#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Install the apt packages that upstream's build image installs, as reported
# by scripts/resolve_toolchain.py. Upstream's image is Debian; a package that
# the runner's distribution does not ship is reported and skipped instead of
# failing the build.
#
#   scripts/install-apt.sh pkg1 pkg2 ...

set -euo pipefail

[[ $# -gt 0 ]] || { echo "no packages requested"; exit 0; }

SUDO=""
[[ $(id -u) -eq 0 ]] || SUDO="sudo"
export DEBIAN_FRONTEND=noninteractive

$SUDO apt-get -q update
available=()
for pkg in "$@"; do
	[[ $pkg =~ ^[a-z0-9][a-z0-9+.-]+$ ]] || { echo "::error::invalid package name: $pkg"; exit 1; }
	candidate=$(apt-cache policy "$pkg" 2>/dev/null | awk '/Candidate:/ {print $2}')
	if [[ -n $candidate && $candidate != "(none)" ]]; then
		available+=("$pkg")
	else
		echo "::warning::apt package $pkg is not available on $(lsb_release -ds 2>/dev/null || uname -s), skipped"
	fi
done
$SUDO apt-get install -y -q --no-install-recommends "${available[@]}"
