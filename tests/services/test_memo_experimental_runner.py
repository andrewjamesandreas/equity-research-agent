"""Exercise the one-request memo experiment using synthetic inputs and HTTP responses."""

import asyncio
from dataclasses import replace
import json

import httpx
import pytest

from evaluation.research_memo.experimental_runner import evaluate_memo
from evaluation.research_memo.report import Failure
from app.services.research_jobs.research_memo.configuration import (
    MemoConfiguration,
)
import memo_run_fixtures
import test_research_memo_inputs as fixtures

complete_set = fixtures.complete_set
financial_set = fixtures.financial_set
financial_input = fixtures.financial_input
span_projection = memo_run_fixtures.span_projection
synthetic_run = memo_run_fixtures.synthetic_run


def memo_draft(citation):
    """Return a three-field draft with a claim in every output section."""
    return {
        "research_memo": f"Revenue. {citation}",
        "assumptions": [
            {
                "premise": citation,
                "basis": "Periods",
                "uncertainty": "Low",
                "implications": "Timing",
            }
        ],
        "ranked_research_backlog": [
            {
                "question": "When?",
                "impact": "low",
                "uncertainty": "low",
                "rationale": "Basis",
                "evidence_needed": "Dates",
                "possible_implications": citation,
            }
        ],
    }


def submission(draft, name="final_result"):
    """Build a scripted Responses gateway reply for exactly one tool call."""
    return httpx.Response(
        200,
        json={
            "id": "resp-test",
            "object": "response",
            "created_at": 0,
            "status": "completed",
            "model": "test-model",
            "output": [
                {
                    "id": "fc-test",
                    "type": "function_call",
                    "call_id": "call-test",
                    "name": name,
                    "arguments": json.dumps(draft),
                }
            ],
            "usage": {
                "input_tokens": 100,
                "output_tokens": 20,
                "total_tokens": 120,
                "output_tokens_details": {"reasoning_tokens": 0},
            },
        },
    )


async def dispatch(synthetic_run, response):
    """Collect actual HTTP requests against the supplied single gateway reply."""
    saved, sec = synthetic_run
    requests = []

    def respond(request):
        """Record each dispatch for the scenario's own outcome assertion."""
        requests.append(request)
        return response

    report = await evaluate_memo(
        saved, sec, live=True, transport=httpx.MockTransport(respond)
    )
    assert len(requests) == report.known_usage["requests"] == 1
    return report, requests[0]


async def test_valid_submission_resolves_labels_in_every_section(synthetic_run):
    """Inspect the pinned Responses request and preserve both draft versions."""
    saved, sec = synthetic_run
    label, pid = next(iter(sec.passage_id_by_label.items()))
    draft = memo_draft(f"[[passage:{label}]]")
    report, request = await dispatch(synthetic_run, submission(draft))
    payload = json.loads(request.content)
    assert request.url.path.endswith("/responses")
    assert request.headers["x-litellm-num-retries"] == "0"
    assert payload["model"] == saved.configuration.model_alias
    assert (
        payload["reasoning"]["effort"]
        == saved.configuration.model_settings.openai_reasoning_effort
    )
    assert payload["max_output_tokens"] == report.preflight.limits["max_output_tokens"]
    assert [t["name"] for t in payload["tools"]] == ["final_result"]
    assert report.status == "accepted"
    assert json.dumps(report.resolved_draft).count(str(pid)) == 3
    assert report.raw_draft == draft
    assert report.provider_response_id == "resp-test"
    assert report.known_usage["input_tokens"] == 100


async def test_uncited_structurally_valid_draft_requires_semantic_review(synthetic_run):
    """Reference integrity and material claim coverage have independent verdicts."""
    report, _ = await dispatch(synthetic_run, submission(memo_draft("Timing")))
    assert report.status == "accepted"
    assert report.citation_review["cited_passages"] == []
    assert report.citation_review["semantic_review"] == "pending"


@pytest.mark.parametrize(
    ("response", "stage", "reason"),
    [
        (
            submission(memo_draft("[[passage:Q999.E1-S2]]")),
            "validation",
            "invalid_output",
        ),
        (
            submission(
                memo_draft("[[financial:00000000-0000-0000-0000-00000000000b]]")
            ),
            "validation",
            "invalid_output",
        ),
        (submission({}), "validation", "invalid_output"),
        (
            httpx.Response(503, json={"error": {"message": "unavailable"}}),
            "dispatch",
            "provider_failure",
        ),
    ],
)
async def test_invalid_or_failed_submission_preserves_single_dispatch(
    synthetic_run, response, stage, reason
):
    """Provider and output-validation failures cannot trigger another HTTP request."""
    report, _ = await dispatch(synthetic_run, response)
    assert report.status == "failed"
    assert (report.failure.stage, report.failure.type) == (stage, reason)


async def test_changed_pin_fails_preflight_without_dispatch(synthetic_run):
    """Refuse a saved run whose expected source digest disagrees."""
    saved, sec = synthetic_run
    result = await evaluate_memo(replace(saved, input_digest="bad"), sec)
    assert result.status == "failed"
    assert result.known_usage == {"requests": 0}


async def test_chat_preflight_measures_complete_requests_and_both_evidence_sections(
    synthetic_run,
):
    """The Chat and Responses routes each use their pinned SDK wire shape."""
    saved, sec = synthetic_run
    config = saved.configuration.model_dump(exclude={"content_digest"})
    config["provider_route"] = "litellm/openai-chat"
    saved = replace(saved, configuration=MemoConfiguration.model_validate(config))
    report = await evaluate_memo(saved, sec)
    assert report.status == "preflight_passed", report
    assert report.known_usage == {"requests": 0}
    request = report.preflight.request
    assert request.bytes > request.components["financial_analysis"].bytes > 0
    assert (
        request.estimated_tokens
        > request.components["assessment_input"].estimated_tokens
        > 0
    )
    assert len(request.sha256) == 64


async def test_oversized_saved_request_stops_before_candidate_dispatch(synthetic_run):
    """An input-byte limit prevents live submission."""
    saved, sec = synthetic_run
    cfg = saved.configuration.model_dump(exclude={"content_digest"})
    cfg["execution_limits"]["max_input_bytes"] = 100
    saved = replace(saved, configuration=MemoConfiguration.model_validate(cfg))
    report = await evaluate_memo(
        saved, sec, live=True, transport=httpx.MockTransport(pytest.fail)
    )
    assert report.status == "failed"
    assert report.failure.type == "input_too_large"
    assert report.known_usage == {"requests": 0}


async def test_timeout_dispatches_once_and_records_unknown_usage(synthetic_run):
    """Exercise the invocation deadline while the fake provider is waiting."""
    saved, sec = synthetic_run
    requests = []

    async def timeout(request):
        """Expire the in-flight HTTP request on its first dispatch."""
        requests.append(request)
        await asyncio.Event().wait()

    cfg = saved.configuration.model_dump(exclude={"content_digest"})
    cfg["execution_limits"]["timeout_seconds"] = 2.0
    saved = replace(saved, configuration=MemoConfiguration.model_validate(cfg))
    report = await evaluate_memo(
        saved, sec, live=True, transport=httpx.MockTransport(timeout)
    )
    assert len(requests) == 1
    assert report.failure == Failure(
        stage="dispatch",
        type="timeout",
        message="Memo invocation exceeded its overall timeout.",
    )
    assert report.known_usage == {"requests": 1}


async def test_sec_projection_for_other_inputs_fails_before_eligible_live_call(
    synthetic_run,
):
    """Reject SEC excerpts projected from an assessment input other than the run's."""
    saved, _ = synthetic_run
    other = saved.inputs.assessment_input.model_copy(
        update={"configuration_digest": "0" * 64}
    )
    sec = span_projection(other)
    report = await evaluate_memo(
        saved, sec, live=True, transport=httpx.MockTransport(pytest.fail)
    )
    assert report.status == "failed"
    assert report.failure.stage == "preflight"
    assert report.known_usage == {"requests": 0}
