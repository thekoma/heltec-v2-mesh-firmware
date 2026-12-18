#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
#
# Apply the repository settings this project relies on, through the GitHub
# API. Idempotent: run it again after changing anything here.
#
#   scripts/configure-repo.sh owner/name [runner]
#
# runner: ubuntu-latest (default) or an ARC runner scale set name.
#
# Needs gh authenticated as a repository admin. Settings that the API cannot
# change are listed in the README checklist.

set -euo pipefail

REPO=${1:?usage: $0 owner/name [runner]}
RUNNER=${2:-ubuntu-latest}
failed=0

step() {
	local what=$1; shift
	if out=$("$@" 2>&1); then
		echo "ok      $what"
	else
		echo "FAILED  $what: $out" >&2
		failed=1
	fi
}

# shellcheck disable=SC2329 # called through step()
api() { gh api --silent -H "X-GitHub-Api-Version: 2022-11-28" "$@"; }

# Repository features this project does not use.
step "disable wiki and projects, delete merged branches" \
	api -X PATCH "repos/$REPO" -F has_wiki=false -F has_projects=false -F delete_branch_on_merge=true

# Actions: only GitHub-owned actions, pinned to a full commit SHA. Every action
# in .github/workflows is under actions/*, so no other pattern is needed.
step "allow only GitHub-owned actions, require SHA pinning" \
	api -X PUT "repos/$REPO/actions/permissions" -F enabled=true -f allowed_actions=selected -F sha_pinning_required=true
step "selected actions: github_owned only" \
	api -X PUT "repos/$REPO/actions/permissions/selected-actions" \
	--input - <<<'{"github_owned_allowed":true,"verified_allowed":false,"patterns_allowed":[]}'

# GITHUB_TOKEN is read-only unless a job asks for more, and cannot approve PRs.
step "default workflow token read-only, no PR approvals" \
	api -X PUT "repos/$REPO/actions/permissions/workflow" \
	-f default_workflow_permissions=read -F can_approve_pull_request_reviews=false

# Every workflow run from a fork by someone outside the repo waits for approval.
step "approval required for all external contributors" \
	api -X PUT "repos/$REPO/actions/permissions/fork-pr-contributor-approval" \
	-f approval_policy=all_external_contributors

# Security features.
step "vulnerability alerts" api -X PUT "repos/$REPO/vulnerability-alerts"
step "Dependabot security updates" api -X PUT "repos/$REPO/automated-security-fixes"
step "private vulnerability reporting" api -X PUT "repos/$REPO/private-vulnerability-reporting"

# Rulesets: main cannot be force-pushed or deleted; release tags (v*) cannot be
# moved or deleted. dev-* tags stay deletable for the retention cleanup.
# Repository admins (role id 5) can bypass, to repair a broken release by hand.
# shellcheck disable=SC2329 # called through step()
ruleset() {
	local name=$1 body=$2 id
	id=$(gh api "repos/$REPO/rulesets" --jq ".[] | select(.name == \"$name\") | .id")
	if [[ -n $id ]]; then
		api -X PUT "repos/$REPO/rulesets/$id" --input - <<<"$body"
	else
		api -X POST "repos/$REPO/rulesets" --input - <<<"$body"
	fi
}
step "ruleset: protect main" ruleset "protect main" '{
  "name": "protect main", "target": "branch", "enforcement": "active",
  "bypass_actors": [{"actor_id": 5, "actor_type": "RepositoryRole", "bypass_mode": "always"}],
  "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
  "rules": [{"type": "deletion"}, {"type": "non_fast_forward"}]
}'
step "ruleset: protect release tags" ruleset "protect release tags" '{
  "name": "protect release tags", "target": "tag", "enforcement": "active",
  "bypass_actors": [{"actor_id": 5, "actor_type": "RepositoryRole", "bypass_mode": "always"}],
  "conditions": {"ref_name": {"include": ["refs/tags/v*"], "exclude": []}},
  "rules": [{"type": "deletion"}, {"type": "non_fast_forward"}, {"type": "update"}]
}'

# The runner label for the build job.
step "variable BUILD_RUNNER=$RUNNER" gh variable set BUILD_RUNNER --repo "$REPO" --body "$RUNNER"

exit "$failed"
