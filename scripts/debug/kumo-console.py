#!/usr/bin/env python3
"""Phase 3 guest lane: amd64 KUMO stays up, serves its consoles and uses a virtio disk.

  build  Make a throwaway root password under --out (never printed), build KUMO's amd64
         image with it through KUMO_SHADOW, keep that staged ESP and a serving disk (serve.img,
         for KUMO_CONSOLE host images) under --out, and rebuild the normal image so the test account never reaches kumo-esp or the appliance.
  test   Boot eight guests under QEMU at once. `serve` carries `options = kumo.serve`: it must
         reach the login prompt, take a login and run commands, hold idle for --hold
         seconds, then still answer. `halt` has no option: it must still print the Phase 2
         marker, so the Phase 2 gate keeps its meaning. `disk` adds a FAT32 data disk: KUMO
         must find it on PCI, mount it and read back a random file exactly, with the
         completions arriving as MSI-X messages. `rodisk` makes that disk read-only: KUMO
         must refuse it. `data` writes a 64 MiB pattern to a RedoxFS disk and is then killed.
         A second boot gets a disk rebuilt from only the writes QEMU saw before the last
         flush, and must report the SHA-256 computed here from the seed. `vcon` adds a virtio
         console and does everything there: log in, hold idle, and read a 64 KiB file back
         byte for byte, with no kernel log in between. COM1 must share the session, and must
         keep working while the host leaves the virtio console unread. `net` adds a network
         device: KUMO must lease an address, look a name up and have 1 MiB echoed back exactly
         by kumo-peer.py within 15 s. `power` writes the pattern to a RedoxFS disk and types
         `reboot`: KUMO must stop the disk, come up again and still report the pattern's
         SHA-256. Then `poweroff` must end QEMU.

Needs build/kumo-patches/0001 to 0012 applied to vendor/kumo, and mtools. Exit status 0 means
every check passed. Transcripts land in --out/{serve,halt,disk,rodisk,data,data-after,vcon,net,power}.log;
vcon's COM1 is in vcon-com1.log.
"""
import argparse
import hashlib
import os
import pty
import re
import secrets
import select
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
KUMO = ROOT / "vendor/kumo"
STAGED = KUMO / "build/images/generic-uefi-x86_64"
HALT_MARKER = b"x86_64 MUREX userland online: Sora serving; HALTING."
LIVE_MARKER = b"x86_64 MUREX userland online: Sora serving; console live."
# TOWER lines are the kernel's crash reports; vec=0x3 is its own breakpoint self-test.
CRASHES = (b"TOWER: KERNEL PANIC", b"x86: fatal exception", b"MUREX userland ended")
GUEST_MAC = "52:54:00:4b:4d:02"
PROMPT = "\u27c1".encode()
DATA_BYTES = 64 << 20
PATTERNS = 8  # in a test image
REDOX_MIB = 160  # room for the 64 MiB pattern and RedoxFS's copy-on-write garbage
DATA_FILE = "/media/DISK/DATA.TXT"
# QEMU's trace of a message with vector 0x32, the first of kumo_abi::sys::x86_msi.
# The console gets the next vector, 0x33, and the network 0x34.
MSI_TRACE = re.compile(r"apic_deliver_irq .*\bvector (5[0-2])\b")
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
        build_image(KUMO_SHADOW=str(shadow), KUMO_REDOXPROBE="1")
        shutil.copytree(STAGED, keep / "esp")
        # The disk a host test image carries (KUMO_CONSOLE in build/phase0.sh).
        with tempfile.TemporaryDirectory() as temp:
            make_disk(keep / "esp", "kumo.serve", Path(temp) / "esp", keep / "serve.img")
        # An empty RedoxFS disk; KUMO never formats one itself.
        subprocess.run(["cargo", "xtask", "redoxfs-image", str(keep / "redox.img"), "--size", str(REDOX_MIB),
                        "--uuid", "kimbap data disk"], cwd=KUMO, check=True, capture_output=True)
        # For host images: the disk without its trailing zeros, and what it must hold later.
        size = write_head(keep / "redox.img", keep / "data-head.img")
        # Most checks take the first line. The sustained one needs data that keeps changing.
        seeds = [secrets.randbits(64) for _ in range(PATTERNS)]
        with ProcessPoolExecutor() as pool:
            (keep / "pattern").write_text("".join(f"{seed} {digest} {size}\n" for seed, digest in
                                                  zip(seeds, pool.map(pattern_digest, seeds))))
        # The FAT32 disk and its file for the virtio-console check, the same way.
        with tempfile.TemporaryDirectory() as temp:
            (keep / "text").write_text(make_data_disk(Path(temp) / "text.img"))
            write_head(Path(temp) / "text.img", keep / "text-head.img")
    finally:
        build_image()
    (args.out / "current").write_text(keep.name + "\n")
    print(f"build  test image in {keep}; normal image rebuilt in {STAGED}")


def write_head(image, head):
    """Copy a disk image without its trailing zeros; returns its full size."""
    data = image.read_bytes()
    head.write_bytes(data[:-(-len(data.rstrip(b"\0")) // 4096) * 4096])
    return len(data)


def make_data_disk(path):
    """A FAT32 volume with no partition table, holding 64 KiB of random uppercase hex lines."""
    text = "".join(secrets.token_hex(31).upper() + "\n" for _ in range(1024))
    with path.open("wb") as disk:
        disk.truncate(DATA_BYTES)
    subprocess.run(["mformat", "-i", str(path), "-F", "-T", str(DATA_BYTES // 512), "-h", "64", "-s", "32", "::"],
                   check=True)
    subprocess.run(["mcopy", "-i", str(path), "-", "::" + Path(DATA_FILE).name], input=text.encode(), check=True)
    return text


def fat_disk(work, mode):
    """QEMU arguments for a FAT32 data disk, and the text of the file on it."""
    text = make_data_disk(work / "data.img")
    return ["-drive", f"if=none,id=data,format=raw,file={work / 'data.img'},{mode}",
            "-device", "virtio-blk-pci,drive=data,disable-legacy=on",
            "-trace", "apic_deliver_irq", "-D", str(work / "trace.log")], text


def redox_disk(image, log=None):
    """QEMU arguments for a writable disk; `log` records its writes and flushes in order."""
    args = ["-blockdev", f"driver=file,filename={image},node-name={'under' if log else 'data'}"]
    if log:
        log.touch()
        args += ["-blockdev", f"driver=file,filename={log},node-name=log",
                 "-blockdev", "driver=blklogwrites,file=under,log=log,node-name=data"]
    return args + ["-device", "virtio-blk-pci,drive=data,disable-legacy=on"]


def flushed_only(log, image):
    """Apply the logged writes up to the last flush to `image`, as if the host then lost power.

    QEMU's blklogwrites uses the dm-log-writes format. Returns (writes, flushes, bytes lost).
    """
    sector, entries, writes, flushes, lost = 512, [], 0, 0, 0
    with log.open("rb") as source, image.open("r+b") as disk:
        magic, version, count, sector = struct.unpack("<QQQI", source.read(28))
        if not magic:  # QEMU writes the superblock at the first flush
            return 0, 0, 0
        if magic != 0x6A736677736872 or version != 1:
            raise ValueError("not a dm-log-writes log")
        at = sector
        for _ in range(count):
            source.seek(at)
            start, sectors, flags, _ = struct.unpack("<QQQQ", source.read(32))
            at += sector
            if flags & 1:
                for target, length, data in entries:
                    source.seek(data)
                    disk.seek(target)
                    disk.write(source.read(length))
                writes, flushes, entries = writes + len(entries), flushes + 1, []
            if sectors and not flags & 4:
                entries.append((start * sector, sectors * sector, at))
                at += sectors * sector
        lost = sum(length for _, length, _ in entries)
    return writes, flushes, lost


def pattern_digest(seed):
    """SHA-256 of KUMO's 64 MiB pattern (userland/redoxprobe/src/pattern.rs), worked out here."""
    mask, digest = (1 << 64) - 1, hashlib.sha256()
    for start in range(0, DATA_BYTES // 8, 1 << 16):
        words = []
        for index in range(start, start + (1 << 16)):
            x = (seed + (index + 1) * 0x9E3779B97F4A7C15) & mask
            x = ((x ^ (x >> 30)) * 0xBF58476D1CE4E5B9) & mask
            x = ((x ^ (x >> 27)) * 0x94D049BB133111EB) & mask
            words.append(x ^ (x >> 31))
        digest.update(struct.pack(f"<{len(words)}Q", *words))
    return digest.hexdigest()


class Stream:
    """One console of the guest: our end of a socket, and everything read from it."""

    def __init__(self):
        self.sock, self.theirs = socket.socketpair()
        self.data, self.paused = b"", False
        self.past = b""  # the transcript of earlier boots


class Guest:
    def __init__(self, name, staged, options, out, work, extra=(), virtio_console=False, may_reboot=False):
        tree, disk, varstore = work / "esp", work / "esp.img", work / "vars.fd"
        make_disk(staged, options, tree, disk)
        code, template = next((pair for pair in FIRMWARE if pair[0].is_file()), (None, None))
        if not code:
            sys.exit("No OVMF firmware found; install QEMU's or run this lane in the builder.")
        shutil.copyfile(template, varstore)
        self.trace = work / "trace.log"
        # `terminal` is where the checks type and read; the kernel log is always on COM1.
        self.com1 = self.terminal = Stream()
        self.logs = {out / f"{name}.log": self.com1}
        if virtio_console:
            self.terminal = Stream()
            self.logs = {out / f"{name}.log": self.terminal, out / f"{name}-com1.log": self.com1}
            extra = [*extra, "-device", "virtio-serial-pci,disable-legacy=on,max_ports=1",
                     "-chardev", f"socket,id=hvc,fd={self.terminal.theirs.fileno()}",
                     "-device", "virtconsole,chardev=hvc"]
        self.streams = list(self.logs.values())
        self.qemu = subprocess.Popen([
            "qemu-system-x86_64", "-M", "q35", "-cpu", "max", "-m", "1088", "-smp", "1",
            "-display", "none", "-vga", "std", *(() if may_reboot else ("-no-reboot",)), "-monitor", "none",
            "-nic", "none", "-drive", f"if=pflash,format=raw,unit=0,readonly=on,file={code}",
            "-drive", f"if=pflash,format=raw,unit=1,file={varstore}",
            "-drive", f"if=none,id=esp,format=raw,readonly=on,file={disk}",
            "-device", "virtio-blk-pci,drive=esp,disable-legacy=on,bootindex=1",
            "-chardev", f"socket,id=com1,fd={self.com1.theirs.fileno()}", "-serial", "chardev:com1", *extra,
        ], pass_fds=[stream.theirs.fileno() for stream in self.streams])
        for stream in self.streams:
            stream.theirs.close()

    @property
    def data(self):
        return self.terminal.data

    def read(self):
        open_ = {stream.sock: stream for stream in self.streams if not stream.paused}
        for sock in select.select(list(open_), [], [], 0.1)[0]:
            open_[sock].data += sock.recv(65536)

    def wait(self, wanted, seconds, start=0, on=None):
        stream, end = on or self.terminal, time.monotonic() + seconds
        while time.monotonic() < end:
            if wanted in stream.data[start:]:
                return True
            if self.qemu.poll() is not None:
                return False
            self.read()
        return False

    def quiet(self, seconds):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            self.read()

    def send(self, line, on=None):
        """Type one line; returns where its echo and output start in the transcript."""
        stream = on or self.terminal
        start = len(stream.data)
        stream.sock.sendall(line.encode() + b"\r")
        return start

    def messages(self, vector):
        """How many MSI-X messages with this vector QEMU traced."""
        return MSI_TRACE.findall(self.trace.read_text(errors="replace")).count(str(vector))

    def close(self):
        self.qemu.kill()
        self.qemu.wait()
        for path, stream in self.logs.items():
            stream.sock.close()
            path.write_bytes(stream.past + stream.data)


def login(guest, password):
    yield "serve loop reached", guest.wait(LIVE_MARKER, 120, on=guest.com1)
    yield "login prompt", guest.wait(b"login: ", 30)
    start = guest.send("root")
    yield "password prompt", guest.wait(b"Password: ", 10, start)
    start = guest.send(password)
    # x86 KUMO ships no /bin/brush, so a login lands in the kumoza shell; this closes its prompt.
    yield "shell after login", guest.wait(PROMPT, 20, start)
    yield "password not echoed", not any(password.encode() in stream.data for stream in guest.streams)


def alive(guest):
    yield "no crash report", not any(mark in guest.com1.data for mark in CRASHES)
    yield "QEMU still running", guest.qemu.poll() is None


def echoes(guest, on=None):
    """Run `echo` and wait for its output line. The echo of the typing starts with a prompt, and
    on COM1 the kernel log can land inside it."""
    token = "kimbap-" + secrets.token_hex(4)
    return guest.wait(f"\n{token}\r".encode(), 10, guest.send(f"echo {token}", on), on=on)


def serve_checks(guest, password, hold):
    yield from login(guest, password)
    for label in ("echo round trip", f"echo after {hold} s idle"):
        yield label, echoes(guest)
        if label == "echo round trip":
            guest.quiet(hold)
    # This guest has no socket device; baton-lab.py checks one that has.
    yield "no host to ask is said so", guest.wait(
        b"baton: no channel to a host on this machine", 10, guest.send("baton check"))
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
    messages = guest.messages(50)
    yield f"MSI-X messages delivered ({messages})", messages > 0
    yield from alive(guest)


def vcon_checks(guest, password, hold):
    yield from login(guest, password)
    yield "disk mounted", guest.wait(b"mounted on /media/DISK (fat32)", 20, on=guest.com1)
    yield "echo round trip", echoes(guest)
    guest.quiet(hold)
    yield f"echo after {hold} s idle", echoes(guest)
    guest.quiet(0.5)
    start = guest.send(f"cat {DATA_FILE}")
    wanted = f"cat {DATA_FILE}\r\n{guest.text}".replace("\r\n", "\n").replace("\n", "\r\n").encode()
    end = guest.text.splitlines()[-1].encode() + b"\r\n"
    yield "last line of the file read", guest.wait(end, 30, start)
    yield "64 KiB read back byte for byte", guest.data[start:start + len(wanted)] == wanted
    # The kernel answers these itself, and its own console is COM1.
    yield "uptime answered", guest.wait(b"\nuptime ", 10, guest.send("uptime"))
    start = guest.send("ps")
    yield "ps answered", guest.wait(b" idle\r\n", 10, start)
    yield "prompt after the answer", guest.wait(PROMPT, 5, guest.data.find(b" idle\r\n", start))
    yield "kernel log only on COM1", b"virtio:" in guest.com1.data and b"virtio:" not in guest.data
    guest.quiet(0.5)
    there = len(guest.data)
    here = guest.send("echo kimbap-shared", guest.com1)
    yield "COM1 shares the session", (guest.wait(b"\nkimbap-shared\r", 10, here, on=guest.com1)
                                      and guest.wait(b"\nkimbap-shared\r", 5, there))
    guest.terminal.paused = True
    # QEMU drops what a virtconsole's reader leaves unread, so the guest never sees a stall
    # here. crosvm does wait for the reader: kimbap-console checks that on the NUC.
    here = guest.send(f"cat {DATA_FILE}", guest.com1)
    yield "COM1 works while the host ignores the virtio console", (
        guest.wait(end, 30, here, on=guest.com1) and echoes(guest, guest.com1))
    guest.terminal.paused = False
    guest.quiet(1)
    yield "virtio console works again once read", echoes(guest)
    messages = guest.messages(51)
    yield f"MSI-X messages delivered ({messages})", messages > 0
    yield from alive(guest)


def net_disk(work):
    """QEMU arguments for a network device on QEMU's own private network, which leases the guest
    an address and passes connections to 10.0.2.2 on to this machine's loopback, where the peer
    listens."""
    peer = subprocess.Popen([sys.executable, str(ROOT / "scripts/debug/kumo-peer.py")],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    return ["-netdev", "user,id=net,restrict=off", "-device",
            f"virtio-net-pci,netdev=net,mac={GUEST_MAC},disable-legacy=on,mq=off",
            "-trace", "apic_deliver_irq", "-D", str(work / "trace.log")], peer


def reach(guest, arguments, verdict):
    """Run KUMO's lookup-and-echo check; returns whether it ended in `verdict`, and its output."""
    start = guest.send(f"net netprobe reach {arguments}")
    return guest.wait(f"\nnetprobe: reach {verdict}".encode(), 40, start), guest.data[start:]


def net_checks(guest, password, hold):
    peer = guest.text
    dns, echo = peer.stdout.readline().split()[1:]
    yield from login(guest, password)
    yield "network device found", b"drv-virtio-net serves frames" in guest.data
    yield "resolver granted", guest.wait(
        b"dns server granted", 10, guest.send(f"netpolicy dns 10.0.2.2 {dns} {dns} off"))
    # The first use starts netstack, so this covers the lease, the lookup and the transfer.
    passed, output = reach(guest, f"host.kimbap {echo} 1024", "PASS")
    yield "address leased over DHCP", b"netstack: dhcp lease 10.0.2.15/24 router 10.0.2.2" in output
    timing = re.search(rb"reach host\.kimbap 10\.0\.2\.2 looked up in (\d+) ms, 1024 KiB echoed by (\d+) ms", output)
    yield (f"name looked up and 1 MiB echoed exactly by {timing[2].decode()} ms" if timing else "lookup and echo",
           passed and bool(timing))
    yield "peer saw the same bytes", peer.stdout.readline().split()[:3] == [
        "echo", str(1 << 20), hashlib.sha256(bytes(((i & 255) * 13 + (i >> 8 & 255)) & 255
                                                    for i in range(1 << 16)) * 16).hexdigest()]
    failed, output = reach(guest, f"absent.kimbap {echo}", "FAIL")
    yield "an unknown name is refused", failed and b"NotFound" in output
    messages = guest.messages(52)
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


def probe(guest, command, name, digest):
    start = guest.send(f"media redoxprobe {command}")
    guest.wait(f"REDOXPROBE {name} ".encode(), 120, start)
    guest.wait(b"\n", 5, guest.data.rfind(f"REDOXPROBE {name} ".encode()))
    found = re.search(rf"REDOXPROBE {name} (.*)", guest.data[start:].decode(errors="replace"))
    yield f"{name.lower()} reports the host's SHA-256", bool(found) and found[1].strip() == f"PASS sha256={digest}"
    yield "no request waited for the driver's watchdog", b"request stalled" not in guest.data


def data_checks(command, name, digest):
    def checks(guest, password, hold):
        yield from login(guest, password)
        yield "RedoxFS disk mounted", guest.wait(b"redoxfsd: serving", 20)
        yield from probe(guest, command, name, digest)
        yield from alive(guest)
    return checks


def power_checks(seed, digest):
    def checks(guest, password, hold):
        yield from login(guest, password)
        yield "RedoxFS disk mounted", guest.wait(b"redoxfsd: serving", 20)
        yield from probe(guest, f"fill {seed}", "FILL", digest)
        yield "power-off and reset found in ACPI", b"ACPI POWER         Check     S5 type" in guest.data
        for line, action in (("reboot", b"rebooting: reset register"), ("poweroff", b"shutting down: ACPI S5")):
            start = guest.send(line)
            yield f"{line} reaches the kernel", guest.wait(action, 20, start)
            stopped = guest.data.find(b"power: /dev/disk5s1 flushed and stopped", start)
            yield "after the disk was stopped", 0 <= stopped < guest.data.find(action, start)
            if line == "reboot":
                seen = guest.data.find(action, start)
                guest.com1.past, guest.com1.data = guest.data[:seen], guest.data[seen:]
                yield from login(guest, password)
                yield "RedoxFS disk mounted after the reboot", guest.wait(b"redoxfsd: serving", 20)
                yield from probe(guest, "sum", "SUM", digest)
        guest.quiet(0.2)
        try:
            yield "QEMU ended by itself", guest.qemu.wait(10) == 0
        except subprocess.TimeoutExpired:
            yield "QEMU ended by itself", False
        yield "no crash report", not any(mark in guest.com1.data for mark in CRASHES)
    return checks


def power_lane(keep, password, args):
    seed = secrets.randbits(64)
    with tempfile.TemporaryDirectory() as temp:
        disk = Path(temp) / "disk.img"
        shutil.copyfile(keep / "redox.img", disk)
        return lane("power", keep / "esp", "kumo.serve", power_checks(seed, pattern_digest(seed)), password, args,
                    lambda work: (redox_disk(disk), None), may_reboot=True)


def data_lane(keep, password, args):
    seed = secrets.randbits(64)
    digest = pattern_digest(seed)
    with tempfile.TemporaryDirectory() as temp:
        disk, after, log = (Path(temp) / name for name in ("disk.img", "after.img", "writes.log"))
        shutil.copyfile(keep / "redox.img", disk)
        shutil.copyfile(keep / "redox.img", after)
        if not lane("data", keep / "esp", "kumo.serve", data_checks(f"fill {seed}", "FILL", digest), password, args,
                    lambda work: (redox_disk(disk, log), None)):
            return False
        writes, flushes, lost = flushed_only(log, after)
        if not flushes:
            print("data   FAIL no flush reached the disk")
            return False
        print(f"data   ok   disk rebuilt from {writes} writes before the last of {flushes} flushes ({lost} bytes dropped)")
        return lane("data-after", keep / "esp", "kumo.serve", data_checks("sum", "SUM", digest), password, args,
                    lambda work: (redox_disk(after), None))


def lane(name, staged, options, checks, password, args, prepare=None, virtio_console=False, may_reboot=False):
    with tempfile.TemporaryDirectory() as temp:
        extra, text = prepare(Path(temp)) if prepare else ((), None)
        guest = Guest(name, staged, options, args.out, Path(temp), extra, virtio_console, may_reboot)
        guest.text = text
        lines = []
        try:
            for label, ok in checks(guest, password, args.hold):
                lines.append(f"{name:6} {'ok  ' if ok else 'FAIL'} {label}")
                if not ok:
                    break
        finally:
            guest.close()
            if isinstance(text, subprocess.Popen):
                text.communicate()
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
                pool.submit(lane, "disk", keep / "esp", "kumo.serve", disk_checks, password, args,
                            lambda work: fat_disk(work, "readonly=off")),
                pool.submit(lane, "rodisk", keep / "esp", "kumo.serve", rodisk_checks, password, args,
                            lambda work: fat_disk(work, "readonly=on")),
                pool.submit(lane, "vcon", keep / "esp", "kumo.serve", vcon_checks, password, args,
                            lambda work: fat_disk(work, "readonly=off"), True),
                pool.submit(lane, "net", keep / "esp", "kumo.serve", net_checks, password, args, net_disk),
                pool.submit(data_lane, keep, password, args),
                pool.submit(power_lane, keep, password, args)]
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
