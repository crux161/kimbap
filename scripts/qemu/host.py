#!/usr/bin/env python3
"""Boot the Phase 0 host, with a serial marker check in smoke mode."""

import argparse
import hashlib
import os
import platform
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path


def preflight(qemu, accelerator):
    available = subprocess.run(
        [qemu, "-accel", "help"], check=True, text=True, stdout=subprocess.PIPE
    ).stdout.split()
    if accelerator not in available:
        sys.exit(f"{qemu} lacks {accelerator} acceleration. Run KVM on amd64 Linux or use --accel tcg for a functional smoke.")
    if accelerator == "tcg":
        return
    if platform.system() != "Linux" or platform.machine() != "x86_64":
        sys.exit("Nested KVM requires an amd64 Linux L0.")
    if not os.access("/dev/kvm", os.R_OK | os.W_OK):
        sys.exit("L0 /dev/kvm is missing or inaccessible.")
    nested = [Path(f"/sys/module/kvm_{vendor}/parameters/nested") for vendor in ("intel", "amd")]
    if not any(path.is_file() and path.read_text().strip() in ("Y", "1") for path in nested):
        sys.exit("Enable nesting in the L0 kvm_intel or kvm_amd driver.")


def smoke(command, markers, timeout):
    try:
        result = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as error:
        sys.stdout.buffer.write(error.stdout or b"")
        sys.exit(f"QEMU did not exit within {timeout:g} seconds.")
    sys.stdout.buffer.write(result.stdout)
    sys.stdout.flush()
    # Markers may carry tab-separated timestamps.
    lines = {line.split(b"\t", 1)[0].strip() for line in result.stdout.splitlines()}
    missing = markers - lines
    if result.returncode or missing:
        sys.exit(f"QEMU exit {result.returncode}. Missing serial markers: {sorted(missing)}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("run", "smoke"))
    parser.add_argument("--images", type=Path, default=Path("out/genkernel"))
    parser.add_argument("--qemu", default="qemu-system-x86_64")
    parser.add_argument("--accel", choices=("kvm", "tcg"), default="kvm")
    parser.add_argument("--ovmf-code", type=Path)
    parser.add_argument("--ovmf-vars", type=Path)
    parser.add_argument("--timeout", type=float, default=90)
    parser.add_argument("--attempts", type=int, default=1)
    args = parser.parse_args()
    if bool(args.ovmf_code) != bool(args.ovmf_vars):
        parser.error("pass both --ovmf-code and --ovmf-vars for an EFI boot")
    if args.timeout <= 0 or args.attempts < 1:
        parser.error("--timeout and --attempts must be positive")

    qemu = shutil.which(args.qemu)
    if qemu is None:
        sys.exit(f"{args.qemu} is missing from PATH.")
    preflight(qemu, args.accel)
    kernel = args.images / "bzImage"
    initramfs = args.images / "init.cpio"
    paths = [kernel, initramfs]
    if args.ovmf_code:
        paths.extend([args.ovmf_code, args.ovmf_vars])
    for path in paths:
        if not path.is_file():
            sys.exit(f"Missing boot input: {path}")
        with path.open("rb") as stream:
            print(hashlib.file_digest(stream, "sha256").hexdigest(), path, flush=True)

    cmdline = "console=ttyS0,115200 earlycon=uart8250,io,0x3f8,115200 rdinit=/init"
    if args.mode == "smoke":
        cmdline += " kimbap.smoke=1"
    command = [
        qemu, "-machine", f"pc-q35-9.2,accel={args.accel}",
        "-cpu", "host" if args.accel == "kvm" else "max",
        "-smp", "4", "-m", "4096",
        "-kernel", str(kernel), "-initrd", str(initramfs), "-append", cmdline,
        "-display", "none", "-serial", "stdio", "-monitor", "none", "-nic", "none",
        "-no-reboot",
    ]
    markers = {b"KIMBAP_INIT_READY"}
    if args.accel == "kvm":
        markers.add(b"KIMBAP_KVM_DEVICE_PRESENT")
        markers.add(b"KIMBAP_KVM_READY")
        markers.add(b"KIMBAP_CROSVM_READY")
    if args.ovmf_code:
        markers.add(b"KIMBAP_EFI_BOOT")

    for _ in range(args.attempts if args.mode == "smoke" else 1):
        with tempfile.TemporaryDirectory(prefix="kimbap-qemu-") as temporary:
            invocation = command.copy()
            if args.ovmf_code:
                varstore = shutil.copyfile(args.ovmf_vars, Path(temporary) / "OVMF_VARS.fd")
                code = str(args.ovmf_code).replace(",", ",,")
                variables = str(varstore).replace(",", ",,")
                invocation.extend([
                    "-drive", f"if=pflash,unit=0,format=raw,readonly=on,file={code}",
                    "-drive", f"if=pflash,unit=1,format=raw,file={variables}",
                ])
            print(shlex.join(invocation), flush=True)
            if args.mode == "run":
                sys.exit(subprocess.call(invocation))
            smoke(invocation, markers, args.timeout)


if __name__ == "__main__":
    main()
