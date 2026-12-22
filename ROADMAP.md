# Kimbap engineering roadmap

Kimbap is an amd64 Linux/KVM appliance that boots KUMO as the primary user-facing OS. It follows the Crostini/Bruschetta model of Linux hardware support, a userspace VMM, and paravirtualized guest devices. Build from upstream Linux Kconfig and a purpose-built initramfs. The host ships without a distribution rootfs, systemd, package manager, or Xen. Develop on nested x86_64 KVM and qualify the Intel NUC7i5DNHE as the initial appliance target.

## Architecture overview and layer boundaries

**Boot chain** Platform UEFI → host UKI in slot A or B → Linux and initramfs `/init` → crosvm and KVM → guest OVMF → Nijigumo → KUMO. The platform and guest each have their own UEFI firmware and EFI System Partition (ESP). Phase 0 exercises the Linux EFI stub with standalone kernel and initramfs files. Linux remains active beneath the guest to service hardware and isolation.

| Layer | Owns |
| --- | --- |
| Linux and host PID 1 | Physical hardware discovery, firmware loading, PCI/USB/NVMe, NIC and Wi-Fi association, DRM/KMS, ACPI power states, IOMMU, and KVM. PID 1 provisions devices and state, supervises workers, and performs final host power transitions. |
| VMM | KVM VM and vCPUs, guest RAM and interrupt routing, the virtual PCI topology, guest firmware, virtual device queues and backend processes, and a private Unix control socket. |
| Baton | Versioned host–guest lifecycle RPC over `virtio-vsock`. It authenticates the configured VM peer, enforces host policy, coordinates guest quiesce and host transitions, and brokers network status and device attachment. PID 1 retains the privileged host operations. |
| KUMO | Nijigumo and `BootInfo`, the microkernel and userspace, guest device frontend drivers, guest filesystem and IP stack, the display and input session, and the guest Baton client. |

The amd64 contract uses modern VirtIO PCI, negotiates `VIRTIO_F_VERSION_1`, and starts with split virtqueues. Pin negotiated features, PCI discovery, interrupt mode, queue sizes, reset behavior, and device IDs per profile. COM1 is the boot and panic channel, and `virtio-console` carries interactive I/O after guest driver initialization. `virtio-blk` exposes a read-only boot ESP and a separate data image backed by a host filesystem on NVMe. `virtio-net` presents Ethernet over TAP regardless of the physical uplink. `virtio-gpu` carries 2D scanout and `virtio-input` carries keyboard and pointer events. `virtio-vsock` uses host CID `2` and an explicitly assigned guest CID. Userspace backends run in separate jails. Kernel `vhost-vsock` is part of the host kernel trust boundary. VFIO is an opt-in native PCIe driver test profile that assigns a whole viable IOMMU group to the VM. [VirtIO specification](https://docs.oasis-open.org/virtio/virtio/v1.2/virtio-v1.2.html) · [VFIO documentation](https://docs.kernel.org/driver-api/vfio.html)

### KUMO baseline

Written against KUMO `3145428139c0`. The pin has since moved to KUMO's trunk with the amd64 device work in it; see [the handoff](docs/HANDOFF.md#kumo-is-pinned-unpatched).

- Build the amd64 payload with `cargo xtask image --arch x86_64 --hardware generic-uefi-x86_64` in `vendor/kumo/`. Package `build/images/generic-uefi-x86_64/` as a raw GPT/FAT ESP image for crosvm, preserving `EFI/BOOT/BOOTX64.EFI` and `EFI/KUMO/`. Fix the partition geometry, build-derived GPT GUIDs, FAT volume ID, filesystem timestamps, and file insertion order for reproducibility. Upstream provides `cargo xtask x86-niji-smoke` for staged ESP boot, `x86-uefi-smoke` for the ISO, and `x86-smoke` for a Multiboot diagnostic. [KUMO build instructions](vendor/kumo/README.md#build-and-run) · [Smoke implementation](vendor/kumo/xtask/src/main.rs)
- Nijigumo loads the ELF and initrd, supplies `BootInfo`, exits UEFI boot services, and transfers control in long mode to `_start_bootinfo` with the `BootInfo` pointer in `rdi`. The amd64 UEFI smoke validates the memory handoff, ACPI and framebuffer path, and serial output. Its terminal Sora marker is followed by a halt, so Phase 3 requires a guest runtime that stays up to service I/O. [Kernel entry](vendor/kumo/kernel/src/main.rs) · [First-light implementation](vendor/kumo/kernel/src/lib.rs) · [Boot ABI](vendor/kumo/lib/kumo-abi/src/boot.rs)
- The working `drv-virtio-blk` path uses modern VirtIO MMIO on the QEMU arm64 board. Reuse its block request and flush logic after decoupling PCI transport and resource provisioning. Plan amd64 discovery, IRQ and DMA setup, driver packaging and launch, and guest frontend work for each additional device. [Block driver](vendor/kumo/userland/servers/drv-virtio-blk/src/main.rs) · [VirtIO library](vendor/kumo/lib/kumo-virtio/src/lib.rs) · [Board resources](vendor/kumo/lib/kumo-bsp/src/lib.rs)

## Early architectural decisions

| ADR and deadline | Default recommendation | Evidence required |
| --- | --- | --- |
| 001 · VMM and PID 1 · Phase 2 | Use pinned crosvm with Minijail for Phases 1–3 and retain it for release by default. PID 1 supervises crosvm as a child. Evaluate a separate `rust-vmm` worker only if profiling identifies a VMM startup bottleneck that blocks the boot budget, or a required device cannot be supported upstream. Prototype with `kvm-ioctls`, `vm-memory`, `vm-superio`, and `vm-virtio`. Keep the prototype outside PID 1 and require equivalent device coverage and jail isolation before adoption. | Compare KVM boot, process and FD boundaries, dependency closure, and measured launch-to-entry time. [crosvm sandbox](https://www.crosvm.dev/book/) · [rust-vmm crates](https://github.com/rust-vmm/rust-vmm) · [16550 emulation](https://github.com/rust-vmm/vm-superio) |
| 002 · Guest boot ABI · Phase 2 | Use crosvm-targeted EDK2/OVMF `CROSVM_CODE.fd` with a matching variables template and unchanged Nijigumo boot. Keep a QEMU-specific OVMF pair as the reference. Defer direct ELF64 boot until a measured firmware cost warrants it. | Confirm valid memory and ACPI tables, entropy, COM1 and GOP on the pinned virtual machine. [ChromiumOS reference VM](https://chromium.googlesource.com/chromiumos/platform2/+/HEAD/vm_tools/reference_vm/README.md#Booting-in-crosvm-directly) |
| 003 · Display and input · Phase 2 prototype, Phase 4 qualification | Start with crosvm 2D `virtio-gpu` scanout in a single fullscreen Wayland surface on Weston’s DRM/KMS backend. Route seat events into `virtio-input`. Retain direct DRM/KMS presentation as a measured follow-up if compositor cost blocks the gate. Keep VFIO GPU passthrough for native-driver experiments. | Prove that the selected crosvm build presents ordinary scanout on Wayland and routes keyboard and pointer events. Record buffer-copy count, frame pacing, and footprint. The guest uses a GPU frontend and its own graphics stack. [crosvm graphics features](https://crosvm.dev/doc/index.html#graphics-features) · [crosvm input](https://crosvm.dev/book/devices/input.html) · [Weston DRM backend](https://wayland.pages.freedesktop.org/weston/toc/running-weston.html) |
| 004 · Uplink and Wi-Fi · Phase 3 | Use a host-managed private bridge and TAP. Route/NAT the guest subnet through the active uplink by default, with an explicit Ethernet bridge profile for lab L2 tests. Configure via rtnetlink, run a small DHCP/DNS service on the private bridge, and use `wpa_supplicant` with `nl80211` and a small DHCP client for the supported Wi-Fi SKU. | Prove Ethernet first. Qualify association, DHCP renewal, uplink changes, and reconnection on one pinned Wi-Fi chipset. Keep Wi-Fi station interfaces off the bridge and credentials in host-only state. |
| 005 · Diagnostics · Phase 2 | Capture host and guest UART output independently and retain symbol files and build IDs. Use the QEMU GDB stub as the reference debugger. Evaluate crosvm's experimental `--gdb` in a debug build. Keep an early serial panic path and a reserved-memory `ramoops` profile where the platform can preserve that region across reboot. | Break at `_start_bootinfo` and symbolize a controlled guest panic using the matching ELF. Bind debugger endpoints locally in the debug profile. [QEMU GDB usage](https://www.qemu.org/docs/master/system/gdb.html) · [crosvm run options](https://crosvm.dev/doc/crosvm/crosvm/cmdline/struct.RunCommand.html) |
| 006 · Host kernel lifecycle and update execution · Phase 0 recipe, Phase 5 rollout | Boot a broad amd64 genkernel for discovery. Initially deploy a fixed slim `vmlinuz` and build a per-install initramfs from its matching driver modules and firmware. Preserve the machine recipe for later source rebuilds. Stage each update as an inactive-slot UKI and commit only after Baton validates KUMO health. | Resolve both recipes reproducibly, prove hotplug still works after pruning, time initramfs regeneration on the NUC, and qualify failed-candidate rollback on its firmware. |

## Host kernel lifecycle and safe updates

### Genkernel to install recipe

- Boot the broad amd64 genkernel to discover the install. Record loaded modules, PCI and USB modaliases including devices present without bound drivers, CPU vendor and VMX/SVM availability, and firmware requests with their success or failure status. Start collection before driver probing and include a first-boot exercise of configured storage, Ethernet, Wi-Fi and hotplug. Record the NUC7i5DNHE model and BIOS revision. Treat parts listed for the board as candidates until the installed machine enumerates them.
- Keep two inputs for each narrowed Kconfig. `base-kimbap.config` protects KVM, VirtIO, VFIO, namespaces, USB HID/storage/CDC-ECM, baseline filesystems, and recovery console. Generate `machine-hardware.config` from the captured inventory using the pinned kernel's modalias and module-to-Kconfig mapping, choosing `KVM_INTEL` or `KVM_AMD` from the CPU vendor. Keep requested firmware in a separate sorted manifest with hashes, module ownership, and unresolved requests.
- Resolve the same recipe on every update using upstream `scripts/kconfig/merge_config.sh` in strict mode, then Kconfig resolution and verification of the resulting mandatory values. Preserve dependency and soft-dependency closure with the matching kernel's module metadata, include the configured recovery and hotplug set, and retain relevant firmware alternatives when a probe reports missing or conditionally requested blobs. An unresolved critical driver or blob keeps the installation on its known-good image until discovery or mapping succeeds. Record the kernel source, recipe and inventory digest, resolved config, toolchain, and module/firmware closure. Avoid blind `localmodconfig`.

### Where builds run

- **Initial default.** Ship a fixed slim `vmlinuz` plus its release-specific hardware driver modules. The installed appliance selects a dependency-closed subset of matching `.ko` files and `/lib/firmware` blobs, prunes the candidate initramfs staging tree, and regenerates only the initramfs. Target <2 s on the NUC with a warm local module and firmware store. Measure selection and archive generation together. Track UKI packing, signing and ESP I/O separately. The hypervisor carries zero compilers in this mode.
- **Future compile path.** The portable recipe can drive a silent background rebuild on a preferred ephemeral or remote builder, or on the installed machine in an isolated Linux build environment with Clang, `lld` and `ccache`. Give the builder immutable source, recipe and toolchain inputs and a separate output directory. Keep compilation and update installation outside the guest-facing control plane. Use standard Kbuild dependency tracking and `fixdep` for any source-level incremental build against a stable recipe. Use a separate output tree for a changed recipe. Never manually reuse or relink partial `.o` sets across config changes. Preprocessor-dependent struct layouts, transitive Kconfig `select` chains, and generated kallsyms, ORC, BTF and alternatives metadata affect the whole build. [Linux LLVM and Kbuild guidance](https://docs.kernel.org/kbuild/llvm.html)

### Atomic A/B candidate boots

1. Package each candidate as a signed amd64 Unified Kernel Image with `.linux`, `.initrd` and `.cmdline`. Bind the module and firmware manifest and build identity to the image. Use a standalone EFI stub with the UKI section contract and a build-side packer. For a personalized initramfs, sign the UKI through the provisioned machine signer or authorized remote signer. Keep fleet signing keys outside the appliance. [UKI specification](https://uapi-group.org/specifications/specs/unified_kernel_image/)
2. Write the candidate to a temporary file in the inactive ESP slot directory, sync, publish it under that slot's boot path, then read back and verify its identity and signature. Record the pending slot and attempt identity durably. Keep the confirmed slot first in `BootOrder`. Set `BootNext` only after verifying the candidate and its recovery path. [UEFI boot manager](https://uefi.org/specs/UEFI/2.10_A/03_Boot_Manager.html)
3. During the candidate boot, Baton accepts an application-level `virtio-vsock` health exchange only from the expected KUMO instance. Bind its reply to the current boot attempt and running host image, and require KUMO critical userspace and required VirtIO services to report ready. The host also checks storage and other mandatory host services. After all checks, Baton asks the privileged supervisor to update and verify `BootOrder` and persist the confirmation. Reconcile startup state against `BootCurrent` and confirmed slot identity if a reset interrupts promotion.
4. If firmware rejects the UKI, let `BootOrder` select the confirmed entry. If Linux or KUMO stalls or health fails, leave `BootOrder` in place and reset through a qualified watchdog or independently supervised reset path. Firmware consumes `BootNext` before transferring control, so the next boot selects the prior slot. Qualify reset coverage on the NUC from EFI handoff through Baton readiness. A watchdog started by PID 1 covers failures only after PID 1 runs. Retain an independent rescue boot entry and verify rollback after torn ESP writes, failed health, and hard resets. [UEFI boot manager](https://uefi.org/specs/UEFI/2.10_A/03_Boot_Manager.html)

## Phased milestone plan

Record each gate with input hashes, exact commands, hardware and firmware IDs, CPU and accelerator profiles, exit status, and timestamped logs. Use a native amd64 Linux KVM runner for the reference lane. TCG is a separate functional lane. Record timings on a single host clock where possible and calibrate any external timestamps with the same collector.

### Phase 0 — Workspace and build harness

**Objective** Produce repeatable boot inputs and a runnable nested VM harness.

**Concrete tasks**

- Pin upstream Linux, BusyBox, crosvm and Minijail, both EDK2 firmware builds, KUMO and its Rust toolchain, QEMU, and build tools. Use a digest-pinned build environment and a hash-verified source cache with an offline rebuild mode.
- Implement the common baseline plus broad amd64 genkernel and a starter NUC7i5DNHE machine recipe. Merge each with `scripts/kconfig/merge_config.sh`, derive the result with `allnoconfig` and `olddefconfig`, verify resolved values, and emit `bzImage`, `vmlinux` and the matching modules. Generate `init.cpio` in `newc` format with sorted entries, normalized ownership and mtimes, fixed modes, and deterministic archive and compression settings. Fix `KBUILD_BUILD_TIMESTAMP`, `KBUILD_BUILD_USER`, `KBUILD_BUILD_HOST`, `KBUILD_BUILD_VERSION`, and `SOURCE_DATE_EPOCH`. Normalize source/build paths in debug info. [Linux reproducible builds](https://docs.kernel.org/kbuild/reproducible-builds.html)
- Boot a removable-media discovery EFI executable with the genkernel and embedded initramfs. Capture the NUC's PCI/USB modaliases, loaded modules, CPU virtualization capability, and firmware loader records before generating the install fragment against that boot's module catalog. Mirror the capture to the AMT SOL UART when present. Keep the base and recovery hardware requirements independent of the attached device inventory. [Phase 0 discovery instructions](README.md#nuc7i5dnhe-first-boot-discovery)
- Enable and check nesting on L0 (`kvm_intel` or `kvm_amd`, `nested=Y` or `1`). Preflight `/dev/kvm` and CPU VMX/SVM exposure in L1. Stage a separate UEFI runner using matching QEMU OVMF CODE and per-run writable VARS files for the outer Linux EFI boot path. Preserve the upstream KUMO smoke as an independent L2 firmware reference. [Nested x86 KVM](https://docs.kernel.org/virt/kvm/x86/running-nested-guests.html) · [QEMU invocation](https://www.qemu.org/docs/master/system/invocation.html)

L0 → L1 direct-kernel invocation for the nested Linux development lane, with disposable run state and no physical devices assigned:

```sh
qemu-system-x86_64 -machine q35,accel=kvm -cpu host -smp 4 -m 4096 \
  -kernel out/genkernel/bzImage -initrd out/genkernel/init.cpio \
  -append 'console=ttyS0,115200 earlycon=uart8250,io,0x3f8,115200 rdinit=/init' \
  -display none -serial stdio -monitor none -nic none -no-reboot
```

Record a versioned Q35 machine type for regression runs. The power-cycle test runner omits `-no-reboot` and observes a new L1 boot ID.

**Artifacts produced** Input lockfile, kernel fragments, build and runner scripts, `bzImage`, `init.cpio`, `vmlinux`, resolved `.config`, and SHA-256 manifest.

**Exit gate** Two offline clean builds from different working directories produce identical SHA-256 hashes for `bzImage` and `init.cpio`. The amd64 runner launches L1 with KVM in 3 of 3 starts and reaches the `/init` marker over serial. An unavailable accelerator produces a failing preflight with a diagnosis. An actual NUC discovery capture generates a machine fragment that passes strict Kconfig resolution and preserves the USB hotplug settings from the base.

### Phase 1 — Minimal Linux hypervisor host

**Objective** Boot a small Linux appliance with working nested KVM and measure host startup independently of KUMO.

**Concrete tasks**

- Build in `CONFIG_PCI`, `CONFIG_ACPI`, `CONFIG_EFI`, `CONFIG_EFI_STUB`, `CONFIG_BLK_DEV_INITRD`, `CONFIG_DEVTMPFS`, `CONFIG_PROC_FS`, `CONFIG_SYSFS`, `CONFIG_TMPFS`, `CONFIG_SERIAL_8250`, `CONFIG_SERIAL_8250_CONSOLE`, `CONFIG_VIRTUALIZATION`, `CONFIG_KVM`, and `CONFIG_KVM_INTEL`/`CONFIG_KVM_AMD`. Assert `CONFIG_KVM_X86` where selected by the pinned tree. Add `CONFIG_NAMESPACES`, `CONFIG_USER_NS`, `CONFIG_PID_NS`, `CONFIG_NET_NS`, `CONFIG_SECCOMP`, and `CONFIG_SECCOMP_FILTER` for the selected Minijail setup and verify namespace prerequisites. Enable kernel features and hardware drivers as their phase requires them. [x86 KVM Kconfig](https://raw.githubusercontent.com/torvalds/linux/master/arch/x86/kvm/Kconfig) · [crosvm host requirements](https://www.crosvm.dev/book/running_crosvm/requirements.html)
- Use a static BusyBox debug profile and a small `/init` that mounts `devtmpfs` at `/dev`, then `/proc`, `/sys` and a tmpfs at `/run`. Set up the console, reap children, forward termination signals, and exit to a bounded diagnostic or recovery path when startup fails. Keep the host network idle in this phase.
- Use a minimal `kvm-ioctls` probe to open `/dev/kvm`, verify `KVM_GET_API_VERSION` equals `12`, create a VM and vCPU, and execute a known stop with `KVM_RUN`. Include the pinned headless crosvm binary, actual shared-library closure if needed, and Minijail policies in the initramfs. Timestamp `/init`, KVM readiness, and crosvm launch separately.

**Artifacts produced** Host config baseline, debug initramfs, KVM probe, crosvm and jail dependencies, and startup baseline report.

**Exit gate** 10 of 10 nested starts reach the expected KVM exit. Target p95 ≤750 ms from first L1 vCPU run to `KVM_READY` on the pinned Linux runner in the direct-kernel profile. Save raw timings and separate the kernel and PID 1 intervals. A denied `/dev/kvm` produces a bounded failure with a useful serial log.

### Phase 2 — VMM bring-up and KUMO boot handoff

**Objective** Boot the existing KUMO amd64 UEFI payload on the appliance and isolate firmware, host, and guest failures.

**Concrete tasks**

- Run `cargo xtask x86-niji-smoke` as the reference. Replay with QEMU/KVM on the same architecture and verify guest OVMF can boot the raw ESP over VirtIO PCI. Use `-drive if=none,id=esp,format=raw,readonly=on,file=kumo-esp.img -device virtio-blk-pci,drive=esp,disable-legacy=on,bootindex=1` and the matched QEMU pflash pair. Keep a GOP-capable virtual display device in the reference configuration even when running with `-display none`.
- Start crosvm with `run --cpus 1 --mem 1088 --bios CROSVM_CODE.fd --pflash path=vars.fd --block path=kumo-esp.img,ro=true --serial hardware=serial,num=1,type=stdout,stdin`. Give each run a private VARS copy and retain separate L1 and L2 transcripts. Confirm GOP and PCI serial requirements against the pinned crosvm firmware and available devices. If a platform option differs, maintain explicit crosvm assertions for equivalent handoff properties and keep the full upstream QEMU checks. [crosvm run options](https://crosvm.dev/doc/crosvm/crosvm/cmdline/struct.RunCommand.html) · [crosvm firmware example](https://chromium.googlesource.com/chromiumos/platform2/+/HEAD/vm_tools/reference_vm/README.md#Booting-in-crosvm-directly)
- Pin vCPU count, CPUID requirements, guest RAM, IRQ mode, virtual PCI devices and boot order. Assert a valid `BootInfo` version, non-overlapping usable and reserved regions, page-table coverage, kernel and initrd placement, and ACPI RSDP. Require valid GOP metadata in the display profile. Assert properties and reserved ranges without hard-coding volatile firmware addresses or entropy.
- Add a debug run with `-S -gdb tcp:127.0.0.1:1234`, break at `_start_bootinfo`, inspect `rdi`, and capture and symbolize a controlled `TOWER: KERNEL PANIC` transcript. Keep this capture path available before guest userspace and VirtIO console come up.
- Specify the optional direct ELF64 handoff. Load the pinned ELF `PT_LOAD` segments, zero BSS, reserve the initrd and handoff pages, supply virtual platform tables and the existing `BootInfo`, and enter in x86 long mode with identity mappings for the boot ranges and `rdi` pointing to `BootInfo`. Define stack, interrupt, and CPU register state, validate all ranges, and supply trusted entropy. Promote it only if it closes a measured boot-budget gap and passes the same ABI, I/O and diagnostic gates.

**Artifacts produced** Pinned firmware and media recipes, crosvm boot profile, guest serial and panic bundles, GDB recipe, and `BootInfo` validation and timing reports.

**Exit gate** The upstream QEMU/Nijigumo smoke passes. In 10 of 10 nested crosvm/KVM boots, the unchanged KUMO image passes handoff checks and reaches the upstream `x86_64 MUREX userland online: Sora serving; HALTING.` marker on COM1 with a bounded 30-second timeout. QEMU GDB stops at the expected entry and one controlled panic is captured and symbolized. A failed crosvm gate keeps QEMU as the diagnostic reference while ADR 001/002 is resolved.

### Phase 3 — Core VirtIO services and Baton

**Objective** Keep amd64 KUMO userspace running with persistent data, network, interactive console, and clean host power transitions.

**Concrete tasks**

- Add KUMO PCI enumeration and resource assignment to userspace drivers, modern VirtIO PCI capabilities, DMA mappings, interrupt delivery, and reset/reinitialization. Reuse `kumo-virtio` queue and block logic. Add amd64 initrd packaging and service supervision, then validate one driver at a time on QEMU before pairing it with crosvm. Add data-disk reads, writes and `VIRTIO_BLK_F_FLUSH`. When a writable backend cannot provide flush semantics, expose it to KUMO read-only.
- Send `virtio-console` through a host PTY and retain COM1 for first light and panics. Provision TAP with host setup privileges, then hand off a TAP FD to crosvm. Add `CONFIG_TUN`, `CONFIG_BRIDGE`, `CONFIG_VETH` for test peers, `CONFIG_NF_TABLES`, `CONFIG_NF_CONNTRACK` and `CONFIG_NFT_MASQ` for routed profiles. Use a private subnet by default, pin MTU and MAC, and report configured uplink, carrier and reachability independently. For a nested uplink, replace `-nic none` with `-netdev tap,id=uplink,ifname=kimbap-l1,script=no,downscript=no -device virtio-net-pci,netdev=uplink` on L0 and enable `CONFIG_VIRTIO_PCI` and `CONFIG_VIRTIO_NET` in L1. Leave `vhost-net` disabled in the initial L2 profile to exercise the jailed userspace network backend.
- Enable `CONFIG_VSOCKETS` and `CONFIG_VHOST_VSOCK`, and run crosvm with `--vsock cid=3`. Add the KUMO `virtio-vsock` transport and a single host `AF_VSOCK` listener at CID `2`, port `4050`. Define an experimental Baton v1 with bounded length-prefixed messages, version, opcode, request ID, status, deadlines, and backpressure. Accept the assigned CID for the VM lifetime and authorize operations by host policy. CID identifies the VM endpoint. KUMO gates access to the client service with its own capabilities.
- Implement `GetCapabilities`, `GetNetworkState`, `PowerOff`, and `Reboot`. Allow one lifecycle transition at a time. Require KUMO to quiesce services and flush data before committing. Acknowledge duplicate IDs without repeating a transition. Hand a typed request to the host supervisor, drain and close the VMM and storage backend, sync host state, then have PID 1 perform the requested action. Timeout before commit leaves the guest running and records the failure. Start crosvm with `--socket` in a host-only runtime directory for the supervisor. [vhost Kconfig](https://raw.githubusercontent.com/torvalds/linux/master/drivers/vhost/Kconfig)

**Artifacts produced** KUMO amd64 runtime and PCI driver changes, host block/TAP/TTY profiles, Baton wire spec and test vectors, host daemon and guest client, and an end-to-end I/O and lifecycle suite.

**Exit gate** KUMO serves I/O for 30 minutes. A 64 MiB data-disk pattern matches its SHA-256 after guest flush and restart. Serial harness verifies bidirectional echo on `virtio-console`. The guest gets a DHCP lease and completes DNS plus TCP transfer against a controlled peer within 15 seconds of link readiness. Ten poweroff and ten reboot cycles preserve acknowledged writes and record the expected L1 exit or new boot ID. Wrong CID, unsupported versions, oversized frames, duplicate IDs and quiesce timeout tests produce their specified outcomes.

### Phase 4 — Display, input and physical amd64

**Objective** Boot Kimbap from physical UEFI and make KUMO usable on the directly attached display and input seat.

**Concrete tasks**

- Implement KUMO `virtio-gpu` 2D resources and scanout (`TRANSFER_TO_HOST_2D`, `RESOURCE_FLUSH`, fences, mode-change handling) and route `virtio-input` key and pointer events to the KUMO seat. Bring up a single fullscreen surface via ADR 003. Select native DRM/KMS, evdev and USB drivers for the reference board, such as `CONFIG_DRM_I915`, `CONFIG_INPUT_EVDEV`, `CONFIG_USB_XHCI_HCD`, and `CONFIG_USB_XHCI_PCI`. Validate VT/seat ownership, vblank pacing, unplug, and fallback to the host serial log.
- Boot the broad host kernel in UEFI mode on the NUC7i5DNHE. Record BIOS, KVM and VT-d settings, CPU vendor, and PCI/USB/firmware inventory. Exercise NVMe and SATA/AHCI boot configurations, I219-LM Ethernet, Wireless-AC 8265, and Kaby Lake graphics as applicable to the unit. Generate the install recipe and qualify a narrowed image with the required hotplug devices absent during discovery and present afterward. Verify `CONFIG_SERIAL_8250_PCI` and the detected console port for AMT Serial-over-LAN where available. Qualify the timing instrumentation on this model. [Linux EFI stub](https://docs.kernel.org/admin-guide/efi-stub.html) · [KUMO hardware matrix](vendor/kumo/README.md#hardware)
- Add Baton suspend capability on the reference board. Quiesce KUMO, acknowledge the request and pause vCPUs and compatible devices before Linux enters the qualified `s2idle` state. Resume through a host wake source, restore the VMM and input/network state, and notify the guest after vsock reconnects. Check device suspend support on the pinned crosvm build and reject requests when an attached device cannot resume safely. [crosvm suspend and resume](https://crosvm.dev/doc/src/crosvm/crosvm/cmdline.rs.html)
- Demonstrate dynamic attachment with one allowlisted spare USB HID device via the private crosvm xHCI control path. Add any amd64 KUMO xHCI/hotplug work needed for the demonstration. Map logical device IDs to host inventory, grant exclusive access, and revoke it when removed or on VM exit. Characterize optional PCIe VFIO separately with `CONFIG_VFIO_PCI`, `CONFIG_INTEL_IOMMU` or `CONFIG_AMD_IOMMU`, a viable group, and a reset-capable spare device. Keep the appliance boot disk, sole NIC, and primary GPU on the host. [crosvm USB attach and detach](https://doc.crosvm.dev/book/devices/usb.html) · [VFIO IOMMU groups](https://docs.kernel.org/driver-api/vfio.html)

**Artifacts produced** EFI boot recipe, reference-board config and runbook, KUMO display/input drivers, kiosk profile, suspend and hotplug traces, and an optional VFIO lab profile.

**Exit gate** 10 of 10 physical cold boots reach the KUMO seat. At 1080p60, a moving test pattern has no visible tearing in a five-minute recording and p95 key-to-visible-response is ≤50 ms over 100 instrumented events. Display reconnect restores scanout and 10 suspend/wake cycles restore input, network and Baton without losing acknowledged writes. Ten USB attach/detach cycles enumerate and remove the approved device. Host Ethernet and the qualified Wi-Fi profile each pass the guest connectivity suite after unplug or disconnect and reconnection. For any enabled VFIO profile, 10 VM start/stop cycles demonstrate guest enumeration and host device reset/rebind.

### Phase 5 — Appliance hardening and production polish

**Objective** Ship one reproducible, verifiable host boot artifact with enforced isolation and a measured boot budget.

**Concrete tasks**

- Replace debug BusyBox in the release with a purpose-built static Rust PID 1 (`x86_64-unknown-linux-musl`). Implement mount setup, process supervision and reaping, bounded restart, and orderly shutdown in Rust. Check that `/init` has no ELF interpreter or shared-library dependencies. Build release and rescue profiles, with diagnostics and recovery tools confined to the rescue image.
- Run user backends with dedicated identities, Minijail namespaces, enforced seccomp allowlists, `no_new_privs`, explicit FD ownership and the minimum mounts. Give Baton only the vsock listener and a narrow authenticated supervisor endpoint. Audit the KVM/vhost kernel boundary separately. Trim release kernel configuration and exposed host interfaces, retaining CPU mitigations and required drivers.
- Ship one signed UKI per A/B slot with the release kernel, its selected initramfs, manifest-pinned guest firmware and boot image, and release policies. Secure Boot uses an enrolled key on the NUC. The signed stub supplies the verified archive and command line, and rejects untrusted external overrides. Mount verified payloads read-only and give the updater bounded write access to inactive ESP and update state. Publish unsigned rebuild hashes alongside the signed release checksum. Implement the trial boot and promotion protocol in ADR 006.
- Profile platform UEFI launch of the host EFI application, Linux initialization, PID 1, VMM creation, OVMF/Nijigumo and KUMO entry with a low-overhead entry marker. Use UEFI start-image instrumentation and the first KUMO entry marker on a shared or calibrated timebase. Track power-button-to-entry and entry-to-interactive-seat separately. Move uplink association and peripheral setup off the critical path when they can run asynchronously. Compare full and minimal feature profiles, selecting the release profile itself for the gate.

**Artifacts produced** Signed UKIs, reproducible unsigned payload and build manifest, SBOM, policy and kernel config audit, A/B update and rollback suite, recovery media recipe, and boot-time traces.

**Exit gate** Two clean offline release builds match on unsigned UKI SHA-256. Secure Boot rejects a modified signed image, the release ignores test overrides of command line and external initramfs, and verified payloads mount read-only. On the NUC run successful A→B and B→A promotions and prove automatic rollback after a rejected image, pre-userspace hang, missing health reply, mismatched health reply, and interrupted update write. The previously confirmed slot remains bootable in each case. Isolation tests observe per-process seccomp and expected namespaces and deny undeclared files, device nodes, and syscalls. Phase 3 and 4 suites pass against the release. Over 30 physical cold boots, p95 from platform UEFI handing control to the host EFI application to KUMO kernel entry is **<2.0 s** on the NUC. Publish p50, p95, slowest run, power-on, seat readiness and per-install initramfs generation time.

## Initial repository layout

```text
.
├── ROADMAP.md
├── Makefile
├── build/
│   ├── phase0.sh                 # fetch, resolve Kconfig, build and stage
│   ├── sources.lock              # revisions, toolchains, digests
│   └── Containerfile             # pinned Linux build environment
├── host/
│   ├── kernel/configs/           # base, genkernel, NUC install recipe
│   ├── initramfs/                # overlays and debug init
│   ├── init/                     # static Rust PID 1
│   └── hardware/                 # reference-board device and firmware manifests
├── vmm/
│   ├── profiles/                 # serial, core, display, lab VFIO
│   ├── firmware/                 # EDK2 recipes and variable-store templates
│   └── seccomp/                  # pinned policies and reviewed overrides
├── baton/
│   ├── protocol/                 # wire spec, operation tables, vectors
│   ├── hostd/                    # unprivileged vsock service
│   └── guest/                    # client library and KUMO integration interface
├── scripts/qemu/                 # L1 runner, L2 reference, smoke and GDB
├── tests/                        # build, I/O, lifecycle, isolation and timing
├── docs/adrs/
└── vendor/kumo/                  # pinned submodule, guest source and image tools
```

Write generated files to ignored `out/`. Land KUMO driver and runtime changes in the KUMO source repository and advance the submodule pin when the integrated gate passes.

## Risk register and unknowns

| Risk | Mitigation and detection |
| --- | --- |
| L0 exposes VMX/SVM but L1 cannot run L2, or Intel and AMD behave differently. | Check L0 nesting, capture L1 CPU features and KVM ioctls, and require an actual L2 execution. Keep native KVM lanes on both vendors and treat TCG results as functional evidence only. |
| QEMU OVMF boots the ESP while the crosvm firmware lacks the matching device or firmware support. | Pin `CROSVM_CODE.fd` and its VARS template, preflight firmware disk enumeration and `BootInfo` fields, and compare the same raw ESP in both VMMs. Treat GOP and PCI serial expectations as explicit profile requirements. |
| KUMO first light is mistaken for an operational guest. | Require a separate amd64 service-ready marker emitted after persistent driver startup. Gate storage flush, networking, interrupts and Baton through guest userspace. |
| Virtual disk flush is acknowledged before data reaches stable storage. | Require flush features and an end-to-end backing-store barrier. Keep separate boot and data images. Run clean lifecycle tests and bounded power-cut tests on disposable data volumes, then verify acknowledged checkpoints and consistency. |
| crosvm build dependencies or userspace jail requirements inflate the appliance. | Measure the package closure per profile in Phase 1. Use feature-minimized builds, explicit library lists, and mandatory sandbox startup checks. Keep graphics dependencies out of serial-only builds. |
| GPU presentation copies and vblank mismatches cause latency or tearing. | Instrument input receipt, guest fences, host buffer presentation and page-flip events. Start with one 2D scanout and correlate page-flip timestamps with the display recording before considering direct KMS. |
| Wi-Fi firmware, regulatory data and supplicant dominate early userspace. | Pin one chipset, distribute its allowed firmware and regulatory data by manifest, defer association until after KUMO entry, and track the size and reconnection time of the Wi-Fi profile. |
| Linux sleep and wake race guest storage, vsock, or device reset. | Serialize power/attach transitions. Test quiesce, flush, pause, wake and network rejoin in order. Fail timed-out quiesce before entering sleep. Gate suspend support by board and live device set. |
| VFIO group members share host dependencies or fail reset. | Require a viable IOMMU group, known reset method and spare devices. Test ownership and reset in the lab before publishing the profile. |
| Firmware timing obscures boot regressions or pushes the platform over budget. | Record platform firmware and guest OVMF intervals separately. Fix firmware versions and boot order on the reference board, then optimize measured critical-path work before considering direct ELF. |
| Install pruning loses boot storage, hotplug drivers or firmware alternatives. | Protect the base, compute module dependencies, record failed firmware requests and re-probe on hardware changes. Exercise disconnected-at-discovery devices before promoting a candidate UKI. |
| A one-shot candidate hangs before guest health or a power cut interrupts promotion. | Keep the confirmed slot first in firmware until health succeeds, verify the staged UKI before setting `BootNext`, and qualify watchdog/reset and state reconciliation on the actual NUC firmware. |
