#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Decide which upstream Meshtastic firmware refs need a build.

The script looks at meshtastic/firmware and finds:
  * the newest Alpha release that is not revoked
  * the newest Beta release that is not revoked
  * the HEAD of the default branch (channel "dev")

For each one it checks whether this repository already has a release with
every asset for every requested env. Whatever is missing goes into a build
matrix, printed as JSON (and written to $GITHUB_OUTPUT when it is set).

It uses only the standard library so it runs the same way in CI and locally:

    GITHUB_TOKEN=$(gh auth token) scripts/plan.py --repo owner/name

Without --repo (and without $GITHUB_REPOSITORY) nothing is skipped: every
candidate is reported as needing a build.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.github.com"
UPSTREAM = "meshtastic/firmware"
CHANNEL_API = "https://api.meshtastic.org/github/firmware/list"
DEFAULT_ENVS = ("heltec-v2_1", "heltec-v2_0")
CHANNELS = ("alpha", "beta", "dev")
SUMS_PREFIX = "SHA256SUMS-"


class GitHub:
    def __init__(self, token: str | None) -> None:
        self.token = token

    def request(self, url: str, accept: str = "application/vnd.github+json") -> bytes:
        if not url.startswith("http"):
            url = f"{API}/{url.lstrip('/')}"
        req = urllib.request.Request(url)
        req.add_header("Accept", accept)
        req.add_header("X-GitHub-Api-Version", "2022-11-28")
        req.add_header("User-Agent", "heltec-v2-mesh-firmware-plan")
        if self.token and url.startswith(API + "/"):
            req.add_header("Authorization", f"Bearer {self.token}")
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.read()

    def get(self, path: str):
        return json.loads(self.request(path))

    def get_or_none(self, path: str):
        try:
            return self.get(path)
        except urllib.error.HTTPError as err:
            if err.code == 404:
                return None
            raise


def log(msg: str) -> None:
    print(msg, file=sys.stderr)


def warn(msg: str) -> None:
    # An annotation in GitHub Actions, plain text elsewhere.
    prefix = "::warning::" if os.environ.get("GITHUB_ACTIONS") == "true" else "warning: "
    print(f"{prefix}{msg}", file=sys.stderr)


def channel_of(release: dict) -> str | None:
    """Map an upstream release to alpha/beta, or None if it must be ignored."""
    title = release.get("name") or ""
    if release.get("draft") or re.search(r"\brevoked\b", title, re.IGNORECASE):
        return None
    if re.search(r"\bbeta\b", title, re.IGNORECASE):
        return "beta"
    if re.search(r"\balpha\b", title, re.IGNORECASE):
        return "alpha"
    return None


def commit_of_tag(gh: GitHub, tag: str) -> str:
    """Resolve a tag to its commit SHA, dereferencing annotated tags.

    target_commitish on upstream releases is sometimes a branch name
    ("develop", "master"), so the tag itself is the only reliable source.
    """
    ref = gh.get(f"repos/{UPSTREAM}/git/ref/tags/{urllib.parse.quote(tag)}")
    obj = ref["object"]
    while obj["type"] == "tag":
        obj = gh.get(obj["url"])["object"]
    return obj["sha"]


def latest_releases(gh: GitHub) -> dict[str, dict]:
    """Newest non-revoked Alpha and Beta, by publish date."""
    found: dict[str, dict] = {}
    releases = gh.get(f"repos/{UPSTREAM}/releases?per_page=100")
    for rel in sorted(releases, key=lambda r: r.get("published_at") or "", reverse=True):
        channel = channel_of(rel)
        if channel and channel not in found:
            found[channel] = rel
        if len(found) == 2:
            break
    return found


def cross_check(found: dict[str, dict]) -> None:
    """Compare with api.meshtastic.org. A mismatch is a warning, never a failure."""
    try:
        req = urllib.request.Request(CHANNEL_API, headers={"User-Agent": "heltec-v2-mesh-firmware-plan"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read())
    except Exception as err:  # noqa: BLE001 - the cross-check is best effort
        warn(f"cross-check skipped, {CHANNEL_API} unreachable: {err}")
        return
    lists = data.get("releases", {})
    # The API files Beta releases under "stable".
    for channel, key in (("alpha", "alpha"), ("beta", "stable")):
        theirs = next(
            (r.get("id") for r in lists.get(key, []) if channel_of({"name": r.get("title")}) == channel),
            None,
        )
        ours = found.get(channel, {}).get("tag_name")
        if theirs and ours and theirs != ours:
            warn(f"{channel}: GitHub says {ours}, {CHANNEL_API} says {theirs}")
        elif theirs and theirs == ours:
            log(f"cross-check {channel}: {ours} agrees with api.meshtastic.org")


def candidate_from_release(gh: GitHub, rel: dict, channel: str, latest_beta: str | None) -> dict:
    tag = rel["tag_name"]
    return {
        "channel": channel,
        "ref": tag,
        "sha": commit_of_tag(gh, tag),
        "tag": tag,
        "upstream_tag": tag,
        "upstream_url": rel["html_url"],
        "make_latest": channel == "beta" and tag == latest_beta,
    }


def candidate_from_commit(gh: GitHub, ref: str) -> dict:
    commit = gh.get(f"repos/{UPSTREAM}/commits/{urllib.parse.quote(ref, safe='')}")
    sha = commit["sha"]
    # The commit date, not today's date, so the tag is the same on every run.
    date = dt.datetime.fromisoformat(commit["commit"]["committer"]["date"].replace("Z", "+00:00"))
    return {
        "channel": "dev",
        "ref": ref,
        "sha": sha,
        "tag": f"dev-{date.strftime('%Y%m%d')}-{sha[:7]}",
        "upstream_tag": "",
        "upstream_url": f"https://github.com/{UPSTREAM}/commit/{sha}",
        "make_latest": False,
    }


def find_upstream_release(gh: GitHub, ref: str) -> dict | None:
    return gh.get_or_none(f"repos/{UPSTREAM}/releases/tags/{urllib.parse.quote(ref)}")


def missing_envs(gh: GitHub, repo: str | None, tag: str, envs: list[str]) -> list[str]:
    """Envs whose assets are not all present on our release `tag`.

    Each env's checksum file lists every asset that env needs, so a release is
    complete for an env when SHA256SUMS-<env>.txt exists and every name in it
    is an uploaded asset.
    """
    if not repo:
        return list(envs)
    release = gh.get_or_none(f"repos/{repo}/releases/tags/{urllib.parse.quote(tag)}")
    if release is None:
        return list(envs)
    assets = {a["name"]: a for a in release.get("assets", []) if a.get("state") == "uploaded"}
    missing = []
    for env in envs:
        sums = assets.get(f"{SUMS_PREFIX}{env}.txt")
        if sums is None:
            missing.append(env)
            continue
        # The public download URL, without a token: the API asset URL redirects
        # to signed storage that rejects a forwarded Authorization header.
        body = gh.request(sums["browser_download_url"], accept="application/octet-stream").decode()
        names = [line.split(maxsplit=1)[1].lstrip("*") for line in body.splitlines() if line.strip()]
        absent = [n for n in names if n not in assets]
        if not names or absent:
            log(f"{tag}/{env}: incomplete, missing {absent or 'checksum entries'}")
            missing.append(env)
    return missing


WORKFLOW_FILE = "build.yml"
FAILED_LOOKBACK = 30  # completed runs of this workflow to look at


def build_job_name(channel: str, env: str, tag: str) -> str:
    """Must match `jobs.build.name` in .github/workflows/build.yml."""
    return f"{channel} {env} {tag}"


def failed_builds(gh: GitHub, repo: str | None) -> dict[str, str]:
    """Build jobs whose Build step failed in a recent run: job name -> job URL.

    A deterministic compile error at a given upstream SHA fails the same way
    every day, so it is not retried until upstream moves (new tag or SHA) or
    the run is started with force. Failures in other steps (checkout, network,
    a lost runner) do not count and are retried.
    """
    if not repo:
        return {}
    failed: dict[str, str] = {}
    try:
        runs = gh.get(f"repos/{repo}/actions/workflows/{WORKFLOW_FILE}/runs"
                      f"?status=completed&per_page={FAILED_LOOKBACK}")["workflow_runs"]
        for run in runs:
            if run.get("conclusion") not in ("failure", "success"):
                continue
            jobs = gh.get(f"repos/{repo}/actions/runs/{run['id']}/jobs?per_page=100")["jobs"]
            for job in jobs:
                build_step = next((st for st in job.get("steps", []) if st["name"] == "Build"), None)
                if build_step and build_step.get("conclusion") == "failure":
                    failed.setdefault(job["name"], job["html_url"])
    except urllib.error.HTTPError as err:
        warn(f"could not read earlier runs ({err}); failed builds will be retried")
    return failed


def parse_args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY"),
                   help="owner/name of this repository, to skip releases that already exist")
    p.add_argument("--envs", default=os.environ.get("PLAN_ENVS") or " ".join(DEFAULT_ENVS),
                   help="space or comma separated PlatformIO envs")
    p.add_argument("--channel", default=os.environ.get("PLAN_CHANNEL") or "all",
                   choices=("all",) + CHANNELS, help="limit to one channel")
    p.add_argument("--ref", default=os.environ.get("PLAN_REF") or "",
                   help="build this upstream ref only: a release tag, branch or commit")
    p.add_argument("--force", action="store_true",
                   default=os.environ.get("PLAN_FORCE", "false").lower() == "true",
                   help="build even when the release has every asset or the build failed before")
    return p.parse_args(argv)


def collect(gh: GitHub, args: argparse.Namespace) -> list[dict]:
    found = latest_releases(gh)
    cross_check(found)
    latest_beta = found.get("beta", {}).get("tag_name")

    if args.ref:
        rel = find_upstream_release(gh, args.ref)
        channel = channel_of(rel) if rel else None
        if rel is not None and channel:
            return [candidate_from_release(gh, rel, channel, latest_beta)]
        if rel is not None:
            warn(f"{args.ref} is a revoked or unlabelled upstream release; building it as dev")
        return [candidate_from_commit(gh, args.ref)]

    wanted = CHANNELS if args.channel == "all" else (args.channel,)
    candidates = []
    for channel in ("alpha", "beta"):
        if channel not in wanted:
            continue
        if channel not in found:
            warn(f"no non-revoked {channel} release found upstream")
            continue
        candidates.append(candidate_from_release(gh, found[channel], channel, latest_beta))
    if "dev" in wanted:
        branch = gh.get(f"repos/{UPSTREAM}")["default_branch"]
        log(f"upstream default branch: {branch}")
        candidates.append(candidate_from_commit(gh, branch))
    return candidates


def main(argv: list[str]) -> int:
    args = parse_args(argv)
    envs = [e for e in re.split(r"[\s,]+", args.envs) if e]
    for env in envs:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", env):
            raise SystemExit(f"invalid env name: {env!r}")
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if not token:
        warn("no GITHUB_TOKEN set; unauthenticated API calls are limited to 60 per hour")
    gh = GitHub(token)

    failed = {} if args.force else failed_builds(gh, args.repo)
    matrix = []
    for cand in collect(gh, args):
        todo = list(envs) if args.force else missing_envs(gh, args.repo, cand["tag"], envs)
        for env in list(todo):
            url = failed.get(build_job_name(cand["channel"], env, cand["tag"]))
            if url:
                warn(f"{cand['tag']}/{env} failed to build before ({url}); not retried, use force to rebuild")
                todo.remove(env)
        state = f"build {', '.join(todo)}" if todo else "nothing to build"
        log(f"{cand['channel']:5} {cand['tag']} ({cand['sha'][:7]}): {state}")
        matrix.extend({**cand, "env": env} for env in todo)

    print(json.dumps({"include": matrix}, indent=2))
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as fh:
            fh.write(f"matrix={json.dumps({'include': matrix})}\n")
            fh.write(f"count={len(matrix)}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
