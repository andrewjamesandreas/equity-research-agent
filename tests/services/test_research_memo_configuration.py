"""Memo configuration snapshots remain independent of mutable runtime defaults."""

import json

import pytest
from pydantic import ValidationError
from pydantic_ai.models.test import TestModel as StubModel

from app.agents import settings as agent_settings
from app.agents.settings import AGENT_REGISTRY, AgentThinkingLevel, WebSearchLevel
from app.services.research_jobs.research_memo import configuration_defaults
from app.services.research_jobs.research_memo.configuration import (
    MemoExecutionLimits,
    MemoModelSettings,
    MemoConfiguration,
    recover_financial_configuration,
)
from app.services.research_jobs.research_memo.execution_limits import (
    MemoInputTooLarge,
    validate_memo_input_size,
)
from app.services.research_jobs.research_memo.configuration_defaults import (
    initial_filings_only_configuration,
    initial_financial_configuration,
)


@pytest.fixture
def configuration():
    return initial_financial_configuration()


@pytest.fixture
def limits(configuration):
    return configuration.execution_limits.model_dump()


def test_configuration_round_trips_with_stable_digest(configuration):
    recovered = MemoConfiguration.model_validate_json(configuration.model_dump_json())

    assert recovered == configuration
    assert len(recovered.content_digest) == 64
    assert recovered.model_dump_json() == configuration.model_dump_json()


@pytest.mark.parametrize("change", ["instructions", "model_alias", "max_input_bytes"])
def test_recovery_rejects_corrupted_content(configuration, change):
    saved = configuration.model_dump(mode="json")
    if change == "max_input_bytes":
        saved["execution_limits"][change] += 1
    else:
        saved[change] += " changed"

    with pytest.raises(ValidationError, match="digest does not match"):
        recover_financial_configuration(json.dumps(saved))


@pytest.mark.parametrize("digest", [None, "", " "])
def test_recovery_requires_original_digest(configuration, digest):
    saved = configuration.model_dump(mode="json")
    if digest is None:
        del saved["content_digest"]
    else:
        saved["content_digest"] = digest

    with pytest.raises(ValidationError, match="digest"):
        recover_financial_configuration(json.dumps(saved))


@pytest.mark.parametrize(
    "field,retired",
    [
        ("configuration_version", "memo-configuration/v1"),
        ("input_version", "future/v99"),
        ("schema_version", "research-memo/v1"),
        ("validator_version", "passage-references/v1"),
        ("prompt_version", "financial-memo/v6"),
        ("allowed_tools", ["get_cited_passage", "get_financial_evidence"]),
    ],
)
@pytest.mark.parametrize("change", ["missing", "unsupported"])
def test_recovery_rejects_missing_or_retired_versions(
    configuration, field, retired, change
):
    saved = configuration.model_dump(mode="json")
    if change == "missing":
        del saved[field]
    else:
        saved[field] = retired

    with pytest.raises(ValidationError, match=field):
        recover_financial_configuration(json.dumps(saved))


def test_snapshot_is_deeply_immutable(configuration):
    with pytest.raises(ValidationError, match="frozen"):
        configuration.model_alias = "changed"
    with pytest.raises(ValidationError, match="frozen"):
        configuration.model_settings.temperature = 1
    with pytest.raises(ValidationError, match="frozen"):
        configuration.execution_limits.max_input_bytes = 100
    detached = configuration.model_dump(mode="json")
    detached["model_settings"]["temperature"] = 1
    detached["allowed_tools"].append("web_search")
    assert configuration.model_settings.temperature is None
    assert configuration.allowed_tools == ()


@pytest.mark.parametrize(
    "field,invalid_values",
    [
        # Broader malformed-number examples live on one field per type family.
        ("max_input_tokens", (0, True, 1.0, 1.5, float("inf"), float("nan"))),
        ("max_output_tokens", (0, True)),
        ("max_input_tokens_per_request", (0, True)),
        ("max_output_tokens_per_request", (0, True)),
        ("max_input_bytes", (0, True)),
        ("max_output_bytes", (0, True)),
        ("max_requests", (0, 2)),
        ("provider_retries", (1,)),
        ("output_retries", (1,)),
        ("timeout_seconds", (0, True, float("inf"))),
        ("retry_backoff_seconds", (-1, True, float("inf"), float("nan"))),
        ("max_retry_backoff_seconds", (0, True, float("inf"))),
    ],
)
def test_each_limit_enforces_its_bounds_and_type(limits, field, invalid_values):
    for value in invalid_values:
        limits[field] = value
        with pytest.raises(ValidationError, match=field):
            MemoExecutionLimits.model_validate(limits)


@pytest.mark.parametrize("field", ["max_input_tokens", "max_output_tokens"])
def test_request_allowance_cannot_exceed_total_budget(limits, field):
    limits[field] = limits[f"{field}_per_request"] - 1

    with pytest.raises(ValidationError, match="per-request"):
        MemoExecutionLimits.model_validate(limits)


@pytest.mark.parametrize("temperature", [-1, 3, True, float("inf"), float("nan")])
def test_model_settings_reject_invalid_temperature(temperature):
    with pytest.raises(ValidationError, match="temperature"):
        MemoModelSettings(temperature=temperature, openai_reasoning_effort="low")


def test_saved_configuration_survives_changed_registry_defaults(monkeypatch):
    original = initial_financial_configuration()
    saved = original.model_dump_json()
    registered = AGENT_REGISTRY["memo_writer"]
    monkeypatch.setitem(
        AGENT_REGISTRY,
        "memo_writer",
        registered.model_copy(
            update={
                "max_tokens": 4096,
                "thinking": AgentThinkingLevel.HIGH,
            }
        ),
    )

    new_run = initial_financial_configuration()
    recovered = MemoConfiguration.model_validate_json(saved)

    assert new_run.content_digest != original.content_digest
    assert new_run.execution_limits.max_output_tokens_per_request == 4096
    assert new_run.model_settings.openai_reasoning_effort == "high"
    assert recovered == original


def test_new_financial_policy_pins_one_sol_request_and_no_evidence_tools():
    config = initial_financial_configuration()
    limits = config.execution_limits

    assert config.prompt_version == "financial-memo/v7"
    assert config.financial_chart_version == "memo-charts/v1"
    assert config.model_alias == "gpt-6.2-sol"
    assert config.provider_route == "litellm/openai"
    assert config.model_settings.openai_reasoning_effort == "low"
    assert config.allowed_tools == ()
    assert not config.provider_search and not config.delegation
    assert config.sec_input_version == "span-excerpts/v1"
    assert config.financial_evidence_version == "inline-observations/v1"
    assert limits.max_requests == 1
    assert limits.max_input_tokens == limits.max_input_tokens_per_request == 500_000
    assert limits.max_output_tokens == limits.max_output_tokens_per_request == 24_000
    assert limits.provider_retries == limits.output_retries == 0
    assert limits.timeout_seconds == 600


@pytest.mark.parametrize("version", ["financial-memo/v7", "financial-memo/v8"])
def test_editing_shared_citations_is_rejected_for_each_published_version(
    monkeypatch, version
):
    original = initial_financial_configuration(prompt_version=version)
    citation_filename = configuration_defaults.FINANCIAL_MEMO_PROMPTS[
        "financial-memo/v7"
    ].citations.filename

    load_prompt = agent_settings.load_prompt

    def load_edited_prompt(filename):
        if filename == citation_filename:
            return "An in-place edit to the shared citation instructions."
        return load_prompt(filename)

    monkeypatch.setattr(agent_settings, "load_prompt", load_edited_prompt)

    with pytest.raises(ValueError, match="differs from its pinned text"):
        initial_financial_configuration(prompt_version=version)
    assert recover_financial_configuration(original.model_dump_json()) == original


def test_initial_configuration_leaves_other_roles_unchanged():
    other_roles = {
        role: registered.model_dump()
        for role, registered in AGENT_REGISTRY.items()
        if role != "memo_writer"
    }

    configuration = initial_financial_configuration()

    assert configuration.provider_route == "litellm/openai"
    assert configuration.allowed_tools == ()
    assert configuration.provider_search is False
    assert configuration.delegation is False
    for role, before in other_roles.items():
        assert AGENT_REGISTRY[role].model_dump() == before
    assert (
        AGENT_REGISTRY["memo_writer"].model is not AGENT_REGISTRY["sec_question"].model
    )


def test_initial_configuration_rejects_provider_search(monkeypatch):
    monkeypatch.setitem(
        AGENT_REGISTRY,
        "memo_writer",
        AGENT_REGISTRY["memo_writer"].model_copy(update={"search": WebSearchLevel.LOW}),
    )

    with pytest.raises(ValueError, match="search"):
        initial_financial_configuration()


def test_initial_configuration_rejects_unsupported_provider_route(monkeypatch):
    unsupported_route = StubModel()
    monkeypatch.setitem(
        AGENT_REGISTRY,
        "memo_writer",
        AGENT_REGISTRY["memo_writer"].model_copy(update={"model": unsupported_route}),
    )

    with pytest.raises(ValueError, match="route"):
        initial_financial_configuration()


@pytest.mark.parametrize("field", ["provider_search", "delegation", "provider_route"])
def test_configuration_does_not_permit_other_capabilities(configuration, field):
    saved = configuration.model_dump(mode="json")
    saved[field] = {
        "provider_search": True,
        "delegation": True,
        "provider_route": "openai/direct",
    }[field]

    with pytest.raises(ValidationError, match=field):
        recover_financial_configuration(json.dumps(saved))


def test_input_size_accepts_complete_text_at_the_limit(limits):
    limits.update(max_input_bytes=11, max_input_tokens_per_request=2)
    content = "hello world"

    size = validate_memo_input_size(content, MemoExecutionLimits.model_validate(limits))

    assert size.bytes == 11
    assert size.estimated_tokens == 2


def test_input_byte_limit_counts_utf8_and_rejects_without_truncating(limits):
    limits["max_input_bytes"] = 1
    content = "é"

    with pytest.raises(MemoInputTooLarge) as error:
        validate_memo_input_size(content, MemoExecutionLimits.model_validate(limits))

    assert error.value.limit_name == "max_input_bytes"
    assert error.value.actual == 2
    assert error.value.maximum == 1


def test_input_token_limit_rejects_complete_input_without_truncating(limits):
    limits["max_input_tokens_per_request"] = 1
    content = "hello world"

    with pytest.raises(MemoInputTooLarge) as error:
        validate_memo_input_size(content, MemoExecutionLimits.model_validate(limits))

    assert error.value.limit_name == "max_input_tokens_per_request"
    assert error.value.actual == 2
    assert error.value.maximum == 1


def test_untrusted_input_can_contain_tokenizer_special_token_strings(configuration):
    size = validate_memo_input_size("<|endoftext|>", configuration.execution_limits)

    assert size.bytes == 13
    assert size.estimated_tokens > 1


@pytest.mark.parametrize(
    "factory,change,reason",
    [
        (
            initial_filings_only_configuration,
            {"financial_evidence_version": "inline-observations/v1"},
            "SEC evidence coverage alone",
        ),
        (
            initial_filings_only_configuration,
            {"evidence_coverage_version": None},
            "SEC evidence coverage alone",
        ),
        (
            initial_financial_configuration,
            {"financial_evidence_version": None},
            "inline financial evidence",
        ),
        (
            initial_financial_configuration,
            {
                "evidence_coverage_version": "evidence-coverage/v1",
                "financial_chart_version": None,
            },
            "inline chart policy",
        ),
    ],
)
def test_each_writer_requires_its_inline_evidence_pins(factory, change, reason):
    values = factory().model_dump(exclude={"content_digest"}) | change

    with pytest.raises(ValidationError, match=reason):
        MemoConfiguration.model_validate(values)
