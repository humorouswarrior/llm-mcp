#!/usr/bin/env bash
# preflight.sh — run before deploying or upgrading llm-mcp. The server runs the other projects' code (codeguide,
# docchat, qbuild, git-ai-commit) in its own process, so a broken edit to any of them is a broken deployment:
# this runs every project's tests that need no model, the MCP server's, the installer's, and `llm-mcp --check`.
#
#   deploy/preflight.sh          ~1 minute, no model needed
#   deploy/preflight.sh --full   also every test against the real model (needs `llm start`; ~15-20 minutes)
set -uo pipefail

HERE="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"
PROJECTS="$(dirname "$(dirname "$HERE")")"
full=0
[ "${1:-}" = "--full" ] && full=1

# project | test file | groups (no model) | groups (with the model, --full only)
SUITES=(
  "commit-writer|tests/test_git_ai_commit.py|Offline|WithServer"
  "query-builder|tests/test_qbuild.py|Offline|WithServer"
  "doc-chat|tests/test_docchat.py|Offline|WithServer"
  "codebase-guide|tests/test_codeguide.py|Offline|WithServer"
  "mcp-server|tests/test_mcp.py|Protocol LocalTools Concurrency HTTP Robustness Deploy Stage1|Interop WithModel"
  "mcp-server|tests/test_install.py||"
  "mcp-server|tests/test_security.py||"   # Redis group skips itself without Docker or LLM_MCP_TEST_REDIS_URL
)

failed=0
printf '%-16s %-26s %-8s %s\n' "project" "tests" "result" "time"
for s in "${SUITES[@]}"; do
  IFS='|' read -r proj file offline online <<<"$s"
  groups="$offline"
  [ "$full" = 1 ] && groups="$offline $online"
  t0=$(date +%s)
  # shellcheck disable=SC2086  # the groups are meant to split into arguments
  out="$(cd "$PROJECTS/$proj" && python3 "$file" $groups 2>&1)"
  rc=$?
  summary="$(grep -E '^(Ran [0-9]+ tests|OK|FAILED)' <<<"$out" | tr '\n' ' ')"
  if [ $rc -eq 0 ]; then result="ok"; else result="FAILED"; failed=1; fi
  printf '%-16s %-26s %-8s %3ss  %s\n' "$proj" "$(basename "$file")" "$result" "$(( $(date +%s) - t0 ))" "$summary"
  if [ $rc -ne 0 ]; then
    grep -E '^(FAIL|ERROR):|Error:|assert' <<<"$out" | head -10 | sed 's/^/    /'
  fi
done

echo
python3 "$PROJECTS/mcp-server/llm-mcp" --check || failed=1
echo
if [ $failed -eq 0 ]; then
  echo "preflight passed: safe to deploy (restart the service, or rebuild the image)"
else
  echo "preflight FAILED: fix the above before deploying"
  exit 1
fi
