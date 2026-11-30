#!/usr/bin/env bash
# One entry point for the Trading 212 and TradingView helpers. `scripts/t212.sh help`.
set -euo pipefail

repo="$(cd "$(dirname "$(readlink -f "$0")")/.." && pwd)"
export T212_INGEST="${T212_INGEST:-$(dirname "$repo")/ingest}"
export TV_CDP_PORT="${TV_CDP_PORT:-9223}"

tool() { exec uv run --quiet --frozen --project "$repo/portfolio" "$@"; }
t212() { tool t212-tv "$@"; }
run() { uv run --quiet --frozen --project "$repo/portfolio" t212-tv "$@"; }
tv() { exec node "$repo/src/cli/index.js" "$@"; }

usage() {
  cat <<'HELP'
Usage: scripts/t212.sh <command> [options]

TradingView
  open                      Start TradingView with the debug port (never closes it)
  update                    Rebuild the plan, then sync watchlists, layout, lines and alerts
  sync                      Sync watchlists, layout and entry lines from the plan
  page [next|prev|N]        Page the layout (--feed boats|perp for out-of-hours)
  verify                    Compare TradingView with the plan; writes nothing
  alerts [--apply] [--prune] [--rearm]
                            Price alerts on pending orders (dry run without --apply)
  tv ...                    Any raw `tv` command, such as `tv watchlist list`

Trading 212 data (read-only)
  keys add NAME --account "STOCKS ISA"     Save an API key (asks for it)
  keys check                Test the saved keys
  refresh                   Fetch orders and positions through the API
  import [FILE]             Import a web snapshot (stdin by default)
  show                      Print the stored orders and positions
  monitor [--watch SECONDS] Distance to each order, and P&L
  history sync|import|summary|trades|export
  pnl                       Unrealized profit and loss per asset

Orders: run these yourself, in your own terminal. --env demo|live is required.
  order list
  order buy|sell TICKER QUANTITY PRICE --validity day|gtc
  order move ID PRICE [--quantity N]
  order cancel ID

Environment: T212_INGEST (data folder), TV_CDP_PORT (default 9223).
HELP
}

command="${1:-help}"
[[ $# -gt 0 ]] && shift
case "$command" in
  help | -h | --help) usage ;;
  open) exec "$repo/scripts/tv-open.sh" "$@" ;;
  update)
    run plan
    run sync
    run alerts "$@"
    ;;
  sync | page | verify | alerts | keys | history | monitor | pnl | plan | feed) t212 "$command" "$@" ;;
  refresh) t212 live pull "$@" ;;
  import) t212 live import "${@:--}" ;;
  show) t212 live show "$@" ;;
  order) tool t212-order "$@" ;;
  tv) tv "$@" ;;
  *)
    echo "Unknown command: $command" >&2
    usage >&2
    exit 2
    ;;
esac
