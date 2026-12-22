#!/usr/bin/env python3
"""Check kimbap-net's routed network in a container: who can reach whom, and as what address.

Run it as root in the builder, which needs no network of its own:

  docker run --rm --network=none --cap-add NET_ADMIN --cap-add SYS_ADMIN --device /dev/net/tun \\
    --security-opt seccomp=unconfined --security-opt apparmor=unconfined -v "$PWD:/workspace:ro" \\
    kimbap-builder python3 /workspace/scripts/debug/net-lab.py

It builds three network namespaces. This one is the host, with an uplink up0. `lan` is what lies
beyond the uplink: a router with a DNS server, and behind it a web server at a public address.
`guest` stands in for the VM: a TAP there exchanges every frame with the TAP kimbap-net made.

With a command after `--`, it only runs that, with up0 left without an address and a DHCP server
on the LAN. That is how the appliance's own scripts and a real guest are tried on the same network.
There up0 receives like a real network card: frames with good checksums are marked so, and the mark
goes with them to the guest.
"""
import contextlib
import ctypes
import fcntl
import os
import select
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
UPLINK, LAN, WEB = "192.0.2.2", "192.0.2.1", "198.51.100.1"
BRIDGE, GUEST = "10.77.0.1", "10.77.0.2"
MAC = "52:54:00:4b:4d:02"
CLONE_NEWNET = 0x40000000
libc = ctypes.CDLL(None, use_errno=True)


# --- namespaces and interfaces ---

class Namespace:
    """A network namespace, kept alive by a file descriptor."""

    def __init__(self, new=True):
        home = os.open("/proc/thread-self/ns/net", os.O_RDONLY)
        if new and libc.unshare(CLONE_NEWNET):
            raise OSError(ctypes.get_errno(), "unshare")
        self.fd = os.open("/proc/thread-self/ns/net", os.O_RDONLY)
        libc.setns(home, CLONE_NEWNET)
        os.close(home)

    @contextlib.contextmanager
    def inside(self):
        home = os.open("/proc/thread-self/ns/net", os.O_RDONLY)
        if libc.setns(self.fd, CLONE_NEWNET):
            raise OSError(ctypes.get_errno(), "setns")
        try:
            yield
        finally:
            libc.setns(home, CLONE_NEWNET)
            os.close(home)


def attribute(kind, data):
    data = data.encode() + b"\0" if isinstance(data, str) else data
    return struct.pack("=HH", 4 + len(data), kind) + data + bytes(-len(data) % 4)


def netlink(kind, body, flags=0x600):
    with socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, 0) as s:
        s.send(struct.pack("=IHHII", 16 + len(body), kind, 5 | flags, 1, 0) + body)
        error = -struct.unpack_from("=i", s.recv(65536), 16)[0]
    if error:
        raise OSError(error, f"rtnetlink {kind}: {os.strerror(error)}")


def link(name, up=True, extra=b""):
    netlink(16, struct.pack("=BxHiII", 0, 0, socket.if_nametoindex(name), int(up), 1) + extra, 0)


def address(name, ip, prefix):
    raw = socket.inet_aton(ip)
    netlink(20, struct.pack("=BBBBi", 2, prefix, 0, 0, socket.if_nametoindex(name)) + attribute(2, raw) + attribute(1, raw))


def route(ip, prefix, via):
    body = struct.pack("=BBBBBBBBI", 2, prefix, 0, 0, 254, 3, 0, 1, 0) + attribute(5, socket.inet_aton(via))
    netlink(24, body + (attribute(1, socket.inet_aton(ip)) if prefix else b""))


def veth(name, peer, namespace):
    other = struct.pack("=BxHiII", 0, 0, 0, 0, 0) + attribute(3, peer) + attribute(28, struct.pack("=i", namespace.fd))
    info = attribute(18, attribute(1, "veth") + attribute(2, attribute(1, other)))
    netlink(16, struct.pack("=BxHiII", 0, 0, 0, 0, 0) + attribute(3, name) + info)


def tap(name, napi=0):
    fd = os.open("/dev/net/tun", os.O_RDWR | os.O_NONBLOCK)
    fcntl.ioctl(fd, 0x400454CA, struct.pack("16sH22x", name.encode(), 0x0002 | 0x1000 | 0x4000 | napi))
    return fd


# --- what lies beyond the uplink ---

class Lan:
    def __init__(self, namespace):
        self.asked, self.clients, self.leaks, self.forge = [], [], [], False
        with namespace.inside():
            self.dns = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            self.dns.bind((LAN, 53))
            self.wire = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(3))
            self.wire.bind(("lan0", 0))
            self.servers = [socket.create_server((WEB, port)) for port in (7, 80)]
        for work, *args in [(self.serve_dns,), (self.watch,), (self.serve, self.servers[0], self.echo),
                            (self.serve, self.servers[1], self.web)]:
            threading.Thread(target=work, args=args, daemon=True).start()

    def serve_dhcp(self, server):
        """Offer UPLINK to whoever asks."""
        while True:
            packet = server.recv(2048)
            options, at = {}, 240
            while packet[at] != 255:
                if packet[at]:
                    options[packet[at]] = packet[at + 2:at + 2 + packet[at + 1]]
                    at += 1 + packet[at + 1]
                at += 1
            self.asked.append((f"DHCP {options[53][0]}", None))
            reply = (b"\2\1\6\0" + packet[4:12] + bytes(4) + socket.inet_aton(UPLINK) + bytes(8) + packet[28:44]
                     + bytes(192) + packet[236:240] + bytes([53, 1, 2 if options[53] == b"\1" else 5]))
            for code, value in ((54, LAN), (51, "0.0.1.0"), (1, "255.255.255.0"), (3, LAN), (6, LAN)):
                reply += bytes([code, 4]) + socket.inet_aton(value)
            server.sendto(reply + b"\xff", ("255.255.255.255", 68))

    def watch(self):
        """Every frame that reaches the LAN with an address of the guest's subnet in it."""
        while True:
            try:
                frame = self.wire.recv(65536)
            except OSError:  # the cable is out
                time.sleep(0.05)
                continue
            if frame[12:14] == b"\x08\0" and socket.inet_aton(GUEST)[:3] in (frame[26:29], frame[30:33]):
                self.leaks.append(frame)

    def serve_dns(self):
        while True:
            query, peer = self.dns.recvfrom(2048)
            at, labels = 12, []
            while query[at]:
                labels.append(query[at + 1:at + 1 + query[at]].decode())
                at += 1 + query[at]
            question = query[12:at + 5]
            self.asked.append((".".join(labels), peer))

            def reply(ip, ident=query[:2], question=question):
                return (ident + b"\x81\x80\0\1\0\1\0\0\0\0" + question + b"\xc0\x0c\0\1\0\1\0\0\0\x3c\0\4"
                        + socket.inet_aton(ip))
            if self.forge:
                self.dns.sendto(reply("203.0.113.66", bytes([query[0] ^ 1, query[1]])), peer)
                self.dns.sendto(reply("203.0.113.66", question=question.replace(b"web", b"bad")), peer)
            if labels[0] != "silent":
                self.dns.sendto(reply(WEB), peer)

    def serve(self, server, handler):
        while True:
            client, peer = server.accept()
            self.clients.append(peer[0])
            threading.Thread(target=handler, args=(client,), daemon=True).start()

    def echo(self, client):
        with client:
            while data := client.recv(65536):
                client.sendall(data)

    def web(self, client):
        with client:
            client.recv(4096)
            client.sendall(b"HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n" + b"kimbap\n" * 4000)


# --- the guest's side ---

def ask(name, server=BRIDGE, timeout=3.0):
    """One DNS question: (status code, address or None)."""
    query = os.urandom(2) + b"\1\0\0\1\0\0\0\0\0\0" + b"".join(
        bytes([len(part)]) + part.encode() for part in name.split(".")) + b"\0\0\1\0\1"
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(timeout)
        s.sendto(query, (server, 53))
        try:
            reply = s.recv(2048)
        except TimeoutError:
            return None
    assert reply[:2] == query[:2]
    return reply[3] & 15, socket.inet_ntoa(reply[-4:]) if reply[7] else None


def opens(ip, port, source=None):
    try:
        with socket.create_connection((ip, port), 1.5, (source, 0) if source else None):
            return True
    except OSError:
        return False


def echoes(ip, size=1 << 20):
    data = os.urandom(size)
    got = bytearray()
    try:
        with socket.create_connection((ip, 7), 5) as s:
            threading.Thread(target=lambda: (s.sendall(data), s.shutdown(socket.SHUT_WR)), daemon=True).start()
            while part := s.recv(65536):
                got += part
    except OSError:
        return False
    return bytes(got) == data


def ping(ip):
    body = b"\x08\0\0\0\x12\x34\0\1kimbap!!"
    total = sum(struct.unpack(f"!{len(body) // 2}H", body))
    total = (total & 0xFFFF) + (total >> 16)
    with socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_ICMP) as s:
        s.settimeout(2)
        s.sendto(body[:2] + struct.pack("!H", ~total & 0xFFFF) + body[4:], (ip, 0))
        try:
            while True:
                packet, peer = s.recvfrom(2048)
                if peer[0] == ip and packet[20] == 0:
                    return True
        except TimeoutError:
            return False


def stray(ip):
    """A TCP segment of no connection, which NAT has no entry for."""
    with socket.socket(socket.AF_INET, socket.SOCK_RAW, socket.IPPROTO_TCP) as s:
        head = struct.pack("!HHIIBBHHH", 4000, 7, 1, 1, 5 << 4, 0x11, 1024, 0, 0)
        pseudo = socket.inet_aton(GUEST) + socket.inet_aton(ip) + struct.pack("!BBH", 0, 6, len(head)) + head
        total = sum(struct.unpack(f"!{len(pseudo) // 2}H", pseudo))
        total = (total & 0xFFFF) + (total >> 16)
        s.sendto(head[:16] + struct.pack("!H", ~(total + (total >> 16)) & 0xFFFF) + head[18:], (ip, 0))


def relay(theirs, ours, done):
    while not done.is_set():
        for fd in select.select([theirs, ours], [], [], 0.05)[0]:
            with contextlib.suppress(BlockingIOError, OSError):
                os.write(ours if fd == theirs else theirs, os.read(fd, 65536))


# --- the checks ---

failed = []


def check(what, good):
    print(f"{'ok  ' if good else 'FAIL'} {what}", flush=True)
    if not good:
        failed.append(what)


def guest_checks(guest, beyond, lan, log):
    for name, want in (("host.kimbap", (0, BRIDGE)), ("peer.kimbap", (0, WEB)), ("PEER.kimbap", (0, WEB)),
                       ("absent.kimbap", (5, None)), ("web.test", (0, WEB))):
        with guest.inside():
            got = ask(name)
        check(f"DNS {name} -> {got}", got == want)
    check("names under .kimbap stay on the host", [name for name, _ in beyond.asked] == ["web.test"])
    beyond.forge = True
    with guest.inside():
        check("a DNS reply with the wrong identifier or question is ignored", ask("web2.test") == (0, WEB))
    beyond.forge = False
    ports = {peer[1] for _, peer in beyond.asked}
    check("each lookup leaves from its own port", len(ports) == len(beyond.asked))
    with guest.inside():
        check("an unanswered lookup blocks nothing", ask("silent.test", timeout=0.3) is None and ask("web.test")[0] == 0)
        check("1 MiB echoed exactly by a server beyond the uplink", echoes(WEB))
        check("ping goes out and comes back", ping(WEB))
        check("ping reaches the host", ping(BRIDGE))
    check("the server saw the host's address, not the guest's", set(beyond.clients) == {UPLINK})

    here = socket.create_server(("0.0.0.0", 9999))
    with lan.inside():
        check("(control) a port on the host is open to the LAN", opens(UPLINK, 9999))
    with guest.inside():
        check("the guest cannot open a port on the host", not opens(BRIDGE, 9999) and not opens(UPLINK, 9999))
        inside = socket.create_server((GUEST, 8000))
    check("(control) the guest's port is open to the host", opens(GUEST, 8000))
    with lan.inside():
        route("10.77.0.0", 24, UPLINK)
        check("the LAN cannot open a connection to the guest", not opens(GUEST, 8000))
    here.close()
    inside.close()

    beyond.leaks.clear()
    with guest.inside():
        address("eth0", "10.77.0.9", 24)
        check("another source address gets no connection out", not opens(WEB, 7, "10.77.0.9"))
        stray(WEB)
        check("(control) the guest still gets out", opens(WEB, 7))
    time.sleep(0.3)
    with lan.inside():
        # The LAN's own attempt above proves the watcher sees such addresses at all.
        opens(GUEST, 8000)
        time.sleep(0.2)
    guest_sent = [f for f in beyond.leaks if f[26:29] == socket.inet_aton(GUEST)[:3]]
    check("(control) the watcher sees the guest's subnet on the wire", len(beyond.leaks) > 0)
    check("nothing leaves with an address of the guest's subnet", not guest_sent)

    with lan.inside():
        link("lan0", up=False)
    time.sleep(1.5)
    check("a pulled cable is reported", "up0 carrier off" in log.read_text())
    check("and Baton's state says so", state(log.parent / "state") == (NO_CABLE, True))
    with lan.inside():
        link("lan0")
        with contextlib.suppress(OSError):
            route("10.77.0.0", 24, UPLINK)
    time.sleep(1.5)
    check("and its return", log.read_text().rstrip().splitlines()[-1].split("\t")[-1].startswith("uplink up0 carrier on"))
    check("in Baton's state too", state(log.parent / "state") == (NO_CABLE | 16, True))
    with guest.inside():
        check("the network works again afterwards", echoes(WEB, 65536))


def stand_in(fd):
    """Run by kimbap-net in place of a VMM: pass its TAP to the parent, then wait to be stopped."""
    with socket.socket(socket.AF_UNIX) as s:
        s.connect(os.environ["LAB_SOCKET"])
        socket.send_fds(s, [b"tap"], [fd])
        os.close(fd)
        s.recv(1)


# There is a network, it has a VMM, no lease was taken, there is an uplink and its resolver answered.
NO_CABLE = 1 | 2 | 8 | 32


def state(path):
    """The flags kimbap-net -s keeps for Baton, and whether it is still there to keep them. The
    addresses must always be right."""
    with path.open("rb") as file:
        flags, *rest = struct.unpack("<I4s4sB3s", file.read())
        check("the state file has the guest's and host's addresses",
              rest == [socket.inet_aton(GUEST), socket.inet_aton(BRIDGE), 24, bytes(3)])
        try:
            fcntl.flock(file, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return flags, True
        return flags, False


def forwarding(name):
    return Path(f"/proc/sys/net/ipv4/conf/{name}/forwarding").read_text().strip()


def main():
    if sys.argv[1:2] == ["stand-in"]:
        return stand_in(int(sys.argv[2]))
    work = Path(tempfile.mkdtemp())
    tool, log = work / "kimbap-net", work / "log"
    compiler = os.environ.get("CC", "clang-19")
    subprocess.run([compiler, "-O2", "-Wall", "-Wextra", "-Werror", "-o", tool, ROOT / "host/tools/kimbap-net.c"], check=True)
    Path("/var/empty").mkdir(exist_ok=True)
    if libc.mount(b"none", b"/proc/sys", None, 32 | 4096, None):  # remount writable, as on the appliance
        raise OSError(ctypes.get_errno(), "remount /proc/sys")
    Path("/proc/sys/net/ipv4/ip_forward").write_text("0")

    lan = Namespace()
    command = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else None
    if command:
        outside = tap("up0", napi=0x0010)  # receive through NAPI and GRO, which check TCP
        with lan.inside():
            inside = tap("lan0")
        threading.Thread(target=relay, args=(outside, inside, threading.Event()), daemon=True).start()
    else:
        veth("up0", "lan0", lan)
        address("up0", UPLINK, 24)
        link("up0")
    with lan.inside():
        link("lo")
        address("lan0", LAN, 24)
        address("lo", WEB, 32)
        link("lan0")
    if not command:
        route("0.0.0.0", 0, LAN)
    beyond = Lan(lan)
    options = [tool, "-n", f"peer.kimbap={WEB}", "-s", work / "state", "-u", "up0", "-r", LAN, "lab"]
    if command:
        with lan.inside():
            server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            server.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            server.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, b"lan0")
            server.bind(("", 67))
        threading.Thread(target=beyond.serve_dhcp, args=(server,), daemon=True).start()
        result = subprocess.run(command).returncode
        print(f"the LAN was asked: {[name for name, _ in beyond.asked]}")
        print(f"its servers saw: {beyond.clients}; frames with the guest's subnet: {len(beyond.leaks)}", flush=True)
        os._exit(result)

    refused = subprocess.run(options[:5] + ["-u", "nowhere0", "-r", LAN, "lab", "true"], capture_output=True, text=True)
    check("an uplink without an address is refused", refused.returncode == 1 and "KIMBAP_NET_FAILED" in refused.stdout)
    for attempt in ("first", "second"):
        listener = socket.socket(socket.AF_UNIX)
        listener.bind(str(work / attempt))
        listener.listen(1)
        with log.open("wb") as out:
            process = subprocess.Popen(options + [sys.executable, __file__, "stand-in", "@TAP@"], stdout=out,
                                       env={**os.environ, "LAB_SOCKET": str(work / attempt)})
        connection, _ = listener.accept()
        _, (theirs,), *_ = socket.recv_fds(connection, 16, 1)
        guest = Namespace()
        with guest.inside():
            ours = tap("eth0")
            link("eth0", extra=attribute(1, bytes.fromhex(MAC.replace(":", ""))))
            address("eth0", GUEST, 24)
            route("0.0.0.0", 0, BRIDGE)
        done = threading.Event()
        passing = threading.Thread(target=relay, args=(theirs, ours, done))
        passing.start()
        if attempt == "first":
            check("only the two interfaces forward", (forwarding("kimbap0"), forwarding("up0"), forwarding("default")) == ("1", "1", "0"))
            guest_checks(guest, beyond, lan, log)
        else:
            with guest.inside():
                check("a second run gets out too", echoes(WEB, 65536))
        done.set()
        passing.join()
        os.close(ours)
        os.close(theirs)
        connection.close()
        check(f"kimbap-net ended cleanly ({attempt} run)", process.wait(10) == 0)
        check("the bridge is gone and the uplink forwards nothing",
              not Path("/sys/class/net/kimbap0").exists() and "kimbap0" not in Path("/proc/net/dev").read_text()
              and forwarding("up0") == "0")
        check("nobody vouches for the state file any more", not state(work / "state")[1])
    if failed:
        print(log.read_text())
    print("net lab FAIL" if failed else "net lab PASS")
    sys.stdout.flush()
    os._exit(bool(failed))


if __name__ == "__main__":
    signal.signal(signal.SIGPIPE, signal.SIG_IGN)
    try:
        main()
    except Exception:
        traceback.print_exc()
        print("net lab FAIL", flush=True)
        os._exit(1)
