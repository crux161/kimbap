# Kimbap handoff: Phase 2 gate passed on the NUC, Phase 3 I/O gate passed once

Written 2026-12-19, updated the same day after KUMO first light, the Phase 2 hardware gate, and the GDB and panic debug lane. Read the [roadmap](../ROADMAP.md) for the architecture and the [README](../README.md) for exact build commands. Phase 3 started on 2026-12-21. This note covers what is true now, what we learned the hard way, and what comes next.

## KUMO is pinned, unpatched

Since 2026-12-22 `vendor/kumo` is a plain commit on KUMO's trunk (`stable/hid-keyboard-shell`), and `build/kumo-patches` is gone. **The pin is `e968dbb7` (J994)**; the first unpatched one was `3765d026` (J988). KUMO took the twelve patches in unchanged, one commit each, as Limb r54 (J988). A last commit repaired KUMO's own two x86 smokes. The patch numbers used below mean these KUMO commits:

| Patch | KUMO commit | What it does |
| --- | --- | --- |
| `0001` | `fc0a2b04` | Sora is reached again on x86, and a clean clone builds |
| `0002` | `bdc89509` | `kumo.panic_test`, a panic on request for the debug lane |
| `0003` | `24edbc7b` | the serve loop, clock, console input and preemption |
| `0004` | `b8bfe20f` | MSI-X, PCI discovery and `virtio-blk` |
| `0005` | `810de769` | the RedoxFS data disk and `redoxprobe` |
| `0006` | `fed2ada0` | `virtio-console` |
| `0007` | `a55aa941` | `virtio-net` |
| `0008` | `38e915af` | the routed network, and fetching a web page |
| `0009` | `d42e0844` | `virtio-vsock` and the Baton client |
| `0010` | `a9cd5ef9` | power-off and reboot |
| `0011` | `4e86038a` | finished processes give back their page tables and stack |
| `0012` | `9d3c4b9e` | finished TCP connections are reused |

J989 to J994 brought these changes:

- `flock` conflicts again between two opens of one file (J989).
- amd64 KUMO keeps the random seed and the boot options its loader found (J990). It is now seeded on the NUC; before, it refused every request for random numbers.
- `vendor/kumo/lib/kumo-virtio/PROFILE.md` is the contract for the virtual machine that KUMO needs (J990). crosvm's options here must keep to it. `scripts/profile-smoke.py` in KUMO checks it on QEMU (J991).
- When a virtio driver dies, KUMO resets the device before it reuses the memory they shared, and starts another driver (J992, rule V10).
- KUMO no longer trusts status 0 alone after such a reset: queue 0 must be off too (J993, rule V4). See below for why.
- arm64 KUMO runs the same disk, console and network drivers over virtio-mmio in QEMU (J994). On amd64 this only moved code that both buses share.

**J994 on the NUC, 2026-12-22**, in one AMT session (same command as below, image `f4e86826…`, crosvm, host kernel and its configuration identical to J992's, all under the jailed crosvm):

| Boots | Result |
| --- | --- |
| 3 cold boots with every check, driver restart included | 3 of 3. Sora 5.00 to 5.02 s after launch, KVM ready by 0.290 s |
| 1 power-off and 1 reboot | both proven by the boot after them, with the 64 MiB intact |
| 30 minutes of I/O | gate PASS, 314 rounds in 1,805 s, 11 lease renewals, guest RAM level at 103.3 MiB, a round 5.79 s median and 6.10 s max |

So the stricter reset check accepts crosvm's good resets: 12 of 12 drivers were replaced. No reset failed in this run, so the case the check is for is still only simulated, in KUMO's `scripts/virtio-restart-smoke.py`.

**J992 on the NUC, 2026-12-22**, in one AMT session (same command as below, image `b8ac4594…`, same crosvm and host kernel configuration, all under the jailed crosvm):

| Boots | Result |
| --- | --- |
| 3 cold boots with every check, driver restart included | 3 of 3. Sora 4.99 to 5.00 s after launch, KVM ready by 0.290 s |
| 1 power-off and 1 reboot | both proven by the boot after them, with the 64 MiB intact |
| 30 minutes of I/O | gate PASS, 314 rounds in 1,803 s, 11 lease renewals, guest RAM level at 103.4 MiB, a round 5.74 s median and 6.15 s max |

**The driver restart check** (`launch_restart` in `host/initramfs/startup`, marker `KIMBAP_RESTART_READY`) is new. In one guest with every device, `virtio-kill` kills the socket, network, disk and console drivers in turn, and each device must then work again: `baton check`, 4 MiB echoed, the 64 MiB pattern read back, and an answer on the new console. `virtio-kill` exists only in KUMO images built with `KUMO_REDOXPROBE=1`, which the test image is. `baton-lab.py` also restarts the socket driver.

*crosvm can hide a failed reset.* At this pin a guest that writes 0 to the status register reads 0 back even if crosvm could not stop the device; only crosvm's stderr says `failed to reset`. crosvm clears `queue_enable` only when the reset worked, so since J993 KUMO reads that too and otherwise keeps the memory and starts no driver. It must read before it writes anything else: crosvm retries at the next register write, and that retry reports success without stopping the device. Look at this again whenever the crosvm pin moves. The restart check also fails on crosvm's message. A failed reset has not been seen; this was found by reading `virtio_pci_device.rs`.

The first unpatched pin, J988, passed `make kumo-console`, `make kumo-debug` and `scripts/debug/baton-lab.py`, and its amd64 image builds from a clean clone.

**It passed on the NUC too**, in one AMT session on 2026-12-22 (`phase1.py nuc --runs 3 --cycles 2 --load 1800 --phase 2 --console`, image `010d42bb…`, all under the jailed crosvm):

| Boots | Result |
| --- | --- |
| 3 cold boots with every check | 3 of 3. Sora 4.97 to 5.00 s after launch, KVM ready by 0.291 s |
| 1 power-off and 1 reboot | both proven by the boot after them, with the 64 MiB intact |
| 30 minutes of I/O | gate PASS, 308 rounds in 1,803 s, 11 lease renewals, guest RAM level at 103.3 MiB |

`phase1.py` still prints `gate FAIL` for the first two, because those gates need 10 boots of each kind. The older NUC results below come from the patched tree. This image's host kernel and crosvm are byte-identical to those of the first 30-minute run.

New KUMO work goes into the KUMO repository first. To move the pin, check out the new commit in `vendor/kumo`, rebuild the image, run `make kumo-console`, and commit the submodule.

## Where things stand

The host boots on the physical Intel NUC7i5DNHE over UEFI PXE, proves KVM, and runs a VM under jailed crosvm. Every timing below comes from 10 AMT-driven cold boots (`scripts/timing/phase1.py nuc`). All 10 passed.

| Interval | p50 | p95 |
| --- | --- | --- |
| Boot clock to `/init` (`KIMBAP_INIT_READY`) | 0.2765 s | 0.2788 s |
| Boot clock to `KIMBAP_KVM_READY` (gate metric, limit 0.750 s) | 0.2769 s | 0.2792 s |
| `/init` to `KVM_READY` (PID 1 share) | 0.41 ms | 0.42 ms |
| crosvm launch to L2 guest serial output | 11.9 ms | 12.0 ms |
| crosvm launch to clean exit | 64.5 ms | 68.6 ms |

Nearly all of the boot time is the kernel. The boot clock starts in early kernel setup, so firmware and decompression time are not included.

**What ships in the initramfs**

- `/init` is `host/tools/kimbap-init.c`, a static C PID 1. It moves `/` off the initramfs `rootfs` mount (see the pitfalls below), runs `/etc/kimbap/startup`, and reaps every process. A console shell takes over when startup finishes, and a failed startup prints `KIMBAP_STARTUP_FAILED` first. `SIGTERM` powers off and Ctrl-Alt-Del reboots, after a 3 s grace period. A shell that keeps exiting immediately causes a power-off rather than a loop.
- `host/initramfs/startup` mounts the pseudo-filesystems, runs the KVM probe, and launches crosvm. Every marker it prints goes to `/run/kimbap-phase1.log` on `CLOCK_BOOTTIME`.
- `host/kvm-probe/kvm-probe.c` opens `/dev/kvm` and checks API version 12. It runs a real-mode guest through one port write and HLT. The roadmap names `kvm-ioctls` (Rust) for the probe. The C version makes the same calls, and swapping it is optional.
- crosvm is pinned in `build/crosvm.lock` (crosvm `c3078afcdee8`, Minijail `7845d899`). It is headless with `--no-default-features` (plus `--features net` since the network slice) and its default Minijail sandbox, and the seccomp policies are compiled in. It ships as a 9.8 MB static PIE, so there is no shared-library closure. `make fetch-crosvm` is the only networked step. It vendors crates against crosvm's `Cargo.lock`, and the build is `--offline --locked`.
- `host/l2-guest/guest.S` is a 4.7 KB ELF that prints `KIMBAP_L2_READY` on COM1 and asks the i8042 for a reset.
- Discovery and verification images POST `/run/kimbap-phase1.log` (prefixed `phase1`) with their hardware report.

**Phase 1 gaps**

- **Nested lane.** The roadmap gate is written for 10 nested starts on an amd64 Linux KVM runner, and so far there are only hardware runs. `scripts/timing/phase1.py qemu --images out/nuc7i5dnhe --runs 10 --out out/timing-qemu` is ready but has not run. No such runner was available, since development happened on an Apple-silicon Mac.
- **Reproducibility.** The Phase 0 reproducibility gate (two clean builds with identical hashes) predates crosvm. Recheck it with crosvm in the archive. Look first at the `--remap-path-prefix` flags and `SOURCE_DATE_EPOCH` in `build/phase0.sh`.
- **syslog noise.** crosvm prints `syslog init failed` because there is no `/dev/log`. It is harmless, and `--no-syslog` does not silence it at this pin (the KUMO launch passes it and still logs the line).

## Working with the NUC

Build in the pinned container (`build/Containerfile`), which runs on arm64 or amd64. It includes upstream Rust 1.88.0, verified by hash. Serve images with the KUMO proxyDHCP/TFTP overlay (`pxehost-kumo`, built by `vendor/kumo/scripts/build-pxehost-kumo.sh`).

- **Reports come back over HTTP.** Build `nuc-verify-efi` with `DISCOVERY_UPLOAD_URL=http://<receiver>:<port>/report/<token>`, `DISCOVERY_CLIENT_IPV4` (the NUC's reserved address), and `DISCOVERY_NETMASK`. Use a fresh random token per run directory and keep it under `out/`. The image brings up `e1000e` and POSTs the report.
- **A reboot from Linux needs AMT's Force PXE set first.** With it, PID 1's `reboot(2)` came back over PXE in 10 of 10 tries. Before AMT was in use, reboots left both HDMI ports dark and never PXE-booted. Whether they hung or went on to the disk without video was not found out, and a reboot without Force PXE has not been tried since.
- **The firmware ignores the netboot priority.** A cold boot goes to disk unless someone presses F10, even with IPv4 netboot listed first.
- **AMT solves both.** `scripts/timing/amt.py` sets a one-time "Intel(r) AMT: Force PXE Boot" and requests a power cycle (CIM power state 5) over WS-Management on port 16992. `phase1.py amt-check --amt-host <addr>` does this once. The password is the MEBx password, because this unit was provisioned locally in Ctrl+P. The harness prompts for it, and `KIMBAP_AMT_PASSWORD` can supply it instead. Never commit it.
- **Serial.** AMT Serial-over-LAN mirrors COM-style output from the ME's PCI UART at `00:16.3`. `vendor/kumo/scripts/amt-sol.py` is the client.
- **The console shell has no applet symlinks.** Call `/bin/busybox <applet>`, for example `/bin/busybox poweroff -f`.

## Pitfalls already paid for

Each of these cost a NUC boot to find. Keep the fixes.

1. **`CONFIG_KVM_IOAPIC`.** Linux 6.18 split the in-kernel I/O APIC, PIC and PIT into this option. It defaults to `y`, but the `allnoconfig` base drops it. Without it, crosvm fails with `failed to create IRQ chip: ENOTTY`. The probe never noticed, because it needs no IRQ chip.
2. **`CONFIG_UNIX`.** crosvm's control and device tubes are Unix socket pairs. Without it you get `failed to crate tube pair: EAFNOSUPPORT` ("crate" is crosvm's own typo).
3. **`pivot_root` on `rootfs`.** The kernel refuses to pivot the initramfs root, and Minijail pivots into every jail, so the error is `libminijail: pivot_root: Invalid argument`. PID 1 bind-mounts `/` onto a directory, `MS_MOVE`s it over `/`, and chroots into it, which makes `/` an ordinary mount without copying anything. Do not move rootfs handling into the startup script, because only PID 1 can do it cleanly.
4. **ELF load address.** crosvm rejects any `PT_LOAD` below 2 MiB (`KERNEL_START_OFFSET`), headers included. The guest links with `-Ttext-segment=0x200000 -z noseparate-code`, and the build fails if a segment slips below.
5. **crosvm exit status.** At this pin, a guest-requested reset logs `vcpu requested reset` but exits 0, not the documented 32. Startup accepts 0 or 32 together with the guest marker.
6. **Recipe changes need a fresh `OUT`.** `phase0.sh` refuses a changed kernel recipe in an old build tree. Initramfs-only changes can reuse the tree.
7. **Debian's Rust is too old.** trixie has rustc 1.85, and crosvm pins 1.88. Arm64 builders cross-compile, with `clang-19` linking build scripts on the host side.
8. **Probe success does not prove VMM readiness.** The probe uses no IRQ chip, Unix sockets, or jail. Every crosvm failure above came after a clean `KIMBAP_KVM_READY`.
9. **Static glibc and `dlsym` inside jails.** `getrandom` 0.3 resolves glibc's `getrandom` with `dlsym`. In the static crosvm this runs glibc's static-dlopen code inside the jailed virtio-rng process, whose seccomp policy kills it with SIGSYS the first time the guest asks for entropy. Here that was Nijigumo's `EFI_RNG_PROTOCOL` seed read. The build passes `--cfg getrandom_backend="linux_raw"`, so the crate makes the plain `getrandom` syscall. Expect the same class of failure from any other device that reaches libc through `dlsym`. The kernel has no audit support, so a seccomp kill shows only as `killed by signal 31` in crosvm's stderr, without the syscall number.
10. **crosvm's MSI-X rules.** crosvm ignores a write to the MSI-X message control register unless it is exactly 16 bits wide at offset 2. It connects a vector only when the table entry goes from masked to unmasked while the function is enabled and unmasked. QEMU accepts any width and order, so a driver can pass there and get no interrupts under crosvm. The signs are `invalid write to MSI-X Capability Structure` in crosvm's stderr and `drv-virtio-blk: request stalled 3 s` on COM1. `kumo-pcie` has a test that models these rules.
11. **KUMO's console level.** Build KUMO with `KUMO_CONSOLE_LOGLEVEL=7`, as `cargo xtask x86-niji-smoke` does. At the default level the kernel checks and Sora's serving marker never reach COM1. The guest still boots, but `KIMBAP_KUMO_READY` never fires and every run times out.

12. **Frames from a real network card carry a mark.** The card verifies checksums, Linux remembers that, and the TAP passes it to the guest as `VIRTIO_NET_HDR_F_DATA_VALID` in the virtio header, even though the guest negotiated no offload. KUMO's driver refused every header that was not zero. The first NUC run of the routed network therefore failed: the Mac answered KUMO's connection, and KUMO dropped the answers. The private network never sets the mark, and neither did the simulated ones. `net-lab.py -- COMMAND` now has an uplink that does, and it fails the same way without the fix in `0008`.

## KUMO first light (Phase 2)

On one AMT cold boot of the NUC, jailed crosvm booted KUMO, with patch `0001`, from its ESP under crosvm's OVMF and printed `x86_64 MUREX userland online: Sora serving; HALTING.` Startup then stopped crosvm through its control socket, status 0.

| Marker (boot clock) | Time |
| --- | --- |
| `KIMBAP_KVM_READY` | 0.244 s |
| `KIMBAP_CROSVM_READY` (Phase 1 L2, sandboxed) | 0.347 s |
| `KIMBAP_KUMO_LAUNCH` (sandboxed) | 0.348 s |
| Nijigumo banner on COM1 | 1.127 s |
| `[MUREX] KUMO x86_64 first light` | 4.231 s |
| `KIMBAP_KUMO_READY` (Sora serving) | 5.479 s |
| `KIMBAP_KUMO_EXIT` | 5.545 s, status 0 |

Launch to Sora is 5.13 s, well inside the 30 s gate bound. 3.0 s of it is Nijigumo's unconditional "Press a key within 3s to pause" window (`prompt_pause` in `boot/niji-uefi/src/main.rs`). Firmware to the Nijigumo banner takes 0.78 s, and the kernel's self-checks take about 1.2 s.

**Phase 2 hardware gate: PASS.** `scripts/timing/phase1.py nuc --phase 2 --runs 10` ran 10 AMT cold boots of the same image (`912b6d0a…`). All 10 reached Sora under the sandboxed crosvm, every crosvm stopped with status 0, and no run logged crosvm stderr.

| Interval | p50 | p95 | max |
| --- | --- | --- | --- |
| Boot clock to `KIMBAP_KVM_READY` | 0.2474 s | 0.2819 s | 0.2819 s |
| KUMO launch to Nijigumo banner | 0.7701 s | 0.7879 s | 0.7879 s |
| KUMO launch to Sora serving (limit 30 s) | 5.1301 s | 5.1464 s | 5.1464 s |
| Boot clock to Sora serving | 5.4826 s | 5.5281 s | 5.5281 s |

The spread is about 20 ms over ten cold boots.

**What was added**

- `build/edk2-crosvm.lock`, `build/edk2-crosvm/` and `build/guest-firmware.sh` (`make fetch-guest-firmware`, `make guest-firmware`). The firmware is ChromiumOS `sys-firmware/edk2-ovmf-crosvm-202211-r9`, upstream `edk2-stable202211` with ten crosvm patches, from chromiumos-overlay `5eab307c`. The tarballs match that overlay's Manifest. It builds offline with Debian's GCC 14. The BaseTools host utilities need GCC 14's new errors relaxed, while the firmware itself builds unmodified. `SECURE_BOOT_ENABLE` is on, as in ChromiumOS, but no keys are enrolled, so Secure Boot is not enforced.
- `build/kumo-esp.py` (`make kumo-esp`) writes a 10 MiB GPT disk with the staged ESP at 1 MiB, with fixed GUIDs, volume ID, file order and timestamps. Two builds produced identical bytes.
- KUMO patch `0001`, applied to `vendor/kumo` before `cargo xtask image` at the time. It is in KUMO's trunk now.
- `launch_kumo` in `host/initramfs/startup`, staged when the image is built with `KUMO_ESP`.
- The builder image gained `gcc`, `g++`, `nasm`, `acpica-tools`, `uuid-dev` and `mtools`.

**Debug lane: PASS.** `make kumo-debug` (`scripts/debug/kumo-debug.py`) runs in the builder under QEMU with OVMF and `gdb-multiarch`, about 9 s for both parts.

- *Entry.* GDB stops at `_start_bootinfo` (`0x10012a9`, the ELF entry). `rdi` is `0x42876018`, a v5 `BootInfo` with flags `0x39`, 131 memory regions, and the kernel at `0x1000000+0x90dd30`.
- *Controlled panic.* `kumo.panic_test` on the boot line (KUMO patch `0002`) panics the x86 kernel once COM1 is live. GDB stops in `core::panicking::panic_fmt`, and the caller `0x100b0c4` symbolizes to `kernel::x86_bring_up`. That matches the transcript's `TOWER: KERNEL PANIC: panicked at kernel/src/lib.rs:2027:9`. The bundle is `out/kumo-debug/panic/panic.txt`.

The roadmap's GDB and panic exit-gate item is met under QEMU. A crosvm equivalent (`crosvm run --gdb`) is not wired up. The x86 panic handler prints no return addresses (only the aarch64 one does), so symbolization relies on the GDB stop.

**Upstream KUMO issues found** (all but the arm64 one are fixed in KUMO's trunk since J988)

- The x86 lane had rotted. J975 (`5dbce79b`) added a process-koid query to every native program's startup, so the hello self-check sees 5 syscalls. `kernel/src/lib.rs` still demanded 4, and halted before Sora on every x86 boot.
- A clean clone cannot build. Five vendored crates (`base64ct`, `cpufeatures`, `crypto-common`, `ruzstd`, `typenum`) list `Cargo.lock` in `.cargo-checksum.json`, but the files were never committed. The patch adds copies that match the recorded checksums. The workspace root `Cargo.lock` is not tracked either.
- The arm64 image needs more than that. From a clean clone, `scripts/relibc-headers.sh` stops on the missing `toolchain/cbindgen/Cargo.lock`, whose hash it checks, and then on the `vendor/relibc` submodule and its two nested ones. The amd64 image needs none of these.
- `cargo xtask x86-niji-smoke` still failed after the patch, because it expected `NIJIGUMO BOOTINFO Check     ABIv3` while the kernel prints `ABIv5` (since J971). The QEMU boot itself reaches Sora.

## Phase 3 so far: amd64 KUMO stays up

KUMO patch `0003` does KUMO's own planned steps U3c and U4 (PLAN/026). With `options = kumo.serve` in `nijigumo.conf`, the x86 kernel no longer halts after Sora's marker. It prints `x86_64 MUREX userland online: Sora serving; console live.` and serves a login on COM1. Without the word nothing changes, so the Phase 2 marker and gate still hold.

| Piece | Before | Now |
| --- | --- | --- |
| `monotonic_nanos` | always 0, so no timer ever expired | the TSC, calibrated against the PIT's latched count |
| `console_read_byte` | always `None` | COM1, then the AMT SOL mirror |
| Interrupt hook | a stub | the local-APIC tick runs the shared `signal_irq` |
| After the POST | `hlt` forever | the boot floor serves the console and sleeps when idle |

`make kumo-console` passes under QEMU (TCG): login, a command, 20 s idle, another command. Guest time stayed within 0.3% of host time over 25 s in three guests, about the resolution of that measurement.

**It also passes under jailed crosvm on the NUC**, in 3 of 3 AMT cold boots on 2026-12-21. Each boot ran the usual Phase 1 and Phase 2 launches first. The serving guest then reached a root shell about 10 s after its launch and answered `echo` and `uptime` before and after 20 s idle. Its clock matched `CLOCK_BOOTTIME` within 0.01% over 21.7 s, and crosvm stopped cleanly through its socket (status 0). Three boots show that it repeats. They are not a 10-run gate, so `phase1.py` still printed `gate FAIL: 3/3`. The roadmap's 30-minute run has not been tried.

The console input is crosvm's own stdin (`--serial ...,stdin=true`), a pipe held by `host/tools/kimbap-console.c`. The serial device inherits it, so the jail needs no extra file access. KUMO polls the UART instead of taking its interrupt, which works because crosvm's 16550 moves queued input into the FIFO on every register read. The AMT SOL input path is still untested.

**Known limits**

- *Console input is slow in bursts.* Each character of a pasted line takes one 50 ms tick to echo. The kernel delivers the whole burst in one message within 3 ms, and then every thread blocks until the next tick. `ttyd` reads one message per `port_wait`, so messages already queued probably wait for the tick's wake. The fix belongs in KUMO's userland. Typing by hand is unaffected.
- *The login shell is `kumoza`,* KUMO's recovery shell, because the x86 initrd has no `/bin/brush`. Accounts are locked unless the image is built with a shadow file (`cargo xtask passwd`, or `KUMO_SHADOW`).
- *KUMO's own x86 checks are still red for older reasons.* `x86-smoke` expects `ABIv3`, and 21 kernel unit tests fail with `arch_x86_64`. Both are the same without `0003`.

### PCI and `virtio-blk`

KUMO patch `0004` lets amd64 KUMO find a disk on PCI and mount it at `/media/DISK`.

| Piece | What it does |
| --- | --- |
| `hal/kumo-hal-x86_64/src/msi.rs` | MSI-X messages to the local APIC, vectors `0x32` to `0x3e`. The vector is the kernel's IRQ number. A message that arrives behind the mask is latched, then raised by a self-IPI at unmask |
| `niji-loader` `acpi/mcfg.rs`, `kumo-pcie` `function.rs` | where configuration space is, and a function's BARs, capabilities and MSI-X |
| `kumo-virtio` `pci.rs` | the modern VirtIO structures behind the register interface the MMIO transport already used, so queue and block code are shared |
| `userland/sora/src/virtio_pci.rs` | scans bus 0, takes the first writable disk, programs MSI-X, and starts `drv-virtio-blk` with a Resource for the VirtIO register pages and one vector |

The driver never gets configuration space or the MSI-X table. It does get bus mastering, and there is no IOMMU between it and guest memory. Read-only disks are skipped, which is how the boot ESP is left alone.

`make kumo-console` also boots a guest with a FAT32 data disk and one with that disk read-only. The first reads a 64 KiB random file back exactly, with MSI-X messages counted in QEMU's trace and no request waiting for the driver's 3 s watchdog. With interrupt delivery deliberately broken the lane fails. With every interrupt rerouted through the self-IPI it passes. Normal runs should not reach the self-IPI, because the driver has one request in flight at a time.

The arm64 MMIO path shares the changed driver, and KUMO's `scripts/redoxfs-smoke.py --persist` passes all five of its boots with `0004` to `0006` applied. (It has not been rerun with `0007`, which does not touch the block path.) That test needs the arm64 inputs a clean clone lacks (listed above).

Limits: one disk, bus 0 only, one queue, and one vector. A device without MSI-X is skipped, and there is no INTx fallback.

### The data disk

KUMO patch `0005` puts `redoxfsd` in the amd64 initrd, so a RedoxFS disk mounts at `/media/DISK`. It also adds `redoxprobe fill <seed>` and `redoxprobe sum`. The first writes and flushes a 64 MiB pattern; the second reads the file back and prints its SHA-256 without being told the seed. `redoxprobe` is only in images built with `KUMO_REDOXPROBE=1`, which `make kumo-console` sets for its test image.

RedoxFS was chosen over FAT32 because KUMO's FAT server takes 256 bytes per write and walks the cluster chain each time. `redoxfsd` takes up to 4 MiB per write, and each acknowledged write is a committed transaction.

| Where | How the restart is made | Result |
| --- | --- | --- |
| QEMU (TCG) | QEMU is killed, then the disk is rebuilt from only the writes logged before the last flush | the host's SHA-256 comes back |
| Jailed crosvm on the NUC | crosvm stops through its socket, then a new crosvm opens the same image | the host's SHA-256 comes back in 3 of 3 AMT cold boots on 2026-12-21, with no stalled request |

On the NUC, filling took about 3.5 s and reading back about 1.9 s, both including the hashing. As with the console check, three boots are not a 10-run gate, so `phase1.py` prints `gate FAIL: 3/3`.

Two controls fail as they should on QEMU: a driver that acknowledges flushes without sending them, and a disk that loses its last flushes.

What this does not prove: under crosvm the image is a file in the host's RAM (`/run`), so the check covers a guest and VMM restart, not a host power cut. crosvm does turn each guest flush into `fdatasync` on the image (`device_virtio_block/src/asynchronous.rs`). The roadmap's flush requirement still has to be met by whatever storage the appliance finally uses. Until then the NUC's own drive is never opened.

`redoxfsd` links with lld's default layout on x86. `kumo-user-x86.ld` names its own program headers, which drops the `PT_GNU_STACK` that carries its 256 KiB stack. Any other x86 server that needs more than the default stack will hit the same thing.

### `virtio-console`

KUMO patch `0006` puts KUMO's terminal on a `virtio-console` as well as COM1. Both show the same session, and both accept typing. The kernel log and panics stay on COM1.

| Piece | What it does |
| --- | --- |
| `kumo-virtio` `console.rs` | the receive and transmit queues, 16 buffers of 256 bytes each, tested on the host |
| `drv-virtio-console` | carries bytes between the device and Sora. It gets the register pages and MSI-X vector `0x33`, nothing else |
| `userland/sora/src/main.rs` | treats the device as one more keyboard, and copies terminal output to it |
| `SHELL_REPLY` on the root channel | lets Sora print what the kernel's own shell answers (`uptime`, `ps`, `mem`, `help`). Those went only to COM1 before |

On the host, `kimbap-console -p` opens a PTY and gives crosvm its path (`--serial type=file,hardware=virtio-console,...`). crosvm opens it before entering the jail. Startup mounts `devpts` for this check only.

When nothing reads the PTY, KUMO waits up to 1 s for a write, warns on COM1, and drops output for the virtio console until there is room again. Linux buffers about 64 KiB in the PTY first.

It passes under QEMU, and under jailed crosvm on the NUC in 3 of 3 AMT cold boots on 2026-12-21. Each boot logged in over the PTY, ran commands around 20 s of idle time, and read a 64 KiB file back byte for byte with no kernel log in it. The PTY was then left unread: KUMO warned, COM1 kept answering, and the PTY worked again once it was read. The guest clock stayed within 0.01% of the host's. As before, three boots are not a 10-run gate, so `phase1.py` prints `gate FAIL: 3/3`.

Controls that fail as they should: a driver that never sends, one that never completes its interrupt, one that goes silent partway through, and a wrong copy of the expected file.

QEMU cannot test the unread case: it silently discards output that a `virtconsole` reader leaves unread, so the guest never sees a stall. In one measurement 397 KB went to COM1 and 8 KB arrived. The QEMU lane checks only that COM1 keeps working.

Limits:

- *Program error messages still go only to COM1.* `cat`, `ls`, `wc`, `args`, `lua-repl` and others report failures with `DebugWrite`, which is the kernel's console. They need a stderr that Sora relays.
- *It is not faster than COM1 yet.* Terminal output is written to both, so COM1 sets the pace. The slow echo of pasted input described above applies here too.
- *One port, no resize.* `MULTIPORT` and `SIZE` are not negotiated.

### `virtio-net` and the private network

KUMO patch `0007` gives amd64 KUMO a network device, and `host/tools/kimbap-net.c` gives the host the other end.

| Piece | What it does |
| --- | --- |
| `kumo-virtio` `net.rs`, `buffers.rs` | one queue pair with 32 receive and 16 transmit buffers and no offload, tested on the host. The console now shares the buffer code |
| `drv-virtio-net` | hands Ethernet frames to KUMO's `netstack`, the way its USB Ethernet driver does. It gets the register pages and MSI-X vector `0x34` |
| `userland/sora/src/virtio_pci.rs` | finds the device on PCI bus 0 and refuses one without a MAC address |
| `netprobe reach <name> <port> [KiB]` | lease, lookup, and a TCP echo compared byte for byte, within 15 s |
| `kimbap-net LABEL COMMAND...` | makes the bridge and TAP over rtnetlink, passes the open TAP to the command (`@TAP@`, `@MAC@`), and serves DHCP and DNS as an unprivileged, chrooted child. `-e` adds the echo server and the 15 s verdict |

The network is pinned: bridge `kimbap0` at 10.77.0.1/24, guest 10.77.0.2 with MAC `52:54:00:4b:4d:02`, MTU 1500, and one DNS name, `host.kimbap`. It is private. The lease names no router, and the host forwards nothing. `kimbap-net` reports uplink, carrier and lease separately (`KIMBAP_NET_STATE`). The TAP device is created with the host's privileges and only its open descriptor reaches crosvm, which keeps its own network jail. `vhost-net` stays off.

KUMO must be told its resolver before the first `net` command: `netpolicy dns 10.77.0.1 53 53 off`. It ignores the DNS server in the lease, because KUMO treats the resolver as an explicit grant. Whether a lease should be able to grant it is a KUMO decision.

One KUMO bug turned up. `netstack`'s resolver socket held four replies, while one turn can deliver 32 frames, so four forged replies arriving together pushed out the valid one. `0007` sizes the socket for a whole window, with a test that fails without the change.

Checks that pass: the QEMU lane, with 1 MiB; KUMO's own TCP and DNS network campaigns over a real TAP in a container; and the network stack being killed and restarted twice with the driver still running. Two broken drivers fail as they should: one that never returns receive buffers, and one that never reports a frame as sent.

The arm64 image shares `netstack`, so KUMO's `scripts/netstack-smoke.py` was run too. Its six network and restart cases pass. Its last case, `fsmeta`, fails three file-lock conflict checks (`lock conflict ex`, `lock conflict sh`, `lock ex vs sh`). It fails the same three at the pinned commit with only `0001` applied, so the Phase 3 patches are not the cause. Both runs used the same relibc copy and lock files, so a mismatch in those inputs is still possible.

It passes under jailed crosvm on the NUC in 3 of 3 AMT cold boots on 2026-12-21. KUMO opened the link, and its first DHCP request followed within 31 ms. Measured from that request, the lease took at most 4 ms, the lookup was done by 1.21 s, and 4 MiB had been echoed back exactly by 4.73 to 4.88 s. That is inside the roadmap's 15 s. Why the lookup takes 1.2 s has not been looked into; it takes about as long over a TAP in a container. As before, three boots are not a 10-run gate, so `phase1.py` prints `gate FAIL: 3/3`.

Limits: one device, one queue pair, no offload, and no IPv6 on the host side. Nothing changes the MTU at run time.

### The routed network

With `-u UPLINK -r RESOLVER`, `kimbap-net` also lets the guest out through the host's uplink. This is the roadmap's NAT profile, and the private network above is still what you get without it.

| Piece | What it does |
| --- | --- |
| `host/initramfs/uplink` (`/bin/kimbap-uplink`) | loads the driver for the PCI Ethernet controller, waits for carrier, and runs BusyBox's DHCP client, which stays to renew. The result is one line in `/run/kimbap-uplink` |
| `host/tools/kimbap-nat.h` | the packet rules, sent to nftables as one transaction. There is no `nft` binary in the image. The header shows the rules as `nft` would print them |
| `kimbap-net -u` | adds the rules, then turns forwarding on for those two interfaces only. The lease names the host as router |
| DNS in `kimbap-net` | passes other names on to the uplink's resolver, each from its own port with a new identifier. Names under `.kimbap` never leave the host. `-n peer.kimbap=ADDRESS` adds a local one |

What may cross:

- The guest can open connections to anything the host can reach. **That includes the LAN the host is on.** The project owner decided on 2026-12-21 to leave this open at this stage. Look at it again if it becomes a security issue, for example once KUMO runs software nobody here trusts, or the appliance goes to other people.
- Nothing on the uplink can open a connection to the guest.
- From the host itself the guest gets DHCP, DNS and ping, and nothing else.
- Only 10.77.0.2 gets out, always behind the host's address. Packets that belong to no connection are dropped, so they cannot leak the guest's own address.

`KIMBAP_NET_STATE` reports the uplink, its carrier, whether its resolver has ever answered, the guest's carrier and its lease as separate facts. It is printed again when the uplink's carrier changes.

The kernel recipe gained `CONFIG_NETFILTER`, connection tracking, NAT, nftables, `CONFIG_PACKET` (for the DHCP client) and `CONFIG_VETH` (for tests).

`scripts/debug/net-lab.py` checks all of this in a container, in about 12 s. It fails, as it should, with masquerading removed, with the forward chain open, with the input chain open, and with the DNS identifier unchecked. The same lab runs the appliance's own scripts with KUMO under QEMU, behind an uplink that marks frames as a real card does (pitfall 12). The appliance's kernel was also booted under QEMU with an emulated `e1000e`, to check the driver search and that this kernel accepts the rules.

**It passes under jailed crosvm on the NUC**, in 3 of 3 AMT cold boots on 2026-12-21. The wired port had a lease about 4 s after the check before it ended. In each boot KUMO then had 4 MiB echoed back exactly by the Mac on the LAN, within 5.1 to 5.4 s of starting the probe, and fetched `http://example.com/` in about 0.34 s through the LAN's own resolver. The Mac saw the NUC's address each time, never the guest's. These are three boots, not a 10-run gate, so `phase1.py` prints `gate FAIL` here too.

The first attempt, earlier the same day, failed: see pitfall 12. The rules about who may connect to whom were tested in the lab only. On the NUC, nobody tried to reach the guest from the LAN.

Limits:

- *DNS is UDP only.* A reply too long for UDP reaches the guest marked as truncated, and there is no TCP service to retry on.
- *An uplink that changes address* needs `kimbap-net` restarted if its resolver changes. The masquerading itself follows the interface.
- *A killed `kimbap-net` leaves its bridge and rules behind.* The rules stay in force, so nothing opens up, but the next start fails until the bridge is deleted.
- *The first wired PCI interface wins.* USB Ethernet and a choice between two ports are not handled.

### vsock and Baton

KUMO patch `0009` gives amd64 KUMO a `virtio-vsock` device, and `host/tools/kimbap-baton.c` answers it on the host. They speak Baton v1, which [baton/protocol](../baton/protocol/README.md) specifies. `vectors.txt` there holds example exchanges that both sides are tested against. KUMO carries a copy, and the lab fails if the two differ.

| Piece | What it does |
| --- | --- |
| `lib/kumo-virtio/src/vsock.rs` | the device's three queues and one stream that the guest opens, with flow control both ways |
| `userland/servers/drv-virtio-vsock` | carries that stream between a channel and the host's port 4050, and no other port |
| `userland/baton` | the protocol's client: `baton caps`, `baton net` and `baton check` in Sora's shell |
| `userland/sora/src/main.rs` | gives each `baton` run a connection of its own, and gives one to no other program |
| `host/tools/kimbap-baton.c` | wraps the VMM's command, listens on CID 2 port 4050, and answers from a child that has its own user, an empty root and no capabilities |
| `kimbap-net -s FILE` | keeps the facts `GetNetworkState` reports, and holds a lock on the file while they are true |

- The guest can ask who the host is, ask what the host knows of its network, and send an echo. Switching the host off or restarting it is offered only on request (next section).
- The host serves only the CID it gave its VM. The kernel drops packets with a forged one.
- A frame is at most 4 KiB. A guest that sends half a frame, or takes no replies, loses its connection after 5 s, and meanwhile the other connections are served.
- If `kimbap-net` dies, the host says the network state is unavailable instead of repeating old facts.
- `leased=no` is normal until a program in KUMO uses the network, since KUMO takes its lease then.
- KUMO picks its first port from its clock. The host can still hold a connection of the VM that had this CID a moment ago, and refuses a new one from the same port.

`scripts/debug/baton-lab.py` checks both sides against a peer that breaks the rules. It fails, as it should, when the daemon serves any CID, has no deadlines, trusts a stale network file, or keeps running as root.

**It passes under jailed crosvm on the NUC**, in 3 of 3 AMT cold boots on 2026-12-21. In each, `baton check` passed, with 1 MiB echoed exactly in about 40 ms. The guest on the routed network was then told of its lease, the uplink and the working resolver. These are three boots, not a 10-run gate. The peers that break rules were tested in the lab only.

Limits:

- *One connection at a time from KUMO.* A second `baton` ends the first one's connection. The host serves up to four.
- *One VM.* The host's port is fixed, so a second `kimbap-baton` cannot start.

### Power-off and reboot

`poweroff` and `reboot` in KUMO's shell now end the whole machine, the host included. KUMO patch `0010` is KUMO's part.

| Step | Who |
| --- | --- |
| Ask whether the host offers it, then *prepare*. The host agrees and waits 30 s for the commit | Sora, through `userland/baton`; `kimbap-baton -t SOCKET` |
| Stop the file servers of mounted volumes. They flush whatever they acknowledge, so nothing is left to write back | Sora |
| *Commit.* From here on the host acts in any case | Sora |
| Leave the VM: ACPI's S5, or the reset register, both found in the FADT and DSDT | the kernel |
| Wait 15 s for the VMM to end, else stop it through its socket, then by signal | `kimbap-baton`, which exits with 40 (power-off) or 41 (reboot) |
| End the processes, sync, `reboot(2)` | PID 1, on SIGTERM or SIGINT from its caller |

- If the host does not offer it, or there is no host to ask, only the VM ends, and KUMO says so.
- A host that refuses leaves KUMO running with its disks. A host that agreed but does not confirm the commit leaves KUMO running without them, since they are stopped by then.
- A prepared transition that is not committed in time is dropped and recorded (`KIMBAP_TRANSITION`), and the guest runs on. The rules on repeated and competing requests are in [the protocol](../baton/protocol/README.md).
- `halt` still stops only KUMO's CPU.
- Only test images act on a transition so far, at the end of `host/initramfs/startup`. A real supervisor has to do the same with `kimbap-baton`'s exit status.
- Sora does not get the exit code of a child that had to wait. Its first version therefore took the host's refusal for a yes. The `baton` program now sends one last byte if it succeeded, and nothing else counts as success.

**The power cycle gate passes on the NUC**, on 2026-12-21: 10 of 10 power-offs and 10 of 10 reboots in one session (`phase1.py nuc --runs 1 --cycles 20`, image `c356ce34…`), which also passed one full run. In each cycle KUMO wrote 64 MiB to a RedoxFS disk and then asked for the transition. A second guest read the pattern back before PID 1 acted.

| Measure | Result |
| --- | --- |
| Proof of a power-off | AMT found the NUC off and had to power it on, 10 of 10 |
| Proof of a reboot | the next boot came with a new boot ID and no AMT power action, 10 of 10 |
| Prepare to commit | 3 to 5 ms |
| Commit to the VMM's end | 0.10 to 0.14 s, always with status 0 |
| Report to the next boot's first request, after a reboot | 34 to 36 s |

crosvm's source maps a guest reset to exit status 32, but it ended with 0 here too. The harness accepts either.

`baton-lab.py` covers what the NUC runs did not: repeated, competing, late and missing commits, a VMM that ignores the guest's end or SIGTERM, a dead service, and hosts that refuse or go silent. It fails, as it should, when a repeated prepare gains time, a commit needs no prepare, or the host waits too long for the VMM.

Limits:

- *The disk is a file in the host's RAM.* The check shows that what KUMO wrote survives its own power-off or reset. It says nothing about a disk across the host's power-off, which needs storage the NUC may write to.
- *Force PXE has to be set before a reboot,* so the harness does that when the report arrives. Otherwise the firmware goes to the disk.

### Thirty minutes of I/O

One guest has every device at once and works until the time is up (`launch_load` in `host/initramfs/startup`, `kimbap-console -l`). Each round:

1. writes a 64 MiB pattern to the RedoxFS disk and flushes it, while a background program has the host echo 2 MiB over TCP;
2. reads the pattern back, with another 2 MiB going over the network;
3. runs `baton check`, and an echo on `virtio-console` and one on COM1.

Eight patterns take turns, so old data cannot pass for new. The host knows their digests from when the image was built. The lease is short enough for several renewals.

**The gate passed on the NUC on 2026-12-21**, under the jailed crosvm:

| What | Result |
| --- | --- |
| Rounds | 312 in 1,801 s; every digest and echo correct |
| Write 64 MiB and flush, with 2 MiB over TCP | 3.10 s median, 3.20 s max |
| Read it back, with 2 MiB over TCP | 2.55 s median, 2.80 s max |
| Whole round | 5.85 s median, 6.00 s p95, 6.10 s max; first tenth 5.85 s, last tenth 5.90 s |
| Lease renewals | 11 |
| Baton | 312 connections, 82,992 requests, 1,872 refused as intended |
| Guest clock against the host's | ratio 1.00000 |
| Host memory free | 30,031 to 30,053 MiB, level |
| Guest RAM touched | 103.4 to 108.2 MiB (see below) |

That image had patches `0001` to `0011`. **Repeated with `0012` on 2026-12-22**, on KUMO's unpatched trunk: 308 rounds in 1,803 s, every digest right, and the guest's RAM stayed at 103.3 MiB from the first round to the last. A round took 5.90 s median, 6.20 s max.

**What the check found: amd64 KUMO never gave back the page tables and the stack of a finished process.** The code that does it was compiled for AArch64 only. A small program cost 36 KiB, so a busy guest would have run out of memory in the end. KUMO patch `0011` fixes it. amd64 needs one step more than AArch64: the dying thread still runs on those tables, and the kernel is mapped through them too, so it moves to the kernel's own first. The gate therefore also fails when the guest's RAM (the VMM's `RssShmem`) grows by more than 8 MiB after the first tenth of the rounds.

**The first 30 minutes on the NUC found a second, smaller leak.** That run passed, but the guest's RAM rose in even steps, from 103.4 to 108.2 MiB: 256 KiB every 16 rounds. KUMO's network server never freed the two 4 KiB buffers of a finished TCP connection. KUMO patch `0012` keeps such a socket for the next connection. A limit of 8 MiB alone would have missed this, so look at the shape of the growth as well.

In QEMU, the check fails as it should when the disk changes under the guest, the host's network service dies, the VMM dies, a digest is wrong, or the lease is never renewed. `phase1.py` was fed made-up reports for the rest: too short, a stalled round, a missing round, growing memory, and a run without the jail.

Limits: the disk is in the host's RAM, and the peer is the host itself. The routed network has only its short check.

**Next slices, in order**

1. **Other uplinks:** the bridged Ethernet profile for lab tests, and Wi-Fi.
2. **Ping sockets still leak** in KUMO's network server, about 4 KiB each, and so does each new generation of the network card. smoltcp has no call that closes a ping socket for reuse, so this needs buffers that can be freed. smoltcp's `alloc` feature would give that, but Cargo then also wants `defmt`, which KUMO does not vendor.

Most of this is KUMO code, so it goes into the KUMO repository, and Kimbap then moves its pin.

## Still open from Phase 2

1. **Ten runs: done** (above). A run passes the `--phase 2` gate when Phase 1 passes and the sandboxed KUMO launch reaches `KIMBAP_KUMO_READY` within 30 s. An unsandboxed retry that reaches Sora still fails the run.
2. **Nested lane.** As for Phase 1, the amd64 Linux KVM runner has not been exercised. It needs an amd64 Linux machine with nested KVM, since development runs on an Apple-silicon Mac and the NUC runs only the appliance.
3. **Decide on KUMO's pause.** Removing or shortening the 3 s `prompt_pause` window, perhaps behind a `nijigumo.conf` option, is a KUMO change. It would bring launch to Sora near 2 s.
4. **Land the KUMO fixes upstream,** then move the submodule pin and delete `0001`. That includes the stale `ABIv3` expectation in `xtask x86-niji-smoke`. `0003` is written to KUMO's PLAN/026 and is meant to land there too. Whether `0002`'s panic trigger belongs upstream (perhaps alongside an x86 return-address dump like aarch64's) is KUMO's call.
5. **Secure Boot and VARS.** The ChromiumOS reference VM enrolls keys into the VARS template with `virt-fw-vars`. Kimbap copies the empty template per run. Decide whether KUMO should boot under enforced Secure Boot before signing Nijigumo.
6. **Size.** The NUC image is 17.9 MB, up from 14.96 MB in Phase 1. The bzImage compresses the embedded ESP (5.3 MB of payload, including both `initrd.img` and `initrd.img.zst`) and the 4 MiB firmware. Dropping the uncompressed initrd from the ESP is a KUMO image-plan question.

Display (ADR 003, `virtio-gpu` behind Weston) remains Phase 4 work. Nijigumo found no GOP under headless crosvm and continued as designed.
