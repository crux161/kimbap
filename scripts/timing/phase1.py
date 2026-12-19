#!/usr/bin/env python3
"""Collect and summarize Phase 1 startup timings.

Every Kimbap boot prints CLOCK_BOOTTIME markers for /init, the KVM_RUN probe
and the jailed crosvm launch. This tool gathers those transcripts from nested
QEMU boots or from unattended NUC PXE boots, keeps them as raw files, and
reduces them to a CSV and a gate verdict.

The gate metric is the boot-clock time of KIMBAP_KVM_READY. CLOCK_BOOTTIME
starts during early kernel setup, so it excludes firmware and the kernel's
decompression before timekeeping starts; the transcript cannot see those.
"""

import argparse
import csv
import getpass
import hashlib
import http.server
import json
import math
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

GATE_RUNS = 10
GATE_P95_SECONDS = 0.750
FIELDS = [
    "run", "source", "init_ready", "kvm_ready", "init_to_kvm_ready", "crosvm_launch",
    "l2_ready", "crosvm_exit", "crosvm_status", "launch_to_l2", "launch_to_exit",
    "crosvm_label", "ok", "failure",
]


def parse(path):
    """Reduce one serial transcript or uploaded report to a timing row."""
    marks, failure = {}, ""
    for raw in path.read_text(errors="replace").splitlines():
        fields = raw.replace("\r", "").split("\t")
        if fields[0] == "phase1":  # uploaded reports prefix the startup log
            fields = fields[1:]
        name = fields[0]
        if name == "KIMBAP_KVM_FAILED" and not failure:
            failure = "kvm: " + " ".join(fields[2:])
        if name == "KIMBAP_CROSVM_FAILED" and not failure:
            failure = "crosvm: " + " ".join(fields[2:])
        if name.startswith("KIMBAP_") and len(fields) > 1 and name not in marks:
            try:
                marks[name] = (float(fields[1]), fields[2:])
            except ValueError:
                continue

    def at(name):
        return marks[name][0] if name in marks else None

    def interval(start, end):
        return None if start is None or end is None else end - start

    ready = marks.get("KIMBAP_CROSVM_READY")
    label = ready[1][0] if ready and ready[1] else ""
    exit_mark = marks.get("KIMBAP_CROSVM_EXIT")
    # Only the sandboxed launch counts: the jail is a mandatory startup check.
    ok = at("KIMBAP_KVM_READY") is not None and label == "sandboxed"
    if not ok and not failure:
        failure = "missing KIMBAP_KVM_READY" if at("KIMBAP_KVM_READY") is None else f"crosvm ready label {label or 'missing'}"
    row = {
        "run": path.stem,
        "source": str(path),
        "init_ready": at("KIMBAP_INIT_READY"),
        "kvm_ready": at("KIMBAP_KVM_READY"),
        "crosvm_launch": at("KIMBAP_CROSVM_LAUNCH"),
        "l2_ready": at("KIMBAP_L2_SERIAL"),
        "crosvm_exit": at("KIMBAP_CROSVM_EXIT"),
        "crosvm_status": exit_mark[1][1] if exit_mark and len(exit_mark[1]) > 1 else "",
        "crosvm_label": label,
        "ok": ok,
        "failure": "" if ok else failure,
    }
    row["init_to_kvm_ready"] = interval(row["init_ready"], row["kvm_ready"])
    row["launch_to_l2"] = interval(row["crosvm_launch"], row["l2_ready"])
    row["launch_to_exit"] = interval(row["crosvm_launch"], row["crosvm_exit"])
    return row


def percentile(values, fraction):
    """Nearest-rank percentile, so the reported value is an observed run."""
    ordered = sorted(values)
    return ordered[max(0, math.ceil(fraction * len(ordered)) - 1)]


def summarize(paths, out):
    rows = [parse(path) for path in paths]
    if not rows:
        sys.exit("No transcripts to summarize.")
    out.mkdir(parents=True, exist_ok=True)
    with (out / "timings.csv").open("w", newline="") as stream:
        writer = csv.DictWriter(stream, FIELDS)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: f"{v:.6f}" if isinstance(v, float) else v for k, v in row.items()})

    stats = {}
    for key in ("init_ready", "kvm_ready", "init_to_kvm_ready", "launch_to_l2", "launch_to_exit"):
        values = [row[key] for row in rows if row["ok"] and row[key] is not None]
        if values:
            stats[key] = {
                "n": len(values), "min": min(values), "p50": percentile(values, 0.50),
                "p95": percentile(values, 0.95), "max": max(values),
            }
    passed = sum(row["ok"] for row in rows)
    p95 = stats.get("kvm_ready", {}).get("p95")
    gate = {
        "runs": len(rows),
        "passed": passed,
        "required_runs": GATE_RUNS,
        "kvm_ready_p95": p95,
        "kvm_ready_p95_limit": GATE_P95_SECONDS,
        "pass": len(rows) >= GATE_RUNS and passed == len(rows) and p95 is not None and p95 <= GATE_P95_SECONDS,
    }
    summary = {"gate": gate, "stats": stats, "failures": {r["run"]: r["failure"] for r in rows if not r["ok"]}}
    (out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")

    print(f"{'interval (s)':<22}{'n':>4}{'min':>10}{'p50':>10}{'p95':>10}{'max':>10}")
    for key, value in stats.items():
        print(f"{key:<22}{value['n']:>4}" + "".join(f"{value[q]:>10.6f}" for q in ("min", "p50", "p95", "max")))
    for run, reason in summary["failures"].items():
        print(f"FAILED {run}: {reason}")
    verdict = "PASS" if gate["pass"] else "FAIL"
    print(f"Gate {verdict}: {passed}/{len(rows)} runs reached sandboxed crosvm (need {GATE_RUNS}/{GATE_RUNS}); "
          f"KVM_READY p95 {p95 if p95 is None else f'{p95:.6f}'} s (limit {GATE_P95_SECONDS} s)")
    print(f"Raw timings: {out / 'timings.csv'}  Summary: {out / 'summary.json'}")
    return gate["pass"]


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def write_manifest(out, **fields):
    fields["collector"] = {"os": os.uname().sysname, "machine": os.uname().machine}
    (out / "manifest.json").write_text(json.dumps(fields, indent=2, default=str) + "\n")


def run_qemu(args):
    """Nested lane: repeated direct-kernel KVM boots through the smoke runner."""
    out = args.out
    (out / "runs").mkdir(parents=True, exist_ok=True)
    runner = Path(__file__).resolve().parents[1] / "qemu" / "host.py"
    command = [sys.executable, str(runner), "smoke", "--images", str(args.images), "--accel", args.accel,
               "--timeout", str(args.timeout)]
    started = time.time()
    for index in range(1, args.runs + 1):
        result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        (out / "runs" / f"run-{index:02d}.log").write_bytes(result.stdout)
        print(f"run {index:02d}: exit {result.returncode}", flush=True)
    write_manifest(out, lane="qemu", command=command, runs=args.runs, started=started, finished=time.time(),
                   inputs={name: sha256(args.images / name) for name in ("bzImage", "init.cpio")})
    return summarize(sorted((out / "runs").glob("run-*.log")), out)


def amt_session(args):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from amt import Amt
    password = os.environ.get("KIMBAP_AMT_PASSWORD") or getpass.getpass(f"AMT password for {args.amt_user}@{args.amt_host}: ")
    return Amt(args.amt_host, args.amt_user, password)


def run_amt_check(args):
    """Force one PXE boot and cold-start the NUC, to check AMT access."""
    amt = amt_session(args)
    amt.force_pxe_next_boot()
    print(f"AMT: Force PXE boot set; {amt.cold_boot()} requested.")
    return True


def run_nuc(args):
    """Hardware lane: AMT cold-boots the NUC into PXE once per run.

    For each run, AMT sets a one-time Force PXE boot and power-cycles the
    host, so every start is cold and skips the firmware boot menu. The first
    report after each cycle is that run; later uploads from the same boot are
    ignored. The PXE server stops after the last run, leaving the NUC at its
    console shell.
    """
    out = args.out
    reports = out / "runs"
    tftp = out / "tftp"
    reports.mkdir(parents=True, exist_ok=True)
    tftp.mkdir(parents=True, exist_ok=True)
    bootfile = "kimbap-timing.efi"
    shutil.copyfile(args.image, tftp / bootfile)
    token = args.token_file.read_text().strip()
    host, port = args.listen.rsplit(":", 1)
    amt = amt_session(args)
    state = {"awaiting": 0, "received": []}
    arrived = threading.Condition()

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            if self.path != f"/report/{token}":
                self.send_response(404)
                self.end_headers()
                return
            data = self.rfile.read(int(self.headers["Content-Length"]))
            with arrived:
                run = state["awaiting"]
                if run:
                    (reports / f"run-{run:02d}.log").write_bytes(data)
                    state["received"].append({"run": run, "received": time.time(), "client": self.client_address[0]})
                    state["awaiting"] = 0
                    arrived.notify_all()
            if run:
                print(f"run {run:02d}: report from {self.client_address[0]} ({len(data)} bytes)", flush=True)
            self.send_response(200)
            self.send_header("Content-Length", "3")
            self.end_headers()
            self.wfile.write(b"OK\n")

    server = http.server.HTTPServer((host, int(port)), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    environment = dict(os.environ, PXEHOST_TFTP_ROOT=str(tftp), PXEHOST_BOOTFILE=bootfile)
    started = time.time()
    cycles = []
    with (out / "pxe.log").open("wb") as log:
        pxe = subprocess.Popen([str(args.pxehost)], env=environment, stdout=log, stderr=subprocess.STDOUT)
    print(f"Serving {args.image} ({sha256(args.image)}) for {args.runs} AMT cold boots.", flush=True)
    try:
        for run in range(1, args.runs + 1):
            if pxe.poll() is not None:
                sys.exit(f"PXE server exited with {pxe.returncode}; see {out / 'pxe.log'}")
            with arrived:
                state["awaiting"] = run
            amt.force_pxe_next_boot()
            action = amt.cold_boot()
            cycles.append({"run": run, "requested": time.time(), "action": action})
            print(f"run {run:02d}: AMT {action} with Force PXE", flush=True)
            with arrived:
                if not arrived.wait_for(lambda: state["awaiting"] == 0, timeout=args.boot_timeout):
                    state["awaiting"] = 0
                    print(f"run {run:02d}: no report within {args.boot_timeout:g} s; stopping.", flush=True)
                    break
            # Let the uploaded boot settle before the next power cycle.
            time.sleep(args.settle)
    finally:
        pxe.send_signal(signal.SIGINT)
        try:
            pxe.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pxe.kill()
        server.shutdown()
    print("PXE server stopped; the NUC stays at its console shell.", flush=True)
    write_manifest(out, lane="nuc-amt", image=str(args.image), image_sha256=sha256(args.image), runs=args.runs,
                   started=started, finished=time.time(), cycles=cycles, reports=state["received"])
    if not state["received"]:
        sys.exit("No reports arrived.")
    return summarize(sorted(reports.glob("run-*.log")), out)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)

    summary = commands.add_parser("summarize", help="reduce saved transcripts or reports")
    summary.add_argument("paths", nargs="+", type=Path)
    summary.add_argument("--out", type=Path, required=True)

    qemu = commands.add_parser("qemu", help="nested lane on an amd64 Linux KVM runner")
    qemu.add_argument("--images", type=Path, required=True)
    qemu.add_argument("--runs", type=int, default=GATE_RUNS)
    qemu.add_argument("--accel", choices=("kvm", "tcg"), default="kvm")
    qemu.add_argument("--timeout", type=float, default=90)
    qemu.add_argument("--out", type=Path, required=True)

    def amt_options(command):
        command.add_argument("--amt-host", required=True, help="the NUC's AMT address")
        command.add_argument("--amt-user", default="admin")

    check = commands.add_parser("amt-check", help="force one PXE boot and cold-start the NUC through AMT")
    amt_options(check)

    nuc = commands.add_parser("nuc", help="hardware lane: AMT cold boots into PXE")
    amt_options(nuc)
    nuc.add_argument("--image", type=Path, required=True, help="nuc-verify.efi built with the upload URL")
    nuc.add_argument("--token-file", type=Path, required=True, help="token baked into the image's upload URL")
    nuc.add_argument("--listen", required=True, help="receiver IPv4:port from the image's upload URL")
    nuc.add_argument("--pxehost", type=Path, required=True)
    nuc.add_argument("--runs", type=int, default=GATE_RUNS)
    nuc.add_argument("--boot-timeout", type=float, default=240)
    nuc.add_argument("--settle", type=float, default=5)
    nuc.add_argument("--out", type=Path, required=True)

    args = parser.parse_args()
    if args.command == "summarize":
        paths = [p for path in args.paths for p in (sorted(path.glob("*.log")) if path.is_dir() else [path])]
        passed = summarize(paths, args.out)
    elif args.command == "qemu":
        passed = run_qemu(args)
    elif args.command == "amt-check":
        passed = run_amt_check(args)
    else:
        passed = run_nuc(args)
    sys.exit(0 if passed else 1)


if __name__ == "__main__":
    main()
