#!/usr/bin/env bash
# UserPromptSubmit launcher: pure bash, never reads stdin, never starts Python.
set -uo pipefail
PLATFORM="${1:-claude}"
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/common.sh"
hook_guard
have_uv || {
  printf '%s\n' '{"systemMessage": "[memsearch-mini] uv not found on PATH — memory disabled (https://docs.astral.sh/uv/)"}'
  exit 0
}
venv_ready || {
  printf '%s\n' '{}'
  exit 0
}
# additionalContext, not systemMessage: systemMessage only reaches the UI, so a
# hint sent there never tells the model that recall exists (SessionStart injects
# its memory through the same channel). It names the skill and says when to use
# it: a bare "recall is available" gave the model nothing to act on.
printf '%s\n' '{"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": "[memsearch-mini] Past sessions of this project are searchable. If this request refers to earlier work, a past decision or its reason, a recurring problem, or something not in this conversation, run the memory-recall skill before answering."}}'
exit 0
