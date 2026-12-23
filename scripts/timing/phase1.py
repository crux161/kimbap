#!/usr/bin/env python3
"""Collect and summarize Phase 1 and Phase 2 startup timings.

Every Kimbap boot prints CLOCK_BOOTTIME markers for /init, the KVM_RUN probe
and the jailed crosvm launch. This tool gathers those transcripts from nested
QEMU boots or from unattended NUC PXE boots, keeps them as raw files, and
reduces them to a CSV and a gate verdict.

The gate metric is the boot-clock time of KIMBAP_KVM_READY. CLOCK_BOOTTIME
starts during early kernel setup, so it excludes firmware and the kernel's
decompression before timekeeping starts; the transcript cannot see those.

With --phase 2 a run must also boot KUMO under the sandboxed crosvm to Sora's
serving marker within PHASE2_LIMIT_SECONDS of its launch. With --console the
sandboxed Phase 3 console, data disk, virtio-console, network, driver restart
and routed network checks (host/tools/kimbap-console.c and kimbap-net.c) must pass
too. The
routed check needs an echo server on this machine, which the nuc lane runs one
port above the receiver. The run counts only if that server saw the transfer
come from the NUC's address.

The nuc lane's --cycles N adds N boots in which KUMO asks, over Baton, to switch
the whole machine off or to reboot it, in turn. Each boot asks this machine which
(`GET` on the report's address), has KUMO write 64 MiB first, and checks them again
before PID 1 acts. The boot after it is the proof: AMT must find the NUC off, or a
report with a new boot ID must arrive without AMT doing anything.

The nuc lane's --load SECONDS adds one boot in which a single guest works on its
disk, network, Baton and consoles for that long, and reduces it to load.json. The
gate needs half an hour.
"""

import argparse
import csv
import getpass
import hashlib
import http.server
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

GATE_RUNS = 10
GATE_P95_SECONDS = 0.750
PHASE2_LIMIT_SECONDS = 30.0
GATE_CYCLES = 10  # of each kind
GATE_LOAD_SECONDS = 1800.0
LOAD_ROUND_LIMIT = 60.0  # a slower round means that something stood still
LOAD_GROWTH_MIB = 8.0  # in guest RAM after the first tenth of the rounds; a leak adds up to far more
POWER_OFF_SECONDS = 12.0  # from a report to the NUC being off
REBOOT_SECONDS = 180.0  # from a report to the next boot asking for its plan
ROUTE_BYTES = 4 << 20  # what launch_route in host/initramfs/startup sends
NIJIGUMO_BANNER = "NIJIGUMO Boot Loader"
FIELDS = [
    "run", "source", "init_ready", "kvm_ready", "init_to_kvm_ready", "crosvm_launch",
    "l2_ready", "crosvm_exit", "crosvm_status", "launch_to_l2", "launch_to_exit",
    "crosvm_label", "kumo_launch", "kumo_banner", "kumo_ready", "kumo_exit", "kumo_status",
    "launch_to_banner", "launch_to_sora", "kumo_label", "ok", "failure",
]


def parse(path, phase=1, console=False):
    """Reduce one serial transcript or uploaded report to a timing row."""
    marks, failure, kumo_failure, banner = {}, "", "", None
    for raw in path.read_text(errors="replace").splitlines():
        fields = raw.replace("\r", "").split("\t")
        if fields[0] == "phase1":  # uploaded reports prefix the startup log
            fields = fields[1:]
        name = fields[0]
        if name == "KIMBAP_KVM_FAILED" and not failure:
            failure = "kvm: " + " ".join(fields[2:])
        if name == "KIMBAP_CROSVM_FAILED" and not failure:
            failure = "crosvm: " + " ".join(fields[2:])
        if name == "KIMBAP_KUMO_FAILED" and not kumo_failure:
            kumo_failure = "kumo: " + " ".join(fields[2:])
        # The first Nijigumo banner of the sandboxed launch, the one the gate counts.
        if (name == "KIMBAP_KUMO_SERIAL" and banner is None and len(fields) > 3
                and fields[2] == "sandboxed" and NIJIGUMO_BANNER in fields[3]):
            try:
                banner = float(fields[1])
            except ValueError:
                pass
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

    kumo_ready = marks.get("KIMBAP_KUMO_READY")
    kumo_exit = marks.get("KIMBAP_KUMO_EXIT")
    row.update({
        "kumo_launch": at("KIMBAP_KUMO_LAUNCH"),
        "kumo_banner": banner,
        "kumo_ready": at("KIMBAP_KUMO_READY"),
        "kumo_exit": at("KIMBAP_KUMO_EXIT"),
        "kumo_status": kumo_exit[1][1] if kumo_exit and len(kumo_exit[1]) > 1 else "",
        "kumo_label": kumo_ready[1][0] if kumo_ready and kumo_ready[1] else "",
    })
    # KIMBAP_KUMO_LAUNCH's first occurrence is the sandboxed launch.
    row["launch_to_banner"] = interval(row["kumo_launch"], banner)
    row["launch_to_sora"] = interval(row["kumo_launch"], row["kumo_ready"])
    if phase == 2 and row["ok"]:
        sora = row["launch_to_sora"]
        if row["kumo_label"] != "sandboxed":
            row["ok"] = False
            row["failure"] = kumo_failure or f"kumo ready label {row['kumo_label'] or 'missing'}"
        elif sora is None or sora > PHASE2_LIMIT_SECONDS:
            row["ok"] = False
            row["failure"] = f"kumo launch to Sora {sora} s exceeds {PHASE2_LIMIT_SECONDS} s"
    if console and row["ok"]:
        # The first label seen is the sandboxed launch; an unsandboxed retry does not count.
        ready = marks.get("KIMBAP_CONSOLE_READY")
        if not ready or ready[1][:1] != ["sandboxed"]:
            failed = marks.get("KIMBAP_CONSOLE_FAILED")
            row["ok"] = False
            row["failure"] = "console: " + (" ".join(failed[1]) if failed else "no KIMBAP_CONSOLE_READY")
        elif marks.get("KIMBAP_DATA_READY", (0, []))[1][:1] != ["sandboxed"]:
            failed = marks.get("KIMBAP_CONSOLE_FAILED")
            row["ok"] = False
            row["failure"] = "data disk: " + (" ".join(failed[1]) if failed else "no KIMBAP_DATA_READY")
        elif marks.get("KIMBAP_VCON_READY", (0, []))[1][:1] != ["sandboxed"]:
            failed = marks.get("KIMBAP_CONSOLE_FAILED")
            row["ok"] = False
            row["failure"] = "virtio-console: " + (" ".join(failed[1]) if failed else "no KIMBAP_VCON_READY")
        elif marks.get("KIMBAP_NET_READY", (0, []))[1][:1] != ["sandboxed"]:
            failed = marks.get("KIMBAP_NET_FAILED") or marks.get("KIMBAP_CONSOLE_FAILED")
            row["ok"] = False
            row["failure"] = "network: " + (" ".join(failed[1]) if failed else "no KIMBAP_NET_READY")
        elif marks.get("KIMBAP_BATON_READY", (0, []))[1][:1] != ["sandboxed"]:
            failed = marks.get("KIMBAP_BATON_FAILED") or marks.get("KIMBAP_CONSOLE_FAILED")
            row["ok"] = False
            row["failure"] = "Baton: " + (" ".join(failed[1]) if failed else "no KIMBAP_BATON_READY")
        elif marks.get("KIMBAP_ROUTE_READY", (0, []))[1][:1] != ["sandboxed"]:
            failed = marks.get("KIMBAP_ROUTE_FAILED")
            row["ok"] = False
            row["failure"] = "routed network: " + (" ".join(failed[1]) if failed else "no KIMBAP_ROUTE_READY")
        elif marks.get("KIMBAP_RESTART_READY", (0, []))[1][:1] != ["sandboxed"]:
            failed = marks.get("KIMBAP_CONSOLE_FAILED") or marks.get("KIMBAP_RESTART_FAILED")
            row["ok"] = False
            row["failure"] = "driver restart: " + (" ".join(failed[1]) if failed else "no KIMBAP_RESTART_READY")
    return row


def parse_cycle(path, transition):
    """One boot of the power cycles: its boot ID, and what is wrong with it."""
    marks = {}
    for raw in path.read_text(errors="replace").splitlines():
        fields = raw.replace("\r", "").split("\t")
        if fields[:1] == ["phase1"] and len(fields) > 3 and fields[1].startswith("KIMBAP_"):
            marks.setdefault(fields[1], []).append(fields[3:])
    boot = marks.get("KIMBAP_BOOT_ID", [[""]])[0][0]
    row = parse(path, 2)
    if not boot or not row["ok"]:
        return boot, row["failure"] or "no boot ID"
    if transition == "stay":
        return boot, ""
    if ["sandboxed", transition] not in marks.get("KIMBAP_POWER_READY", []):
        failed = marks.get("KIMBAP_POWER_FAILED") or marks.get("KIMBAP_CONSOLE_FAILED") or [["no KIMBAP_POWER_READY"]]
        return boot, " ".join(failed[0])
    # crosvm ends with 0 after a power-off. Its source maps a reset to 32; the NUC has shown 0.
    status = [mark[1] for mark in marks.get("KIMBAP_CONSOLE_EXIT", []) if mark[0] == "power-sandboxed"]
    if len(status) != 1 or status[0] not in (("0",) if transition == "poweroff" else ("0", "32")):
        return boot, f"crosvm status {status}"
    return boot, ""


def summarize_cycles(boots, out):
    """`boots` are the power boots and the one after the last, in order."""
    rows, passed = [], {"poweroff": 0, "reboot": 0}
    for this, after in zip(boots, boots[1:]):
        boot, failure = parse_cycle(this["path"], this["transition"]) if this["path"] else ("", "no report")
        next_boot = parse_cycle(after["path"], "stay")[0] if after["path"] else ""
        expected = "power on" if this["transition"] == "poweroff" else "none"
        if not failure and after["action"] != expected:
            failure = f"AMT action before the next boot: {after['action']}, not {expected}"
        if not failure and (not next_boot or next_boot == boot):
            failure = f"next boot ID {next_boot or 'missing'}"
        passed[this["transition"]] += not failure
        rows.append({"cycle": len(rows) + 1, "transition": this["transition"], "boot_id": boot,
                     "next_action": after["action"], "next_boot_id": next_boot,
                     "seconds_to_next": round(after["asked"] - this["received"], 1)
                     if after["asked"] and this["received"] else None, "failure": failure})
        if failure:
            print(f"FAILED cycle {len(rows):02d} ({this['transition']}): {failure}")
    count = {kind: sum(row["transition"] == kind for row in rows) for kind in passed}
    good = all(passed[kind] == count[kind] >= GATE_CYCLES for kind in passed)
    (out / "cycles.json").write_text(json.dumps({"pass": good, "cycles": rows}, indent=2) + "\n")
    print(f"Power cycle gate {'PASS' if good else 'FAIL'}: " + ", ".join(
        f"{passed[kind]}/{count[kind]} {kind}" for kind in passed) + f" (need {GATE_CYCLES} of each)")
    return good


def summarize_load(path, out):
    """The boot that worked for a long time: one line per round, and a verdict."""
    row, rounds, done, launch, failure = parse(path, 2), [], None, 0, ""
    ready, failed = False, []
    for raw in path.read_text(errors="replace").splitlines():
        fields = raw.replace("\r", "").split("\t")
        if fields[0] == "phase1":
            fields = fields[1:]
        if len(fields) < 3 or not fields[0].startswith("KIMBAP_"):
            continue
        text = fields[3] if len(fields) > 3 else ""
        if fields[0] == "KIMBAP_LOAD_READY":
            ready = fields[2] == "sandboxed"
        elif fields[2] != "load-sandboxed":
            continue
        elif fields[0] == "KIMBAP_CONSOLE_LAUNCH":
            launch += 1
        elif fields[0].endswith("_FAILED"):
            failed.append(text)
        elif fields[0] == "KIMBAP_CONSOLE_LOAD":
            if found := re.fullmatch(r"round (\d+) write ([\d.]+) s read ([\d.]+) s all ([\d.]+) s, "
                                     r"guest RAM ([\d.]+) MiB, host free (\d+) MiB", text):
                rounds.append(dict(zip(("round", "write", "read", "all", "guest_mib", "host_free_mib"),
                                       map(float, found.groups()))))
            elif found := re.fullmatch(r"done: (\d+) rounds in ([\d.]+) s, (\d+) lease renewals", text):
                done = {"rounds": int(found[1]), "seconds": float(found[2]), "renewals": int(found[3])}
    slowest = max((r["all"] for r in rounds), default=0)
    if not row["ok"]:
        failure = row["failure"]
    elif not ready or failed or not done:
        failure = (", ".join(failed) or "no KIMBAP_LOAD_READY") + f" after {len(rounds)} rounds"
    elif launch != 1 or [r["round"] for r in rounds] != list(range(1, done["rounds"] + 1)):
        failure = f"{launch} launches, {len(rounds)} of {done['rounds']} rounds reported"
    elif done["seconds"] < GATE_LOAD_SECONDS:
        failure = f"{done['seconds']:.0f} s is less than {GATE_LOAD_SECONDS:.0f} s"
    elif not done["renewals"]:
        failure = "the lease was never renewed"
    elif slowest > LOAD_ROUND_LIMIT:
        failure = f"a round took {slowest} s"
    elif (grown := rounds[-1]["guest_mib"] - rounds[len(rounds) // 10]["guest_mib"]) > LOAD_GROWTH_MIB:
        failure = f"KUMO's memory grew by {grown:.1f} MiB after the first tenth of the rounds"
    (out / "load.json").write_text(json.dumps({"pass": not failure, "failure": failure, "done": done, "rounds": rounds},
                                              indent=1) + "\n")
    if rounds:
        first, last = rounds[:len(rounds) // 10 or 1], rounds[-(len(rounds) // 10 or 1):]
        for key in ("write", "read", "all", "guest_mib", "host_free_mib"):
            print(f"{key:<14} first tenth {percentile([r[key] for r in first], 0.5):>9.2f}  last tenth "
                  f"{percentile([r[key] for r in last], 0.5):>9.2f}  max {max(r[key] for r in rounds):>9.2f}")
    print(f"Sustained I/O gate {'FAIL: ' + failure if failure else 'PASS'}"
          + (f": {done['rounds']} rounds in {done['seconds']:.0f} s, {done['renewals']} lease renewals" if done else ""))
    return not failure


def percentile(values, fraction):
    """Nearest-rank percentile, so the reported value is an observed run."""
    ordered = sorted(values)
    return ordered[max(0, math.ceil(fraction * len(ordered)) - 1)]


def summarize(paths, out, phase=1, console=False):
    rows = [parse(path, phase, console) for path in paths]
    if not rows:
        sys.exit("No transcripts to summarize.")
    out.mkdir(parents=True, exist_ok=True)
    with (out / "timings.csv").open("w", newline="") as stream:
        writer = csv.DictWriter(stream, FIELDS)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: f"{v:.6f}" if isinstance(v, float) else v for k, v in row.items()})

    stats = {}
    keys = ["init_ready", "kvm_ready", "init_to_kvm_ready", "launch_to_l2", "launch_to_exit"]
    if phase == 2:
        keys += ["launch_to_banner", "launch_to_sora", "kumo_ready"]
    for key in keys:
        values = [row[key] for row in rows if row["ok"] and row[key] is not None]
        if values:
            stats[key] = {
                "n": len(values), "min": min(values), "p50": percentile(values, 0.50),
                "p95": percentile(values, 0.95), "max": max(values),
            }
    passed = sum(row["ok"] for row in rows)
    p95 = stats.get("kvm_ready", {}).get("p95")
    gate = {
        "phase": phase,
        "console": console,
        "runs": len(rows),
        "passed": passed,
        "required_runs": GATE_RUNS,
        "kvm_ready_p95": p95,
        "kvm_ready_p95_limit": GATE_P95_SECONDS,
        "pass": len(rows) >= GATE_RUNS and passed == len(rows) and p95 is not None and p95 <= GATE_P95_SECONDS,
    }
    if phase == 2:
        gate["launch_to_sora_limit"] = PHASE2_LIMIT_SECONDS
        gate["launch_to_sora_max"] = stats.get("launch_to_sora", {}).get("max")
    summary = {"gate": gate, "stats": stats, "failures": {r["run"]: r["failure"] for r in rows if not r["ok"]}}
    (out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")

    print(f"{'interval (s)':<22}{'n':>4}{'min':>10}{'p50':>10}{'p95':>10}{'max':>10}")
    for key, value in stats.items():
        print(f"{key:<22}{value['n']:>4}" + "".join(f"{value[q]:>10.6f}" for q in ("min", "p50", "p95", "max")))
    for run, reason in summary["failures"].items():
        print(f"FAILED {run}: {reason}")
    verdict = "PASS" if gate["pass"] else "FAIL"
    reached = "Sora under sandboxed crosvm" if phase == 2 else "sandboxed crosvm"
    if console:
        reached += " and passed the console, data disk, virtio-console, network, Baton, driver restart and routed network checks"
    print(f"Phase {phase} gate {verdict}: {passed}/{len(rows)} runs reached {reached} (need {GATE_RUNS}/{GATE_RUNS}); "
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
    return summarize(sorted((out / "runs").glob("run-*.log")), out, args.phase, args.console)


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
    console shell. Power cycles come after the runs; see the top of this file.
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
    # Every boot of this session, in order.
    boots = [{"checks": "all", "transition": "stay"} for _ in range(args.runs)]
    boots += [{"checks": "power", "transition": ("poweroff", "reboot")[n % 2]} for n in range(args.cycles)]
    if args.cycles:
        boots.append({"checks": "none", "transition": "stay"})
    if args.load:
        boots.append({"checks": "load", "transition": "stay"})
    for number, boot in enumerate(boots, 1):
        boot.update(name=f"run-{number:02d}" if boot["checks"] == "all" else "load" if boot["checks"] == "load" else f"cycle-{number - args.runs:02d}",
                    path=None, asked=None, received=None, action="none")
    state = {"awaiting": 0, "received": []}
    arrived = threading.Condition()

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            """A boot asks what it should do."""
            run = state["awaiting"]
            if self.path != f"/report/{token}" or not run:
                self.send_response(404)
                self.end_headers()
                return
            boot = boots[run - 1]
            with arrived:
                boot["asked"] = boot["asked"] or time.time()
                arrived.notify_all()
            plan = f"{boot['checks']} {boot['transition']}{f' {args.load}' * (boot['checks'] == 'load')}\n".encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(plan)))
            self.end_headers()
            self.wfile.write(plan)

        def do_POST(self):
            if self.path != f"/report/{token}":
                self.send_response(404)
                self.end_headers()
                return
            data = self.rfile.read(int(self.headers["Content-Length"]))
            with arrived:
                run = state["awaiting"]
                if run:
                    boot = boots[run - 1]
                    boot["path"], boot["received"] = reports / f"{boot['name']}.log", time.time()
                    boot["path"].write_bytes(data)
                    state["received"].append({"run": run, "received": time.time(), "client": self.client_address[0]})
                    state["awaiting"] = 0
                    arrived.notify_all()
            if run:
                print(f"{boot['name']}: report from {self.client_address[0]} ({len(data)} bytes)", flush=True)
                if boot["transition"] == "reboot":
                    # The NUC reboots by itself once it has this answer, and must find PXE again.
                    amt.force_pxe_next_boot()
            self.send_response(200)
            self.send_header("Content-Length", "3")
            self.end_headers()
            self.wfile.write(b"OK\n")

    server = http.server.HTTPServer((host, int(port)), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    # What the guest's routed network must reach. It closes with this process.
    echoes, peer = [], None
    if args.console:
        peer = subprocess.Popen([sys.executable, str(Path(__file__).resolve().parents[1] / "debug/kumo-peer.py"),
                                 "--bind", host, "--port", str(int(port) + 1)],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        if not peer.stdout.readline().startswith("ports "):
            sys.exit(f"The echo server could not listen on {host}:{int(port) + 1}.")

        def collect():
            for line in peer.stdout:
                _, size, digest, client = line.split()
                echoes.append({"run": state["awaiting"], "bytes": int(size), "sha256": digest, "client": client})
                print(f"run {state['awaiting']:02d}: {size} bytes echoed to {client}", flush=True)
        threading.Thread(target=collect, daemon=True).start()
    environment = dict(os.environ, PXEHOST_TFTP_ROOT=str(tftp), PXEHOST_BOOTFILE=bootfile)
    started = time.time()
    cycles = []
    with (out / "pxe.log").open("wb") as log:
        pxe = subprocess.Popen([str(args.pxehost)], env=environment, stdout=log, stderr=subprocess.STDOUT)
    print(f"Serving {args.image} ({sha256(args.image)}) for {len(boots)} boots.", flush=True)
    try:
        for run, boot in enumerate(boots, 1):
            before = boots[run - 2]["transition"] if run > 1 else "stay"
            if pxe.poll() is not None:
                sys.exit(f"PXE server exited with {pxe.returncode}; see {out / 'pxe.log'}")
            with arrived:
                state["awaiting"] = run
            if before == "reboot":
                with arrived:
                    alone = arrived.wait_for(lambda: boot["asked"], timeout=REBOOT_SECONDS)
                print(f"{boot['name']}: " + ("the NUC rebooted by itself" if alone else
                                             f"no sign of the NUC {REBOOT_SECONDS:g} s after its reboot"), flush=True)
            if before != "reboot" or not alone:
                amt.force_pxe_next_boot()
                boot["action"] = amt.cold_boot()
                print(f"{boot['name']}: AMT {boot['action']} with Force PXE", flush=True)
            cycles.append({"boot": boot["name"], "requested": time.time(), "action": boot["action"]})
            with arrived:
                limit = args.boot_timeout + (args.load if boot["checks"] == "load" else 0)
                if not arrived.wait_for(lambda: state["awaiting"] == 0, timeout=limit):
                    state["awaiting"] = 0
                    print(f"{boot['name']}: no report within {limit:g} s; stopping.", flush=True)
                    break
            if boot["action"] != {"stay": boot["action"], "poweroff": "power on", "reboot": "none"}[before]:
                print(f"{boot['name']}: the {before} before it did not happen; stopping.", flush=True)
                break
            # Let the uploaded boot settle before the next power cycle.
            time.sleep(POWER_OFF_SECONDS if boot["transition"] == "poweroff" else
                       0 if boot["transition"] == "reboot" else args.settle)
    finally:
        pxe.send_signal(signal.SIGINT)
        try:
            pxe.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pxe.kill()
        server.shutdown()
        if peer:
            peer.stdin.close()
            peer.wait(timeout=10)
    print("PXE server stopped; the NUC stays at its console shell.", flush=True)
    write_manifest(out, lane="nuc-amt", image=str(args.image), image_sha256=sha256(args.image), runs=args.runs,
                   started=started, finished=time.time(), cycles=cycles, reports=state["received"], echoes=echoes)
    if not state["received"]:
        sys.exit("No reports arrived.")
    passed = True
    if args.runs:
        passed = summarize(sorted(reports.glob("run-*.log")), out, args.phase, args.console)
    if args.cycles:
        passed = summarize_cycles(boots[args.runs:min(run, args.runs + args.cycles + 1)], out) and passed
    if args.load:
        if boots[-1]["path"]:
            passed = summarize_load(boots[-1]["path"], out) and passed
        else:
            print("Sustained I/O gate FAIL: no report")
            passed = False
    for report in state["received"][:args.runs] if args.console else ():
        # The guest checks the bytes; this end checks who it appears to be.
        seen = [e for e in echoes if e["run"] == report["run"] and e["bytes"] == ROUTE_BYTES]
        if not seen or any(e["client"] != report["client"] for e in seen):
            print(f"FAILED run-{report['run']:02d}: no {ROUTE_BYTES}-byte echo from {report['client']}: {seen}")
            passed = False
    return passed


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
    nuc.add_argument("--cycles", type=int, default=0, help="boots that end in a power-off or a reboot, in turn")
    nuc.add_argument("--load", type=int, default=0, metavar="SECONDS", help="one more boot of sustained I/O; the gate needs 1800")
    nuc.add_argument("--boot-timeout", type=float, default=240)
    nuc.add_argument("--settle", type=float, default=5)
    nuc.add_argument("--out", type=Path, required=True)

    for command in (summary, qemu, nuc):
        command.add_argument("--phase", type=int, choices=(1, 2), default=1,
                             help="2 also requires KUMO to reach Sora under sandboxed crosvm")
        command.add_argument("--console", action="store_true",
                             help="also require the Phase 3 console, data disk, virtio-console, network, Baton, driver restart and routed network checks (images built with KUMO_CONSOLE)")

    args = parser.parse_args()
    if args.command == "summarize":
        paths = [p for path in args.paths for p in (sorted(path.glob("*.log")) if path.is_dir() else [path])]
        passed = summarize(paths, args.out, args.phase, args.console)
    elif args.command == "qemu":
        passed = run_qemu(args)
    elif args.command == "amt-check":
        passed = run_amt_check(args)
    else:
        passed = run_nuc(args)
    sys.exit(0 if passed else 1)


if __name__ == "__main__":
    main()
