#!/bin/sh
set -eu

root=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
out=${OUT:-"$root/out"}
cache=${CACHE:-"$root/out/cache"}
profile=${PROFILE:-genkernel}
jobs=${JOBS:-4}

fail() {
    printf '%s\n' "$*" >&2
    exit 1
}

verify_archive() {
    actual_digest=$(sha256sum < "$2") || return 1
    [ "${actual_digest%% *}" = "$1" ]
}

read_crosvm_lock() {
    while read -r name location commit; do
        case "$name" in
            crosvm) crosvm_url=$location crosvm_commit=$commit ;;
            minijail) minijail_path=$location minijail_commit=$commit ;;
        esac
    done < "$root/build/crosvm.lock"
    [ -n "${crosvm_commit:-}" ] && [ -n "${minijail_commit:-}" ] || fail "Incomplete build/crosvm.lock"
}

# The git commit pins the crosvm tree and its Minijail gitlink. Cargo.lock at
# that commit pins every vendored crate, and cargo verifies them when building.
verify_crosvm() {
    [ "$(git -C "$1" rev-parse HEAD)" = "$crosvm_commit" ] || fail "crosvm source in $1 is not $crosvm_commit"
    [ "$(git -C "$1" ls-tree HEAD "$minijail_path" | cut -f 1 | cut -d ' ' -f 3)" = "$minijail_commit" ] ||
        fail "crosvm $crosvm_commit does not pin Minijail $minijail_commit"
    [ "$(git -C "$1/$minijail_path" rev-parse HEAD)" = "$minijail_commit" ] || fail "Minijail source is not $minijail_commit"
    [ -z "$(git -C "$1" status --porcelain --untracked-files=all)" ] || fail "crosvm source in $1 has local changes"
}

case "${1:-}" in
    fetch-crosvm)
        command -v cargo > /dev/null && command -v git > /dev/null ||
            fail "Run fetch-crosvm in the builder container with network access (see README.md)."
        read_crosvm_lock
        dest="$cache/crosvm-$crosvm_commit"
        if [ -d "$dest" ]; then
            verify_crosvm "$dest/src"
            exit 0
        fi
        mkdir -p "$cache"
        temporary=$(mktemp -d "$cache/crosvm.XXXXXX")
        trap 'rm -rf "$temporary"' EXIT
        export HOME="$temporary" CARGO_HOME="$temporary/cargo-home"
        git init -q "$temporary/src"
        git -C "$temporary/src" fetch -q --depth 1 "$crosvm_url" "$crosvm_commit"
        git -C "$temporary/src" -c advice.detachedHead=false checkout -q FETCH_HEAD
        git -C "$temporary/src" submodule update -q --init --depth 1 -- "$minijail_path"
        verify_crosvm "$temporary/src"
        cargo vendor --quiet --locked --versioned-dirs --manifest-path "$temporary/src/Cargo.toml" \
            "$temporary/vendor" > /dev/null
        rm -rf "$temporary/cargo-home" "$temporary/.gitconfig"
        mv "$temporary" "$dest"
        trap - EXIT
        exit 0
        ;;
    fetch)
        mkdir -p "$cache"
        while read -r digest archive url; do
            case "$digest" in '#'|'') continue ;; esac
            if [ -e "$cache/$archive" ]; then
                verify_archive "$digest" "$cache/$archive" || fail "Hash mismatch in $cache/$archive"
                continue
            fi
            temporary=$(mktemp "$cache/$archive.XXXXXX")
            trap 'rm -f "$temporary"' EXIT
            curl --fail --location --silent --show-error "$url" --output "$temporary"
            verify_archive "$digest" "$temporary" || fail "Download hash mismatch for $archive"
            mv "$temporary" "$cache/$archive"
            trap - EXIT
        done < "$root/build/sources.lock"
        exit 0
        ;;
    config|image|discovery-efi|nuc-verify-efi) action=$1 ;;
    *) fail "Usage: $0 fetch|fetch-crosvm|config|image|discovery-efi|nuc-verify-efi" ;;
esac

[ "$(uname -s)" = Linux ] || fail "Run $action in the Linux builder (see README.md)."
base="$root/host/kernel/configs/base-kimbap.config"
case "$profile" in
    genkernel) hardware="$root/host/kernel/configs/genkernel.config" ;;
    nuc7i5dnhe)
        hardware=${MACHINE_CONFIG:-"$root/host/kernel/configs/nuc7i5dnhe/machine-hardware.config"} ;;
    *) fail "Unknown PROFILE: $profile (expected genkernel or nuc7i5dnhe)" ;;
esac
[ "$action" != discovery-efi ] || [ "$profile" = genkernel ] ||
    fail "The discovery EFI executable requires PROFILE=genkernel."
[ "$action" != nuc-verify-efi ] || [ "$profile" = nuc7i5dnhe ] ||
    fail "The NUC verification EFI executable requires PROFILE=nuc7i5dnhe."
hardware=$(realpath -e "$hardware")
set -- "$base" "$hardware"
if [ "$action" = nuc-verify-efi ]; then
    set -- "$@" "$root/host/kernel/configs/nuc-verify.config"
fi
mkdir -p "$out" "$cache"
out=$(realpath "$out")
cache=$(realpath "$cache")
case "$root$out$cache$hardware" in
    *[[:space:]]*) fail "Kbuild and gen_init_cpio require build paths without whitespace" ;;
esac

export LC_ALL=C TZ=UTC SOURCE_DATE_EPOCH=1797638400
export KBUILD_BUILD_TIMESTAMP='Sat Dec 19 00:00:00 UTC 2026'
export KBUILD_BUILD_USER=kimbap KBUILD_BUILD_HOST=builder KBUILD_BUILD_VERSION=1
export KCONFIG_NOTIMESTAMP=1

work="$out/work/$profile"
object="$work/linux-obj"
artifacts="$out/$profile"
mkdir -p "$object"
exec 9>"$work/build.lock"
flock -x 9

recipe=$(
    {
        sha256sum < "$root/build/sources.lock"
        for fragment do sha256sum < "$fragment"; done
        clang-19 --version
        ld.lld-19 --version
    } | sha256sum | cut -d ' ' -f 1
)
if [ -f "$work/recipe.sha256" ]; then
    [ "$(cat "$work/recipe.sha256")" = "$recipe" ] ||
        fail "Recipe changed for $profile. Select a fresh OUT for this build tree."
else
    printf '%s\n' "$recipe" > "$work/recipe.sha256"
fi

while read -r digest archive url; do
    case "$archive" in
        linux-*.tar.xz) source="$work/${archive%.tar.xz}" ;;
        busybox-*.tar.bz2)
            [ "$action" != config ] || continue
            busybox="$work/${archive%.tar.bz2}"
            ;;
        *) continue ;;
    esac
    [ -f "$cache/$archive" ] || fail "Missing $cache/$archive. Run make fetch."
    verify_archive "$digest" "$cache/$archive" || fail "Hash mismatch in $cache/$archive"
    if [ ! -d "$work/${archive%.tar.*}" ]; then
        unpack=$(mktemp -d "$work/unpack.XXXXXX")
        trap 'rm -rf "$unpack"' EXIT
        tar -xf "$cache/$archive" -C "$unpack"
        mv "$unpack/${archive%.tar.*}" "$work/"
        rmdir "$unpack"
        trap - EXIT
    fi
done < "$root/build/sources.lock"

if [ "${USE_CCACHE:-1}" = 1 ]; then
    export CCACHE_DIR=${CCACHE_DIR:-"$out/ccache"}
    kernel_cc="ccache clang-19"
else
    kernel_cc=clang-19
fi

kbuild() {
    make --no-print-directory -C "$source" O="$object" ARCH=x86_64 LLVM=-19 CC="$kernel_cc" \
        KCFLAGS="-ffile-prefix-map=$work=/build/kimbap" "$@"
}

(
    cd "$work"
    KCONFIG_CONFIG="$object/requested.config" "$source/scripts/kconfig/merge_config.sh" -m -s "$@"
)
kbuild KCONFIG_ALLCONFIG="$object/requested.config" allnoconfig
kbuild olddefconfig
python3 "$root/build/check-config.py" "$object/requested.config" "$object/.config"
if [ "$action" = config ]; then
    printf 'Resolved config: %s\n' "$object/.config"
    exit 0
fi

kbuild -j"$jobs" bzImage modules
build_busybox() {
    make --no-print-directory -C "$busybox" ARCH=x86_64 HOSTCC=clang-19 CROSS_COMPILE=x86_64-linux-gnu- "$@"
}
build_busybox allnoconfig
"$source/scripts/config" --file "$busybox/.config" \
    --enable STATIC --enable ASH --enable ASH_ECHO --enable ASH_PRINTF --enable ASH_TEST \
    --enable SH_IS_ASH --enable FEATURE_SH_MATH \
    --enable MOUNT --enable POWEROFF \
    --enable REBOOT --enable KILL --enable CAT --enable LS --enable DMESG --enable MODPROBE --enable LSMOD \
    --enable INSMOD --enable RMMOD --enable FEATURE_MODUTILS_ALIAS --enable FEATURE_MODUTILS_SYMBOLS \
    --enable CP --enable MKDIR --enable RM --enable TRUNCATE --enable GREP --enable READLINK --enable FEATURE_READLINK_FOLLOW \
    --enable SLEEP --enable FEATURE_FANCY_SLEEP --enable FLOAT_DURATION --enable MV --enable STTY --enable SYNC --enable TIMEOUT --enable UMOUNT --enable UNAME \
    --enable IFCONFIG --enable ROUTE --enable UDHCPC --enable LONG_OPTS --enable WGET --enable FEATURE_WGET_LONG_OPTIONS \
    --set-str DEFAULT_MODULES_DIR /lib/modules --set-str DEFAULT_DEPMOD_FILE modules.dep
if ! yes '' | build_busybox oldconfig > "$work/busybox-config.log" 2>&1; then
    cat "$work/busybox-config.log" >&2
    exit 1
fi
grep -qx 'CONFIG_FEATURE_WGET_LONG_OPTIONS=y' "$busybox/.config" ||
    fail "BusyBox must support wget --post-file for discovery uploads"
build_busybox -j"$jobs" busybox
for tool in kvm-probe/kvm-probe tools/kimbap-stamp tools/kimbap-init tools/kimbap-console tools/kimbap-net tools/kimbap-baton; do
    x86_64-linux-gnu-gcc -static -s -O2 -Wall -Wextra -Werror -ffile-prefix-map="$root=/src/kimbap" \
        -o "$work/${tool#*/}" "$root/host/$tool.c"
done
# crosvm loads ELF segments at or above 2 MiB (KERNEL_START_OFFSET), headers included.
x86_64-linux-gnu-gcc -nostdlib -static -no-pie -Wl,-Ttext-segment=0x200000 -Wl,-z,noseparate-code \
    -Wl,--build-id=none -Wl,-z,noexecstack -o "$work/l2-guest.elf" "$root/host/l2-guest/guest.S"
x86_64-linux-gnu-readelf -lW "$work/l2-guest.elf" | python3 -c '
import sys
loads = [int(f[3], 16) for f in (line.split() for line in sys.stdin) if f[:1] == ["LOAD"]]
sys.exit(not loads or min(loads) < 0x200000)' || fail "L2 guest has a PT_LOAD segment below 0x200000"

# Headless crosvm with its default Minijail sandbox and built-in seccomp
# policies, linked as a static PIE so the initramfs needs no library closure.
read_crosvm_lock
crosvm_source="$cache/crosvm-$crosvm_commit"
[ -d "$crosvm_source" ] || fail "Missing $crosvm_source. Run make fetch-crosvm in the builder with network access."
verify_crosvm "$crosvm_source/src"
host_triple=$(rustc -vV | sed -n 's/^host: //p')
host_variable=$(printf '%s' "$host_triple" | tr 'a-z-' 'A-Z_')
target_cc=x86_64-linux-gnu-gcc
# getrandom 0.3 finds glibc's getrandom through dlsym, which in a static binary
# runs glibc's static dlopen code inside jailed devices; their seccomp policies
# kill virtio-rng for it. The linux_raw backend issues the getrandom syscall
# directly, which every device policy allows.
env HOME="$work" CARGO_HOME="$work/cargo-home" CARGO_TARGET_DIR="$work/crosvm-target" \
    PYTHONDONTWRITEBYTECODE=1 PKG_CONFIG_ALLOW_CROSS=1 LIBCLANG_PATH=/usr/lib/llvm-19/lib \
    "CARGO_TARGET_${host_variable}_LINKER=clang-19" "CC_$(printf '%s' "$host_triple" | tr - _)=clang-19" \
    CARGO_TARGET_X86_64_UNKNOWN_LINUX_GNU_LINKER=$target_cc CC_x86_64_unknown_linux_gnu=$target_cc \
    AR_x86_64_unknown_linux_gnu=x86_64-linux-gnu-ar \
    BINDGEN_EXTRA_CLANG_ARGS="--target=x86_64-linux-gnu -I/usr/x86_64-linux-gnu/include" \
    RUSTFLAGS="-C target-feature=+crt-static --cfg getrandom_backend=\"linux_raw\" --remap-path-prefix=$crosvm_source=/build/crosvm --remap-path-prefix=$work=/build/kimbap" \
    cargo build --quiet --offline --locked --release --no-default-features --features net --target x86_64-unknown-linux-gnu \
        --jobs "$jobs" --manifest-path "$crosvm_source/src/Cargo.toml" \
        --config "source.crates-io.replace-with='vendored'" \
        --config "source.vendored.directory='$crosvm_source/vendor'"
crosvm_binary="$work/crosvm-target/x86_64-unknown-linux-gnu/release/crosvm"
x86_64-linux-gnu-strip -o "$work/crosvm" "$crosvm_binary"

stage=$(mktemp -d "$work/stage.XXXXXX")
trap 'rm -rf "$stage"' EXIT
kbuild INSTALL_MOD_PATH="$stage" INSTALL_MOD_STRIP=1 modules_install
kernel_release=$(kbuild -s kernelrelease)
rm -f "$stage/lib/modules/$kernel_release/build" "$stage/lib/modules/$kernel_release/source"
if [ "$profile" = nuc7i5dnhe ]; then
    python3 "$root/build/nuc-firmware.py" "$cache/nuc-firmware" stage "$stage"
fi

cat > "$stage/initramfs.list" <<EOF
dir /bin 0755 0 0
dir /dev 0755 0 0
nod /dev/console 0600 0 0 c 5 1
dir /proc 0555 0 0
dir /sys 0555 0 0
dir /run 0755 0 0
dir /mnt 0755 0 0
dir /sbin 0755 0 0
slink /sbin/modprobe /bin/busybox 0777 0 0
file /init $work/kimbap-init 0755 0 0
dir /etc 0755 0 0
dir /etc/kimbap 0755 0 0
file /etc/kimbap/startup $root/host/initramfs/startup 0755 0 0
file /bin/busybox $busybox/busybox 0755 0 0
file /bin/kimbap-discover $root/host/initramfs/discover 0755 0 0
file /bin/kimbap-uplink $root/host/initramfs/uplink 0755 0 0
file /bin/kimbap-kvm-probe $work/kvm-probe 0755 0 0
file /bin/kimbap-stamp $work/kimbap-stamp 0755 0 0
file /bin/kimbap-console $work/kimbap-console 0755 0 0
file /bin/kimbap-net $work/kimbap-net 0755 0 0
file /bin/kimbap-baton $work/kimbap-baton 0755 0 0
file /bin/crosvm $work/crosvm 0755 0 0
dir /var 0755 0 0
dir /var/empty 0755 0 0
EOF
install -D -m 0644 "$work/l2-guest.elf" "$stage/lib/kimbap/l2-guest.elf"
# Phase 2: KUMO's ESP disk image and crosvm guest firmware, when given. The
# firmware comes from build/guest-firmware.sh and the image from build/kumo-esp.py.
if [ -n "${KUMO_ESP:-}" ]; then
    firmware=${GUEST_FIRMWARE:-"$root/out/guest-firmware"}
    [ -f "$KUMO_ESP" ] || fail "KUMO_ESP $KUMO_ESP does not exist"
    (cd "$firmware" && sha256sum -c --quiet SHA256SUMS) || fail "Guest firmware in $firmware fails its SHA256SUMS"
    install -m 0644 "$KUMO_ESP" "$stage/lib/kimbap/kumo-esp.img"
    install -m 0644 "$firmware/CROSVM_CODE.fd" "$firmware/CROSVM_VARS.fd" "$stage/lib/kimbap/"
fi
# Phase 3 console check, for test images only: a serving KUMO built with a
# throwaway root password, and that password (scripts/debug/kumo-console.py).
if [ -n "${KUMO_CONSOLE:-}" ]; then
    [ -n "${KUMO_ESP:-}" ] || fail "KUMO_CONSOLE also needs KUMO_ESP"
    for file in serve.img password pattern data-head.img text text-head.img; do
        [ -f "$KUMO_CONSOLE/$file" ] ||
            fail "KUMO_CONSOLE $KUMO_CONSOLE has no $file; run kumo-console.py build"
    done
    install -D -m 0644 "$KUMO_CONSOLE/serve.img" "$stage/lib/kimbap/console/serve.img"
    install -m 0644 "$KUMO_CONSOLE/pattern" "$KUMO_CONSOLE/data-head.img" \
        "$KUMO_CONSOLE/text" "$KUMO_CONSOLE/text-head.img" "$stage/lib/kimbap/console/"
    install -m 0600 "$KUMO_CONSOLE/password" "$stage/lib/kimbap/console/password"
fi
python3 - "$stage" >> "$stage/initramfs.list" <<'PY'
import sys
from pathlib import Path

root = Path(sys.argv[1])
for directory in (root / "lib", root / "usr"):
    if not directory.exists():
        continue
    for path in [directory, *sorted(directory.rglob("*"))]:
        target = "/" + str(path.relative_to(root))
        if path.is_dir():
            print(f"dir {target} 0755 0 0")
        elif path.is_file():
            print(f"file {target} {path} 0644 0 0")
        else:
            sys.exit(f"Unexpected initramfs tree entry: {path}")
PY
"$object/usr/gen_init_cpio" -t "$SOURCE_DATE_EPOCH" "$stage/initramfs.list" > "$stage/init.cpio"
install -m 0644 "$object/arch/x86/boot/bzImage" "$stage/bzImage"
install -m 0644 "$object/vmlinux" "$stage/vmlinux"
install -m 0644 "$object/.config" "$stage/kernel.config"
install -m 0755 "$crosvm_binary" "$stage/crosvm"
(
    cd "$stage"
    sha256sum bzImage init.cpio vmlinux kernel.config crosvm > SHA256SUMS
)
mkdir -p "$artifacts"
for artifact in bzImage init.cpio vmlinux kernel.config crosvm SHA256SUMS; do
    mv "$stage/$artifact" "$artifacts/$artifact"
done

if [ "$action" = discovery-efi ] || [ "$action" = nuc-verify-efi ]; then
    object="$work/linux-efi-obj"
    mkdir -p "$object"
    cp "$artifacts/kernel.config" "$object/.config"
    discovery_cmdline='kimbap.discover=1 firmware_class.dyndbg=+p'
    efi=discovery.efi
    if [ "$action" = nuc-verify-efi ]; then
        discovery_cmdline="$discovery_cmdline kimbap.verify_usb=1"
        efi=nuc-verify.efi
    fi
    if [ -n "${DISCOVERY_UPLOAD_URL:-}" ]; then
        upload_args=$(python3 - "$DISCOVERY_UPLOAD_URL" "${DISCOVERY_CLIENT_IPV4:-}" "${DISCOVERY_NETMASK:-}" <<'PY'
import ipaddress
import re
import sys
from urllib.parse import urlsplit

url, client, mask = sys.argv[1:]
try:
    server = urlsplit(url)
    if not re.fullmatch(r"http://[0-9.]+:[0-9]+/[a-zA-Z0-9/._-]+", url) or not server.port:
        raise ValueError("expected HTTP receiver with explicit IPv4 address and port")
    subnet = ipaddress.IPv4Network(f"{client}/{mask}", strict=False)
    if ipaddress.IPv4Address(server.hostname) not in subnet:
        raise ValueError("client address and upload receiver must be on the same subnet")
except ValueError as error:
    sys.exit(f"Invalid discovery upload settings: {error}")
print(f"kimbap.upload={url} kimbap.client_ipv4={client} kimbap.netmask={subnet.netmask}")
PY
)
        discovery_cmdline="$discovery_cmdline $upload_args"
    fi
    "$source/scripts/config" --file "$object/.config" \
        --set-str INITRAMFS_SOURCE "$artifacts/init.cpio" \
        --enable CMDLINE_BOOL \
        --set-str CMDLINE "$discovery_cmdline"
    kbuild olddefconfig
    kbuild -j"$jobs" bzImage
    install -m 0644 "$object/arch/x86/boot/bzImage" "$stage/$efi"
    (cd "$stage" && sha256sum "$efi" > "$efi.sha256")
    mv "$stage/$efi" "$stage/$efi.sha256" "$artifacts/"
fi
printf 'Artifacts: %s\n' "$artifacts"
