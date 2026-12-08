#!/usr/bin/env bash
# -*- coding: utf-8 -*-
# verify_ci_green.sh — fail unless the CI workflow passed for a commit.
#
# Usage: scripts/verify_ci_green.sh <commit-sha>
#
# Used by .github/workflows/release.yml before anything is built, so a tag
# pushed on a commit whose CI is red (or never ran) cannot publish a release.
# Fails CLOSED: no run found, a run that is not "success", a timeout, or an
# API error all exit non-zero.
#
# Environment (all optional):
#   GH_REPO                 owner/repo (default: GITHUB_REPOSITORY, else the
#                           repo gh resolves from the current directory)
#   CPSM_CI_WORKFLOW        workflow file name (default: ci.yml)
#   CPSM_CI_TIMEOUT         seconds to wait for a run to finish (default 1800)
#   CPSM_CI_NO_RUN_GRACE    seconds to wait for a run to APPEAR (default 300);
#                           covers a tag pushed together with its commit,
#                           before GitHub has created the CI run
#   CPSM_CI_POLL            seconds between polls (default 30)
#
# Requires gh (preinstalled on GitHub runners) with GH_TOKEN set, and the
# workflow permission "actions: read".
set -euo pipefail

sha="${1:-}"
if [[ ! "$sha" =~ ^[0-9a-f]{40}$ ]]; then
  echo "verify-ci: expected a full 40-hex commit SHA, got '${sha}'" >&2
  exit 2
fi

workflow="${CPSM_CI_WORKFLOW:-ci.yml}"
timeout="${CPSM_CI_TIMEOUT:-1800}"
grace="${CPSM_CI_NO_RUN_GRACE:-300}"
poll="${CPSM_CI_POLL:-30}"
repo="${GH_REPO:-${GITHUB_REPOSITORY:-}}"
repo_path="repos/{owner}/{repo}"
[[ -n "$repo" ]] && repo_path="repos/${repo}"

start=$(date +%s)
while true; do
  elapsed=$(( $(date +%s) - start ))
  # Newest run first. Only push events: that is the run for the commit as it
  # landed on a branch, not a PR merge-preview of something else.
  if ! line=$(gh api "${repo_path}/actions/workflows/${workflow}/runs?head_sha=${sha}&event=push&per_page=20" \
      -q '.workflow_runs | sort_by(.created_at) | reverse | .[0] // empty
          | "\(.id) \(.status) \(.conclusion // "none")"'); then
    echo "verify-ci: GitHub API query failed" >&2
    exit 1
  fi

  if [[ -z "$line" ]]; then
    if (( elapsed >= grace )); then
      echo "verify-ci: no ${workflow} push run found for ${sha} after ${elapsed}s" >&2
      exit 1
    fi
    echo "verify-ci: no ${workflow} run for ${sha} yet (${elapsed}s); waiting"
  else
    read -r run_id status conclusion <<<"$line"
    if [[ "$status" == "completed" ]]; then
      if [[ "$conclusion" == "success" ]]; then
        echo "verify-ci: ${workflow} run ${run_id} for ${sha} succeeded"
        exit 0
      fi
      echo "verify-ci: ${workflow} run ${run_id} for ${sha} concluded '${conclusion}'" >&2
      exit 1
    fi
    if (( elapsed >= timeout )); then
      echo "verify-ci: ${workflow} run ${run_id} still '${status}' after ${elapsed}s" >&2
      exit 1
    fi
    echo "verify-ci: run ${run_id} is '${status}' (${elapsed}s); waiting"
  fi
  sleep "$poll"
done
