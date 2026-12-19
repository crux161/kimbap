#!/usr/bin/env python3
"""Generate a NUC7i5DNHE fragment from a complete Kimbap discovery capture."""

import argparse
import fnmatch
import hashlib
import json
import re
import tempfile
from pathlib import Path


NET_INTEL = "ETHERNET=y NET_VENDOR_INTEL=y"
WIFI = "WIRELESS=y WLAN=y WLAN_VENDOR_INTEL=y CFG80211=m MAC80211=m"
# Top-level drivers in the Phase 0 genkernel. Kconfig and modules.dep
# select the supporting subsystems. Review additions alongside genkernel.config.
DRIVERS = {
    "ahci": "ATA=m SATA_AHCI=m",
    "libata": "ATA=m",
    "nvme": "BLK_DEV_NVME=m",
    "e1000e": f"{NET_INTEL} E1000E=m",
    "igb": f"{NET_INTEL} IGB=m",
    "igc": f"{NET_INTEL} IGC=m",
    "r8169": "ETHERNET=y NET_VENDOR_REALTEK=y R8169=m",
    "cfg80211": "WIRELESS=y CFG80211=m",
    "mac80211": "WIRELESS=y CFG80211=m MAC80211=m",
    "iwlwifi": f"{WIFI} IWLWIFI=m IWLMVM=m",
    "iwlmvm": f"{WIFI} IWLWIFI=m IWLMVM=m",
    "drm": "DRM=m",
    "i915": "DRM=m DRM_I915=m",
}
NUC_REQUIRED = (
    "KVM_INTEL=y PCI_MSI=y INTEL_IOMMU=y "
    "SERIAL_8250_PCI=y SERIAL_8250_NR_UARTS=8 SERIAL_8250_RUNTIME_UARTS=8 "
    "ATA=m SATA_AHCI=m BLK_DEV_NVME=m"
)
CATALOG_FILES = {
    "modules.alias", "modules.dep", "modules.softdep", "modules.builtin", "modules.builtin.modinfo",
}
BEGIN = "KIMBAP_DISCOVERY_BEGIN\t1"
END = "KIMBAP_DISCOVERY_END"


def module(name):
    return name.removesuffix(".ko").replace("-", "_")


def capture(path):
    raw = path.read_bytes()
    lines = raw.decode(errors="replace").splitlines()
    if BEGIN not in lines:
        raise ValueError("no Kimbap discovery header found")
    start = len(lines) - 1 - lines[::-1].index(BEGIN)
    if END not in lines[start + 1:]:
        raise ValueError("the latest discovery capture is incomplete")
    fields = {}
    dmi = {}
    devices = []
    loaded = set()
    firmware = set()
    for line in lines[start + 1:lines.index(END, start + 1)]:
        kind, *values = line.split("\t")
        if kind in {"kernel", "cpu"} and kind in fields:
            raise ValueError(f"duplicate {kind} record")
        if kind == "kernel" and len(values) == 1 and re.fullmatch(r"[0-9][.\w+-]*", values[0]):
            fields[kind] = values[0]
        elif kind == "cpu" and len(values) == 2:
            fields[kind] = values
        elif kind == "dmi" and len(values) == 2:
            dmi[values[0]] = values[1]
        elif kind == "device" and len(values) == 4 and values[0] in {"pci", "usb"}:
            bus, address, alias, driver = values
            if re.fullmatch(r"[0-9a-zA-Z:._-]+", address) and re.fullmatch(rf"{bus}:[0-9a-zA-Z:._*-]+", alias):
                devices.append((bus, address, alias, module(driver) if driver != "-" else None))
        elif kind == "module" and len(values) == 1 and re.fullmatch(r"[\w-]+", values[0]):
            loaded.add(module(values[0]))
        elif kind == "firmware" and len(values) == 1:
            for pattern, status in (
                (r"Direct firmware load for (\S+) failed with error (-\d+)", "failed"),
                (r"(?:Loading firmware from /(?:usr/)?lib/firmware/|direct-loading )(\S+)", "loaded"),
                (r"firmware: requesting (\S+)", "requested"),
            ):
                if match := re.search(pattern, values[0]):
                    error = match[2] if match.lastindex == 2 else ""
                    firmware.add((match[1], status, error))
                    break
    product = dmi.get("product_name")
    if product != "NUC7i5DNHE" and not (
        dmi.get("board_name") == "NUC7i5DNB"
        and product in {None, "", "Default string", "System Product Name", "NUC7i5DNB"}
    ):
        raise ValueError(f"capture does not identify a NUC7i5DNHE (product {product!r})")
    cpu = fields.get("cpu", [])
    if len(cpu) != 2 or cpu[0] != "GenuineIntel" or cpu[1] not in {"vmx", "none"} or "kernel" not in fields:
        raise ValueError("capture needs a kernel release and an Intel CPU record")
    if not any(bus == "pci" for bus, *_ in devices):
        raise ValueError("capture contains no PCI inventory")
    devices = sorted(set(devices), key=lambda item: (*item[:3], item[3] or ""))
    return fields["kernel"], dmi, cpu, devices, loaded, firmware, hashlib.sha256(raw).hexdigest()


def catalog(path, release):
    files = {}
    prefix = f"lib/modules/{release}/"
    with path.open("rb") as stream:
        while header := stream.read(110):
            if len(header) != 110 or header[:6] != b"070701":
                raise ValueError("expected the uncompressed Phase 0 newc initramfs")
            size = int(header[54:62], 16)
            name_size = int(header[94:102], 16)
            if not 1 <= name_size <= 4096:
                raise ValueError("invalid newc name length")
            name = stream.read(name_size).rstrip(b"\0").decode().lstrip("/")
            if name == "TRAILER!!!":
                break
            stream.seek(-stream.tell() % 4, 1)
            filename = name.removeprefix(prefix)
            if name.startswith(prefix) and filename in CATALOG_FILES:
                if size > 16 * 1024 * 1024:
                    raise ValueError(f"oversize catalog entry {filename}")
                files[filename] = stream.read(size).decode()
            else:
                stream.seek(size, 1)
            stream.seek(-stream.tell() % 4, 1)
        else:
            raise ValueError("initramfs is missing its newc trailer")
    if missing := CATALOG_FILES - files.keys():
        raise ValueError(f"initramfs lacks catalog for capture kernel {release}: {', '.join(sorted(missing))}")
    dependencies = {}
    for line in files["modules.dep"].splitlines():
        stem, _, helpers = line.partition(":")
        dependencies[module(Path(stem).name)] = {module(Path(helper).name) for helper in helpers.split()}
    for line in files["modules.softdep"].splitlines():
        words = line.split()
        if words and words[0] == "softdep" and module(words[1]) in dependencies:
            dependencies[module(words[1])].update(
                name for value in words[2:] if (name := module(value)) in dependencies
            )
    aliases = []
    for line in files["modules.alias"].splitlines():
        words = line.split()
        if len(words) == 3 and words[0] == "alias":
            aliases.append((words[1], module(words[2])))
    for item in files["modules.builtin.modinfo"].split("\0"):
        _, separator, pattern = item.partition(".alias=")
        if separator:
            aliases.append((pattern, None))
    builtin = {module(Path(name).name) for name in files["modules.builtin"].splitlines()}
    return dependencies, aliases, builtin


def closure(roots, dependencies):
    pending = list(roots)
    selected = set()
    while pending:
        name = pending.pop()
        if name not in selected:
            selected.add(name)
            pending.extend(dependencies.get(name, ()))
    return selected


def atomic_write(path, contents):
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(contents)
            stream.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path)
    parser.add_argument("--initramfs", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=Path("out/discovery"))
    args = parser.parse_args()
    try:
        release, dmi, cpu, devices, loaded, firmware, capture_hash = capture(args.capture)
        dependencies, aliases, builtin = catalog(args.initramfs, release)
        selected = set(loaded)
        matches = []
        for bus, address, alias, driver in devices:
            hits = {name for pattern, name in aliases if fnmatch.fnmatchcase(alias, pattern)}
            if driver in builtin:
                hits.add(None)
            elif driver is not None:
                hits.add(driver)
            modules = sorted(name for name in hits if name is not None)
            selected.update(modules)
            matches.append({
                "bus": bus, "address": address, "alias": alias,
                "module": driver, "catalog_modules": modules, "builtin_alias": None in hits,
            })
        if unknown := selected - dependencies.keys():
            raise ValueError(f"module absent from pinned genkernel: {', '.join(sorted(unknown))}")
        mapped = selected & DRIVERS.keys()
        if unknown := selected - closure(mapped, dependencies):
            raise ValueError(f"no reviewed Kconfig mapping for: {', '.join(sorted(unknown))}")
        options = set(NUC_REQUIRED.split())
        for name in mapped:
            options.update(DRIVERS[name].split())
        args.output.mkdir(parents=True, exist_ok=True)
        report = {
            "kernel": release, "dmi": dmi, "cpu": {"vendor": cpu[0], "virtualization": cpu[1]},
            "capture_sha256": capture_hash,
            "devices": matches, "loaded_modules": sorted(loaded),
            "selected_modules": sorted(closure(mapped, dependencies)),
            "firmware": [{"name": name, "status": status, "errno": error or None}
                         for name, status, error in sorted(firmware)],
        }
        atomic_write(args.output / "inventory.json", json.dumps(report, indent=2, sort_keys=True) + "\n")
        target = args.output / "machine-hardware.config"
        atomic_write(target, "# Generated from NUC7i5DNHE discovery. Merge with base-kimbap.config.\n"
                     + "".join(f"CONFIG_{option}\n" for option in sorted(options)))
        print(target)
    except (OSError, ValueError) as error:
        parser.exit(1, f"NUC discovery: {error}\n")


if __name__ == "__main__":
    main()
