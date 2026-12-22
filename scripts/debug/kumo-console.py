#!/usr/bin/env python3
"""Phase 3 guest lane: amd64 KUMO stays up, answers on COM1 and reads a virtio disk.

  build  Make a throwaway root password under --out (never printed), build KUMO's amd64
         image with it through KUMO_SHADOW, keep that staged ESP and a serving disk (serve.img,
         for KUMO_CONSOLE host images) under --out, and rebuild the normal image so the test account never reaches kumo-esp or the appliance.
  test   Boot four guests under QEMU at once. `serve` carries `options = kumo.serve`: it must
         reach the login prompt, take a login and run commands, hold idle for --hold
         seconds, then still answer. `halt` has no option: it must still print the Phase 2
         marker, so the Phase 2 gate keeps its meaning. `disk` adds a FAT32 data disk: KUMO
         must find it on PCI, mount it and read back a random file exactly, with the
         completions arriving as MSI-X messages. `rodisk` makes that disk read-only: KUMO
         must refuse it.

Needs build/kumo-patches/0001 to 0004 applied to vendor/kumo, and mtools. Exit status 0 means
every check passed. Transcripts land in --out/{serve,halt,disk,rodisk}.log.
"""
import argparse
import os
import pty
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
KUMO = ROOT / "vendor/kumo"
STAGED = KUMO / "build/images/generic-uefi-x86_64"
HALT_MARKER = b"x86_64 MUREX userland online: Sora serving; HALTING."
LIVE_MARKER = b"x86_64 MUREX userland online: Sora serving; console live."
# TOWER lines are the kernel's crash reports; vec=0x3 is its own breakpoint self-test.
CRASHES = (b"TOWER: KERNEL PANIC", b"x86: fatal exception", b"MUREX userland ended")
PROMPT = "\u27c1".encode()
DATA_BYTES = 64 << 20
DATA_FILE = "/media/DISK/DATA.TXT"
# QEMU's trace of a message with vector 0x32, the first of kumo_abi::sys::x86_msi.
MSI_TRACE = re.compile(r"apic_deliver_irq .*\bvector 50\b")
FIRMWARE = (
    (Path("/usr/share/OVMF/OVMF_CODE_4M.fd"), Path("/usr/share/OVMF/OVMF_VARS_4M.fd")),
    (Path("/opt/homebrew/share/qemu/edk2-x86_64-code.fd"), Path("/opt/homebrew/share/qemu/edk2-i386-vars.fd")),
)


def set_password(shadow, password):
    """Drive `cargo xtask passwd root`, which reads only from a terminal."""
    env = dict(os.environ, KUMO_SHADOW=str(shadow))
    pid, fd = pty.fork()
    if pid == 0:
        os.chdir(KUMO)
        os.execvpe("cargo", ["cargo", "xtask", "passwd", "root"], env)
    seen, sent = b"", 0
    prompts = (b"New KUMO password for root: ", b"Retype it: ")
    while True:
        try:
            data = os.read(fd, 4096)
        except OSError:
            break
        if not data:
            break
        seen += data
        if sent < len(prompts) and prompts[sent] in seen:
            time.sleep(0.2)  # the prompt is written just before echo goes off
            os.write(fd, password.encode() + b"\n")
            sent += 1
    if os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]):
        sys.exit("cargo xtask passwd failed:\n" + seen.decode(errors="replace").replace(password, "***"))


def build_image(**extra):
    env = dict(os.environ, KUMO_CONSOLE_LOGLEVEL="7", **extra)
    result = subprocess.run(["cargo", "xtask", "image", "--arch", "x86_64", "--hardware", "generic-uefi-x86_64"],
                            cwd=KUMO, env=env, capture_output=True, text=True)
    if result.returncode:
        sys.exit("KUMO image build failed:\n" + result.stderr[-3000:])


def make_disk(staged, options, tree, disk):
    shutil.copytree(staged, tree)
    if options:
        with (tree / "EFI/KUMO/nijigumo.conf").open("a") as conf:
            conf.write(f"options = {options}\n")
    subprocess.run([sys.executable, str(ROOT / "build/kumo-esp.py"), str(tree), str(disk)],
                   check=True, stdout=subprocess.DEVNULL)


def build(args):
    args.out.mkdir(parents=True, exist_ok=True)
    keep = Path(tempfile.mkdtemp(prefix="image-", dir=args.out))
    password, shadow = secrets.token_hex(12), keep / "shadow"
    set_password(shadow, password)
    secret = keep / "password"
    secret.touch(mode=0o600)
    secret.write_text(password)
    try:
        build_image(KUMO_SHADOW=str(shadow))
        shutil.copytree(STAGED, keep / "esp")
        # The disk a host test image carries (KUMO_CONSOLE in build/phase0.sh).
        with tempfile.TemporaryDirectory() as temp:
            make_disk(keep / "esp", "kumo.serve", Path(temp) / "esp", keep / "serve.img")
    finally:
        build_image()
    (args.out / "current").write_text(keep.name + "\n")
    print(f"build  test image in {keep}; normal image rebuilt in {STAGED}")


def make_data_disk(path):
    """A FAT32 volume with no partition table, holding 64 KiB of random uppercase hex lines."""
    text = "".join(secrets.token_hex(31).upper() + "\n" for _ in range(1024))
    with path.open("wb") as disk:
        disk.truncate(DATA_BYTES)
    subprocess.run(["mformat", "-i", str(path), "-F", "-T", str(DATA_BYTES // 512), "-h", "64", "-s", "32", "::"],
                   check=True)
    subprocess.run(["mcopy", "-i", str(path), "-", "::" + Path(DATA_FILE).name], input=text.encode(), check=True)
    return text


class Guest:
    def __init__(self, name, staged, options, out, work, data=None):
        tree, disk, varstore = work / "esp", work / "esp.img", work / "vars.fd"
        make_disk(staged, options, tree, disk)
        code, template = next((pair for pair in FIRMWARE if pair[0].is_file()), (None, None))
        if not code:
            sys.exit("No OVMF firmware found; install QEMU's or run this lane in the builder.")
        shutil.copyfile(template, varstore)
        self.log, self.data = out / f"{name}.log", b""
        self.trace, extra = work / "trace.log", []
        if data:
            self.text = make_data_disk(work / "data.img")
            extra = ["-drive", f"if=none,id=data,format=raw,file={work / 'data.img'},{data}",
                     "-device", "virtio-blk-pci,drive=data,disable-legacy=on",
                     "-trace", "apic_deliver_irq", "-D", str(self.trace)]
        ours, theirs = socket.socketpair()
        self.sock = ours
        self.sock.settimeout(0.1)
        self.qemu = subprocess.Popen([
            "qemu-system-x86_64", "-M", "q35", "-cpu", "max", "-m", "1088", "-smp", "1",
            "-display", "none", "-vga", "std", "-no-reboot", "-monitor", "none", "-nic", "none",
            "-drive", f"if=pflash,format=raw,unit=0,readonly=on,file={code}",
            "-drive", f"if=pflash,format=raw,unit=1,file={varstore}",
            "-drive", f"if=none,id=esp,format=raw,readonly=on,file={disk}",
            "-device", "virtio-blk-pci,drive=esp,disable-legacy=on,bootindex=1",
            "-chardev", f"socket,id=com1,fd={theirs.fileno()}", "-serial", "chardev:com1", *extra,
        ], pass_fds=(theirs.fileno(),))
        theirs.close()

    def read(self):
        try:
            self.data += self.sock.recv(65536)
        except TimeoutError:
            pass

    def wait(self, wanted, seconds, start=0, count=1):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if self.data[start:].count(wanted) >= count:
                return True
            if self.qemu.poll() is not None:
                return False
            self.read()
        return False

    def quiet(self, seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.read()

    def send(self, line):
        """Type one line; returns where its echo and output start in the transcript."""
        start = len(self.data)
        self.sock.sendall(line.encode() + b"\r")
        return start

    def close(self):
        self.qemu.kill()
        self.qemu.wait()
        self.sock.close()
        self.log.write_bytes(self.data)


def login(guest, password):
    yield "serve loop reached", guest.wait(LIVE_MARKER, 120)
    yield "login prompt", guest.wait(b"login: ", 30)
    start = guest.send("root")
    yield "password prompt", guest.wait(b"Password: ", 10, start)
    start = guest.send(password)
    # x86 KUMO ships no /bin/brush, so a login lands in the kumoza shell; this closes its prompt.
    yield "shell after login", guest.wait(PROMPT, 20, start)
    yield "password not echoed", password.encode() not in guest.data


def alive(guest):
    yield "no crash report", not any(mark in guest.data for mark in CRASHES)
    yield "QEMU still running", guest.qemu.poll() is None


def serve_checks(guest, password, hold):
    yield from login(guest, password)
    for label in ("echo round trip", f"echo after {hold} s idle"):
        token = "kimbap-" + secrets.token_hex(4)
        start = guest.send(f"echo {token}")
        # Once as the terminal's echo of the typing, once as the command's own output.
        yield label, guest.wait(token.encode(), 10, start, count=2)
        if label == "echo round trip":
            guest.quiet(hold)
    yield from alive(guest)


def disk_checks(guest, password, hold):
    yield from login(guest, password)
    yield "disk mounted", guest.wait(b"mounted on /media/DISK (fat32)", 20)
    guest.quiet(1)
    start = guest.send(f"cat {DATA_FILE}")
    lines = guest.text.splitlines()
    yield "last line of the file read", guest.wait(lines[-1].encode(), 30, start)
    # KUMO's own log lines share COM1 and can land inside a line. They start in lowercase, which
    # the file never uses, so cut each one out whole.
    output = re.sub(r"[a-z][^\r\n]*\r\n", "", guest.data[start:].decode(errors="replace"))
    seen = re.findall(r"^([0-9A-F]{62})\r?$", output, re.M)
    yield f"file read back exactly ({len(seen)} of {len(lines)} lines)", seen == lines
    yield "no request waited for the driver's watchdog", b"request stalled" not in guest.data
    messages = len(MSI_TRACE.findall(guest.trace.read_text(errors="replace")))
    yield f"MSI-X messages delivered ({messages})", messages > 0
    yield from alive(guest)


def rodisk_checks(guest, password, hold):
    yield from login(guest, password)
    # The boot disk is refused for the same reason, and first.
    yield "both read-only disks refused", guest.data.count(b"skipped: read-only disk") == 2
    yield "nothing offered", b"/dev/disk5s1" not in guest.data
    yield from alive(guest)


def halt_checks(guest, password, hold):
    yield "Phase 2 marker", guest.wait(HALT_MARKER, 120)
    yield "no serve loop without the option", LIVE_MARKER not in guest.data


def lane(name, staged, options, checks, password, args, data=None):
    with tempfile.TemporaryDirectory() as temp:
        guest = Guest(name, staged, options, args.out, Path(temp), data)
        lines = []
        try:
            for label, ok in checks(guest, password, args.hold):
                lines.append(f"{name:6} {'ok  ' if ok else 'FAIL'} {label}")
                if not ok:
                    break
        finally:
            guest.close()
    print("\n".join(lines))
    return "FAIL" not in "".join(lines)


def test(args):
    current = args.out / "current"
    if not current.is_file():
        sys.exit("No test image yet; run `kumo-console.py build` first.")
    keep = args.out / current.read_text().strip()
    password = (keep / "password").read_text()
    with ThreadPoolExecutor() as pool:
        runs = [pool.submit(lane, "serve", keep / "esp", "kumo.serve", serve_checks, password, args),
                pool.submit(lane, "halt", keep / "esp", None, halt_checks, password, args),
                pool.submit(lane, "disk", keep / "esp", "kumo.serve", disk_checks, password, args, "readonly=off"),
                pool.submit(lane, "rodisk", keep / "esp", "kumo.serve", rodisk_checks, password, args, "readonly=on")]
        ok = all([run.result() for run in runs])
    print("console PASS" if ok else "console FAIL")
    return 0 if ok else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("step", choices=("build", "test", "all"), nargs="?", default="all")
    parser.add_argument("--out", type=Path, default=ROOT / "out/kumo-console")
    parser.add_argument("--hold", type=float, default=20, help="idle seconds before the last command")
    args = parser.parse_args()
    args.out = args.out.resolve()
    if args.step in ("build", "all"):
        build(args)
    sys.exit(test(args) if args.step in ("test", "all") else 0)


if __name__ == "__main__":
    main()
