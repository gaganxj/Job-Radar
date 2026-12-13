#!/bin/zsh
# Weekly job-radar run for macOS. Called by launchd (see README).
# Reads the API key from the macOS Keychain, so the key never lives in a file
# and is only visible to this one run, not to the rest of the Mac.

cd "$(dirname "$0")" || exit 1
mkdir -p logs

KEY="$(security find-generic-password -s job-radar-anthropic -w 2>/dev/null)"
if [[ -z "$KEY" ]]; then
  osascript -e 'display notification "API key not found in Keychain" with title "Job Radar failed"'
  exit 1
fi

echo "=== $(date) ===" >> logs/run.log
if ANTHROPIC_API_KEY="$KEY" .venv/bin/python job_radar.py >> logs/run.log 2>&1; then
  latest="$(ls -t digests/*.md 2>/dev/null | head -1)"
  osascript -e 'display notification "This week'\''s digest is ready" with title "Job Radar"'
  [[ -n "$latest" ]] && open -e "$latest"
else
  osascript -e 'display notification "Run failed. Check logs/run.log" with title "Job Radar failed"'
  exit 1
fi
