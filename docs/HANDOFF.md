# Kimbap handoff: Phase 1 host done, KUMO first light next

Written 2026-12-19 at commit `617c6b7` plus the license and this file. Read the [roadmap](../ROADMAP.md) for the architecture and the [README](../README.md) for exact build commands. This note covers what is true now, what we learned the hard way, and the shortest path to KUMO first light.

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
- crosvm is pinned in `build/crosvm.lock` (crosvm `c3078afcdee8`, Minijail `7845d899`). It is headless with `--no-default-features` and its default Minijail sandbox, and the seccomp policies are compiled in. It ships as a 9.8 MB static PIE, so there is no shared-library closure. `make fetch-crosvm` is the only networked step. It vendors crates against crosvm's `Cargo.lock`, and the build is `--offline --locked`.
- `host/l2-guest/guest.S` is a 4.7 KB ELF that prints `KIMBAP_L2_READY` on COM1 and asks the i8042 for a reset.
- Discovery and verification images POST `/run/kimbap-phase1.log` (prefixed `phase1`) with their hardware report.

**Phase 1 gaps**

- **Nested lane.** The roadmap gate is written for 10 nested starts on an amd64 Linux KVM runner, and so far there are only hardware runs. `scripts/timing/phase1.py qemu --images out/nuc7i5dnhe --runs 10 --out out/timing-qemu` is ready but has not run. No such runner was available, since development happened on an Apple-silicon Mac.
- **Reproducibility.** The Phase 0 reproducibility gate (two clean builds with identical hashes) predates crosvm. Recheck it with crosvm in the archive. Look first at the `--remap-path-prefix` flags and `SOURCE_DATE_EPOCH` in `build/phase0.sh`.
- **syslog noise.** crosvm prints `syslog init failed` because there is no `/dev/log`. It is harmless. Pass `--no-syslog` (a global crosvm flag) when you next touch the launch line.

## Working with the NUC

Build in the pinned container (`build/Containerfile`), which runs on arm64 or amd64. It includes upstream Rust 1.88.0, verified by hash. Serve images with the KUMO proxyDHCP/TFTP overlay (`pxehost-kumo`, built by `vendor/kumo/scripts/build-pxehost-kumo.sh`).

- **Reports come back over HTTP.** Build `nuc-verify-efi` with `DISCOVERY_UPLOAD_URL=http://<receiver>:<port>/report/<token>`, `DISCOVERY_CLIENT_IPV4` (the NUC's reserved address), and `DISCOVERY_NETMASK`. Use a fresh random token per run directory and keep it under `out/`. The image brings up `e1000e` and POSTs the report.
- **Warm resets hang this NUC.** A reboot from Linux (`reboot(2)`, BusyBox `reboot -f`) leaves both HDMI ports dark, and the firmware never PXE-boots. Use a cold start.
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

## Next: KUMO first light on crosvm (Phase 2)

The goal is the roadmap's Phase 2 gate: unchanged KUMO reaches `x86_64 MUREX userland online: Sora serving; HALTING.` on COM1 under crosvm, 10 of 10 times, within 30 s. On the way, Nijigumo's own console output on COM1 is the first light worth celebrating. A suggested order:

1. **Reference first.** In `vendor/kumo` (pinned at `3145428139c0`), run `cargo xtask image --arch x86_64 --hardware generic-uefi-x86_64` and then `cargo xtask x86-niji-smoke`. This proves the payload with QEMU and OVMF and gives the transcript to compare against. It needs `qemu-system-x86_64` and OVMF, and runs fine under TCG on a Mac.
2. **Pin guest firmware.** ADR 002 calls for a crosvm-targeted EDK2/OVMF `CROSVM_CODE.fd` and a matching VARS template. Confirm the source and build recipe against the ChromiumOS `reference_vm` README linked in the roadmap. Pin it like crosvm (commit plus hashes), build it in the container, and record a SHA-256 for the `.fd` files.
3. **Package the ESP.** Turn `build/images/generic-uefi-x86_64/` into a raw GPT/FAT image with fixed geometry, GUIDs, volume ID, timestamps, and file order, per the roadmap's KUMO baseline section. Keep `EFI/BOOT/BOOTX64.EFI` and `EFI/KUMO/`.
4. **Get it onto the host.** The NUC boots diskless over PXE, so the ESP, the firmware, and a per-run VARS copy must ride in the initramfs. They could instead be fetched once at boot, which keeps the archive small. Measure the ESP size before deciding.
5. **Launch.** Start from the roadmap line: `crosvm run --cpus 1 --mem 1088 --bios CROSVM_CODE.fd --pflash path=vars.fd --block path=kumo-esp.img,ro=true --serial hardware=serial,num=1,type=stdout,stdin`. `--bios`, `--pflash`, and `--block` are available in the current headless build. Reuse `launch_crosvm` in `startup`, which already timestamps each guest serial line, records stderr, and retries unsandboxed once for diagnosis.
6. **Stopping is your job.** KUMO prints the Sora marker and then halts, and crosvm will not exit on a halted guest. Watch the serial stream for the marker, then stop crosvm through its control socket (`crosvm stop <socket>` with `--socket` at launch) or kill it. Keep the 30 s bound. The current launch helper assumes the guest exits by itself, so this is the main change it needs.
7. **No GOP yet.** A headless crosvm has no display device, and Nijigumo reports `framebuffer: absent` and carries on. Serial-only first light is expected. Display (ADR 003, `virtio-gpu` behind Weston) is Phase 4 work, and it needs crosvm's `gpu` feature and a much bigger dependency closure.
8. **Then the gate.** Extend `scripts/timing/phase1.py`, or add a Phase 2 sibling, to require the Sora marker and record launch to Nijigumo output and launch to marker. Reuse the AMT lane for hardware runs and the `qemu` lane for nested runs.

Expect at least one more kernel-config surprise on the host side. Candidates are virtio-blk backends, which need file I/O only, and anything crosvm's block or pflash devices open. The unsandboxed retry and the stderr capture in `startup` exist to turn each surprise into a one-boot fix.
