#!/bin/sh
# Build crosvm's guest UEFI firmware (CROSVM_CODE.fd, CROSVM_VARS.fd) from the
# recipe pinned in build/edk2-crosvm.lock. `fetch` needs network access; `build`
# runs offline in the Linux builder.
set -eu

root=$(CDPATH='' cd -- "$(dirname -- "$0")/.." && pwd)
out=${GUEST_FIRMWARE:-"$root/out/guest-firmware"}
cache=${CACHE:-"$root/out/cache"}
jobs=${JOBS:-4}
lock="$root/build/edk2-crosvm.lock"

fail() {
    printf '%s\n' "$*" >&2
    exit 1
}

verify() {
    actual=$(sha256sum < "$2") || return 1
    [ "${actual%% *}" = "$1" ]
}

archives() { grep '^archive ' "$lock" | cut -d ' ' -f 2-; }
patches() { grep '^patch ' "$lock" | cut -d ' ' -f 2-; }

case "${1:-}" in
    fetch)
        mkdir -p "$cache"
        archives | while read -r digest archive url; do
            if [ -e "$cache/$archive" ]; then
                verify "$digest" "$cache/$archive" || fail "Hash mismatch in $cache/$archive"
                continue
            fi
            temporary=$(mktemp "$cache/$archive.XXXXXX")
            curl --fail --location --silent --show-error "$url" --output "$temporary"
            verify "$digest" "$temporary" || { rm -f "$temporary"; fail "Download hash mismatch for $archive"; }
            mv "$temporary" "$cache/$archive"
        done
        exit 0
        ;;
    build) ;;
    *) fail "Usage: $0 fetch|build" ;;
esac

[ "$(uname -s)" = Linux ] || fail "Run build in the Linux builder (see README.md)."
archives | while read -r digest archive url; do
    [ -e "$cache/$archive" ] || fail "Missing $cache/$archive. Run make fetch-guest-firmware."
    verify "$digest" "$cache/$archive" || fail "Hash mismatch in $cache/$archive"
done
patches | while read -r digest name; do
    verify "$digest" "$root/build/edk2-crosvm/$name" || fail "Hash mismatch in build/edk2-crosvm/$name"
done

work="$out/work"
rm -rf "$work"
mkdir -p "$work"
for archive in $(archives | cut -d ' ' -f 3); do
    tar -xzf "$cache/$archive" -C "$work"
done
src="$work/edk2-edk2-stable202211"
openssl=$(echo "$work"/openssl-*)
brotli=$(echo "$work"/brotli-*)
cp -R "$openssl"/. "$src/CryptoPkg/Library/OpensslLib/openssl/"
cp -R "$brotli"/. "$src/BaseTools/Source/C/BrotliCompress/brotli/"
cp -R "$brotli"/. "$src/MdeModulePkg/Library/BrotliCustomDecompressLib/brotli/"
patches | while read -r digest name; do
    (cd "$src" && GIT_CEILING_DIRECTORIES="$work" git apply --whitespace=nowarn "$root/build/edk2-crosvm/$name") ||
        fail "Patch $name failed"
done

# Upstream 202211 predates GCC 14, which promotes several warnings to errors.
# The BaseTools host utilities need them relaxed; firmware objects keep -Werror.
(
    cd "$src"
    export PYTHON_COMMAND=python3 SOURCE_DATE_EPOCH=1669852800
    make -s -j "$jobs" -C BaseTools \
        BUILD_CC=gcc BUILD_CXX=g++ CC=gcc CXX=g++ \
        EXTRA_OPTFLAGS="-Wno-register -Wno-error -Wno-implicit-function-declaration -Wno-incompatible-pointer-types -Wno-int-conversion" \
        COPT="-O -std=gnu11 -Wno-error" > "$out/basetools.log" 2>&1 ||
        { tail -40 "$out/basetools.log" >&2; fail "EDK2 BaseTools build failed (see $out/basetools.log)"; }
    # edksetup.sh is a bash script that reads unset variables.
    GCC5_BIN=x86_64-linux-gnu- JOBS=$jobs bash -c '. ./edksetup.sh > /dev/null && build -q -n "$JOBS" \
        -p OvmfPkg/Crosvm/CrosvmX64.dsc -t GCC5 -a X64 -b RELEASE \
        -D SECURE_BOOT_ENABLE -D FD_SIZE_4MB' > "$out/build.log" 2>&1 ||
        { tail -60 "$out/build.log" >&2; fail "EDK2 build failed (see $out/build.log)"; }
)
cp "$src"/Build/CrosvmX64/RELEASE_GCC5/FV/CROSVM_CODE.fd "$src"/Build/CrosvmX64/RELEASE_GCC5/FV/CROSVM_VARS.fd "$out/"
(cd "$out" && sha256sum CROSVM_CODE.fd CROSVM_VARS.fd > SHA256SUMS && cat SHA256SUMS)
rm -rf "$work"
