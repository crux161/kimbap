#!/usr/bin/env python3
"""The other end of the guest network checks: a DNS server for one name and a TCP echo server.

Prints one line with the ports it got, then one line per finished echo: bytes,
SHA-256 and who asked. It serves until its
standard input closes, so it cannot outlive the script that started it.
"""
import argparse
import hashlib
import socket
import socketserver
import struct
import sys
import threading


def answer(query, name, address):
    """The reply to one DNS question: an A record for `name`, NXDOMAIN for anything else."""
    labels, at = [], 12
    while query[at]:
        labels.append(query[at + 1:at + 1 + query[at]])
        at += 1 + query[at]
    question = query[12:at + 5]
    known = b".".join(labels).decode("latin-1").lower() == name and question[-4:] == b"\0\1\0\1"
    header = query[:2] + struct.pack("!HHHHH", 0x8180 if known else 0x8183, 1, int(known), 0, 0)
    record = b"\xc0\x0c" + struct.pack("!HHIH", 1, 1, 60, 4) + socket.inet_aton(address)
    return header + question + (record if known else b"")


class Echo(socketserver.BaseRequestHandler):
    def handle(self):
        digest, count = hashlib.sha256(), 0
        while data := self.request.recv(65536):
            digest.update(data)
            count += len(data)
            self.request.sendall(data)
        print(f"echo {count} {digest.hexdigest()} {self.client_address[0]}", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0, help="the echo server's port (default: any free one)")
    parser.add_argument("--name", default="host.kimbap")
    parser.add_argument("--address", default="10.0.2.2", help="what --name resolves to")
    args = parser.parse_args()
    dns = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    dns.bind((args.bind, 0))
    socketserver.ThreadingTCPServer.daemon_threads = True
    echo = socketserver.ThreadingTCPServer((args.bind, args.port), Echo)

    def serve_dns():
        while True:
            query, peer = dns.recvfrom(2048)
            dns.sendto(answer(query, args.name, args.address), peer)

    for work in (serve_dns, echo.serve_forever):
        threading.Thread(target=work, daemon=True).start()
    print(f"ports {dns.getsockname()[1]} {echo.server_address[1]}", flush=True)
    sys.stdin.read()


if __name__ == "__main__":
    main()
