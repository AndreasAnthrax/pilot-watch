#!/usr/bin/env bash
# PILOT Watch — one cadence cycle. YOU control when this runs.
#
# Runs exactly ONE pass: poll all enabled watches (--poll-once), then ingest any new change
# artifacts into the watchtower approval queue (--ingest). It does NOT loop, schedule, or
# self-install — there is no daemon/cron/LaunchAgent here. You invoke it: by hand, from a
# scheduler YOU own (your own crontab / launchd plist), or however you like.
#
#   bash ~/.openclaw/workspace/pilot/watch/cadence.sh
#
# To run it on a cadence you control, add ONE line to YOUR crontab (crontab -e), e.g. hourly:
#   0 * * * * /bin/bash $HOME/.openclaw/workspace/pilot/watch/cadence.sh >> $HOME/.openclaw/workspace/pilot/watch/logs/cadence.out 2>&1
# (PILOT will not add that line for you — installing autostart is your decision.)
#
# After a cycle, review what queued:  python watchtower.py --list-queue
# Approve/reject:                      python watchtower.py --approve <id> | --reject <id>
# Post approved (gated):               python watchtower.py --post-approved --send
set -euo pipefail

DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="$HOME/.openclaw/mcp/camofox_shim/.venv/bin/python"
TS="$(date '+%Y-%m-%d %H:%M:%S')"

echo "=== PILOT Watch cadence cycle @ $TS ==="
echo "--- poll-once (detect changes -> review-only artifacts) ---"
"$PY" "$DIR/pilot_watch.py" --poll-once
echo "--- watchtower --ingest (score/dedupe/memory -> approval queue) ---"
"$PY" "$DIR/watchtower.py" --ingest
echo "=== cycle done. Review: python $DIR/watchtower.py --list-queue ==="
