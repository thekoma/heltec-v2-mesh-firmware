#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Build one PlatformIO env of a meshtastic/firmware checkout and collect the
# release files, the way upstream's build_firmware.yml does for ESP32.
#
#   scripts/build.sh check-env <firmware-dir> <env>
#       exit 0 if the env exists in that checkout, 1 otherwise
#
#   scripts/build.sh build <firmware-dir> <env> <out-dir> [ota-url]
#       build, add the unified OTA image to the manifest, copy the release
#       files to <out-dir> and write SHA256SUMS-<env>.txt and build-info-<env>.json
#
# Python and PlatformIO (pioarduino) must already be on PATH. Runs on Linux
# and macOS.

set -euo pipefail

die() { echo "error: $*" >&2; exit 1; }

valid_env() {
	[[ $1 =~ ^[A-Za-z0-9_.-]+$ ]] || die "invalid env name: $1"
}

sha256() {
	if command -v sha256sum >/dev/null 2>&1; then sha256sum "$@"; else shasum -a 256 "$@"; fi
}

check_env() {
	local fw=$1 env=$2
	valid_env "$env"
	# An env is declared as "[env:<name>]" in platformio.ini or a variant ini.
	grep -rqsF --include='*.ini' "[env:${env}]" "$fw"
}

# Upstream's "Update manifest with OTA file" step, unchanged in behaviour.
add_ota_to_manifest() {
	local manifest=$1 ota=$2
	local md5 size name
	name=$(basename "$ota")
	if command -v md5sum >/dev/null 2>&1; then md5=$(md5sum "$ota" | cut -d' ' -f1); else md5=$(md5 -q "$ota"); fi
	size=$(stat -c%s "$ota" 2>/dev/null || stat -f%z "$ota")
	jq --arg name "$name" --arg md5 "$md5" --argjson bytes "$size" --arg part app1 \
		'if .files | map(select(.name == $name)) | length == 0
		 then .files += [{"name": $name, "md5": $md5, "bytes": $bytes, "part_name": $part}]
		 else . end' "$manifest" >"$manifest.tmp"
	mv "$manifest.tmp" "$manifest"
}

# Fallback when a ref has no bin/build-esp32.sh: build with pio and copy the
# same files the script would.
pio_fallback() {
	local env=$1 version=$2 build=.pio/build/$1
	pio run --environment "$env"
	pio run --environment "$env" -t buildfs || true
	mkdir -p release
	local base=firmware-$env-$version
	cp "$build/firmware.factory.bin" "release/$base.factory.bin" 2>/dev/null || true
	cp "$build/firmware.bin" "release/$base.bin" 2>/dev/null || true
	cp "$build/firmware.elf" "release/$base.elf" 2>/dev/null || true
	cp "$build/littlefs.bin" "release/littlefs-$env-$version.bin" 2>/dev/null || true
	cp bin/device-install.* bin/device-update.* release/ 2>/dev/null || true
}

build() {
	local fw=$1 env=$2 out=$3 ota_url=${4:-}
	valid_env "$env"
	mkdir -p "$out"
	out=$(cd "$out" && pwd)
	fw=$(cd "$fw" && pwd)

	pushd "$fw" >/dev/null
	local version
	version=$(python bin/buildinfo.py long)
	echo "Building $env, version $version"

	if [[ -x bin/build-esp32.sh ]]; then
		bin/build-esp32.sh "$env"
	else
		echo "::warning::bin/build-esp32.sh not found in this ref, falling back to pio run"
		pio_fallback "$env" "$version"
	fi

	local base=firmware-$env-$version
	if [[ -n $ota_url ]]; then
		local ota
		ota=release/$(basename "$ota_url")
		curl -fsSL --retry 3 -o "$ota" "$ota_url"
		[[ -f release/$base.mt.json ]] && add_ota_to_manifest "release/$base.mt.json" "$ota"
	else
		echo "::warning::no unified OTA URL in this ref's CI; device-install.sh may need it"
	fi

	local required=("$base.factory.bin" "$base.bin" "littlefs-$env-$version.bin" "$base.mt.json")
	local optional=("$base.elf" device-install.sh device-install.bat device-update.sh device-update.bat)
	[[ -n $ota_url ]] && required+=("$(basename "$ota_url")")
	local f
	for f in "${required[@]}"; do
		[[ -f release/$f ]] || die "expected release/$f after the build"
		cp "release/$f" "$out/"
	done
	for f in "${optional[@]}"; do
		if [[ -f release/$f ]]; then cp "release/$f" "$out/"; else echo "::warning::release/$f not produced"; fi
	done
	popd >/dev/null

	(
		cd "$out"
		local files=()
		for f in "${required[@]}" "${optional[@]}"; do [[ -f $f ]] && files+=("$f"); done
		sha256 "${files[@]}" >"SHA256SUMS-$env.txt"
		jq -n --arg env "$env" --arg version "$version" --arg sha "$(git -C "$fw" rev-parse HEAD)" \
			--arg pio "$(pio --version 2>/dev/null | head -n1)" --arg python "$(python --version 2>&1)" \
			--arg toolchain "${TOOLCHAIN_SOURCE:-}" \
			'{env: $env, version: $version, sha: $sha, platformio: $pio, python: $python, toolchain: $toolchain}' \
			>"build-info-$env.json"
	)
	echo "Release files for $env:"
	ls -l "$out"
}

case "${1:-}" in
check-env) shift; [[ $# -eq 2 ]] || die "usage: $0 check-env <firmware-dir> <env>"; check_env "$@" ;;
build) shift; [[ $# -ge 3 ]] || die "usage: $0 build <firmware-dir> <env> <out-dir> [ota-url]"; build "$@" ;;
*) sed -n '3,15p' "$0" >&2; exit 2 ;;
esac
