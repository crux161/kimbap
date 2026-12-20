#!/usr/bin/env python3
"""Phase 2 debug lane: GDB at KUMO's kernel entry and a symbolized controlled panic.

Runs in the builder (QEMU with OVMF, gdb-multiarch, llvm-symbolizer). From a staged
KUMO ESP it makes two debug disks with build/kumo-esp.py and boots each under QEMU
paused behind its GDB stub (-S -gdb):

  entry  GDB stops at _start_bootinfo (the ELF entry), reads rdi and checks that
         it points at a current-ABI BootInfo: version, regions, kernel placement.
  panic  nijigumo.conf gains `options = kumo.panic_test`, which makes the x86
         kernel panic once COM1 is live (build/kumo-patches/0002). GDB stops in
         core::panicking::panic_fmt, and the caller's return address is
         symbolized against kumo-kernel.elf beside the TOWER: KERNEL PANIC line.

Each lane writes serial.log and gdb.log under --out; the panic lane adds panic.txt,
the symbolized bundle. Exit status 0 means both checks passed.
"""
import argparse
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ABI_VERSION = 5
KERNEL_PHYS = 0x1000000
PANIC_WORD = "kumo.panic_test"
PANIC_LINE = "TOWER: KERNEL PANIC"
PANIC_FN = "_RNvNtCs8ROlWsJZPDz_4core9panicking9panic_fmt"
OVMF_CODE = Path("/usr/share/OVMF/OVMF_CODE_4M.fd")
OVMF_VARS = Path("/usr/share/OVMF/OVMF_VARS_4M.fd")


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def tool(*names):
    for name in names:
        path = shutil.which(name) or shutil.which(name.removesuffix("-19"), path="/usr/lib/llvm-19/bin")
        if path:
            return path
    sys.exit(f"Missing {names[0]}; run this lane in the builder (see README.md).")


def symbol(elf, name):
    nm = tool("llvm-nm-19", "llvm-nm")
    for line in subprocess.run([nm, str(elf)], check=True, capture_output=True, text=True).stdout.splitlines():
        fields = line.split()
        if len(fields) == 3 and fields[2] == name:
            return int(fields[0], 16)
    sys.exit(f"{elf} has no symbol {name}")


def make_disk(staged, work, options):
    tree = work / "esp"
    shutil.copytree(staged, tree)
    if options:
        conf = tree / "EFI" / "KUMO" / "nijigumo.conf"
        conf.write_text(conf.read_text() + f"options = {options}\n")
    disk = work / "esp.img"
    subprocess.run([sys.executable, str(ROOT / "build" / "kumo-esp.py"), str(tree), str(disk)],
                   check=True, stdout=subprocess.DEVNULL)
    return disk


def boot(name, staged, elf, out, options, gdb_body, wait_for, timeout):
    """Boot one debug disk paused behind the GDB stub and run gdb_body against it."""
    lane = out / name
    lane.mkdir(parents=True, exist_ok=True)
    serial = lane / "serial.log"
    with tempfile.TemporaryDirectory() as temp:
        work = Path(temp)
        disk = make_disk(staged, work, options)
        vars_copy = work / "vars.fd"
        shutil.copyfile(OVMF_VARS, vars_copy)
        port = free_port()
        qemu = subprocess.Popen([
            tool("qemu-system-x86_64"), "-M", "q35", "-cpu", "max", "-m", "1088", "-smp", "1",
            "-display", "none", "-vga", "std", "-no-reboot", "-monitor", "none", "-nic", "none",
            "-drive", f"if=pflash,format=raw,unit=0,readonly=on,file={OVMF_CODE}",
            "-drive", f"if=pflash,format=raw,unit=1,file={vars_copy}",
            "-drive", f"if=none,id=esp,format=raw,readonly=on,file={disk}",
            "-device", "virtio-blk-pci,drive=esp,disable-legacy=on,bootindex=1",
            "-serial", f"file:{serial}", "-S", "-gdb", f"tcp:127.0.0.1:{port}",
        ])
        script = lane / "gdb.cmd"
        script.write_text("\n".join([
            "set pagination off", "set confirm off", "set width 0",
            f"file {elf}", f"target remote 127.0.0.1:{port}", *gdb_body, "kill", "quit", "",
        ]))
        try:
            result = subprocess.run([tool("gdb-multiarch"), "-q", "-batch", "-x", str(script)],
                                    capture_output=True, text=True, timeout=timeout)
            log = result.stdout + result.stderr
        except subprocess.TimeoutExpired as err:
            log = (err.stdout or b"").decode(errors="replace") + "\nKIMBAP_GDB_TIMEOUT\n"
        if wait_for:
            # The guest writes the panic report after GDB lets panic_fmt run on.
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline and wait_for not in serial.read_text(errors="replace"):
                time.sleep(0.5)
        qemu.kill()
        qemu.wait()
    (lane / "gdb.log").write_text(log)
    return log, serial.read_text(errors="replace")


def values(log, marker):
    line = next((l for l in log.splitlines() if l.startswith(marker)), None)
    return dict(re.findall(r"(\w+)=(\S+)", line)) if line else None


def entry_lane(args, elf, entry):
    log, transcript = boot("entry", args.staged, elf, args.out, None, [
        f"hbreak *{entry:#x}", "continue",
        'printf "KIMBAP_GDB_ENTRY rip=%#lx rdi=%#lx\\n", $rip, $rdi',
        'printf "KIMBAP_GDB_BOOTINFO version=%u flags=%#x regions_ptr=%#lx regions=%lu '
        'kernel_phys=%#lx kernel_len=%#lx\\n", *(unsigned int *)$rdi, *(unsigned int *)($rdi + 4), '
        '*(unsigned long *)($rdi + 8), *(unsigned long *)($rdi + 16), *(unsigned long *)($rdi + 24), '
        '*(unsigned long *)($rdi + 32)',
        "info symbol $rip",
    ], None, args.timeout)
    hit, info = values(log, "KIMBAP_GDB_ENTRY"), values(log, "KIMBAP_GDB_BOOTINFO")
    problems = []
    if not hit or not info:
        problems.append("GDB did not stop at the entry")
    else:
        rdi = int(hit["rdi"], 16)
        if int(hit["rip"], 16) != entry:
            problems.append(f"stopped at {hit['rip']}, not {entry:#x}")
        if rdi == 0 or rdi % 8:
            problems.append(f"rdi {hit['rdi']} is not an aligned BootInfo pointer")
        if int(info["version"]) != ABI_VERSION:
            problems.append(f"BootInfo version {info['version']}, expected {ABI_VERSION}")
        if int(info["regions"]) == 0 or int(info["regions_ptr"], 16) == 0:
            problems.append("BootInfo has no memory regions")
        if int(info["kernel_phys"], 16) != KERNEL_PHYS or int(info["kernel_len"], 16) == 0:
            problems.append(f"kernel placed at {info['kernel_phys']}+{info['kernel_len']}")
    if "NIJIGUMO Boot Loader" not in transcript:
        problems.append("no Nijigumo banner on COM1")
    verdict = "PASS" if not problems else "FAIL: " + "; ".join(problems)
    print(f"entry  {verdict}")
    if hit and info:
        print(f"       rip {hit['rip']} rdi {hit['rdi']}  BootInfo v{info['version']} flags {info['flags']} "
              f"{info['regions']} regions  kernel {info['kernel_phys']}+{info['kernel_len']}")
    return not problems


def panic_lane(args, elf):
    panic_fn = symbol(elf, PANIC_FN)
    log, transcript = boot("panic", args.staged, elf, args.out, PANIC_WORD, [
        f"hbreak *{panic_fn:#x}", "continue",
        'printf "KIMBAP_GDB_PANIC rip=%#lx caller=%#lx\\n", $rip, *(unsigned long *)$rsp',
        # Detaching resumes the guest, which then prints its panic report on COM1.
        "delete", "detach",
    ], PANIC_LINE, args.timeout)
    hit = values(log, "KIMBAP_GDB_PANIC")
    problems = []
    lines = transcript.splitlines()
    first = next((i for i, line in enumerate(lines) if PANIC_LINE in line), None)
    # The panic line and the message lines the handler prints after it.
    report = lines[first:first + 3] if first is not None else []
    symbolized = ""
    if not hit:
        problems.append("GDB did not stop in panic_fmt")
    else:
        caller = int(hit["caller"], 16)
        # A return address points after the call; symbolize the call itself.
        symbolized = subprocess.run([tool("llvm-symbolizer-19", "llvm-symbolizer"), "--demangle",
                                     f"--obj={elf}", f"{caller - 1:#x}"],
                                    check=True, capture_output=True, text=True).stdout.split("\n")[0]
        if "x86_bring_up" not in symbolized:
            problems.append(f"panic caller {hit['caller']} symbolizes to {symbolized!r}")
    if not report:
        problems.append(f"no {PANIC_LINE} on COM1")
    elif PANIC_WORD not in transcript.split(PANIC_LINE, 1)[1][:400]:
        problems.append("panic report does not name the controlled trigger")
    bundle = [
        f"kernel: {elf}",
        f"trigger: nijigumo.conf options = {PANIC_WORD}",
        f"panic_fmt: {hit['rip'] if hit else '-'}",
        f"caller: {hit['caller'] if hit else '-'} -> {symbolized or '-'}",
        "transcript:",
        *(f"  {line}" for line in report),
    ]
    (args.out / "panic" / "panic.txt").write_text("\n".join(bundle) + "\n")
    verdict = "PASS" if not problems else "FAIL: " + "; ".join(problems)
    print(f"panic  {verdict}")
    print("\n".join("       " + line for line in bundle[2:]))
    return not problems


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--staged", type=Path, default=ROOT / "vendor/kumo/build/images/generic-uefi-x86_64")
    parser.add_argument("--out", type=Path, default=ROOT / "out/kumo-debug")
    parser.add_argument("--lane", choices=("entry", "panic", "both"), default="both")
    parser.add_argument("--timeout", type=float, default=600)
    args = parser.parse_args()
    elf = args.staged / "EFI" / "KUMO" / "kernel" / "kumo-kernel.elf"
    if not elf.is_file():
        sys.exit(f"Missing {elf}. Build KUMO's amd64 image first (see README.md).")
    entry = int(subprocess.run([tool("llvm-readelf-19", "llvm-readelf"), "-h", str(elf)], check=True,
                               capture_output=True, text=True).stdout.split("Entry point address:")[1].split()[0], 16)
    if entry != symbol(elf, "_start_bootinfo"):
        sys.exit(f"{elf} entry {entry:#x} is not _start_bootinfo")
    args.out.mkdir(parents=True, exist_ok=True)
    ok = True
    if args.lane in ("entry", "both"):
        ok &= entry_lane(args, elf, entry)
    if args.lane in ("panic", "both"):
        ok &= panic_lane(args, elf)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
