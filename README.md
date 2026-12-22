# Kimbap

Kimbap is a Linux/KVM appliance for booting KUMO. The first hardware target is the Intel NUC7i5DNHE. See the [engineering roadmap](ROADMAP.md) for hardware discovery, per-install kernel recipes, and A/B updates.

The [handoff note](docs/HANDOFF.md) records the current state, NUC lab practice, and the next steps toward KUMO first light. Kimbap is released under the [MIT License](LICENSE).

## Phase 0 development build

The build produces an amd64 kernel and static BusyBox initramfs. The Linux build container can run on either arm64 or amd64. The builder pins its Debian image and package snapshots. `make fetch` downloads and verifies both source archives against [the lockfile](build/sources.lock). The builder also installs hash-pinned upstream Rust 1.88.0 for crosvm. `make fetch-crosvm` runs in the builder with network access. It checks out the crosvm and Minijail commits in [the crosvm lockfile](build/crosvm.lock) and vendors the crates that crosvm's `Cargo.lock` pins. Build with the source cache mounted and the container network disabled.

```sh
make fetch
docker build -f build/Containerfile -t kimbap-builder build
docker run --rm --user "$(id -u):$(id -g)" -v "$PWD:/workspace" kimbap-builder make fetch-crosvm
docker run --rm --network=none --user "$(id -u):$(id -g)" \
  -v "$PWD:/workspace" kimbap-builder make JOBS=8 image
```

The broad genkernel is the default. Use `make PROFILE=nuc7i5dnhe config` in the container to resolve the starter install recipe, or `make PROFILE=nuc7i5dnhe image` to build it. Set `MACHINE_CONFIG` to a recipe mounted inside the container to supply your own. A separate `OUT` is required when a profile's recipe changes. Kbuild uses ccache for incremental work. For an independent rebuild, set `USE_CCACHE=0`, `CACHE=/workspace/out/cache`, and a fresh absolute `OUT`.

Each profile emits `bzImage`, `init.cpio`, `vmlinux`, `kernel.config`, and `SHA256SUMS` under `out/<profile>/`. The archive stages kernel-matched modules, a headless static crosvm with its default Minijail sandbox and built-in seccomp policies, and a small L2 test guest. `/init` is a static PID 1. It moves the root off the initramfs `rootfs` mount so Minijail can call `pivot_root`, runs `/etc/kimbap/startup`, reaps every process, and then keeps a serial shell. A failed startup prints `KIMBAP_STARTUP_FAILED` before the shell starts. `SIGTERM` powers off and Ctrl-Alt-Del reboots, after a 3-second grace period for other processes. Call BusyBox applets through `/bin/busybox` in the shell. The checked-in NUC fragment comes from a physical NUC7i5DNHE PXE capture with genkernel 6.18.69. Run discovery again when installing on a different unit or changing the hardware. Install pruning, signed UKI generation, and slot promotion are later milestones.

Run `make fetch-nuc-firmware` before building a NUC image. The slim profile stages the checksum-pinned Intel 8265 API 36 microcode, Kaby Lake DMC firmware, and signed wireless regulatory database with their license files. [NUC firmware sources and hashes](build/nuc-firmware.lock)

## NUC7i5DNHE first-boot discovery

In the offline Linux builder, run `make discovery-efi` with the genkernel profile. Use a fresh `OUT` if an earlier recipe already occupies the build tree. Copy the resulting `out/genkernel/discovery.efi` to `EFI/BOOT/BOOTX64.EFI` on a temporary FAT32 UEFI boot drive. The Phase 0 executable is unsigned and needs a firmware boot mode that accepts unsigned EFI applications. Use the NUC's one-time firmware boot menu to select the drive. The discovery initramfs probes hardware and writes the report in RAM at `/run/kimbap-discovery.log`. It leaves internal disks unmounted.

For remote capture, open the existing authenticated SOL session before boot and stop the viewer after `KIMBAP_DISCOVERY_END`. The KUMO SOL client prompts for AMT credentials when needed. Its `--probe` option checks reachability and the authentication challenge. The Linux initramfs mirrors the discovery transcript when the Intel PCI SOL UART at `00:16.3` has a tty device. With HDMI and USB input, the local shell can rerun `/bin/kimbap-discover` after attaching optional devices, or use `/bin/busybox mount`, `cp`, and `umount` to copy `/run/kimbap-discovery.log` to a temporary writable drive. [KUMO SOL setup](vendor/kumo/README.md#netbooting-hardware)

```sh
python3 vendor/kumo/scripts/amt-sol.py --log out/nuc-discovery.log <NUC-AMT-address>
python3 scripts/discovery/recipe.py out/nuc-discovery.log \
  --initramfs out/genkernel/init.cpio --output out/discovery
```

The generator requires a complete Linux capture for the NUC and the matching genkernel initramfs. It resolves device aliases using that image's module catalog, retains SATA/NVMe and SOL for recovery, and reports firmware loads and failures in `inventory.json`. USB HID, storage, and CDC-ECM stay in the shared base even if their devices were absent during discovery. Review the report, including devices with no catalog matches. Resolve the resulting `machine-hardware.config` with `make PROFILE=nuc7i5dnhe MACHINE_CONFIG=/workspace/out/discovery/machine-hardware.config OUT=/workspace/out/nuc-discovered config` in the offline Linux builder.

For an optional wired capture, build `discovery-efi` with `DISCOVERY_UPLOAD_URL`, `DISCOVERY_CLIENT_IPV4`, and `DISCOVERY_NETMASK` in the builder environment. Use the NUC's reserved address and a receiver on the same subnet. The EFI image POSTs the capture to that URL through the onboard `e1000e` interface after inventory collection.

For the slim PXE test, build `make PROFILE=nuc7i5dnhe nuc-verify-efi` in a fresh `OUT` and stage `out/nuc7i5dnhe/nuc-verify.efi` through the target's UEFI PXE boot service. This build merges the generated recipe and shared base with a verification fragment for firmware logging and the local display console. With the same optional wired upload settings, it sends an initial report and updates when USB devices or their input, block, or network endpoints change during the five-minute watch. Start with the test device unplugged, then insert and remove it after `KIMBAP_USB_WATCH_READY`. Storage enumeration uses sysfs and devtmpfs.

## Boot smoke

The runner uses Python 3.11 or later and QEMU with the `pc-q35-9.2` machine type. On amd64 Linux, enable L0 KVM nesting and grant access to `/dev/kvm`. The KVM smoke expects the init marker, an L1 `/dev/kvm` device, and `KIMBAP_KVM_READY`. On every boot, `/init` runs the static KVM probe, which creates a VM and vCPU and runs a real-mode guest through a known port write and HLT. It timestamps each step against `CLOCK_BOOTTIME`. A missing or denied `/dev/kvm` prints one `KIMBAP_KVM_FAILED` line and boot continues. Startup then launches crosvm on the L2 guest. The guest prints `KIMBAP_L2_READY` on COM1 and requests a reset. `KIMBAP_CROSVM_READY` requires that line and a clean crosvm exit. A failed sandboxed launch records crosvm's stderr and retries once with `--disable-sandbox` to separate jail setup from KVM problems. Discovery and NUC verification reports include this timing transcript. Use `make run` for the interactive serial console or `make smoke` for a single automated boot.

```sh
python3 scripts/qemu/host.py smoke --attempts 3
```

For a functional smoke on an arm64 host, pass `--accel tcg`. For the EFI-stub smoke, pass both `--ovmf-code PATH` and `--ovmf-vars PATH` from the same QEMU-compatible OVMF build. The runner copies the variables template for every attempt and checks the EFI marker. It prints input hashes and commands for the test record.

## Phase 1 timing

`scripts/timing/phase1.py` collects the Phase 1 timing markers into raw files and reduces them to `timings.csv`, `summary.json`, and a gate verdict. A run passes when its sandboxed crosvm launch reaches `KIMBAP_CROSVM_READY`. The gate needs 10 of 10 passing runs and a `KIMBAP_KVM_READY` p95 of at most 750 ms. `CLOCK_BOOTTIME` starts during early kernel setup, so the metric excludes firmware and kernel decompression. The CSV keeps the kernel interval (to `KIMBAP_INIT_READY`) separate from the PID 1 interval (to `KIMBAP_KVM_READY`).

On the amd64 Linux KVM runner, the nested lane repeats the direct-kernel smoke boot:

```sh
python3 scripts/timing/phase1.py qemu --images out/nuc7i5dnhe --runs 10 --out out/timing-qemu
```

On the NUC, the hardware lane uses Intel AMT. The NUC's firmware ignores the netboot priority without F10, so for each run AMT forces a one-time PXE boot and power-cycles the host. Build `nuc-verify-efi` with the upload settings, using a fresh token and an upload URL of the form `http://<receiver-ip>:<port>/report/<token>`. Then run the harness from an interactive terminal. It prompts for the AMT admin password, which is the MEBx password on a locally provisioned NUC. `KIMBAP_AMT_PASSWORD` supplies it for unattended use. Run `amt-check` once to test AMT access on its own. `--cycles 20` adds 20 boots in which KUMO switches the NUC off or reboots it, in turn (images built with `KUMO_CONSOLE`). Each writes 64 MiB first and checks them afterwards. The gate needs 10 of each, and a session takes about half an hour. `--load 1800` adds one boot in which a single guest uses its disk, network, Baton and both consoles for that many seconds. It fails on wrong data, a stalled round, a lease that is not renewed, or growing guest memory, and writes `load.json`.

```sh
python3 scripts/timing/phase1.py nuc --amt-host <NUC-AMT-address> \
  --image out/nuc7i5dnhe/nuc-verify.efi --token-file <token-file> --listen <receiver-ip>:<port> \
  --pxehost <pxehost-kumo> --runs 10 --out out/timing-nuc
python3 scripts/timing/phase1.py summarize out/timing-nuc/runs --out out/timing-nuc
```

The harness serves the image itself and keeps the first report from each boot. It stops the PXE server after the last run or after a boot that does not report.


## Phase 2: KUMO on crosvm

The host can boot KUMO from its ESP under crosvm's guest UEFI firmware. `KIMBAP_KUMO_LAUNCH`, a `KIMBAP_KUMO_SERIAL` line per guest serial line, `KIMBAP_KUMO_READY` on `x86_64 MUREX userland online: Sora serving; HALTING.`, and `KIMBAP_KUMO_EXIT` join the Phase 1 markers on the same clock. KUMO halts after that line and crosvm keeps a halted guest running, so startup stops crosvm through its control socket once the marker arrives. A launch that does not reach the marker within 30 s prints crosvm's stderr and retries once unsandboxed.

The firmware is ChromiumOS's crosvm build of OVMF: upstream `edk2-stable202211` and ten crosvm patches, pinned in [the firmware lockfile](build/edk2-crosvm.lock) with the patches under `build/edk2-crosvm/`. `make fetch-guest-firmware` needs network access. `make guest-firmware` runs offline in the builder and writes `CROSVM_CODE.fd`, `CROSVM_VARS.fd`, and `SHA256SUMS` to `out/guest-firmware`.

KUMO carries twelve patches at the pinned commit (see their headers in `build/kumo-patches/`), applied in order. `0001` is needed for x86 first light. `0002` adds a debug-only panic trigger that does nothing unless asked. `0003` starts Phase 3: with `options = kumo.serve` in `nijigumo.conf`, amd64 KUMO stays up and serves a login on COM1 instead of halting after Sora's marker. `0004` adds MSI-X device interrupts, PCI discovery, and the VirtIO PCI transport, so that KUMO mounts a writable `virtio-blk` disk. `0005` adds the RedoxFS server and a 64 MiB write-and-verify tool for that disk. `0006` puts KUMO's terminal on `virtio-console` as well as COM1. `0007` gives KUMO a network over `virtio-net`. `0008` makes that network work behind a real network card, and lets the network probe fetch a web page. `0009` adds `virtio-vsock` and the `baton` command, which asks the host about itself. `0010` makes `poweroff` and `reboot` work, for the host as well if it offers that. `0011` gives back the memory of finished processes. `0012` does the same for finished TCP connections. Build KUMO's amd64 image with the KUMO toolchain on the development machine, at console level 7. At KUMO's default level the kernel checks and Sora's serving marker stay off COM1, so a default build never reports `KIMBAP_KUMO_READY`. Then package the staged ESP in the builder. `kumo-esp.py` writes a GPT disk with fixed GUIDs, volume ID, file order, and timestamps, so the same staged tree gives the same image.

```sh
git submodule update --init vendor/kumo
git -C vendor/kumo apply ../../build/kumo-patches/0001-x86-first-light.patch
git -C vendor/kumo apply ../../build/kumo-patches/0002-debug-panic-test.patch
git -C vendor/kumo apply ../../build/kumo-patches/0003-x86-serve-loop.patch
git -C vendor/kumo apply ../../build/kumo-patches/0004-x86-pci-virtio-blk.patch
git -C vendor/kumo apply ../../build/kumo-patches/0005-x86-redoxfs-data-disk.patch
git -C vendor/kumo apply ../../build/kumo-patches/0006-x86-virtio-console.patch
git -C vendor/kumo apply ../../build/kumo-patches/0007-x86-virtio-net.patch
git -C vendor/kumo apply ../../build/kumo-patches/0008-x86-routed-network.patch
git -C vendor/kumo apply ../../build/kumo-patches/0009-x86-virtio-vsock-baton.patch
git -C vendor/kumo apply ../../build/kumo-patches/0010-x86-power.patch
git -C vendor/kumo apply ../../build/kumo-patches/0011-x86-free-tables.patch
git -C vendor/kumo apply ../../build/kumo-patches/0012-netstack-reuse-sockets.patch
(cd vendor/kumo && KUMO_CONSOLE_LOGLEVEL=7 cargo xtask image --arch x86_64 --hardware generic-uefi-x86_64)
docker run --rm --user "$(id -u):$(id -g)" -v "$PWD:/workspace" kimbap-builder make fetch-guest-firmware
docker run --rm --network=none --user "$(id -u):$(id -g)" -v "$PWD:/workspace" kimbap-builder make guest-firmware kumo-esp
```

Set `KUMO_ESP=/workspace/out/kumo-esp.img` when building an image (with `GUEST_FIRMWARE` if the firmware lives elsewhere) to stage the ESP and firmware under `/lib/kimbap`. Without `KUMO_ESP` the host image carries no KUMO files and stops after the Phase 1 launch. Pass `--phase 2` to `scripts/timing/phase1.py` (`summarize`, `qemu`, or `nuc`) to gate on KUMO as well. A run then also needs the sandboxed launch to reach `KIMBAP_KUMO_READY` within 30 s, and the CSV adds launch to Nijigumo banner and launch to Sora.

`make kumo-debug` runs the Phase 2 debug lane in the builder, which carries QEMU, OVMF, and `gdb-multiarch`. It boots two debug copies of the staged ESP under QEMU, paused behind the GDB stub. In the first, GDB stops at `_start_bootinfo`, the kernel's ELF entry, and checks that `rdi` points at a current-ABI `BootInfo` with memory regions and the kernel at `0x1000000`. The second adds `options = kumo.panic_test` to `nijigumo.conf`. GDB stops in `core::panicking::panic_fmt`, and the caller's return address is symbolized against `kumo-kernel.elf` beside the `TOWER: KERNEL PANIC` transcript. Results go to `out/kumo-debug/{entry,panic}`, and `panic/panic.txt` holds the symbolized bundle.

```sh
docker run --rm --network=none --user "$(id -u):$(id -g)" -v "$PWD:/workspace" kimbap-builder make kumo-debug
```

`make kumo-console` runs the Phase 3 guest lane on the development machine, with KUMO's toolchain, `qemu-system-x86_64`, and mtools. It builds a test image with a throwaway root password (kept under `out/kumo-console`, never printed), then rebuilds the normal image so the test account stays out of it. Seven guests boot at once, and an eighth follows. One serves: the lane logs in over COM1, runs `echo`, leaves the guest idle for 20 s, and runs `echo` again. The other boots without `kumo.serve` and must still print the Phase 2 marker. The third has a FAT32 data disk and must read a random file back exactly over MSI-X; the fourth has the same disk read-only and must refuse it. The fifth writes a 64 MiB pattern to a RedoxFS disk and is killed. The lane rebuilds that disk from only the writes QEMU saw before the last flush, and the last guest must read back the SHA-256 the host computed for itself. The sixth has a `virtio-console`, where the lane logs in and reads a 64 KiB file back exactly while the kernel log stays on COM1. The seventh has a network device: KUMO must lease an address, look a name up, and have 1 MiB echoed back exactly by a small peer on the development machine. After the build, `python3 scripts/debug/kumo-console.py test` repeats the boots in under a minute.

The routed network has its own check, which needs no KUMO and no network. It builds a LAN, a router and a stand-in guest from network namespaces, and tests who can reach whom. With a command after `--` it runs that on the same LAN instead:

```sh
docker run --rm --network=none --cap-add NET_ADMIN --cap-add SYS_ADMIN --device /dev/net/tun \
  --security-opt seccomp=unconfined --security-opt apparmor=unconfined -v "$PWD:/workspace:ro" \
  kimbap-builder python3 /workspace/scripts/debug/net-lab.py
```

[Baton](baton/protocol/README.md), the protocol between KUMO and the host, has a check too. It plays a guest that breaks the rules against the host's `kimbap-baton`, then boots the test image from `make kumo-console` and runs KUMO's `baton check`, `poweroff` and `reboot` against it, and then puts KUMO in front of hosts that break the rules. It takes about 75 s and needs `vhost-vsock` in the kernel under the containers, which OrbStack has. Without KUMO's image, add `--no-kumo`:

```sh
docker run --rm --network=none --security-opt seccomp=unconfined --device-cgroup-rule 'c 10:* rwm' \
  -v "$PWD:/workspace:ro" kimbap-builder python3 /workspace/scripts/debug/baton-lab.py
```

To run the same check under jailed crosvm on the NUC, add `KUMO_CONSOLE=/workspace/out/kumo-console/<image directory>` (its name is in `out/kumo-console/current`) next to `KUMO_ESP` when building `nuc-verify-efi`. After the Phase 2 launch, the startup script then boots the serving disk with crosvm's stdin on COM1, and `/bin/kimbap-console` logs in, runs commands around 20 s of idle time, and compares the guest's clock with the host's. Two more guests then share one writable RedoxFS disk image in RAM: the first writes the 64 MiB pattern, crosvm stops, and the second must read back the SHA-256 computed when the image was built (`KIMBAP_DATA_READY`). Another guest repeats the console check on `virtio-console` through a host PTY, reads a 64 KiB file back exactly, and must keep working on COM1 while nothing reads the PTY (`KIMBAP_VCON_READY`). The next guest gets a TAP on a private bridge. `/bin/kimbap-net` makes both, answers DHCP and DNS there, and requires a lease, a lookup and an exact 4 MiB TCP echo within 15 s of the guest's first request (`KIMBAP_NET_READY`). Another guest also has a vsock device, and must pass `baton check` against `/bin/kimbap-baton` (`KIMBAP_BATON_READY`). When the image has an upload URL, a last guest goes out through the NUC's Ethernet. The host takes an address by DHCP, and KUMO must have 4 MiB echoed by the development machine, on the port above the receiver's, and fetch the front page of `example.com`, and then be told over Baton that this uplink is there (`KIMBAP_ROUTE_READY`). `phase1.py` runs that echo server, and the run counts only if the connection came from the NUC's own address. The NUC's own drive is never opened. Pass `--phase 2 --console` to `scripts/timing/phase1.py` to require it. Such an image contains the throwaway password and logs in as root by itself, so keep it under `out/` and do not ship it.
