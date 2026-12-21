"""Public loading and snapshot contract for SEC retrieval configurations."""

from copy import deepcopy
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from retrieval_configuration_test_fixtures import build_small_retrieval_configuration

from app.services.documents.regulatory_filings.policies import (
    CURRENT_SEC_PARSER_RELEASE,
    resolve_chunking_policy,
    resolve_embedding_policy,
)
from app.services.research_jobs.sec_evidence.retrieval_configuration import (
    SecRetrievalConfiguration,
    load_retrieval_configuration,
)

SEC_CONFIGURATION_FIXTURE = (
    Path(__file__).resolve().parents[1]
    / "fixtures"
    / "sec_evidence"
    / "champion-v2.yaml"
)


@pytest.fixture(scope="module")
def private_retrieval_configuration(sec_retrieval_configuration):
    """Share a frozen small model; each test dumps its own mutable payload."""
    return build_small_retrieval_configuration(sec_retrieval_configuration)


def test_champion_reproduces_the_evaluated_execution_settings() -> None:
    configuration = load_retrieval_configuration(
        SEC_CONFIGURATION_FIXTURE.with_name("champion-v1.yaml")
    )
    settings = configuration.execution_settings

    assert (configuration.configuration_id, configuration.version) == (
        "sec-retrieval-champion",
        "v1",
    )
    assert settings.chunking_policy.model_dump(mode="json") == {
        "policy_id": "sec_document",
        "version": "v27",
        "strategy": "document",
        "tokenizer": "cl100k_base",
        "max_tokens": 400,
        "overlap_tokens": 25,
    }
    assert settings.embedding_policy.model_dump(mode="json") == {
        "policy_id": "sentence_transformers",
        "version": "v2",
        "model": "BAAI/bge-base-en-v1.5",
        "model_revision": "a5beb1e3e68b9ab74eb54cfd186867f64f240e1a",
        "embedding_dimension": 768,
        "normalization": True,
        "query_prefix": "Represent this sentence for searching relevant passages: ",
        "batch_size": 32,
    }
    assert (settings.question_set.set_id, settings.question_set.version) == (
        "sec-core",
        "v3",
    )
    assert len(settings.question_set.questions) == 104
    assert settings.question_set.content_digest == (
        "b080a0e382b18a8a193715ee69b556c6357129bc727383d4632836473226c73e"
    )
    assert configuration.execution_digest == (
        "4d002439318d970dcdbfcce55e08ddd2b04e6073612574bc06195a532e96ab96"
    )
    assert settings.query_policy.model_dump() == {"policy_id": "fixed", "version": "v1"}
    assert settings.retrieval_policy.model_dump() == {
        "policy_id": "rrf",
        "version": "v1",
        "rrf_k": 60,
    }
    assert settings.keyword_policy.model_dump() == {
        "policy_id": "postgres_fts",
        "version": "v1",
        "enabled": True,
        "text_search_config": "english",
    }
    assert settings.evidence_selection.k == 8
    assert all(
        query.result_limit == 5 and query.keyword_query
        for question in settings.question_set.questions
        for query in question.queries
    )
    assert str(configuration.provenance.source_eval_run_id) == (
        "39869c06-d8cd-4e00-86ff-acc1defaf22d"
    )


def test_default_uses_the_current_parser_release() -> None:
    current = load_retrieval_configuration()

    assert current.version == "v6"
    assert (
        current.execution_settings.chunking_policy
        == resolve_chunking_policy(policy_id="sec_document", version="v27")
        == CURRENT_SEC_PARSER_RELEASE.policy
    )
    assert current.provenance.source_eval_run_id is None


def test_new_champion_adds_frozen_latest_counts_without_reinterpreting_v1(
    sec_retrieval_configuration,
) -> None:
    champion = sec_retrieval_configuration
    assert champion.version == "v2"
    assert champion.execution_settings.latest_filings.per_form == {
        "10-K": 1,
        "10-Q": 1,
        "8-K": 1,
    }
    with pytest.raises(TypeError):
        champion.execution_settings.latest_filings.per_form["8-K"] = 2
    payload = champion.model_dump(mode="json", exclude={"execution_digest"})
    payload["execution_settings"]["latest_filings"]["per_form"]["8-K"] = 3
    private = SecRetrievalConfiguration.model_validate(payload)
    assert private.execution_digest != champion.execution_digest
    assert (
        SecRetrievalConfiguration.model_validate(champion.model_dump(mode="json"))
        == champion
    )


@pytest.mark.parametrize(
    "policy",
    [
        {"per_form": {"8-K": True}},
        {"per_form": {"8-K": 0}},
        {"per_form": {"8-K": -1}},
        {"per_form": {"8-K": "2"}},
        {"per_form": {"10-K/A": 1}},
        {"per_form": {}},
        {"per_form": {"10-K": 1}, "unknown": 1},
    ],
)
def test_latest_filings_configuration_rejects_invalid_policy(
    tmp_path, policy, private_retrieval_configuration
) -> None:
    payload = private_retrieval_configuration.model_dump(
        mode="json", exclude={"execution_digest"}
    )
    payload["execution_settings"]["latest_filings"] = policy
    path = tmp_path / "private.yaml"
    path.write_text(yaml.safe_dump(payload))
    with pytest.raises(ValidationError):
        load_retrieval_configuration(path)


@pytest.mark.parametrize(
    "policy, field, value",
    [
        ("chunking_policy", "tokenizer", "o200k_base"),
        ("chunking_policy", "max_tokens", 800),
        ("chunking_policy", "overlap_tokens", 100),
        ("embedding_policy", "model", "BAAI/bge-base-en-v1.5"),
        ("embedding_policy", "model_revision", "a" * 40),
        ("embedding_policy", "embedding_dimension", 768),
        ("embedding_policy", "normalization", False),
        ("embedding_policy", "query_prefix", "query: "),
        ("embedding_policy", "batch_size", 32),
    ],
)
def test_reserved_policy_settings_must_match_yaml_before_processing(
    tmp_path: Path,
    policy: str,
    field: str,
    value: object,
    private_retrieval_configuration,
) -> None:
    payload = private_retrieval_configuration.model_dump(
        mode="json", exclude={"execution_digest"}
    )
    historical = (
        resolve_chunking_policy(policy_id="sec_document", version="v27")
        if policy == "chunking_policy"
        else resolve_embedding_policy(policy_id="sentence_transformers", version="v1")
    )
    supplied = historical.model_dump(mode="json")
    supplied[field] = value
    payload["execution_settings"][policy] = supplied
    path = tmp_path / "private.yaml"
    path.write_text(yaml.safe_dump(payload), encoding="utf-8")

    with pytest.raises(ValidationError, match="historical definition"):
        load_retrieval_configuration(path)

    supplied["version"] = "private-v1"
    path.write_text(yaml.safe_dump(payload), encoding="utf-8")
    assert (
        load_retrieval_configuration(path).execution_settings.model_dump(mode="json")[
            policy
        ]
        == supplied
    )


def test_historical_configuration_is_independent_of_current_champion(
    sec_retrieval_configuration,
) -> None:
    payload = sec_retrieval_configuration.model_dump(
        mode="json", exclude={"execution_digest"}
    )
    payload["execution_settings"].update(
        chunking_policy=resolve_chunking_policy(
            policy_id="sec_document", version="historical-v1"
        ).model_dump(mode="json"),
        embedding_policy=resolve_embedding_policy(
            policy_id="sentence_transformers", version="v1"
        ).model_dump(mode="json"),
    )
    historical = SecRetrievalConfiguration.model_validate(payload)
    assert historical.execution_settings.chunking_policy.max_tokens == 200
    assert historical.execution_settings.embedding_policy.embedding_dimension == 384
    assert historical.execution_digest != sec_retrieval_configuration.execution_digest


@pytest.mark.parametrize(
    ("policy", "changes", "message"),
    [
        ("query_policy", {"policy_id": "generated"}, "query policy"),
        ("query_policy", {"version": "v2"}, "query policy"),
        ("retrieval_policy", {"policy_id": "other"}, "retrieval policy"),
        ("retrieval_policy", {"version": "v2"}, "retrieval policy"),
        ("retrieval_policy", {"rrf_k": 0}, "rrf_k"),
        ("evidence_selection", {"k": 0}, "k"),
        ("evidence_selection", {"k": True}, "k"),
        ("embedding_policy", {"model_revision": "main"}, "immutable"),
        ("embedding_policy", {"policy_id": "other"}, "embedding policy"),
        ("embedding_policy", {"batch_size": 0}, "batch_size"),
        ("embedding_policy", {"embedding_dimension": True}, "embedding_dimension"),
        ("embedding_policy", {"normalization": "true"}, "normalization"),
        ("chunking_policy", {"max_tokens": 0}, "max_tokens"),
        ("chunking_policy", {"max_tokens": True}, "max_tokens"),
        ("chunking_policy", {"overlap_tokens": 400}, "overlap_tokens"),
        ("chunking_policy", {"tokenizer": "unknown"}, "tokenizer"),
        ("keyword_policy", {"text_search_config": "simple"}, "text_search_config"),
        ("keyword_policy", {"unknown": True}, "extra_forbidden"),
    ],
)
def test_rejects_invalid_execution_settings(
    tmp_path: Path,
    policy: str,
    changes: dict,
    message: str,
    private_retrieval_configuration,
) -> None:
    payload = private_retrieval_configuration.model_dump(
        mode="json", exclude={"execution_digest"}
    )
    if policy in ("chunking_policy", "embedding_policy"):
        payload["execution_settings"][policy]["version"] = "invalid-settings-v1"
    payload["execution_settings"][policy].update(changes)
    path = tmp_path / "private.yaml"
    path.write_text(yaml.safe_dump(payload), encoding="utf-8")
    with pytest.raises(ValidationError, match=message):
        load_retrieval_configuration(path)


def test_keyword_alternatives_require_v2_before_processing(
    tmp_path: Path, private_retrieval_configuration
) -> None:
    payload = private_retrieval_configuration.model_dump(
        mode="json", exclude={"execution_digest"}
    )
    questions = payload["execution_settings"]["question_set"]
    questions.pop("content_digest")
    questions["questions"][0]["queries"][0]["keyword_query"] = ["products", "services"]
    path = tmp_path / "private.yaml"
    path.write_text(yaml.safe_dump(payload), encoding="utf-8")
    with pytest.raises(ValidationError, match="alternatives require postgres_fts/v2"):
        load_retrieval_configuration(path)

    payload["execution_settings"]["keyword_policy"]["version"] = "v2"
    path.write_text(yaml.safe_dump(payload), encoding="utf-8")
    assert (
        load_retrieval_configuration(path).execution_settings.keyword_policy.version
        == "v2"
    )


def test_private_references_resolve_beside_yaml_and_snapshot_survives_source_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, private_retrieval_configuration
) -> None:
    original = private_retrieval_configuration
    payload = original.model_dump(mode="json")
    questions_path = tmp_path / "questions.yaml"
    questions_path.write_text(
        yaml.safe_dump(payload["execution_settings"]["question_set"]), encoding="utf-8"
    )
    payload["execution_settings"]["question_set"] = {"path": "questions.yaml"}
    configuration_path = tmp_path / "private.yaml"
    configuration_path.write_text(yaml.safe_dump(payload), encoding="utf-8")
    monkeypatch.chdir(tmp_path.parent)

    loaded = load_retrieval_configuration(configuration_path)
    assert loaded == original
    payload["execution_settings"]["question_set"]["path"] = str(questions_path)
    configuration_path.write_text(yaml.safe_dump(payload), encoding="utf-8")
    assert load_retrieval_configuration(configuration_path) == original

    questions_path.write_text("invalid: true\n", encoding="utf-8")
    snapshot = loaded.model_dump(mode="json")
    assert SecRetrievalConfiguration.model_validate(snapshot) == original
    assert loaded.execution_settings.question_set.questions[0].queries[
        0
    ].keyword_query == ("smartphones personal computers")
    with pytest.raises(ValidationError):
        load_retrieval_configuration(configuration_path)


def test_execution_digest_ignores_yaml_ordering_labels_and_provenance(
    tmp_path: Path, private_retrieval_configuration
) -> None:
    original = private_retrieval_configuration
    payload = original.model_dump(mode="json")
    path = tmp_path / "private.yaml"
    path.write_text(yaml.safe_dump(payload, sort_keys=True), encoding="utf-8")
    assert load_retrieval_configuration(path) == original
    path.write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")
    assert load_retrieval_configuration(path) == original

    payload.update(configuration_id="private", version="v9", provenance={})
    path.write_text(yaml.safe_dump(payload), encoding="utf-8")
    assert (
        load_retrieval_configuration(path).execution_digest == original.execution_digest
    )


@pytest.mark.parametrize(
    ("field_path", "value"),
    [
        (("chunking_policy", "max_tokens"), 401),
        (("chunking_policy", "overlap_tokens"), 26),
        (("chunking_policy", "version"), "private-v1"),
        (("embedding_policy", "model_revision"), "b" * 40),
        (("embedding_policy", "batch_size"), 16),
        (("embedding_policy", "query_prefix"), "query: "),
        (("embedding_policy", "normalization"), False),
        (("embedding_policy", "embedding_dimension"), 384),
        (("retrieval_policy", "rrf_k"), 61),
        (("evidence_selection", "k"), 9),
        (("keyword_policy", "enabled"), False),
        (("keyword_policy", "version"), "v2"),
        (("question_set", "version"), "private-v1"),
        (("question_set", "questions", 0, "research_question"), "What is sold?"),
        (("question_set", "questions", 0, "queries", 0, "keyword_query"), "products"),
        (("question_set", "questions", 0, "queries", 0, "result_limit"), 6),
        (
            ("question_set", "questions", 0, "queries", 0, "filters", "form_type"),
            "10-Q",
        ),
    ],
)
def test_changed_resolved_setting_changes_digest_and_rejects_stale_digest(
    field_path: tuple[str | int, ...], value: object, private_retrieval_configuration
) -> None:
    original = private_retrieval_configuration
    if field_path[0] in ("chunking_policy", "embedding_policy"):
        private = original.model_dump(mode="json", exclude={"execution_digest"})
        private["execution_settings"][field_path[0]]["version"] = "digest-test-v1"
        original = SecRetrievalConfiguration.model_validate(private)
    payload = deepcopy(original.model_dump(mode="json"))
    settings = payload["execution_settings"]
    settings["question_set"].pop("content_digest")
    target = settings
    for key in field_path[:-1]:
        target = target[key]
    target[field_path[-1]] = value

    with pytest.raises(ValidationError, match="execution_digest"):
        SecRetrievalConfiguration.model_validate(payload)
    payload.pop("execution_digest")
    changed = SecRetrievalConfiguration.model_validate(payload)
    assert changed.execution_digest != original.execution_digest
    if field_path == ("evidence_selection", "k"):
        assert (
            changed.execution_settings.question_set
            == original.execution_settings.question_set
        )


@pytest.mark.parametrize(
    ("field_path", "value", "message"),
    [
        (("unexpected",), True, "extra_forbidden"),
        (("configuration_id",), " ", "blank"),
        (("execution_settings", "unexpected"), True, "extra_forbidden"),
        (("execution_settings", "question_set", "unexpected"), True, "extra_forbidden"),
        (
            (
                "execution_settings",
                "question_set",
                "questions",
                0,
                "queries",
                0,
                "result_limit",
            ),
            21,
            "result_limit",
        ),
        (
            ("execution_settings", "question_set", "content_digest"),
            "0" * 64,
            "content_digest",
        ),
        (
            ("execution_settings", "question_set"),
            {"path": "questions.yaml", "unknown": True},
            "extra_forbidden",
        ),
    ],
)
def test_loader_rejects_invalid_configuration_and_question_set_content(
    tmp_path: Path,
    field_path: tuple[str | int, ...],
    value: object,
    message: str,
    private_retrieval_configuration,
) -> None:
    payload = private_retrieval_configuration.model_dump(
        mode="json", exclude={"execution_digest"}
    )
    target = payload
    for key in field_path[:-1]:
        target = target[key]
    target[field_path[-1]] = value
    path = tmp_path / "private.yaml"
    path.write_text(yaml.safe_dump(payload), encoding="utf-8")
    with pytest.raises(ValidationError, match=message):
        load_retrieval_configuration(path)
