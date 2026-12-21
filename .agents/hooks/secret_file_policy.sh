#!/usr/bin/env bash
# Block direct `.env` access before a shell command or file edit runs.
set -euo pipefail

event="$(cat)"
# Shell tools and Codex's apply_patch pass `command`; Claude Code's file tools
# pass `file_path`, `notebook_path` or `path`. Check every one that is present.
targets="$(jq -r '.tool_input | [.command, .file_path, .notebook_path, .path]
  | map(select(type == "string")) | .[]' <<<"$event")"

# Match the exact `.env` filename, including relative and absolute paths, but
# deliberately do not match `.env.example`.
if grep -Eq '(^|[^[:alnum:]_.-])\.env([^[:alnum:]_.-]|$)' <<<"$targets"; then
  jq -n '{
    hookSpecificOutput: {
      hookEventName: "PreToolUse",
      permissionDecision: "deny",
      permissionDecisionReason: "Access to `.env` is blocked because it may contain secrets. Use `.env.example` for configuration guidance instead."
    }
  }'
else
  printf '{}\n'
fi
