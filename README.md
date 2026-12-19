# Kimbap

Kimbap is a Linux/KVM appliance for booting KUMO. The first hardware target is the Intel NUC7i5DNHE. See the [engineering roadmap](ROADMAP.md) for hardware discovery, per-install kernel recipes, and A/B updates.

## Phase 0 development build

The build produces an amd64 kernel and static BusyBox initramfs. The Linux build container can run on either arm64 or amd64. The builder pins its Debian image and package snapshots. `make fetch` downloads and verifies both source archives against [the lockfile](build/sources.lock). Build with the source cache mounted and the container network disabled.

```sh
make fetch
docker build -f build/Containerfile -t kimbap-builder build
docker run --rm --network=none --user "$(id -u):$(id -g)" \
  -v "$PWD:/workspace" kimbap-builder make JOBS=8 image
```

The broad genkernel is the default. Use `make PROFILE=nuc7i5dnhe config` in the container to resolve the starter install recipe, or `make PROFILE=nuc7i5dnhe image` to build it. Set `MACHINE_CONFIG` to a recipe mounted inside the container to supply your own. A separate `OUT` is required when a profile's recipe changes. Kbuild uses ccache for incremental work. For an independent rebuild, set `USE_CCACHE=0`, `CACHE=/workspace/out/cache`, and a fresh absolute `OUT`.

Each profile emits `bzImage`, `init.cpio`, `vmlinux`, `kernel.config`, and `SHA256SUMS` under `out/<profile>/`. The Phase 0 archive stages kernel-matched modules and provides a serial shell. The checked-in NUC fragment is a starting point for physical discovery. Firmware collection, install pruning, signed UKI generation, and slot promotion are later milestones.

## Boot smoke

The runner uses Python 3.11 or later and QEMU with the `pc-q35-9.2` machine type. On amd64 Linux, enable L0 KVM nesting and grant access to `/dev/kvm`. The KVM smoke expects both the init marker and an L1 `/dev/kvm` device. Use `make run` for the interactive serial console or `make smoke` for a single automated boot.

```sh
python3 scripts/qemu/host.py smoke --attempts 3
```

For a functional smoke on an arm64 host, pass `--accel tcg`. For the EFI-stub smoke, pass both `--ovmf-code PATH` and `--ovmf-vars PATH` from the same QEMU-compatible OVMF build. The runner copies the variables template for every attempt and checks the EFI marker. It prints input hashes and commands for the test record.
