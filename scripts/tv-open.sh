#!/usr/bin/env bash
# Open TradingView Desktop with a debug port, so `tv` and `t212-tv` can drive it.
# Never closes a running app. Port: $TV_CDP_PORT (default 9223, as Chrome often holds 9222).
# Anything on this machine can control the app through this port while it is open.
set -euo pipefail

port="${TV_CDP_PORT:-9223}"

answering() {
  curl -fsS --max-time 2 "http://127.0.0.1:$port/json/list" 2>/dev/null | grep -q 'tradingview\.com'
}

if answering; then
  echo "TradingView is already listening on port $port."
  exit 0
fi

app="${TV_APP:-}"
if [[ -z "$app" ]]; then
  for found in /snap/bin/tradingview "$(command -v tradingview || true)" /opt/TradingView/tradingview \
    "/Applications/TradingView.app/Contents/MacOS/TradingView"; do
    if [[ -n "$found" && -x "$found" ]]; then app="$found"; break; fi
  done
fi
[[ -n "$app" ]] || { echo "TradingView not found. Set TV_APP to its executable." >&2; exit 1; }

if pgrep -x -i tradingview >/dev/null 2>&1; then
  echo "TradingView is running without port $port. Quit it yourself, then run this again." >&2
  exit 1
fi

log="${XDG_STATE_HOME:-$HOME/.local/state}/t212-tv"
mkdir -p "$log"
nohup "$app" --remote-debugging-port="$port" >"$log/tradingview.log" 2>&1 &

for _ in $(seq 1 30); do
  sleep 1
  if answering; then
    echo "TradingView is listening on port $port."
    exit 0
  fi
done
echo "Started, but port $port did not answer within 30s. See $log/tradingview.log." >&2
exit 1
