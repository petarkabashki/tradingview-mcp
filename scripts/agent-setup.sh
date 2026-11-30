#!/usr/bin/env bash
# Make this repo's skills and MCP server available to the coding agents installed here.
# `status` only reads. The other commands change your own agent configuration.
set -euo pipefail

repo=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd -P)
port=${TV_CDP_PORT:-9223}
harnesses=(claude codex grok)

usage() {
  cat <<'HELP'
Usage: scripts/agent-setup.sh <command>

  status          Show what each agent can see; changes nothing (default)
  skills          Link the skills for Claude Code inside this repo (.claude/skills)
  skills --user   Link the skills for every project (~/.agents/skills, ~/.claude/skills)
  mcp             Register the tradingview MCP server with each installed agent

Codex and Grok already find the skills inside this repo through .agents/skills.
Grok loads them only in a trusted folder (/hooks-trust, or start with --trust).
Nothing existing is overwritten. TV_CDP_PORT sets the port for `mcp` (default 9223).
HELP
}

# The state of one link: ok, missing, or other (something else has that name).
state() {
  if [ -e "$1" ] && [ "$(cd "$1" 2>/dev/null && pwd -P)" = "$2" ]; then echo ok
  elif [ -e "$1" ] || [ -L "$1" ]; then echo other
  else echo missing
  fi
}

each_skill() { # each_skill FUNCTION TARGET_DIR
  local source
  for source in "$repo"/skills/*/; do
    source=${source%/}
    if [ -f "$source/SKILL.md" ]; then "$1" "$2/${source##*/}" "$source"; fi
  done
}

link_one() {
  case $(state "$1" "$2") in
    ok) echo "ok       $1" ;;
    other) echo "skipped  $1 (already exists and is not this skill)" ;;
    missing) mkdir -p "$(dirname "$1")" && ln -s "$2" "$1" && echo "linked   $1" ;;
  esac
}

report_one() { printf '%-8s %s\n' "$(state "$1" "$2")" "$1"; }

# The server's name starts its line; this repo's own path also contains the word.
registered() {
  local listed
  listed=$("$1" mcp list 2>/dev/null) || return 1
  grep -qE '^[[:space:]]*tradingview([[:space:]:]|$)' <<<"$listed"
}

register() {
  local server="$repo/src/server.js"
  case $1 in
    claude) claude mcp add tradingview --scope user -e "TV_CDP_PORT=$port" -- node "$server" ;;
    codex) codex mcp add tradingview --env "TV_CDP_PORT=$port" -- node "$server" ;;
    grok) grok mcp add tradingview --scope user -e "TV_CDP_PORT=$port" -- node "$server" ;;
  esac
}

case ${1:-status} in
  status)
    for dir in "$repo/.agents/skills" "$repo/.claude/skills" "$HOME/.agents/skills" "$HOME/.claude/skills"; do
      echo "Skills in $dir"
      each_skill report_one "$dir" | sed 's/^/  /'
    done
    echo "MCP server 'tradingview'"
    for tool in "${harnesses[@]}"; do
      if ! command -v "$tool" >/dev/null; then echo "  $tool: not installed"
      elif registered "$tool"; then echo "  $tool: registered"
      else echo "  $tool: not registered"
      fi
    done
    ;;
  skills)
    case ${2:-} in
      "") each_skill link_one "$repo/.claude/skills" ;;
      --user) each_skill link_one "$HOME/.agents/skills"; each_skill link_one "$HOME/.claude/skills" ;;
      *) usage >&2; exit 2 ;;
    esac
    ;;
  mcp)
    for tool in "${harnesses[@]}"; do
      command -v "$tool" >/dev/null || continue
      if registered "$tool"; then echo "$tool: already registered, left alone"
      else echo "$tool: registering" && register "$tool"
      fi
    done
    ;;
  help | -h | --help) usage ;;
  *) usage >&2; exit 2 ;;
esac
