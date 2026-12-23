#!/usr/bin/env python3
"""Check kimbap-baton, the host's side of Baton, against a guest that breaks rules, and then KUMO.

Run it as root in the builder. The kernel under the containers needs vhost-vsock (OrbStack's has it):

  docker run --rm --network=none --security-opt seccomp=unconfined --device-cgroup-rule 'c 10:* rwm' \\
    -v "$PWD:/workspace:ro" kimbap-builder python3 /workspace/scripts/debug/baton-lab.py [--no-kumo]

The first part needs no VM: this script takes the VMM's place at /dev/vhost-vsock and is the guest
too, so it can have any CID and send anything. The second boots the image that
`kumo-console.py build` made, under QEMU with the same kernel device, and runs KUMO's `baton check`,
`poweroff` and `reboot`, the last also against hosts that refuse or go silent halfway.
Vsock ports belong to the whole kernel, so only one copy of this can run at a time.
"""
import ctypes
import fcntl
import mmap
import os
import random
import select
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PORT, CID, STRANGER = 4050, 3, 9
VECTORS = ROOT / "baton/protocol/vectors.txt"
REQUEST, RESPONSE, RST, SHUTDOWN, RW, CREDIT_UPDATE, CREDIT_REQUEST = range(1, 8)
ROOM = 1 << 16
failures = 0


def check(what, good):
    global failures
    failures += not good
    print(f"{'ok  ' if good else 'FAIL'} {what}", flush=True)
    return good


# --- a guest made of system calls ---

class Guest:
    """A VM's end of /dev/vhost-vsock: two virtqueues in this process's memory."""

    SIZE, BUFFER = 64, 4096
    AVAIL, USED, DATA = 0x1000, 0x2000, 0x3000

    def __init__(self, cid):
        self.cid, self.vhost = cid, os.open("/dev/vhost-vsock", os.O_RDWR | os.O_CLOEXEC)
        self.span = self.DATA + self.SIZE * self.BUFFER
        self.memory = mmap.mmap(-1, 2 * self.span)
        self.base = ctypes.addressof(ctypes.c_char.from_buffer(self.memory))
        self.ioctl(0xAF01)  # VHOST_SET_OWNER
        self.ioctl(0x4008AF00, struct.pack("<Q", 1 << 32))  # features: VERSION_1
        # One region: guest address 0 is the start of `memory`.
        self.ioctl(0x4008AF03, struct.pack("<IIQQQQ", 1, 0, 0, 2 * self.span, self.base, 0))
        self.kick, self.call = [], []
        for queue in range(2):
            at = self.base + queue * self.span
            self.ioctl(0x4008AF10, struct.pack("<II", queue, self.SIZE))
            self.ioctl(0x4008AF12, struct.pack("<II", queue, 0))
            self.ioctl(0x4028AF11, struct.pack("<IIQQQQ", queue, 0, at, at + self.USED, at + self.AVAIL, 0))
            for request, all_ in ((0x4008AF20, self.kick), (0x4008AF21, self.call)):
                all_.append(os.eventfd(0, os.EFD_NONBLOCK | os.EFD_CLOEXEC))
                self.ioctl(request, struct.pack("<Ii", queue, all_[-1]))
        self.avail, self.seen, self.free = [0, 0], [0, 0], list(range(self.SIZE))
        self.streams, self.next_port, self.strays = {}, random.randrange(1024, 1 << 31), []
        for slot in range(self.SIZE):
            self.post(0, slot, self.BUFFER, 2)
        self.ioctl(0x4008AF60, struct.pack("<Q", cid))  # VHOST_VSOCK_SET_GUEST_CID
        self.ioctl(0x4004AF61, struct.pack("<i", 1))  # VHOST_VSOCK_SET_RUNNING
        os.eventfd_write(self.kick[0], 1)

    def ioctl(self, request, data=0):
        fcntl.ioctl(self.vhost, request, data)

    def close(self):
        os.close(self.vhost)

    def post(self, queue, slot, length, flags):
        base = queue * self.span
        struct.pack_into("<QIHH", self.memory, base + slot * 16, base + self.DATA + slot * self.BUFFER, length, flags, 0)
        struct.pack_into("<H", self.memory, base + self.AVAIL + 4 + self.avail[queue] % self.SIZE * 2, slot)
        self.avail[queue] = self.avail[queue] + 1 & 0xFFFF
        struct.pack_into("<H", self.memory, base + self.AVAIL + 2, self.avail[queue])

    def done(self, queue):
        """The buffers the kernel has finished with: their slots and lengths."""
        base = queue * self.span
        while struct.unpack_from("<H", self.memory, base + self.USED + 2)[0] != self.seen[queue]:
            slot, length = struct.unpack_from("<II", self.memory, base + self.USED + 4 + self.seen[queue] % self.SIZE * 8)
            self.seen[queue] = self.seen[queue] + 1 & 0xFFFF
            yield slot, length

    def packet(self, src, dst, op, body=b"", flags=0, used=0, src_cid=None):
        self.free += [slot for slot, _ in self.done(1)]
        while not self.free:
            select.select([self.call[1]], [], [], 0.01)
            self.free += [slot for slot, _ in self.done(1)]
        slot = self.free.pop(0)
        data = struct.pack("<QQIIIHHIII", src_cid or self.cid, 2, src, dst, len(body), 1, op, flags, ROOM, used) + body
        at = self.span + self.DATA + slot * self.BUFFER
        self.memory[at:at + len(data)] = data
        self.post(1, slot, len(data), 0)
        os.eventfd_write(self.kick[1], 1)

    def pump(self, seconds=0.0):
        """Take what arrived, waiting at most `seconds` for something."""
        if select.select([self.call[0]], [], [], seconds)[0]:
            os.eventfd_read(self.call[0])
        for slot, length in list(self.done(0)):
            at = self.DATA + slot * self.BUFFER
            data = self.memory[at:at + length]
            src_cid, dst_cid, src, dst, size, _, op, _, room, used = struct.unpack("<QQIIIHHIII", data[:44])
            stream = self.streams.get(dst)
            if stream and (src_cid, dst_cid, src) == (2, self.cid, stream.port):
                stream.take(op, data[44:44 + size], room, used)
            else:
                self.strays.append(op)
            self.post(0, slot, self.BUFFER, 2)
            os.eventfd_write(self.kick[0], 1)

    def connect(self, port=PORT, src_cid=None):
        return Stream(self, port, src_cid)


class Stream:
    def __init__(self, guest, port, src_cid):
        self.guest, self.port, self.ours = guest, port, guest.next_port
        guest.next_port += 1
        self.data, self.state = b"", "connecting"
        self.sent = self.used = self.room = self.host_used = 0
        self.lazy = False  # do not tell the host that its bytes were used
        guest.streams[self.ours] = self
        guest.packet(self.ours, port, REQUEST, src_cid=src_cid)

    def take(self, op, body, room, used):
        self.room, self.host_used = room, used
        if op == RESPONSE:
            self.state = "open"
        elif op == RW:
            self.data += body
            self.used += len(body)
            if not self.lazy:
                self.guest.packet(self.ours, self.port, CREDIT_UPDATE, used=self.used)
        elif op in (RST, SHUTDOWN):
            self.state = "closed"
            if op == SHUTDOWN:
                self.guest.packet(self.ours, self.port, RST)

    def wait(self, wanted, seconds):
        end = time.monotonic() + seconds
        while not wanted() and time.monotonic() < end:
            self.guest.pump(0.05)
        return wanted()

    def opened(self, seconds=2):
        return self.wait(lambda: self.state != "connecting", seconds) and self.state == "open"

    def closed(self, seconds):
        return self.wait(lambda: self.state == "closed", seconds)

    def send(self, data, seconds=5):
        """Send what the host has room for; returns how many bytes that was."""
        at, end = 0, time.monotonic() + seconds
        while at < len(data) and time.monotonic() < end:
            size = min(len(data) - at, self.guest.BUFFER - 44, self.room - (self.sent - self.host_used))
            if size > 0:
                self.guest.packet(self.ours, self.port, RW, data[at:at + size], used=0 if self.lazy else self.used)
                at, self.sent = at + size, self.sent + size
                self.guest.pump()
            else:
                self.guest.pump(0.05)
        return at

    def frame(self, seconds=2):
        """The next whole frame from the host, or what there is of it."""
        def whole():
            return len(self.data) >= 4 and len(self.data) >= 4 + struct.unpack("<I", self.data[:4])[0]
        self.wait(lambda: whole() or self.state == "closed", seconds)
        size = 4 + struct.unpack("<I", self.data[:4])[0] if whole() else len(self.data)
        out, self.data = self.data[:size], self.data[size:]
        return out

    def end(self):
        self.guest.packet(self.ours, self.port, SHUTDOWN, flags=3)
        return self.closed(2)


# --- the daemon ---

class Daemon:
    def __init__(self, binary, *options, cid=CID, command=("/bin/cat",)):
        self.process = subprocess.Popen([binary, *options, str(cid), "lab", *command], stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, text=True)
        self.lines = []
        self.first = self.process.stdout.readline()
        threading.Thread(target=lambda: self.lines.extend(self.process.stdout), daemon=True).start()

    def service(self):
        """The unprivileged child."""
        children = Path(f"/proc/{self.process.pid}/task/{self.process.pid}/children").read_text().split()
        return next(int(p) for p in children if Path(f"/proc/{p}/comm").read_text().startswith("kimbap-baton"))

    def log(self):
        return "".join(self.lines)

    def stop(self):
        self.process.stdin.close()
        return self.ended()

    def ended(self):
        code = self.process.wait(15)
        time.sleep(0.1)
        return code


def request(op, ident, body=b"", length=None):
    return struct.pack("<IHHIHH", 12 + len(body) if length is None else length, 1, op, ident, 0, 0) + body


def reply(op, ident, body=b"", status=0):
    return struct.pack("<IHHIHH", 12 + len(body), 1, op, ident, status, 1) + body


def vectors():
    return [line.split() for line in VECTORS.read_text().splitlines() if line[0] != "#"]


def transition_checks(binary, hasty, work):
    """`hasty` is the same program with limits of 1 s."""
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip().replace("-", "")
    guest, off, reboot = Guest(CID), 3, 4

    def ask(op, ident, step):
        """One step on a connection of its own; returns the reply's status, or None."""
        stream = guest.connect()
        if not stream.opened():
            return None
        stream.send(request(op, ident, struct.pack("<HH", step, 0)))
        frame = stream.frame()
        stream.end()
        return struct.unpack("<IHHIHH", frame[:16])[4] if len(frame) >= 16 else None

    prepare, commit, cancel = 1, 2, 3
    daemon = Daemon(binary, "-t", "-")
    lines = vectors()
    for name, asked, wanted in lines[lines.index(["transitions"]) + 1:]:
        stream = guest.connect()  # a transition outlives the connection it began on
        stream.opened()
        stream.send(bytes.fromhex(asked))
        check(f"vector {name}", stream.frame() == bytes.fromhex(wanted.replace("{boot}", boot)))
        stream.end()
    check("a committed reboot exits with 41 once the guest ends", daemon.stop() == 41)
    steps = [line.split("\t")[-1].strip() for line in daemon.lines if "KIMBAP_TRANSITION" in line]
    check(f"and each step is recorded once: {', '.join(steps)}", steps == [
        "poweroff prepared", "poweroff cancelled", "reboot prepared", "reboot committed", "reboot guest ended"])

    daemon = Daemon(hasty, "-t", "-")
    ok = ask(off, 1, prepare) == 0
    time.sleep(0.6)
    ok &= ask(off, 1, prepare) == 0  # must not extend the time
    time.sleep(0.6)
    check("a prepare without a commit expires, and repeating it gains no time", ok and ask(off, 1, commit) == 7)
    check("then the guest still runs, and may try again", daemon.process.poll() is None and ask(reboot, 2, prepare) == 0)
    check("a guest that ends before its commit starts nothing", daemon.stop() == 0)
    check("both are recorded", "poweroff expired: the guest did not commit" in daemon.log()
          and "reboot dropped: the guest ended without committing" in daemon.log())

    daemon = Daemon(hasty, "-t", "-")
    ok, begin = ask(off, 1, prepare) == 0 and ask(off, 1, commit) == 0, time.monotonic()
    time.sleep(0.5)
    ok &= ask(off, 1, commit) == 0  # must not extend the time either
    check("a VMM that outlives the commit is stopped", ok and daemon.ended() == 40 and
          0.9 < time.monotonic() - begin < 1.5 and "poweroff guest did not end: stopping it" in daemon.log())

    # A VMM that ignores SIGTERM: stopped over its control socket, or killed.
    pid, stopped = work / "pid", work / "stopped"
    stubborn = ("/bin/sh", "-c", f"trap '' TERM; echo $$ > {pid}; exec cat")
    crosvm = Path("/bin/crosvm")
    crosvm.write_text(f'#!/bin/sh\necho "$@" > {stopped}\nkill -9 $(cat {pid})\n')
    crosvm.chmod(0o755)
    daemon = Daemon(hasty, "-t", "/run/lab.sock", command=stubborn)
    ok, begin = ask(off, 1, prepare) == 0 and ask(off, 1, commit) == 0, time.monotonic()
    check("through its control socket first", ok and daemon.ended() == 40 and time.monotonic() - begin < 1.5
          and stopped.read_text() == "--no-syslog stop /run/lab.sock\n")
    crosvm.unlink()
    daemon = Daemon(hasty, "-t", "-", command=stubborn)
    ok, begin = ask(reboot, 1, prepare) == 0 and ask(reboot, 1, commit) == 0, time.monotonic()
    check("and killed at last", ok and daemon.ended() == 41 and 5.5 < time.monotonic() - begin < 7)

    daemon = Daemon(hasty, "-t", "-")
    ok = ask(off, 1, prepare) == 0
    os.kill(daemon.service(), 9)
    time.sleep(0.3)
    check("if the service dies, the guest runs on", ok and daemon.process.poll() is None and daemon.stop() == 1)
    guest.close()


def protocol_checks(binary, work):
    kumo = ROOT / "vendor/kumo/userland/baton/src/vectors.txt"
    check("KUMO's copy of the vectors is the same", kumo.read_text() == VECTORS.read_text())
    lines = vectors()
    lines = lines[:lines.index(["transitions"])]
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    state = work / "state"
    state.write_bytes(bytes.fromhex(lines[0][1]))
    keeper = state.open()
    fcntl.flock(keeper, fcntl.LOCK_EX)  # as kimbap-net does while it runs

    daemon = Daemon(binary, "-n", str(state))
    check("the daemon names this boot", f"cid {CID} port {PORT} boot {boot}" in daemon.first)
    status = Path(f"/proc/{daemon.service()}/status").read_text()
    check("the service has no privileges", all(line in status for line in (
        "Uid:\t4050\t4050\t4050\t4050", "Gid:\t4050\t4050\t4050\t4050", "CapEff:\t0000000000000000",
        "CapPrm:\t0000000000000000", "NoNewPrivs:\t1")) and "Groups:\t \n" in status)

    guest, stranger = Guest(CID), Guest(STRANGER)
    for name, asked, wanted in lines[1:]:
        stream = guest.connect()
        if not check(f"vector {name}: connected", stream.opened()):
            continue
        stream.send(bytes.fromhex(asked))
        good = stream.frame() == bytes.fromhex(wanted.replace("{boot}", boot.replace("-", "")))
        if name in ("oversized", "undersized"):
            check(f"vector {name}, and the connection closes", good and stream.closed(1))
        else:
            check(f"vector {name}, and the connection stays",
                  good and stream.send(request(5, 1, b"on")) and stream.frame() == reply(5, 1, b"on"))
            stream.end()

    outsider = stranger.connect()
    outsider.opened(1)
    outsider.send(request(1, 1), 0.2)
    check("another CID is closed unanswered", outsider.closed(2) and not outsider.data)
    forged = stranger.connect(src_cid=CID)
    check("a forged CID gets nowhere", not forged.opened(1) and not forged.data)
    check("nothing else listens", not guest.connect(4051).opened(1))

    stream = guest.connect()
    stream.opened()
    both = request(5, 7, b"a" * 4080) + request(5, 7, b"b")
    for at in range(0, len(both), 1111):
        stream.send(both[at:at + 1111])
    check("frames may be cut anywhere, and an ID may repeat",
          [stream.frame(), stream.frame()] == [reply(5, 7, b"a" * 4080), reply(5, 7, b"b")])
    stream.end()

    fcntl.flock(keeper, fcntl.LOCK_UN)
    stream = guest.connect()
    stream.opened()
    stream.send(request(2, 1))
    check("a network nobody keeps any more is unavailable", stream.frame() == reply(2, 1, status=5))
    stream.end()
    fcntl.flock(keeper, fcntl.LOCK_EX)

    # Everything with a deadline, at once. Four connections are served; two more have to wait.
    begin = time.monotonic()
    partial, deaf, idle, busy = streams = [guest.connect() for _ in range(4)]
    check("four connections at once", all(s.opened() for s in streams))
    waiting = guest.connect()
    waiting.opened(1)
    waiting.send(request(5, 9, b"w"), 0.2)
    partial.send(request(5, 1, b"half a frame")[:20])
    deaf.lazy = True
    asked = deaf.send(request(5, 2, b"x" * 4080) * 400, 1.5)
    check(f"a guest that takes no replies is stopped after {asked >> 10} KiB", ROOM < asked < 1 << 20)
    check("others are served meanwhile", busy.send(request(5, 3, b"y")) and busy.frame() == reply(5, 3, b"y"))
    check("a fifth connection waits its turn", not waiting.data)
    late = partial.closed(7) and time.monotonic() - begin
    check(f"half a frame is given up after {late:.1f} s", 4.9 < late < 6.5 and not partial.data)
    check("then the fifth is served", waiting.frame() == reply(5, 9, b"w"))
    check(f"so is a reply nobody takes, after {deaf.closed(4) and time.monotonic() - begin:.1f} s", deaf.state == "closed")
    check("an idle connection stays", idle.send(request(5, 4, b"z")) and idle.frame() == reply(5, 4, b"z"))

    # The VM goes away with connections open, and another takes its CID.
    guest.close()
    guest = Guest(CID)
    stream = guest.connect()
    check("the next guest with this CID is served", stream.opened() and stream.send(request(5, 5, b"new"))
          and stream.frame() == reply(5, 5, b"new"))
    check("the daemon ends with its command", daemon.stop() == 0)
    check("connections end with the daemon", stream.closed(2) and not guest.connect().opened(1))
    report = "".join(daemon.lines)
    check("the log names the stranger", f"refused a connection from CID {STRANGER}" in report)
    print(report, end="")

    daemon = Daemon(binary)
    stream = guest.connect()
    stream.opened()
    stream.send(request(2, 1))
    check("without a network, all facts are 0", stream.frame() == reply(2, 1, bytes(16)))
    daemon.stop()
    broken = subprocess.run([binary, "2", "lab", "true"], capture_output=True).returncode
    check("the host's own CID is no guest", broken == 2)
    guest.close()
    stranger.close()


# --- KUMO ---

def answer(status, body=b""):
    """Take one request with a 4-byte step or nothing, and answer it like that."""
    def behave(peer):
        head = peer.recv(16)
        size, _, op, ident, _, _ = struct.unpack("<IHHIHH", head)
        if size > 12:
            peer.recv(size - 12)
        peer.send(reply(op, ident, body, status))
    return behave


def bad_host(listener):
    """Hosts that break the rules, one after another; KUMO connects once for each."""
    def requested(peer):
        data = b""
        while len(data) < 16:
            data += peer.recv(16 - len(data))
        return struct.unpack("<IHHIHH", data)[3]
    held = []
    for behave in (
        lambda peer: None,  # says nothing
        lambda peer: peer.send(reply(1, requested(peer) + 1, bytes(32))),  # answers another request
        lambda peer: peer.send(struct.pack("<I", 1 << 30) + bytes(100)),  # a length no frame has
        lambda peer: (requested(peer), peer.send(reply(1, 1, bytes(32))[:30]), peer.close()),  # half a reply
        lambda peer: peer.send(reply(1, requested(peer), struct.pack("<HHIQ16x", 2, 3, 4096, 1 << 63))),
        # `reboot` twice: refused, and then agreed but never confirmed.
        answer(0, struct.pack("<HHIQ16x", 1, 1, 4096, 0x3E)), answer(6),
        answer(0, struct.pack("<HHIQ16x", 1, 1, 4096, 0x3E)), answer(0, struct.pack("<I", 30000)),
        lambda peer: peer.close(), lambda peer: peer.close(),
    ):
        peer, _ = listener.accept()
        held.append(peer)
        behave(peer)
    listener.close()


def kumo_run(work, name, wrapper, console, steps, shown, code=0, ends=False):
    """Boot KUMO with the socket device and run `steps` in its shell."""
    images = ROOT / "out/kumo-console"
    keep = images / (images / "current").read_text().strip()
    firmware = Path("/usr/share/OVMF")
    variables = work / f"{name}.fd"
    variables.write_bytes((firmware / "OVMF_VARS_4M.fd").read_bytes())
    command = [*wrapper, console, *(["-e"] if ends else [])]
    for step in steps:
        command += ["-x", *step]
    # Two possible CPUs make QEMU keep x86's memory order on an Arm host, which the kernel's
    # threads at the other end of the queues rely on.
    command += [name, str(keep / "password"), "0", "-", "qemu-system-x86_64", "-M", "q35", "-cpu", "max", "-m", "1088",
                "-smp", "1,maxcpus=2", "-display", "none", "-no-reboot", "-monitor", "none", "-nic", "none",
                "-drive", f"if=pflash,format=raw,unit=0,readonly=on,file={firmware / 'OVMF_CODE_4M.fd'}",
                "-drive", f"if=pflash,format=raw,unit=1,file={variables}",
                "-drive", f"if=none,id=esp,format=raw,readonly=on,file={keep / 'serve.img'}",
                "-device", "virtio-blk-pci,drive=esp,disable-legacy=on,bootindex=1",
                "-device", f"vhost-vsock-pci-non-transitional,guest-cid={CID}", "-serial", "stdio"]
    run = subprocess.run(command, capture_output=True, timeout=120)
    text = run.stdout.decode(errors="replace")
    for line in text.splitlines():
        if any(mark in line for mark in ("baton: ", "power: ", "KIMBAP_BATON", "KIMBAP_TRANSITION", "_FAILED", "socket device")) and "proc koid" not in line:
            print("   ", line.split("\t", 1)[-1][:150])
    if not check(shown, run.returncode == code):
        print(text[-3000:], run.stderr.decode(errors="replace")[-1500:])


def kumo_checks(daemon, console, work):
    state = work / "state"
    state.write_bytes(struct.pack("<I4s4sB3x", 0b10111, bytes([10, 77, 0, 2]), bytes([10, 77, 0, 1]), 24))
    keeper = state.open()
    fcntl.flock(keeper, fcntl.LOCK_EX)
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    kumo_run(work, "kumo", [daemon, "-n", str(state), str(CID), "kumo"], console, (
        ("caps", "baton caps", f"baton: host boot {boot}"),
        ("net", "baton net", "baton: uplink=no carrier=yes resolver-answered=no"),
        ("check", "baton check", "baton: check PASS"),
        ("again", "baton caps", f"baton: host boot {boot}"),
        ("killed", "virtio-kill socket", "virtio-kill: drv-virtio-vsock runs again"),
        ("replaced", "baton check", "baton: check PASS"),
        ("usage", "baton reboot", "baton: usage: baton [caps|net|check]"),
        ("alone", "poweroff", "power: the host does not offer this; only this VM ends"),
    ), "KUMO's baton commands, `check` again over a second socket driver, and `poweroff` for the VM alone", ends=True)
    kumo_run(work, "whole", [daemon, "-t", "-", str(CID), "whole"], console, (
        ("check", "baton check", "baton: check PASS"),
        ("typed", "baton power commit reboot 1", "baton: usage: baton [caps|net|check]"),
        ("reboot", "reboot", "baton: the host takes over the reboot"),
    ), "`reboot` takes the host along", 41, ends=True)

    listener = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
    listener.bind((2, PORT))
    listener.listen(1)
    threading.Thread(target=bad_host, args=(listener,), daemon=True).start()
    kumo_run(work, "bad", [], console, (
        ("silent", "baton caps", "baton: no answer within 5 s"),
        ("other", "baton caps", "baton: the host's answer makes no sense"),
        ("length", "baton caps", "baton: the host's answer makes no sense"),
        ("half", "baton caps", "baton: the host closed the connection"),
        ("later", "baton check", "baton: FAIL the host speaks this version"),
        ("busy", "reboot", "power: the host did not agree; power command refused"),
        ("unconfirmed", "reboot", "power: the host did not confirm; KUMO keeps running without its disks"),
        ("nobody", "baton check", "baton: check FAIL"),
    ), "KUMO says what is wrong with a host that breaks the rules, and survives it")


def main():
    with tempfile.TemporaryDirectory() as temp:
        work = Path(temp)
        tools = []
        for tool, name, options in (("kimbap-baton", "kimbap-baton", []), ("kimbap-console", "kimbap-console", []),
                                    ("kimbap-baton", "kimbap-baton-1s", ["-DCOMMIT_LIMIT=1", "-DEXIT_LIMIT=1"])):
            tools.append(str(work / name))
            native = subprocess.run(["cc", "-static", "-O2", "-Wall", "-Wextra", "-Werror", *options, "-o", tools[-1],
                                     str(ROOT / f"host/tools/{tool}.c")])
            native.check_returncode()
        os.makedirs("/var/empty", exist_ok=True)
        if not os.path.exists("/dev/vhost-vsock"):
            minor = next(int(line.split()[0]) for line in open("/proc/misc") if "vhost-vsock" in line)
            os.mknod("/dev/vhost-vsock", 0o20600, os.makedev(10, minor))
        protocol_checks(tools[0], work)
        transition_checks(tools[0], tools[2], work)
        if "--no-kumo" not in sys.argv:
            kumo_checks(*tools[:2], work)
    print("baton lab FAIL" if failures else "baton lab PASS")
    return bool(failures)


if __name__ == "__main__":
    sys.exit(main())
