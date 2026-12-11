#!/usr/bin/env bash
# Fires the daily Discord summary by dispatching .github/workflows/discord-summary.yml.
#
# This exists because GitHub's own `schedule` trigger cannot be relied on for a time
# anyone reads off a clock: that workflow's 01:47 UTC event drifted from ~1h late in
# August 2026 to 15h21m on 11 Dec, and a delay past 24h makes GitHub drop a slot,
# which silently loses a day of activity (2 Dec 2026 was never posted). A dispatch
# starts within seconds, so the time this runs is the time the summary goes out.
#
# Installed in this machine's crontab:
#   0 10 * * *  /home/pavelg/unicity/briefing/scripts/trigger_daily_summary.sh
#
# Pass a day as $1 (YYYY-MM-DD, UTC) to post that day instead of yesterday, e.g. to
# fill a gap after the machine was down. Every call appends to $LOG; cron discards
# output, so that file is the only record of whether the trigger fired.
#
# The day is always sent, never left for the workflow to infer. The script that posts
# falls back to "yesterday" at run time, which is the behaviour that lost 2 Dec 2026:
# a job re-run from the Actions UI after UTC midnight would recompute it and report a
# different day. Pinning it here means the run reports the day its trigger meant, no
# matter when it is retried.
set -uo pipefail

REPO=${BRIEFING_REPO:-unicitynetwork/briefing}
GH=${GH_BIN:-/usr/bin/gh}
LOG=${BRIEFING_TRIGGER_LOG:-$HOME/.local/state/briefing-trigger.log}
DAY=${1:-$(date -u -d yesterday +%F)}

if [[ ! $DAY =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]]; then
  echo "trigger_daily_summary: date must be YYYY-MM-DD, got '$DAY'" >&2
  exit 2
fi
args=(workflow run discord-summary.yml --repo "$REPO" -f "date=$DAY")

mkdir -p "$(dirname "$LOG")"
if out=$("$GH" "${args[@]}" 2>&1); then
  printf '%s  dispatched date=%s  %s\n' "$(date -Is)" "$DAY" "${out//$'\n'/ | }" >>"$LOG"
else
  rc=$?
  printf '%s  FAILED rc=%s date=%s  %s\n' "$(date -Is)" "$rc" "$DAY" "${out//$'\n'/ | }" >>"$LOG"
  exit "$rc"
fi
