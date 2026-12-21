#!/usr/bin/env bash
# Require an explicit documentation-review decision for changed source seams.
set -euo pipefail

# Hooks pipe a JSON event. Manual runs and --complete-review must not wait on input.
event="{}"
if [[ "${1:-}" != "--complete-review" && ! -t 0 ]]; then
  event="$(cat)"
  [[ -n "$event" ]] || event="{}"
fi
root="$(git rev-parse --show-toplevel)"
state_path="$root/.doc-review-state/doc-review.json"
session_id="$(jq -r '.session_id // ""' <<<"$event")"
hook_event="$(jq -r '.hook_event_name // ""' <<<"$event")"

# Serialized path lists must be independent of the caller's locale.
changed_paths="$({
  git diff --name-only
  git diff --cached --name-only
  git ls-files --others --exclude-standard
} | LC_ALL=C sort -u)"
changed_json="$(printf '%s\n' "$changed_paths" | sed '/^$/d' | jq -R . | jq -sc .)"

record_invocation() {
  local prompt mode
  prompt="$(jq -r '.prompt // ""' <<<"$event")"
  if ! grep -Eqi '(^|[^[:alnum:]-])\$?doc-review([^[:alnum:]-]|$)' <<<"$prompt"; then
    return
  fi
  mode="targeted-update"
  if grep -Eqi '(^|[^[:alnum:]])full([[:space:]]+scan)?([^[:alnum:]]|$)' <<<"$prompt"; then
    mode="full-scan"
  fi
  mkdir -p "$(dirname "$state_path")"
  jq -n --arg session_id "$session_id" --arg mode "$mode" \
    --arg requested_at "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    '{session_id: $session_id, mode: $mode, requested_at: $requested_at, status: "requested"}' \
    > "$state_path"
}

if [[ "$hook_event" == "UserPromptSubmit" ]]; then
  record_invocation
  exit 0
fi

has_changed_path() {
  grep -Fqx "$1" <<<"$changed_paths"
}

group_changed() {
  local documents="$1" document
  IFS=',' read -r -a document_list <<<"$documents"
  for document in "${document_list[@]}"; do
    if has_changed_path "$document"; then
      return 0
    fi
  done
  return 1
}

candidate_documents=""
missing_groups=""
check_group() {
  local documents="$1"
  candidate_documents+="${documents//,/$'\n'}"$'\n'
  if ! group_changed "$documents"; then
    missing_groups+="$documents"$'\n'
  fi
}

while IFS= read -r path; do
  [[ -z "$path" ]] && continue
  case "$path" in
    src/app/api/*)
      check_group "docs/api.md,docs/user-flow.md" ;;
    src/app/services/research_jobs/submissions.py|src/app/services/research_jobs/pipeline.py|src/app/services/research_jobs/reasoning_trace/*|src/app/services/accounts.py)
      check_group "docs/user-flow.md,docs/api.md" ;;
    src/app/agents/*)
      check_group "docs/investment-agents.md,docs/investment-graph.md" ;;
    src/app/domain/standardized_facts/*)
      check_group "docs/standardized-facts.md,docs/data-engineering-pipelines.md" ;;
    src/app/domain/financial_analysis/*)
      check_group "src/app/domain/financial_analysis/README.md" ;;
    src/app/external_apis/adapters/object_storage.py)
      check_group "docs/runtime-configuration.md" ;;
    src/app/external_apis/adapters/*)
      check_group "docs/data-engineering-pipelines.md,src/app/external_apis/adapters/README.md" ;;
    src/app/services/research_jobs/financial_evidence/*)
      check_group "docs/data-engineering-pipelines.md,docs/standardized-facts.md" ;;
    src/app/services/research_jobs/question_assessment/*)
      check_group "src/app/services/research_jobs/question_assessment/README.md,docs/investment-agents.md" ;;
    src/app/services/research_jobs/sec_evidence/configurations/*)
      check_group "src/app/services/research_jobs/sec_evidence/configurations/README.md,src/app/services/research_jobs/sec_evidence/README.md,docs/data-engineering-pipelines.md" ;;
    src/app/services/research_jobs/sec_evidence/*)
      check_group "src/app/services/research_jobs/sec_evidence/README.md,docs/data-engineering-pipelines.md" ;;
    src/app/services/documents/regulatory_filings/*)
      check_group "src/app/services/documents/regulatory_filings/README.md,docs/data-engineering-pipelines.md" ;;
    src/evaluation/sec_extraction/*)
      check_group "src/evaluation/sec_extraction/README.md,src/evaluation/README.md,docs/investment-agents.md" ;;
    src/evaluation/sec_retrieval/*)
      check_group "src/evaluation/sec_retrieval/README.md,src/evaluation/README.md" ;;
    src/evaluation/chunk_time_benchmarking/*)
      check_group "src/evaluation/chunk_time_benchmarking/README.md,src/evaluation/README.md" ;;
    src/evaluation/research_memo/*)
      check_group "src/evaluation/research_memo/README.md,src/evaluation/README.md" ;;
    src/evaluation/*)
      check_group "src/evaluation/README.md" ;;
    src/app/services/documents/*)
      check_group "src/app/services/documents/README.md,docs/data-engineering-pipelines.md" ;;
    src/database/*|alembic/*)
      check_group "docs/database-design.md" ;;
    src/app/config/*|src/app/task_queue/*|src/main.py|docker-compose.yml|litellm_config.yaml|.env.example)
      check_group "docs/runtime-configuration.md" ;;
  esac
done <<<"$changed_paths"

candidate_documents="$(printf '%s' "$candidate_documents" | sed '/^$/d' | LC_ALL=C sort -u)"
missing_groups="$(printf '%s' "$missing_groups" | sed '/^$/d' | LC_ALL=C sort -u)"

if [[ "${1:-}" == "--affected-docs" ]]; then
  printf '%s\n' "$candidate_documents" | sed '/^$/d' | jq -R . | jq -sc .
  exit 0
fi

state="{}"
[[ -f "$state_path" ]] && state="$(<"$state_path")"
state_session="$(jq -r '.session_id // ""' <<<"$state")"
state_status="$(jq -r '.status // ""' <<<"$state")"
state_paths="$(jq -c '.reviewed_paths // []' <<<"$state")"

if [[ "$state_session" == "$session_id" && "$state_status" == "completed" && "$state_paths" == "$changed_json" ]]; then
  exit 0
fi

complete_requested_review() {
  if [[ "${1:-}" == "manual" ]]; then
    [[ "$state_status" == "requested" ]] || return 1
  else
    [[ "$state_session" == "$session_id" && "$state_status" == "requested" ]] || return 1
  fi
  mkdir -p "$(dirname "$state_path")"
  jq --arg completed_at "$(date -u +%Y-%m-%dT%H:%M:%SZ)" --argjson paths "$changed_json" \
    '.status = "completed" | .completed_at = $completed_at | .reviewed_paths = $paths' \
    <<<"$state" > "$state_path"
}

request_targeted_review() {
  if [[ "$state_session" == "$session_id" && "$state_status" == "requested" ]]; then
    return
  fi
  mkdir -p "$(dirname "$state_path")"
  jq -n --arg session_id "$session_id" \
    --arg requested_at "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
    '{session_id: $session_id, mode: "targeted-update", requested_at: $requested_at, status: "requested"}' \
    > "$state_path"
}

if [[ "${1:-}" == "--complete-review" ]]; then
  complete_requested_review manual
  exit 0
fi

if [[ -z "$missing_groups" ]]; then
  complete_requested_review || true
  exit 0
fi

reason="Documentation review required: changed code crosses a documented boundary. Run \`\$doc-review\` in Targeted Update mode and review: $(tr '\n' ';' <<<"$missing_groups" | sed 's/;$//')."

if [[ "$hook_event" == "PreToolUse" ]]; then
  command="$(jq -r '.tool_input.command // ""' <<<"$event")"
  if grep -Eq '(^|[;&|][[:space:]]*)git([[:space:]]+-C[[:space:]]+[^[:space:]]+)?[[:space:]]+add([[:space:]]|$)' <<<"$command"; then
    request_targeted_review
    jq -n --arg reason "$reason" '{decision: "block", reason: $reason}'
  fi
  exit 0
fi

if [[ "$hook_event" == "Stop" ]] && complete_requested_review; then
  exit 0
fi

if [[ "$hook_event" == "Stop" && "$(jq -r '.stop_hook_active // false' <<<"$event")" != "true" ]]; then
  request_targeted_review
  jq -n --arg reason "$reason" '{decision: "block", reason: $reason}'
fi
