#!/usr/bin/env bash
# What the claude-review-sweep.yml workflow runs: cleans up after Claude review runs the runner lost mid-job.
#
#   review-sweep-run.sh sweep
#
# A lost run is a completed claude-review.yml run whose PR comment still shows that run's own working
# placeholder: the job died with its runner, so neither the post step nor the failure notice ran, the
# PR shows "Analyzing Pull Request..." forever and the commit status stays pending (confirmed live:
# about 20 runs in Sept-Nov 2026, several at once each time a runner restarted). For each one this
# replaces the placeholder with an error notice (the quoted previous review and the markers stay),
# turns the pending commit status into a warning, re-dispatches the review once per PR head SHA while
# the PR is open, and reports everything in one Telegram message.
#
# Env: GITEA_TOKEN, GITEA_HOST, GITHUB_REPOSITORY (where claude-review.yml lives), GITHUB_RUN_ID,
# SWEEP_LOOKBACK_HOURS (default 6), SWEEP_DRY_RUN (true: report only, change nothing),
# SWEEP_DISPATCH_REF (default master: only runs of this branch are re-dispatched, on it),
# REVIEW_BOT_LOGIN (required: the account behind PAT_GITEA_TOKEN that posts the review comments; others' comments are ignored),
# TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID (optional).

set -euo pipefail

# shellcheck source=review-run.sh
source "$(dirname "${BASH_SOURCE[0]}")/review-run.sh"

REVIEW_WORKFLOW="claude-review.yml"
WORKFLOW_REPO="${GITHUB_REPOSITORY:-ONLYOFFICE/ga-common}"
SWEEP_CONTACT="@evgeniy-antonyuk"

# Prints a JSON array of the review workflow's runs created in the lookback window, newest first.
list_recent_review_runs() {
  local cutoff page=1 lines="" batch count
  cutoff=$(date -u -d "-${SWEEP_LOOKBACK_HOURS:-6} hours" +%Y-%m-%dT%H:%M:%SZ)
  while [ "$page" -le 40 ]; do
    batch=$(gitea_api "$WORKFLOW_REPO/actions/runs?limit=50&page=$page") || return 1
    # One run per line, joined on stdin at the end: passing the whole list back in as an argument broke
    # past ~500 runs (Linux caps one argument at 128 KiB), and the error was swallowed (confirmed live).
    lines+=$(jq -c --arg wf "$REVIEW_WORKFLOW" --arg cutoff "$cutoff" '
      .workflow_runs[]?
        | select((.path // "") | split("@")[0] | . == $wf or endswith("/" + $wf))
        | select((.created_at // "") >= $cutoff)
        | {id, path, display_title, status, conclusion, created_at}' <<< "$batch") || return 1
    lines+=$'\n'
    count=$(jq '.workflow_runs | length' <<< "$batch") || return 1
    # The listing is newest first: stop at a short page or one that already reaches past the window.
    [ "$count" -ge 50 ] || break
    jq -e --arg cutoff "$cutoff" '[.workflow_runs[].created_at] | min >= $cutoff' <<< "$batch" > /dev/null || break
    page=$((page + 1))
  done
  jq -cs '.' <<< "$lines"
}

# From the runs, one line per PR with no queued or running review: {pr_url, runs: [{id, path}]}.
# A PR with a live run is left alone, that run owns the comment.
pick_finished_review_prs() {
  jq -c '[.[] | select((.display_title // "") | startswith("Review • "))
          | . + {pr_url: (.display_title | ltrimstr("Review • "))}]
         | group_by(.pr_url)
         | map(select(all(.status == "completed")) | {pr_url: .[0].pr_url, runs: map({id, path})})[]' <<< "$1"
}

# Rewrites a lost run's placeholder comment body (stdin) into the error notice. Arguments: run URL, next-step text, retried marker or "".
# Everything after the placeholder line (the quoted previous review, the markers) is kept; every retried marker is replaced by the given one.
render_interrupted_body() {
  python3 -c 'import sys
run_url, next_step, retried, placeholder = sys.argv[1:5]
lines = sys.stdin.buffer.read().decode("utf-8", "replace").split("\n")
cut = next(i for i, line in enumerate(lines) if placeholder in line)
rest = [line for line in lines[cut + 1:] if not line.startswith("<!-- Claude-Review-Retried:")]
head = ("**Review error** — the review was interrupted: the CI runner lost the job before it finished, so no result was posted. "
        "See the [workflow run](%s) for details." % run_url)
if next_step:
    head += "\n\n" + next_step
body = head + "\n".join([""] + rest).rstrip("\n")
if retried:
    body += "\n" + retried
sys.stdout.buffer.write(body.encode("utf-8"))' "$@" "$WORKING_PLACEHOLDER_TEXT"
}

# Turns the PR head's "Claude Code Review" status into a warning, but only while it is the lost run's own pending one.
fix_pending_status() {
  local repo_path="$1" sha="$2" run_id="$3" run_url="$4" latest
  latest=$(gitea_api "$repo_path/commits/$sha/statuses?limit=50" 2>/dev/null \
    | jq -c '[.[]? | select(.context == "Claude Code Review")] | max_by(.id) // empty' 2>/dev/null || true)
  [ -n "$latest" ] || return 1
  jq -e --arg tail "/actions/runs/$run_id" '(.status // .state) == "pending" and ((.target_url // "") | endswith($tail))' <<< "$latest" > /dev/null || return 1
  gitea_api_json "$repo_path/statuses/$sha" -X POST \
    -d "$(jq -n --arg url "$run_url" '{state:"warning",context:"Claude Code Review",description:"/ Review interrupted",target_url:$url}')" > /dev/null
}

# Sends one Telegram message to every chat in TELEGRAM_CHAT_ID; a copy of the alert loop in the workflows, keep them identical.
send_telegram() {
  local TEXT="$1"
  if [ -z "${TELEGRAM_BOT_TOKEN:-}" ] || [ -z "${TELEGRAM_CHAT_ID:-}" ]; then
    echo "::warning::TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is unset - alert not sent"; return 0
  fi
  # TELEGRAM_CHAT_ID may hold several chat IDs separated by commas; blanks and repeats are skipped
  local SENT_COUNT=0 SEEN_IDS="," CHAT_ID
  local -a CHAT_IDS
  IFS=',' read -ra CHAT_IDS <<< "$TELEGRAM_CHAT_ID"
  for CHAT_ID in "${CHAT_IDS[@]}"; do
    CHAT_ID="${CHAT_ID//[[:space:]]/}"
    [ -n "$CHAT_ID" ] || continue
    case "$SEEN_IDS" in *",$CHAT_ID,"*) continue ;; esac
    SEEN_IDS+="$CHAT_ID,"
    if curl -sS --fail --max-time 20 --retry 2 -o /dev/null -X POST \
      "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
      -H "Content-Type: application/json" \
      -d "$(jq -n --arg id "$CHAT_ID" --arg text "$TEXT" \
            '{chat_id:$id,text:$text,disable_web_page_preview:true}')"; then
      SENT_COUNT=$((SENT_COUNT + 1))
    else
      echo "::warning::Telegram alert was not delivered to chat $CHAT_ID"
    fi
  done
  if [ "$SENT_COUNT" -gt 0 ]; then echo "Failure alert sent"; else echo "::warning::Telegram alert was not delivered to any chat"; fi
}

# Handles one PR (JSON from pick_finished_review_prs); prints one report line when its comment shows a lost run, nothing otherwise.
handle_pr() {
  local entry="$1" pr_url org repo pr repo_path
  pr_url=$(jq -r '.pr_url' <<< "$entry")
  if [[ ! "$pr_url" =~ ^https?://[^/]+/([^/]+)/([^/]+)/pulls/([0-9]+)$ ]]; then
    echo "::warning::Cannot parse a PR URL from the run title '$pr_url' - skipped" >&2; return 0
  fi
  org="${BASH_REMATCH[1]}"; repo="${BASH_REMATCH[2]}"; pr="${BASH_REMATCH[3]}"
  repo_path="$org/$repo"

  local comments tracked comment_id body run_id run_ref run_url
  comments=$(fetch_all_comments "$repo_path/issues/$pr/comments") \
    || { echo "::warning::$repo_path!$pr: cannot read the comments - skipped" >&2; return 0; }
  tracked=$(jq -c '[.[] | select(.body | contains("<!-- Claude-Review:"))] | last // empty' <<< "$comments")
  [ -n "$tracked" ] || return 0
  body=$(jq -r '.body' <<< "$tracked")
  grep -qF "$WORKING_PLACEHOLDER_TEXT" <<< "$body" || return 0
  # Anyone who can comment could plant a placeholder and have the sweep start paid reviews again and again
  # (the Lambda lets only the PR author send /review for that reason): only the review account's own comment counts.
  local comment_author
  comment_author=$(jq -r '.user.login // empty' <<< "$tracked")
  if [ "${comment_author,,}" != "${REVIEW_BOT_LOGIN,,}" ]; then
    echo "$pr_url - placeholder comment #$(jq -r '.id' <<< "$tracked") was posted by ${comment_author:-unknown}, not by the review account - left alone"
    return 0
  fi
  # Lost only if the run that posted the placeholder has ended: every run of this PR in the window has, and an older one is out of reach.
  run_id=$(grep -oE "/$WORKFLOW_REPO/actions/runs/[0-9]+\)" <<< "$body" | head -1 | grep -oE '[0-9]+' || true)
  [ -n "$run_id" ] || return 0
  run_ref=$(jq -r --argjson id "$run_id" '.runs[] | select(.id == $id) | .path | split("@")[1] // "" | ltrimstr("refs/heads/")' <<< "$entry")
  [ -n "$run_ref" ] || return 0
  run_url="https://$GITEA_HOST/$WORKFLOW_REPO/actions/runs/$run_id"
  comment_id=$(jq -r '.id' <<< "$tracked")

  local pr_json pr_state head_sha retry=false next_step retried_marker="" action
  pr_json=$(gitea_api "$repo_path/pulls/$pr" 2>/dev/null) || pr_json="{}"
  pr_state=$(jq -r 'if .merged == true then "merged" else (.state // "unknown") end' <<< "$pr_json")
  head_sha=$(jq -r '.head.sha // empty' <<< "$pr_json")
  if [ "$pr_state" = "open" ] && [ -n "$head_sha" ] && [ "$run_ref" = "${SWEEP_DISPATCH_REF:-master}" ] \
     && ! grep -qF "${RETRIED_MARKER_PREFIX}${head_sha} -->" <<< "$body"; then
    retry=true
    retried_marker="${RETRIED_MARKER_PREFIX}${head_sha} -->"
    next_step="A new review run was started automatically."
    action="re-dispatched"
  else
    # Keep the marker the comment already has, or a run lost again on the same head would be retried once more.
    retried_marker=$(grep -E "^${RETRIED_MARKER_PREFIX}[a-f0-9]+ -->\$" <<< "$body" | tail -1 || true)
    if [ "$pr_state" = "open" ]; then
      next_step="To retry, comment \`/review\` (PR author only) or push a new commit. If it keeps failing, write to $SWEEP_CONTACT."
      action="comment fixed, not re-dispatched (already retried for this head, or not a ${SWEEP_DISPATCH_REF:-master} run)"
    else
      next_step=""
      action="comment fixed, PR is $pr_state"
    fi
  fi

  if [ "${SWEEP_DRY_RUN:-false}" = "true" ]; then
    echo "$pr_url - lost run $run_url - dry run, would be: $action"
    return 0
  fi

  # Comment first, dispatch last: the new run queues behind nothing and may post its own placeholder within seconds.
  local new_body
  new_body=$(render_interrupted_body "$run_url" "$next_step" "$retried_marker" <<< "$body")
  if ! gitea_api_json "$repo_path/issues/comments/$comment_id" -X PATCH -d "$(jq -n --arg body "$new_body" '{body:$body}')" > /dev/null; then
    echo "$pr_url - lost run $run_url - could not update comment #$comment_id"
    return 0
  fi
  if [ -n "$head_sha" ] && fix_pending_status "$repo_path" "$head_sha" "$run_id" "$run_url"; then
    action="$action, status set to warning"
  fi
  if $retry; then
    # force: the lost run had already passed every skip check, so the retry must not stop at one (e.g. a /review on a release branch).
    if ! gitea_api_json "$WORKFLOW_REPO/actions/workflows/$REVIEW_WORKFLOW/dispatches" -X POST \
         -d "$(jq -n --arg ref "$run_ref" --arg url "$pr_url" '{ref:$ref,inputs:{pr_url:$url,force:"true"}}')" > /dev/null; then
      action="comment fixed, re-dispatch FAILED"
    fi
  fi
  echo "$pr_url - lost run $run_url - $action"
}

sweep_main() {
  local runs report="" line entry
  if [ -z "${REVIEW_BOT_LOGIN:-}" ]; then
    echo "::error::REVIEW_BOT_LOGIN is unset - set the repository variable to the account that posts the review comments"
    return 1
  fi
  if ! runs=$(list_recent_review_runs) || ! jq -e 'type == "array"' <<< "$runs" > /dev/null; then
    echo "::error::Cannot list the $REVIEW_WORKFLOW runs"
    return 1
  fi
  echo "Review runs in the last ${SWEEP_LOOKBACK_HOURS:-6}h: $(jq 'length' <<< "$runs")"
  while IFS= read -r entry; do
    [ -n "$entry" ] || continue
    # One PR's error must not stop the sweep of the others.
    line=$(handle_pr "$entry") || { echo "::warning::Sweep of $(jq -r '.pr_url' <<< "$entry") failed"; continue; }
    [ -n "$line" ] || continue
    echo "$line"
    report+="$line"$'\n'
  done < <(pick_finished_review_prs "$runs")

  if [ -z "$report" ]; then
    echo "No lost review runs"
    return 0
  fi
  [ "${SWEEP_DRY_RUN:-false}" = "true" ] && return 0
  # Telegram refuses a message over 4096 characters, so the list is cut at a line boundary; the full one is in the job log above.
  local text shown_lines="" shown=0 total=0
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    total=$((total + 1))
    # Only a contiguous head of the list: once one line does not fit, the later ones are counted, not shown.
    if [ "$shown" -eq $((total - 1)) ] && [ $(( ${#shown_lines} + ${#line} )) -lt 3500 ]; then
      shown_lines+="$line"$'\n'
      shown=$((shown + 1))
    fi
  done <<< "$report"
  [ "$shown" -lt "$total" ] && shown_lines+="... and $((total - shown)) more, see the sweep log"$'\n'
  text=$(printf '%s\n%s' "⚠️ Claude Review: runs lost by the runner" "$shown_lines")
  [ -n "${GITHUB_RUN_ID:-}" ] && text=$(printf '%s\nSweep: https://%s/%s/actions/runs/%s' "$text" "$GITEA_HOST" "$WORKFLOW_REPO" "$GITHUB_RUN_ID")
  send_telegram "$text"
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
  case "${1:-}" in
    sweep) sweep_main ;;
    *) echo "usage: review-sweep-run.sh sweep" >&2; exit 2 ;;
  esac
fi
