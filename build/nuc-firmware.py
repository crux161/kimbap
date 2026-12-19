#!/usr/bin/env python3
"""Fetch or stage the checksum-pinned firmware for the NUC7i5DNHE."""

import argparse
import base64
import hashlib
import subprocess
import tempfile
from pathlib import Path


def write_file(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(data)
            stream.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cache", type=Path)
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("fetch")
    stage = actions.add_parser("stage")
    stage.add_argument("root", type=Path)
    args = parser.parse_args()
    lock = Path(__file__).with_suffix(".lock")
    try:
        for line in lock.read_text().splitlines():
            if not line.strip() or line.startswith("#"):
                continue
            digest, name, url = line.split()
            cached = args.cache / name
            if cached.is_file():
                data = cached.read_bytes()
            elif args.action == "fetch":
                data = subprocess.check_output(["curl", "-fsSL", "--max-time", "30", url])
                if url.endswith("?format=TEXT"):
                    data = base64.b64decode(data)
            else:
                raise ValueError(f"missing {cached}; run make fetch-nuc-firmware")
            if hashlib.sha256(data).hexdigest() != digest:
                raise ValueError(f"SHA-256 mismatch for {cached}")
            if args.action == "stage":
                write_file(args.root / name, data)
            elif not cached.exists():
                write_file(cached, data)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"NUC firmware: {error}\n")


if __name__ == "__main__":
    main()
