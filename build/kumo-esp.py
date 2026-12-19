#!/usr/bin/env python3
"""Package a staged KUMO ESP directory as a reproducible GPT disk image.

The disk has one EFI System Partition at 1 MiB. Disk and partition GUIDs, the
FAT volume ID and label, file order, and timestamps are fixed, so the same
staged tree always produces the same bytes. FAT is written with mtools, so no
loop device or root access is needed.
"""
import argparse
import os
import struct
import subprocess
import sys
import tempfile
import uuid
import zlib
from pathlib import Path

SECTOR = 512
ALIGN = 1 << 20
ESP_TYPE = uuid.UUID("c12a7328-f81f-11d2-ba4b-00a0c93ec93b")
DISK_GUID = uuid.UUID("4b494d42-4150-4b55-4d4f-000000000001")
PART_GUID = uuid.UUID("4b494d42-4150-4b55-4d4f-000000000002")
VOLUME_ID = "4b554d4f"
LABEL = "KUMO-ESP"
ENTRIES = 128
ENTRY_SIZE = 128


def gpt_header(current, backup, first, last, entries_lba, entries_crc):
    fields = struct.pack(
        "<8sIIIIQQQQ16sQIII",
        b"EFI PART", 0x00010000, 92, 0, 0, current, backup, first, last,
        DISK_GUID.bytes_le, entries_lba, ENTRIES, ENTRY_SIZE, entries_crc,
    )
    crc = zlib.crc32(fields)
    fields = fields[:16] + struct.pack("<I", crc) + fields[20:]
    return fields.ljust(SECTOR, b"\0")


def write_gpt(disk, total, part_first, part_last):
    entry = struct.pack(
        "<16s16sQQQ72s", ESP_TYPE.bytes_le, PART_GUID.bytes_le, part_first, part_last, 0,
        "EFI System Partition".encode("utf-16-le"),
    )
    entries = entry.ljust(ENTRIES * ENTRY_SIZE, b"\0")
    entries_crc = zlib.crc32(entries)
    entry_sectors = len(entries) // SECTOR
    last_lba = total - 1
    first_usable = 2 + entry_sectors
    last_usable = last_lba - 1 - entry_sectors
    mbr = bytearray(SECTOR)
    mbr[446:462] = struct.pack("<B3sB3sII", 0, b"\0\x02\0", 0xEE, b"\xff\xff\xff", 1, min(total - 1, 0xFFFFFFFF))
    mbr[510:512] = b"\x55\xaa"
    disk.seek(0)
    disk.write(mbr)
    disk.write(gpt_header(1, last_lba, first_usable, last_usable, 2, entries_crc))
    disk.write(entries)
    disk.seek((last_lba - entry_sectors) * SECTOR)
    disk.write(entries)
    disk.write(gpt_header(last_lba, 1, first_usable, last_usable, last_lba - entry_sectors, entries_crc))


def mtools(*args, env):
    subprocess.run(args, check=True, env=env, stdout=subprocess.DEVNULL)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("staged", type=Path, help="staged ESP directory (contains EFI/)")
    parser.add_argument("image", type=Path)
    parser.add_argument("--size-mib", type=int, default=0, help="partition size; default fits the tree")
    args = parser.parse_args()
    files = sorted(p for p in args.staged.rglob("*") if p.is_file())
    dirs = {p for f in files for p in f.relative_to(args.staged).parents if p != Path(".")}
    if not any(f.relative_to(args.staged).as_posix().upper() == "EFI/BOOT/BOOTX64.EFI" for f in files):
        sys.exit(f"{args.staged} has no EFI/BOOT/BOOTX64.EFI")
    payload = sum(f.stat().st_size for f in files)
    size_mib = args.size_mib or max(8, (payload * 5 // 4 + ALIGN - 1) // ALIGN + 1)
    part_bytes = size_mib * ALIGN
    total = (ALIGN + part_bytes + ALIGN) // SECTOR
    part_first = ALIGN // SECTOR
    part_last = part_first + part_bytes // SECTOR - 1

    env = dict(os.environ, MTOOLS_SKIP_CHECK="1", SOURCE_DATE_EPOCH=os.environ.get("SOURCE_DATE_EPOCH", "1765000000"), TZ="UTC")
    with tempfile.TemporaryDirectory() as work:
        part = Path(work, "esp.fat")
        with part.open("wb") as handle:
            handle.truncate(part_bytes)
        # 64 heads x 32 sectors keeps mformat's geometry independent of the host.
        mtools("mformat", "-i", str(part), "-T", str(part_bytes // SECTOR), "-h", "64", "-s", "32",
               "-H", "0", "-N", VOLUME_ID, "-v", LABEL, "::", env=env)
        for directory in sorted(dirs, key=lambda p: (len(p.parts), p.as_posix())):
            mtools("mmd", "-i", str(part), "::" + directory.as_posix(), env=env)
        epoch = int(env["SOURCE_DATE_EPOCH"])
        for path in files:
            # mcopy -m keeps the mtime, so copy through a file stamped with the fixed epoch.
            stamped = Path(work, "file")
            stamped.write_bytes(path.read_bytes())
            os.utime(stamped, (epoch, epoch))
            mtools("mcopy", "-o", "-i", str(part), "-m", str(stamped), "::" + path.relative_to(args.staged).as_posix(), env=env)
        args.image.parent.mkdir(parents=True, exist_ok=True)
        with args.image.open("wb") as disk:
            disk.truncate(total * SECTOR)
            write_gpt(disk, total, part_first, part_last)
            disk.seek(part_first * SECTOR)
            disk.write(part.read_bytes())
    print(f"{args.image}: {total * SECTOR} bytes, ESP {size_mib} MiB, {len(files)} files, {payload} payload bytes")


if __name__ == "__main__":
    main()
