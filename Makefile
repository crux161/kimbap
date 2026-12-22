OUT ?= $(CURDIR)/out
CACHE ?= $(CURDIR)/out/cache
PROFILE ?= genkernel
MACHINE_CONFIG ?= host/kernel/configs/nuc7i5dnhe/machine-hardware.config
JOBS ?= 4
GUEST_FIRMWARE ?= $(CURDIR)/out/guest-firmware
KUMO_STAGED ?= vendor/kumo/build/images/generic-uefi-x86_64
KUMO_ESP_IMAGE ?= $(CURDIR)/out/kumo-esp.img
export OUT CACHE PROFILE MACHINE_CONFIG JOBS GUEST_FIRMWARE

.PHONY: all fetch fetch-crosvm fetch-nuc-firmware fetch-guest-firmware guest-firmware kumo-esp kumo-debug kumo-console config image \
	discovery-efi nuc-verify-efi run smoke
all: image

fetch fetch-crosvm config image discovery-efi nuc-verify-efi:
	./build/phase0.sh $@

fetch-nuc-firmware:
	python3 build/nuc-firmware.py "$(CACHE)/nuc-firmware" fetch

fetch-guest-firmware:
	./build/guest-firmware.sh fetch

guest-firmware:
	./build/guest-firmware.sh build

# Package KUMO's staged ESP (cargo xtask image in vendor/kumo) as a GPT disk image.
kumo-esp:
	python3 build/kumo-esp.py "$(KUMO_STAGED)" "$(KUMO_ESP_IMAGE)"

# GDB at KUMO's kernel entry and a symbolized controlled panic, under QEMU in the builder.
kumo-debug:
	python3 scripts/debug/kumo-debug.py --staged "$(KUMO_STAGED)"

# Log in to a serving amd64 KUMO over COM1 under QEMU. Builds KUMO, so it needs KUMO's toolchain.
kumo-console:
	python3 scripts/debug/kumo-console.py

run smoke:
	python3 scripts/qemu/host.py $@ --images "$(OUT)/$(PROFILE)"
