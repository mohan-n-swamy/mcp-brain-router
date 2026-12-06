#!/usr/bin/env bash
# MSEE-128 guard: Code Workshop is Annapurna-only as of 6 Dec 2026. The Mac vault paths are retired, so no
# tracked file may name them. Fails (exit 1, files listed) on a hit; exits 0 when clean; 2 when it cannot run.
# Usage: scripts/code-workshop-paths.sh [repo-dir]   (default: the repo holding this script)
# The search string is built in parts so this file, and its test, never match themselves.
# Historical logs are left alone: projects/**/memory/* and history.jsonl.
set -u
repo=${1:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}
name="code"" ""workshop"
re="(~/|\\\$HOME/|\\\$\\{HOME\\}/|/Users/[^/[:space:]]+/|home\\(\\) */ *\")${name}"
hits=$(git -C "$repo" grep -n -I -E -e "$re" -- . ':(exclude,glob)projects/**/memory/*' ':(exclude)history.jsonl'); rc=$?
if [ "$rc" -eq 0 ]; then
  echo "FAIL: retired Mac Code Workshop path in tracked files (use \$CODE_WORKSHOP or \$HOME/work/code-workshop):" >&2
  printf '%s\n' "$hits" | cut -c1-200 >&2
  exit 1
fi
[ "$rc" -eq 1 ] && { echo "ok: no retired Code Workshop paths"; exit 0; }
echo "error: git grep failed (rc=$rc) in $repo" >&2; exit 2
