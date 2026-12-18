#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Read the build toolchain that upstream CI uses for a firmware checkout.

Upstream builds ESP32 targets in .github/workflows/build_firmware.yml with
`uses: meshtastic/gh-action-firmware@<ref>`, a container whose Containerfile
pins the Python version, the apt packages and the pip requirements (pioarduino
for ESP32). This script reads that workflow in the checkout, fetches the
action's files at the ref it names, and reports the same toolchain so the job
can install it without Docker. Older refs without that action fall back to
.github/actions/setup-base/action.yml.

    scripts/resolve_toolchain.py <firmware-dir> <platform> <out-dir>

It writes requirements.txt (and constraints.txt when there is one) into
<out-dir>, prints the result as JSON and appends it to $GITHUB_OUTPUT.
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

ACTION_REPO = "meshtastic/gh-action-firmware"
RAW = "https://raw.githubusercontent.com"
# Packages that only make sense on the upstream Debian image.
IGNORED_APT = {"deb-multimedia-keyring"}


def fetch(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "heltec-v2-mesh-firmware"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read().decode()


def fetch_first(base: str, names: list[str]) -> tuple[str, str]:
    for name in names:
        try:
            return name, fetch(f"{base}/{name}")
        except urllib.error.HTTPError as err:
            if err.code != 404:
                raise
    raise SystemExit(f"none of {names} found under {base}")


def join_continuations(text: str) -> list[str]:
    """Dockerfile/shell lines with trailing backslashes folded into one."""
    out, cur = [], ""
    for line in text.splitlines():
        stripped = line.rstrip()
        if stripped.endswith("\\"):
            cur += stripped[:-1] + " "
            continue
        out.append(cur + stripped)
        cur = ""
    if cur:
        out.append(cur)
    return out


def apt_packages(lines: list[str]) -> list[str]:
    pkgs: list[str] = []
    for line in lines:
        for segment in re.split(r"&&|;|\|\|", line):
            words = segment.split()
            if "install" not in words or not any(w in ("apt-get", "apt") for w in words):
                continue
            for word in words[words.index("install") + 1:]:
                if word.startswith("-") or word in IGNORED_APT:
                    continue
                if re.fullmatch(r"[a-z0-9][a-z0-9+.-]+", word) and word not in pkgs:
                    pkgs.append(word)
    return pkgs


def expand_requirements(base: str, name: str, seen: set[str] | None = None) -> list[str]:
    """Requirement lines of `name`, with `-r other.txt` includes inlined."""
    seen = seen or set()
    if name in seen:
        return []
    seen.add(name)
    lines = []
    for line in fetch(f"{base}/{name}").splitlines():
        m = re.match(r"\s*-r\s+(\S+)", line)
        if m:
            lines += expand_requirements(base, Path(m.group(1)).name, seen)
        elif line.strip() and not line.lstrip().startswith("#"):
            lines.append(line.strip())
    return lines


def from_gh_action(action_ref: str, platform: str, out: Path) -> dict:
    base = f"{RAW}/{ACTION_REPO}/{action_ref}"
    name, containerfile = fetch_first(base, ["Containerfile", "Dockerfile"])
    lines = join_continuations(containerfile)

    py = re.search(r"^FROM\s+\S*python:?(\d+\.\d+)", containerfile, re.MULTILINE | re.IGNORECASE)
    if not py:
        raise SystemExit(f"no Python version in {ACTION_REPO}@{action_ref}/{name}")

    # The requirements file for this platform comes from the `case` in the
    # Containerfile (esp32* -> requirements_pioarduino.txt today).
    req_name = None
    in_case = False
    for line in lines:
        if re.search(r'case\s+"?\$\{?PIO_PLATFORM', line):
            in_case = True
        if in_case:
            for pattern, body in re.findall(r"([\w*|]+)\)\s*(.*?);;", line):
                if any(re.fullmatch(p.replace("*", ".*"), platform) for p in pattern.split("|")):
                    m = re.search(r"-r\s+\S*?(requirements\w*\.txt)", body)
                    req_name = req_name or (m.group(1) if m else None)
    if req_name is None:
        m = re.search(r"-r\s+\S*?(requirements\w*\.txt)", containerfile)
        if not m:
            raise SystemExit(f"no requirements file for {platform} in {name}")
        req_name = m.group(1)

    reqs = expand_requirements(base, req_name)
    (out / "requirements.txt").write_text("\n".join(reqs) + "\n")
    constraints = ""
    if re.search(r"constraints\.txt", containerfile):
        (out / "constraints.txt").write_text(fetch(f"{base}/constraints.txt"))
        constraints = str(out / "constraints.txt")

    return {
        "source": f"{ACTION_REPO}@{action_ref} ({name}, {req_name})",
        "python_version": py.group(1),
        "apt_packages": " ".join(apt_packages(lines)),
        "requirements": str(out / "requirements.txt"),
        "constraints": constraints,
    }


def from_setup_base(fw: Path, out: Path) -> dict:
    action = fw / ".github/actions/setup-base/action.yml"
    if not action.exists():
        raise SystemExit("neither gh-action-firmware nor setup-base found in this ref's CI")
    text = action.read_text()
    py = re.search(r"python-version:\s*['\"]?([\w.]+)", text)
    reqs: list[str] = []
    for line in join_continuations(text):
        m = re.search(r"pip install\s+(.*)", line)
        if not m:
            continue
        args = m.group(1).split()
        if "-r" in args:
            reqs += (fw / args[args.index("-r") + 1]).read_text().splitlines()
        else:
            reqs += [a.strip("'\"") for a in args if not a.startswith("-") and a != "pip"]
    reqs = [r for r in reqs if r.strip() and not r.startswith("#")]
    (out / "requirements.txt").write_text("\n".join(reqs) + "\n")
    return {
        "source": f"{action.relative_to(fw)}",
        "python_version": py.group(1) if py else "3.x",
        "apt_packages": " ".join(apt_packages(join_continuations(text))),
        "requirements": str(out / "requirements.txt"),
        "constraints": "",
    }


def ota_url(workflow: str, platform: str) -> str:
    """The unified OTA image URL that upstream adds to ESP32 releases."""
    m = re.search(r"OTA_URL:\s*['\"]?(https://\S*unified-ota.*?)['\"]?\s*$", workflow, re.MULTILINE)
    if not m:
        return ""
    return re.sub(r"\$\{\{\s*inputs\.platform\s*\}\}", platform, m.group(1))


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print(__doc__, file=sys.stderr)
        return 2
    fw, platform, out = Path(argv[0]), argv[1], Path(argv[2])
    out.mkdir(parents=True, exist_ok=True)

    workflow_path = fw / ".github/workflows/build_firmware.yml"
    workflow = workflow_path.read_text() if workflow_path.exists() else ""
    m = re.search(rf"uses:\s*{re.escape(ACTION_REPO)}@(\S+)", workflow)
    result = from_gh_action(m.group(1), platform, out) if m else from_setup_base(fw, out)
    result["ota_url"] = ota_url(workflow, platform)

    print(json.dumps(result, indent=2))
    gh_out = os.environ.get("GITHUB_OUTPUT")
    if gh_out:
        with open(gh_out, "a", encoding="utf-8") as fh:
            for key, value in result.items():
                fh.write(f"{key}={value}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
