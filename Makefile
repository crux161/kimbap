OUT ?= $(CURDIR)/out
CACHE ?= $(CURDIR)/out/cache
PROFILE ?= genkernel
MACHINE_CONFIG ?= host/kernel/configs/nuc7i5dnhe/machine-hardware.config
JOBS ?= 4
export OUT CACHE PROFILE MACHINE_CONFIG JOBS

.PHONY: all fetch fetch-crosvm fetch-nuc-firmware config image discovery-efi nuc-verify-efi run smoke
all: image

fetch fetch-crosvm config image discovery-efi nuc-verify-efi:
	./build/phase0.sh $@

fetch-nuc-firmware:
	python3 build/nuc-firmware.py "$(CACHE)/nuc-firmware" fetch

run smoke:
	python3 scripts/qemu/host.py $@ --images "$(OUT)/$(PROFILE)"
