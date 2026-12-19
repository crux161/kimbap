OUT ?= $(CURDIR)/out
CACHE ?= $(CURDIR)/out/cache
PROFILE ?= genkernel
MACHINE_CONFIG ?= host/kernel/configs/nuc7i5dnhe/machine-hardware.config
JOBS ?= 4
export OUT CACHE PROFILE MACHINE_CONFIG JOBS

.PHONY: all fetch config image run smoke
all: image

fetch config image:
	./build/phase0.sh $@

run smoke:
	python3 scripts/qemu/host.py $@ --images "$(OUT)/$(PROFILE)"
