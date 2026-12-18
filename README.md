# heltec-v2-mesh-firmware

Unofficial builds of the [Meshtastic firmware](https://github.com/meshtastic/firmware)
for the **Heltec WiFi LoRa 32 V2** (PlatformIO envs `heltec-v2_1` and `heltec-v2_0`),
published as [GitHub Releases](../../releases).

> **Unofficial, not affiliated with or endorsed by Meshtastic LLC.** Meshtastic is a
> registered trademark of Meshtastic LLC. This repository only compiles unmodified
> upstream source. Please report firmware bugs upstream only if you can reproduce them
> on supported hardware; anything specific to these builds belongs here.

## Why

Upstream still carries the Heltec V2 variants, but marks them
`custom_meshtastic_actively_supported = false` and `board_level = extra`, so its CI
no longer builds them and its releases have no Heltec V2 binaries. This repository
builds them from the same commits, with the same toolchain that upstream CI uses, and
publishes them per channel:

| Channel | Source | Release tag | Marked as |
| --- | --- | --- | --- |
| Beta | newest upstream release titled "Beta", not revoked | upstream tag, e.g. `v2.7.26.54e0d8d` | latest |
| Alpha | newest upstream release titled "Alpha", not revoked | upstream tag, e.g. `v2.8.3.65961e2` | pre-release |
| dev | HEAD of upstream's default branch | `dev-<YYYYMMDD>-<shortsha>` (commit date) | pre-release, last 5 kept |

Nobody upstream tests these builds on hardware. Flash them at your own risk.

## Which file, and how to flash

The two envs differ only in the battery sense pin: `heltec-v2_1` for boards labelled
V2.1 (GPIO37), `heltec-v2_0` for the original V2 (GPIO13).

Each release lists, per env:

- `firmware-<env>-<version>.factory.bin`: **first install**. `device-install.sh` erases
  the flash, writes it, then writes `littlefs-<env>-<version>.bin` and the OTA loader
  `mt-esp32-ota.bin` at the offsets in `firmware-<env>-<version>.mt.json`.
- `firmware-<env>-<version>.bin`: **update**, keeps settings. `device-update.sh` writes
  it at the app offset (0x10000).
- `SHA256SUMS-<env>.txt`, the `.elf` (for decoding crash backtraces) and the
  `device-*.sh` / `.bat` scripts from the same upstream commit.

You need Python with `esptool` (`pip install esptool`) and `jq`. Put the files of one
env, the scripts and `mt-esp32-ota.bin` in one directory:

```sh
sha256sum -c SHA256SUMS-heltec-v2_1.txt
./device-install.sh -p /dev/ttyUSB0 -f firmware-heltec-v2_1-<version>.factory.bin   # first install
./device-update.sh  -p /dev/ttyUSB0 -f firmware-heltec-v2_1-<version>.bin           # update
```

On Windows, use the `.bat` scripts with `-p COM3`.

## How the pipeline works

One workflow, [`.github/workflows/build.yml`](.github/workflows/build.yml), runs
daily and on demand (`workflow_dispatch`, with optional `ref`, `channel`, `envs` and
`force`).

1. **plan** (GitHub-hosted) runs [`scripts/plan.py`](scripts/plan.py). It finds the
   newest non-revoked Alpha and Beta and the default branch HEAD through the GitHub
   API, cross-checks the channels with `api.meshtastic.org`, and builds a matrix of
   `{channel, ref, sha, tag, env}` for every env whose release here is missing or
   incomplete. A build whose compile step already failed at the same tag is not
   retried until upstream moves on (or the run uses `force`). An empty matrix ends
   the run.
2. **build** (`runs-on: ${{ vars.BUILD_RUNNER }}`: GitHub-hosted `ubuntu-latest` by
   default, or a self-hosted ARC runner scale set, see [docs/arc.md](docs/arc.md)) checks out
   `meshtastic/firmware` at the exact SHA with submodules, and skips with a warning
   if the env does not exist in that ref. It then reads that ref's own CI with
   [`scripts/resolve_toolchain.py`](scripts/resolve_toolchain.py). Upstream builds
   ESP32 targets in the `meshtastic/gh-action-firmware` container, so the script
   takes the Python version, apt packages, pip requirements (pioarduino) and
   constraints from that action's Containerfile, at the ref that the workflow names.
   Older refs fall back to `.github/actions/setup-base`.
   [`scripts/build.sh`](scripts/build.sh) then runs upstream's `bin/build-esp32.sh`
   (or `pio run` if a ref lacks it), adds the unified OTA loader to the manifest as
   upstream does, and writes the checksums. The output goes to a workflow artifact
   that expires after one day.
3. **release** (GitHub-hosted, the only job with `contents: write`) runs
   [`scripts/release.py`](scripts/release.py). It creates a draft release per tag,
   uploads every env, writes the notes (upstream links, exact commit, GPL source
   links, which file to use), publishes the release, and deletes dev releases beyond
   the newest five.

All scripts run locally too:

```sh
GITHUB_TOKEN=$(gh auth token) scripts/plan.py --repo <owner>/heltec-v2-mesh-firmware
scripts/resolve_toolchain.py path/to/firmware esp32 /tmp/toolchain
scripts/build.sh build path/to/firmware heltec-v2_1 dist <ota-url from the resolver>
```

### Repository variables

| Variable | Default | Purpose |
| --- | --- | --- |
| `BUILD_RUNNER` | `ubuntu-latest` | runner for the build job: `ubuntu-latest`, or an ARC runner scale set name |
| `BUILD_ENVS` | `heltec-v2_1 heltec-v2_0` | envs to build on schedule |
| `BUILD_MAX_PARALLEL` | `2` | parallel build jobs; on ARC, keep at or below the scale set's `maxRunners` |
| `INSTALL_APT_PACKAGES` | `true` | set `false` to skip apt on a hardened ARC runner (see [docs/arc.md](docs/arc.md#hardening)) |

## Security

The repository is public. The build runs on GitHub-hosted runners by default, which
are free for public repositories and keep upstream code off your own machines. The
rules below also hold if you move the build to self-hosted runners:

- The build workflow has no `pull_request`, `pull_request_target`, `issue_comment` or
  `workflow_run` trigger. The lint workflow, which does run on pull requests, uses
  `ubuntu-latest` only.
- The workflow token is `contents: read`; only the release job, on a GitHub-hosted
  runner, gets `contents: write`. No PATs, no other secrets.
- Every action is pinned to a commit SHA, with its version in a comment, and
  Dependabot updates them.
- `workflow_dispatch` runs the workflow file of whichever branch it is started
  from, so anyone with write access can run their own code on the build runner.
  On self-hosted runners, which cannot be restricted to a branch, give write access
  only to people you would give a shell on the runner.
- The release job treats the build output as untrusted: it uploads only plain
  files named in the checksum files, from the artifact's own directory.
- If you use ARC: a scale set that serves this repository only, in its own namespace,
  with no Kubernetes permissions and a NetworkPolicy that allows the internet but not
  the cluster or the LAN. See [docs/arc.md](docs/arc.md).

### Settings checklist

[`scripts/configure-repo.sh`](scripts/configure-repo.sh) applies these through the API:

- [x] Workflow token read-only by default; workflows cannot approve pull requests
- [x] Approval required for workflow runs from forks of all external contributors
- [x] Only GitHub-owned actions allowed, pinned to a full SHA
- [x] Rulesets: `main` cannot be force-pushed or deleted; `v*` tags cannot be moved or deleted
- [x] Vulnerability alerts, Dependabot security updates, private vulnerability reporting
- [x] Wiki and projects off; `BUILD_RUNNER` variable set

Set by hand (no API, or outside GitHub):

- [ ] Only if you build on ARC: install the runner scale set as described in
      [docs/arc.md](docs/arc.md), check that its runner shows up under
      *Settings → Actions → Runners*, and give the GitHub App behind ARC access to
      this repository
- [ ] *Settings → Actions → General → Artifact and log retention*: lower it (e.g. 7
      days) if you like; the build artifacts already expire after one day
- [ ] Leave *immutable releases* off: when a release misses an env, a later run
      completes it by uploading to the existing release

## License

The scripts and workflows in this repository are licensed under the
[GNU General Public License v3.0](LICENSE), like the Meshtastic firmware. The firmware
binaries in the releases are built from upstream source under GPL-3.0; each release
links the exact source commit.
