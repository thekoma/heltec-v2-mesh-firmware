#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Publish the built firmware as GitHub Releases, one per channel/tag.

    MATRIX='{"include":[...]}' scripts/release.py <artifacts-dir>

<artifacts-dir> holds one directory per build (fw-<tag>-<env>), each with the
release files, SHA256SUMS-<env>.txt and build-info-<env>.json written by
scripts/build.sh. Builds that were skipped or failed have no directory and are
left out; the next scheduled run picks them up again.

A new release is created as a draft, filled, then published, so nobody sees a
half-uploaded release. Afterwards only the newest DEV_KEEP dev releases are
kept. Needs the gh CLI with GH_TOKEN, and GITHUB_REPOSITORY.

    --dry-run   print what would happen and the release notes, change nothing
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from collections import defaultdict
from pathlib import Path

UPSTREAM = "meshtastic/firmware"
DEV_KEEP = int(os.environ.get("DEV_KEEP", "5"))
# Files that every env of one ref shares; uploaded once.
SHARED = ("device-install.sh", "device-install.bat", "device-update.sh", "device-update.bat")


def gh(*args: str, capture: bool = False, dry: bool = False) -> str:
    cmd = ["gh", *args]
    if dry:
        print("+ " + " ".join(cmd))
        return ""
    res = subprocess.run(cmd, check=True, text=True, capture_output=capture)
    return res.stdout if capture else ""


SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*")


def read_sums(path: Path) -> dict[str, str]:
    """Checksum entries of one build, refusing anything outside its directory.

    The artifact was produced by a job that ran upstream code, so its file
    list is not trusted: a name like ../../x must not make this job (which
    holds contents: write) upload an arbitrary file.
    """
    sums = {}
    for line in path.read_text().splitlines():
        if not line.strip():
            continue
        digest, name = line.split(maxsplit=1)
        name = name.lstrip("*")
        if not re.fullmatch(r"[0-9a-f]{64}", digest) or not SAFE_NAME.fullmatch(name) \
                or not (path.parent / name).is_file() or (path.parent / name).is_symlink():
            raise SystemExit(f"{path}: refusing entry {name!r}")
        sums[name] = digest
    return sums


def check_shared(builds: list[dict]) -> None:
    """Files with the same name in two envs must be byte-identical."""
    seen: dict[str, tuple[str, str]] = {}
    for b in builds:
        for name, digest in b["sums"].items():
            if name.startswith(("firmware-", "littlefs-")):
                continue
            if name in seen and seen[name][0] != digest:
                raise SystemExit(f"{name} differs between {seen[name][1]} and {b['env']}; refusing to publish")
            seen[name] = (digest, b["env"])


def title_for(entry: dict, version: str) -> str:
    if entry["channel"] == "dev":
        return f"Heltec V2 firmware {version} dev ({entry['ref']} {entry['tag'].split('-')[1]})"
    return f"Heltec V2 firmware {version} {entry['channel'].capitalize()}"


def notes_for(entry: dict, builds: list[dict], repo: str, run_url: str, own_sha: str) -> str:
    sha = entry["sha"]
    version = builds[0]["info"]["version"]
    lines = [
        "> [!WARNING]",
        "> **Unofficial build, not affiliated with or endorsed by Meshtastic LLC.** "
        "Upstream no longer supports the Heltec WiFi LoRa 32 V2: its variants are marked "
        "`custom_meshtastic_actively_supported = false` and `board_level = extra`, so the official "
        "CI does not build them. This firmware is compiled from unmodified upstream source and is "
        "not tested on hardware by anyone upstream. Flash it at your own risk.",
        "",
        "## Upstream",
        "",
    ]
    if entry["channel"] == "dev":
        lines += [
            f"- Channel: **dev**, HEAD of `{entry['ref']}` at build time (no upstream release).",
            f"- Changes: [commit history up to this commit](https://github.com/{UPSTREAM}/commits/{sha})",
        ]
    else:
        lines += [
            f"- Channel: **{entry['channel'].capitalize()}**, upstream release "
            f"[{entry['upstream_tag']}]({entry['upstream_url']})",
            f"- Changelog: [{entry['upstream_tag']} release notes]({entry['upstream_url']})",
        ]
    lines += [
        f"- Commit: [`{sha}`](https://github.com/{UPSTREAM}/commit/{sha})",
        "",
        "## Source code (GPL-3.0)",
        "",
        f"- Firmware source for this exact build: https://github.com/{UPSTREAM}/tree/{sha} "
        f"(`git clone --recurse-submodules https://github.com/{UPSTREAM}.git && git -C firmware checkout {sha} "
        "&& git -C firmware submodule update --init --recursive`)",
        f"- Build scripts: https://github.com/{repo}/tree/{own_sha}",
        f"- Build log: {run_url}",
        "",
        "## Which file do I need?",
        "",
        "| Board | PlatformIO env | Battery sense pin |",
        "| --- | --- | --- |",
        "| Heltec WiFi LoRa 32 **V2.1** | `heltec-v2_1` | GPIO37 |",
        "| Heltec WiFi LoRa 32 **V2** (2.0) | `heltec-v2_0` | GPIO13 |",
        "",
        "The two builds differ only in the battery voltage pin (and V2.1 drives GPIO37 for an "
        "optional GPS). Envs missing below did not build for this ref.",
        "",
    ]
    for b in builds:
        env, base = b["env"], f"firmware-{b['env']}-{version}"
        lines += [
            f"### `{env}`",
            "",
            f"- **First install** (erases the whole flash, settings included): "
            f"`{base}.factory.bin` with `device-install.sh`. It also writes "
            f"`littlefs-{env}-{version}.bin` and the OTA loader named in `{base}.mt.json`, so keep "
            "those files in the same directory.",
            f"- **Update** (keeps settings): `{base}.bin` with `device-update.sh`, which writes only "
            "the app partition at offset 0x10000.",
            f"- Checksums: `SHA256SUMS-{env}.txt`."
            + (f" Built with {b['info']['platformio']} and {b['info']['python']}." if b["info"].get("platformio") else ""),
            "",
        ]
    env0 = builds[0]["env"]
    lines += [
        "## How to flash",
        "",
        "Needs Python with `esptool` (`pip install esptool`) and `jq`. Download the files for your env "
        "plus the `device-*` scripts and `mt-esp32-ota.bin` into one directory, then:",
        "",
        "```sh",
        f"sha256sum -c SHA256SUMS-{env0}.txt",
        f"./device-install.sh -p /dev/ttyUSB0 -f firmware-{env0}-{version}.factory.bin   # first install",
        f"./device-update.sh  -p /dev/ttyUSB0 -f firmware-{env0}-{version}.bin           # update",
        "```",
        "",
        "On Windows use the `.bat` scripts with the same arguments (`-p COM3`).",
    ]
    return "\n".join(lines) + "\n"


def delete_stale_drafts(repo: str, tag: str, dry: bool) -> None:
    """Drafts left by an interrupted run: invisible to `gh release view <tag>`."""
    for line in list_releases(repo):
        if line["draft"] and line["tag_name"] == tag:
            print(f"{tag}: deleting stale draft {line['id']}")
            gh("api", "-X", "DELETE", f"repos/{repo}/releases/{line['id']}", dry=dry)


def list_releases(repo: str) -> list[dict]:
    out = gh("api", f"repos/{repo}/releases?per_page=100", "--paginate",
             "--jq", ".[] | {id, tag_name, published_at, draft}", capture=True)
    return [json.loads(line) for line in out.splitlines() if line.strip()]


def release_exists(repo: str, tag: str) -> bool:
    res = subprocess.run(["gh", "release", "view", tag, "--repo", repo, "--json", "tagName"],
                         capture_output=True, text=True)
    return res.returncode == 0


def publish(entry: dict, builds: list[dict], args, repo: str, run_url: str, own_sha: str) -> None:
    tag = entry["tag"]
    version = builds[0]["info"]["version"]
    # Shared files (device-* scripts, OTA loader) are identical across envs
    # (check_shared), so each name is uploaded once.
    by_name: dict[str, str] = {}
    for b in builds:
        for name in [*b["sums"], f"SHA256SUMS-{b['env']}.txt"]:
            by_name.setdefault(name, str(b["dir"] / name))
    files = list(by_name.values())

    notes = notes_for(entry, builds, repo, run_url, own_sha)
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as fh:
        fh.write(notes)
        notes_file = fh.name
    if args.dry_run:
        print(f"--- {tag}: {len(files)} files, notes:\n{notes}")

    flags = ["--prerelease", "--latest=false"] if entry["channel"] in ("alpha", "dev") else (
        ["--prerelease=false", f"--latest={'true' if entry['make_latest'] else 'false'}"])
    title = title_for(entry, version)

    if release_exists(repo, tag) and not args.dry_run:
        print(f"{tag}: release exists, uploading {len(builds)} env(s)")
        gh("release", "upload", tag, "--repo", repo, "--clobber", *files)
        # Notes list the envs on the release, including ones from earlier runs.
        gh("release", "edit", tag, "--repo", repo, "--title", title, "--notes-file",
           merged_notes(entry, builds, repo, run_url, own_sha), *flags)
        return

    print(f"{tag}: creating release")
    if not args.dry_run:
        delete_stale_drafts(repo, tag, args.dry_run)
    gh("release", "create", tag, "--repo", repo, "--draft", "--title", title,
       "--notes-file", notes_file, *files, dry=args.dry_run)
    gh("release", "edit", tag, "--repo", repo, "--draft=false", *flags, dry=args.dry_run)


def merged_notes(entry: dict, builds: list[dict], repo: str, run_url: str, own_sha: str) -> str:
    """Notes for an existing release: this run's envs plus envs already uploaded."""
    have = {b["env"] for b in builds}
    assets = json.loads(gh("release", "view", entry["tag"], "--repo", repo, "--json", "assets",
                           capture=True))["assets"]
    for a in assets:
        name = a["name"]
        if name.startswith("SHA256SUMS-") and name[len("SHA256SUMS-"):-len(".txt")] not in have:
            env = name[len("SHA256SUMS-"):-len(".txt")]
            builds = builds + [{"env": env, "info": {"version": builds[0]["info"]["version"], "env": env}, "sums": {}}]
            have.add(env)
    builds.sort(key=lambda b: b["env"], reverse=True)
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as fh:
        fh.write(notes_for(entry, builds, repo, run_url, own_sha))
        return fh.name


def prune_dev(repo: str, keep_tags: set[str], dry: bool) -> None:
    # published_at, not created_at: for releases created_at is the date of the
    # target commit (our main HEAD), the same for every release in a row.
    dev = sorted((r for r in list_releases(repo) if r["tag_name"].startswith("dev-") and not r["draft"]),
                 key=lambda r: r["published_at"] or "", reverse=True)
    for old in dev[DEV_KEEP:]:
        if old["tag_name"] in keep_tags:
            continue
        print(f"pruning {old['tag_name']}")
        gh("release", "delete", old["tag_name"], "--repo", repo, "--cleanup-tag", "--yes", dry=dry)


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("artifacts", type=Path)
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args(argv)

    repo = os.environ["GITHUB_REPOSITORY"]
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
    run_url = f"{server}/{repo}/actions/runs/{os.environ.get('GITHUB_RUN_ID', '0')}"
    own_sha = os.environ.get("GITHUB_SHA", "main")
    matrix = json.loads(os.environ["MATRIX"])["include"]

    groups: dict[str, list[dict]] = defaultdict(list)
    entries: dict[str, dict] = {}
    for entry in matrix:
        d = args.artifacts / f"fw-{entry['tag']}-{entry['env']}"
        sums = d / f"SHA256SUMS-{entry['env']}.txt"
        if not sums.exists():
            print(f"::warning::{entry['tag']}/{entry['env']}: no build output, skipped")
            continue
        info = json.loads((d / f"build-info-{entry['env']}.json").read_text())
        if info.get("sha") != entry["sha"] or info.get("env") != entry["env"]:
            raise SystemExit(f"{d}: build-info does not match {entry['env']}@{entry['sha']}")
        if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(\.[0-9a-f]{7,})?", str(info.get("version"))):
            raise SystemExit(f"{d}: unexpected version {info.get('version')!r}")
        info = {k: str(info.get(k, ""))[:100] for k in ("env", "version", "sha", "platformio", "python")}
        groups[entry["tag"]].append({"env": entry["env"], "dir": d, "sums": read_sums(sums), "info": info})
        entries[entry["tag"]] = entry

    for tag, builds in groups.items():
        check_shared(builds)
        builds.sort(key=lambda b: b["env"], reverse=True)
        publish(entries[tag], builds, args, repo, run_url, own_sha)

    prune_dev(repo, set(groups), args.dry_run)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
