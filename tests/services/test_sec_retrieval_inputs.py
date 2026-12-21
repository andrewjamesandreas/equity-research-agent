"""Contracts for versioned SEC retrieval evaluation inputs."""

from copy import deepcopy
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from evaluation.sec_retrieval import contracts
from evaluation.sec_retrieval.contracts import (
    EvaluationDocumentSet,
    GoldenRetrievalSet,
    RetrievalScenario,
)
from evaluation.sec_retrieval.loaders import (
    EvaluationInputReferenceError,
    load_draft_evaluation_inputs,
    load_scenario,
)
from app.services.documents.regulatory_filings.policies import (
    ChunkingPolicy,
    EmbeddingPolicy,
)
from app.services.research_jobs.sec_evidence import retrieval_configuration
from app.services.research_jobs.sec_evidence.questions import QuestionSet
from app.services.research_jobs.sec_evidence.retrieval_configuration import (
    SecRetrievalConfiguration,
    load_retrieval_configuration,
)
from retrieval_configuration_test_fixtures import load_sec_core_v1_questions


HASH_A = "a" * 64
HASH_B = "b" * 64
REVISION = "c" * 40

SEC_CONFIGURATION_FIXTURE = (
    Path(__file__).resolve().parents[1]
    / "fixtures"
    / "sec_evidence"
    / "champion-v2.yaml"
)


def test_configuration_inputs_resolve_shared_settings_without_source_run_lookup(
    tmp_path: Path,
) -> None:
    from evaluation.sec_retrieval.loaders import (
        load_configuration_evaluation_inputs,
    )

    documents, _, golden = inputs()
    configuration = load_retrieval_configuration(SEC_CONFIGURATION_FIXTURE).model_dump(
        mode="json"
    )
    golden["question_set_version"] = "v3"
    golden["questions"][0]["question_id"] = configuration["execution_settings"][
        "question_set"
    ]["questions"][0]["question_id"]
    configuration["provenance"]["source_eval_run_id"] = (
        "00000000-0000-0000-0000-000000000001"
    )
    paths = [
        tmp_path / name for name in ("documents.yaml", "golden.yaml", "private.yaml")
    ]
    for path, payload in zip(paths, (documents, golden, configuration), strict=True):
        path.write_text(yaml.safe_dump(payload), encoding="utf-8")

    resolved = load_retrieval_configuration(paths[2])
    loaded_documents, scenario, loaded_golden = load_configuration_evaluation_inputs(
        *paths[:2], resolved
    )

    assert loaded_documents.document_set_id == loaded_golden.document_set_id == "sample"
    assert resolved.execution_digest == configuration["execution_digest"]
    assert scenario.chunking_policy.max_tokens == 400
    assert scenario.embedding_policy == resolved.execution_settings.embedding_policy
    assert scenario.retrieval_policy.rrf_k == 60
    assert scenario.keyword_policy == resolved.execution_settings.keyword_policy
    assert resolved.execution_settings.evidence_selection.k == 8
    # Latest counts affect the ResearchJob execution identity, never the manifest,
    # evaluation scenario digest, or golden labels.
    configuration["execution_settings"]["latest_filings"]["per_form"] = {"8-K": 5}
    configuration.pop("execution_digest")
    paths[2].write_text(yaml.safe_dump(configuration), encoding="utf-8")
    different_configuration = load_retrieval_configuration(paths[2])
    different_documents, different_scenario, different_golden = (
        load_configuration_evaluation_inputs(*paths[:2], different_configuration)
    )
    assert different_documents == loaded_documents
    assert different_golden == loaded_golden
    assert different_scenario.content_digest == scenario.content_digest
    assert different_configuration.execution_digest != resolved.execution_digest
    historical = load_retrieval_configuration(
        SEC_CONFIGURATION_FIXTURE.with_name("champion-v1.yaml")
    )
    assert SecRetrievalConfiguration.model_validate(
        historical.model_dump(mode="json")
    ).execution_digest == (
        "4d002439318d970dcdbfcce55e08ddd2b04e6073612574bc06195a532e96ab96"
    )

    golden["question_set_version"] = "v1"
    paths[1].write_text(yaml.safe_dump(golden), encoding="utf-8")
    with pytest.raises(EvaluationInputReferenceError, match="question set reference"):
        load_configuration_evaluation_inputs(*paths[:2], different_configuration)


def test_evaluation_uses_production_owned_policy_contracts() -> None:
    assert contracts.Policy is retrieval_configuration.Policy
    assert contracts.RetrievalPolicy is retrieval_configuration.RetrievalPolicy
    assert contracts.KeywordSearchPolicy is retrieval_configuration.KeywordSearchPolicy


def inputs() -> tuple[dict, dict, dict]:
    question_id = load_sec_core_v1_questions().questions[0].question_id
    documents = {
        "document_set_id": "sample",
        "version": "v1",
        "documents": [
            {
                "cik": "0001652044",
                "accession_number": "0001652044-26-000018",
                "document_name": "filing.htm",
                "document_sha256": HASH_A,
            }
        ],
    }
    scenario = {
        "scenario_id": "hybrid",
        "version": "v1",
        "document_set_id": "sample",
        "chunking_policy": {
            "policy_id": "sections",
            "version": "v1",
            "strategy": "document",
            "tokenizer": "cl100k_base",
            "max_tokens": 100,
            "overlap_tokens": 10,
        },
        "embedding_policy": {
            "policy_id": "st",
            "version": "v1",
            "model": "mini",
            "model_revision": REVISION,
            "embedding_dimension": 384,
            "normalization": True,
        },
        "query_policy": {"policy_id": "fixed", "version": "v1"},
        "retrieval_policy": {"policy_id": "rrf", "version": "v1", "rrf_k": 60},
    }
    golden = {
        "evaluation_set_id": "gold",
        "version": "v1",
        "question_set_id": "sec-core",
        "question_set_version": "v1",
        "document_set_id": "sample",
        "questions": [
            {
                "question_id": question_id,
                "evidence_requirements": [
                    {
                        "requirement_id": "margin",
                        "evidence_role": "required",
                        "acceptable_spans": [
                            {
                                "document_sha256": HASH_A,
                                "section_path": "item_7",
                                "start_offset": 1,
                                "end_offset": 5,
                                "text_sha256": HASH_B,
                            }
                        ],
                    }
                ],
            }
        ],
    }
    return documents, scenario, golden


@pytest.mark.parametrize(
    ("index", "change"),
    [
        (
            0,
            lambda d: d["documents"].append(
                {**d["documents"][0], "document_name": "other.htm"}
            ),
        ),
        (1, lambda d: d["retrieval_policy"].update(rrf_k=61)),
        (1, lambda d: d["embedding_policy"].update(model_revision="d" * 40)),
        (
            2,
            lambda d: d["questions"][0]["evidence_requirements"][0]["acceptable_spans"][
                0
            ].update(end_offset=6),
        ),
        (
            2,
            lambda d: d["questions"].append(
                {
                    **d["questions"][0],
                    "question_id": load_sec_core_v1_questions()
                    .questions[1]
                    .question_id,
                }
            ),
        ),
    ],
)
def test_digest_changes_with_ordered_content(index: int, change) -> None:
    models = (EvaluationDocumentSet, RetrievalScenario, GoldenRetrievalSet)
    original = inputs()[index]
    changed = deepcopy(original)
    change(changed)
    assert (
        models[index].model_validate(original).content_digest
        != models[index].model_validate(changed).content_digest
    )


@pytest.mark.parametrize("model_index", [0, 1, 2])
def test_digest_is_stable_and_supplied_stale_digest_fails(model_index: int) -> None:
    model = (EvaluationDocumentSet, RetrievalScenario, GoldenRetrievalSet)[model_index]
    data = inputs()[model_index]
    digest = model.model_validate(data).content_digest
    assert (
        model.model_validate({**data, "content_digest": digest}).content_digest
        == digest
    )
    with pytest.raises(ValidationError, match="content_digest"):
        model.model_validate({**data, "content_digest": "0" * 64})


def test_inline_chunking_policy_is_pinned_in_scenario_digest(tmp_path: Path) -> None:
    scenario = inputs()[1]
    scenario["chunking_policy"] = {
        "policy_id": "sec_document",
        "version": "experiment-v1",
        "strategy": "document",
        "tokenizer": "cl100k_base",
        "max_tokens": 1000,
        "overlap_tokens": 50,
    }
    path = tmp_path / "scenario.yaml"
    path.write_text(yaml.safe_dump(scenario), encoding="utf-8")
    original = load_scenario(path)
    assert isinstance(original.chunking_policy, ChunkingPolicy)
    assert original.chunking_policy.max_tokens == 1000
    assert (
        original.model_dump(mode="json")["chunking_policy"]
        == scenario["chunking_policy"]
    )

    changed = deepcopy(scenario)
    changed["chunking_policy"]["overlap_tokens"] = 100
    assert (
        RetrievalScenario.model_validate(changed).content_digest
        != original.content_digest
    )

    changed["chunking_policy"]["overlap_tokens"] = 1000
    with pytest.raises(ValidationError, match="overlap_tokens"):
        RetrievalScenario.model_validate(changed)

    changed["chunking_policy"]["overlap_tokens"] = 50
    changed["chunking_policy"]["unexpected"] = True
    with pytest.raises(ValidationError, match="extra_forbidden"):
        RetrievalScenario.model_validate(changed)


def test_inline_embedding_policy_is_pinned_in_scenario_digest(tmp_path: Path) -> None:
    scenario = inputs()[1]
    scenario["embedding_policy"].update(
        embedding_dimension=384,
        normalization=True,
        query_prefix="query: ",
        batch_size=32,
    )
    path = tmp_path / "scenario.yaml"
    path.write_text(yaml.safe_dump(scenario), encoding="utf-8")

    original = load_scenario(path)
    assert isinstance(original.embedding_policy, EmbeddingPolicy)
    assert original.embedding_policy.query_prefix == "query: "
    assert (
        original.model_dump(mode="json")["embedding_policy"]
        == scenario["embedding_policy"]
    )

    changed = deepcopy(scenario)
    changed["embedding_policy"]["batch_size"] = 16
    assert (
        RetrievalScenario.model_validate(changed).content_digest
        != original.content_digest
    )

    changed["embedding_policy"]["batch_size"] = 0
    with pytest.raises(ValidationError, match="batch_size"):
        RetrievalScenario.model_validate(changed)

    changed["embedding_policy"]["batch_size"] = 32
    changed["embedding_policy"]["model_revision"] = "main"
    with pytest.raises(ValidationError, match="immutable"):
        RetrievalScenario.model_validate(changed)


@pytest.mark.parametrize("missing_field", ["max_tokens", "embedding_dimension"])
def test_scenario_requires_complete_policies(missing_field: str) -> None:
    scenario = inputs()[1]
    policy_name = (
        "chunking_policy" if missing_field == "max_tokens" else "embedding_policy"
    )
    scenario[policy_name].pop(missing_field)

    with pytest.raises(ValidationError, match=missing_field):
        RetrievalScenario.model_validate(scenario)


def test_rejects_unknown_fields_duplicate_ids_and_moving_revision() -> None:
    documents, scenario, golden = inputs()
    with pytest.raises(ValidationError, match="extra_forbidden"):
        EvaluationDocumentSet.model_validate({**documents, "unexpected": True})
    documents["documents"].append(documents["documents"][0])
    with pytest.raises(ValidationError, match="unique"):
        EvaluationDocumentSet.model_validate(documents)
    golden["questions"].append(golden["questions"][0])
    with pytest.raises(ValidationError, match="unique"):
        GoldenRetrievalSet.model_validate(golden)
    scenario["embedding_policy"]["model_revision"] = "main"
    with pytest.raises(ValidationError, match="immutable"):
        RetrievalScenario.model_validate(scenario)


def executable_inputs() -> tuple[dict, dict, dict]:
    """Return inputs whose scenario production retrieval can run."""
    documents, scenario, golden = inputs()
    scenario["embedding_policy"].update(
        policy_id="sentence_transformers", version="fixture-v1"
    )
    return documents, scenario, golden


def test_loader_checks_references_before_downstream_work(tmp_path: Path) -> None:
    paths = [
        tmp_path / name for name in ("documents.yaml", "scenario.yaml", "golden.yaml")
    ]
    values = list(executable_inputs())
    for path, value in zip(paths, values, strict=True):
        path.write_text(yaml.safe_dump(value), encoding="utf-8")
    assert (
        load_draft_evaluation_inputs(*paths, question_set=load_sec_core_v1_questions())[
            0
        ].document_set_id
        == "sample"
    )

    values[2]["questions"][0]["question_id"] = "missing"
    paths[2].write_text(yaml.safe_dump(values[2]), encoding="utf-8")
    with pytest.raises(EvaluationInputReferenceError, match="unknown golden question"):
        load_draft_evaluation_inputs(*paths, question_set=load_sec_core_v1_questions())

    values[2]["questions"][0]["question_id"] = (
        load_sec_core_v1_questions().questions[0].question_id
    )
    values[1]["document_set_id"] = "different"
    paths[1].write_text(yaml.safe_dump(values[1]), encoding="utf-8")
    paths[2].write_text(yaml.safe_dump(values[2]), encoding="utf-8")
    with pytest.raises(EvaluationInputReferenceError, match="scenario document_set_id"):
        load_draft_evaluation_inputs(*paths, question_set=load_sec_core_v1_questions())

    values[1]["document_set_id"] = "sample"
    values[2]["document_set_id"] = "different"
    paths[1].write_text(yaml.safe_dump(values[1]), encoding="utf-8")
    paths[2].write_text(yaml.safe_dump(values[2]), encoding="utf-8")
    with pytest.raises(EvaluationInputReferenceError, match="golden document_set_id"):
        load_draft_evaluation_inputs(*paths, question_set=load_sec_core_v1_questions())


@pytest.mark.parametrize(
    ("scenario_changes", "keyword_query", "message"),
    [
        (
            {"retrieval_policy": {"policy_id": "other", "version": "v1", "rrf_k": 60}},
            None,
            "Unsupported retrieval policy",
        ),
        (
            {"embedding_policy": inputs()[1]["embedding_policy"]},
            None,
            "Unsupported embedding policy",
        ),
        (
            {"keyword_policy": {"policy_id": "postgres_fts", "version": "v1"}},
            ["maturities", "term debt"],
            "alternatives require postgres_fts/v2",
        ),
    ],
)
def test_draft_loader_rejects_scenarios_production_retrieval_cannot_run(
    tmp_path: Path,
    scenario_changes: dict,
    keyword_query: list[str] | None,
    message: str,
) -> None:
    paths = [
        tmp_path / name for name in ("documents.yaml", "scenario.yaml", "golden.yaml")
    ]
    documents, scenario, golden = executable_inputs()
    for path, value in zip(
        paths, (documents, {**scenario, **scenario_changes}, golden), strict=True
    ):
        path.write_text(yaml.safe_dump(value), encoding="utf-8")
    question_payload = load_sec_core_v1_questions().model_dump(
        mode="json", exclude={"content_digest"}
    )
    question_payload["questions"][0]["queries"][0]["keyword_query"] = keyword_query
    question_set = QuestionSet.model_validate(question_payload)

    with pytest.raises(ValueError, match=message):
        load_draft_evaluation_inputs(*paths, question_set=question_set)


def test_loader_pins_optional_keyword_policy_without_changing_legacy_digest(
    tmp_path: Path,
) -> None:
    """Verify keyword policy snapshots affect digests and reject stale identities.

    Args:
        tmp_path: Isolated directory for the scenario YAML consumed by the loader.
    """
    data = inputs()[1]
    path = tmp_path / "scenario.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    semantic = load_scenario(path)
    assert (
        semantic.content_digest
        == "c611a272813e17d7c6af0eb3603bfc173a67eabe4e22ab01a641eb15846c5730"
    )
    assert semantic.keyword_policy is None
    assert "keyword_policy" not in semantic.model_dump(mode="json")

    data["keyword_policy"] = {
        "policy_id": "postgres_fts",
        "version": "v1",
        "enabled": True,
        "text_search_config": "english",
    }
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    hybrid = load_scenario(path)
    assert hybrid.content_digest != semantic.content_digest
    assert hybrid.model_dump(mode="json")["keyword_policy"] == data["keyword_policy"]
    assert load_scenario(path) == hybrid

    data["content_digest"] = semantic.content_digest
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    with pytest.raises(ValidationError, match="content_digest"):
        load_scenario(path)


def test_keyword_alternative_policy_version_has_a_distinct_scenario_digest():
    data = inputs()[1]
    data["keyword_policy"] = {
        "policy_id": "postgres_fts",
        "version": "v1",
        "enabled": True,
        "text_search_config": "english",
    }
    original = RetrievalScenario.model_validate(data)
    data["keyword_policy"]["version"] = "v2"
    alternative = RetrievalScenario.model_validate(data)
    assert alternative.keyword_policy.version == "v2"
    assert alternative.content_digest != original.content_digest


@pytest.mark.parametrize(
    "changes",
    [
        {"text_search_config": "simple"},
        {"text_search_config": "english'); DROP TABLE documents; --"},
        {"enabled": "true"},
        {"policy_id": "other"},
        {"version": "v3"},
        {"unknown": True},
    ],
)
def test_loader_rejects_unsupported_keyword_policies(tmp_path: Path, changes) -> None:
    """Verify the loader rejects unsupported or coercible keyword policy values.

    Args:
        tmp_path: Isolated directory for the scenario YAML consumed by the loader.
        changes: Invalid keyword fields to overlay on an otherwise valid policy.
    """
    data = inputs()[1]
    data["keyword_policy"] = {
        "policy_id": "postgres_fts",
        "version": "v1",
        "enabled": True,
        "text_search_config": "english",
        **changes,
    }
    path = tmp_path / "scenario.yaml"
    path.write_text(yaml.safe_dump(data), encoding="utf-8")
    with pytest.raises(ValidationError):
        load_scenario(path)
