"""Persistence contract for terminal SEC retrieval evaluations."""

import hashlib
import json
import os
from fractions import Fraction
from pathlib import Path
import subprocess
import sys
import yaml
from types import SimpleNamespace
from uuid import UUID
from unittest.mock import AsyncMock

import pytest
from click.testing import CliRunner
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from evaluation.sec_retrieval import evaluator, loaders, runs
from evaluation.sec_retrieval import run as run_command
from evaluation.sec_retrieval.compare import (
    compare_runs,
)
from evaluation.sec_retrieval.contracts import (
    EvaluationDocumentSet,
    GoldenRetrievalSet,
    RetrievalScenario,
)
from evaluation.sec_retrieval.preparation import (
    PreparedRetrievalScenario,
)
from app.services.documents.regulatory_filings import policies
from app.services.research_jobs.sec_evidence.questions import QuestionSet
from app.services.research_jobs.sec_evidence.retrieval_configuration import (
    CHAMPION_CONFIGURATION_PATH,
    SecRetrievalConfiguration,
)
from database.documents.evaluation_models import (
    SecRetrievalEvaluationRun,
    SecRetrievalQuestionResult,
)
from retrieval_configuration_test_fixtures import load_sec_core_v1_questions


def test_fraction_json_records_decimal_and_exact_ratio() -> None:
    assert runs.to_json(Fraction(1, 19)) == {
        "numerator": 1,
        "denominator": 19,
        "decimal": 0.05263157894736842,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_question", [None, 1])
@pytest.mark.parametrize("keyword_enabled", [None, False, True])
@pytest.mark.parametrize("configured", [False, True])
async def test_run_persists_two_terminal_questions_and_only_complete_aggregates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failed_question: int | None,
    keyword_enabled: bool | None,
    configured: bool,
) -> None:
    questions = load_sec_core_v1_questions().questions[:2]
    documents = EvaluationDocumentSet.model_validate(
        {
            "document_set_id": "docs",
            "version": "v1",
            "documents": [
                {
                    "cik": "0001652044",
                    "accession_number": "0001652044-26-000018",
                    "document_name": "filing.htm",
                    "document_sha256": "a" * 64,
                }
            ],
        }
    )
    scenario_data = {
        "scenario_id": "scenario",
        "version": "v1",
        "document_set_id": "docs",
        "chunking_policy": policies.resolve_chunking_policy(
            policy_id="sec_document", version="v27"
        ).model_dump(mode="json"),
        "embedding_policy": {
            "policy_id": "st",
            "version": "v1",
            "model": "mini",
            "model_revision": "a" * 40,
            "embedding_dimension": 2,
            "normalization": True,
        },
        "query_policy": {"policy_id": "fixed", "version": "v1"},
        "retrieval_policy": {"policy_id": "rrf", "version": "v1", "rrf_k": 60},
    }
    if keyword_enabled is not None:
        scenario_data["keyword_policy"] = {
            "policy_id": "postgres_fts",
            "version": "v1",
            "enabled": keyword_enabled,
            "text_search_config": "english",
        }
    if configured:
        scenario_data["embedding_policy"]["policy_id"] = "sentence_transformers"
        scenario_data["embedding_policy"]["version"] = "fixture-v1"
        scenario_data["retrieval_policy"]["rrf_k"] = 17
    scenario = RetrievalScenario.model_validate(scenario_data)
    golden = GoldenRetrievalSet.model_validate(
        {
            "evaluation_set_id": "gold",
            "version": "v1",
            "question_set_id": "sec-core",
            "question_set_version": "v1",
            "document_set_id": "docs",
            "questions": [
                {
                    "question_id": question.question_id,
                    "evidence_requirements": [
                        {
                            "requirement_id": "evidence",
                            "evidence_role": "required",
                            "acceptable_spans": [
                                {
                                    "document_sha256": "a" * 64,
                                    "section_path": "item_1",
                                    "start_offset": 0,
                                    "end_offset": 4,
                                    "text_sha256": "b" * 64,
                                }
                            ],
                        }
                    ],
                }
                for question in questions
            ],
        }
    )
    monkeypatch.setattr(
        loaders,
        "load_draft_evaluation_inputs",
        lambda *args, **kwargs: (documents, scenario, golden),
    )
    monkeypatch.setattr(evaluator, "resolve_pinned_documents", _resolved)
    monkeypatch.setattr(evaluator, "validate_golden_spans", lambda *args: None)

    async def prepared(*args, **kwargs):
        return PreparedRetrievalScenario(
            scenario,
            (7,),
            (UUID(int=1),),
            scenario.embedding_policy,
        )

    monkeypatch.setattr(evaluator, "prepare_retrieval_scenario", prepared)
    question_payload = load_sec_core_v1_questions().model_dump(
        mode="json", exclude={"content_digest"}
    )
    question_payload["questions"] = question_payload["questions"][:2]
    question_payload["questions"][0]["queries"][0]["keyword_query"] = "net sales"
    question_set = QuestionSet.model_validate(question_payload)
    monkeypatch.setattr(loaders, "load_question_set", lambda path: question_set)

    class Adapter:
        async def embed(self, texts, *, policy):
            return [[1.0, 0.0]]

    class Search:
        def __init__(self):
            self.calls = 0
            self.keyword_calls = []

        async def similarity_search_prepared(self, **kwargs):
            self.calls += 1
            if failed_question is not None and self.calls == 3:
                raise RuntimeError("query unavailable")
            return []

        async def keyword_search_prepared(self, **kwargs):
            """Record a keyword request and model a successful search with no hits.

            Args:
                **kwargs: Prepared scope, query text, filters, and keyword policy.

            Returns:
                An empty result list that must persist as a completed query.
            """
            self.keyword_calls.append(kwargs)
            return []

    search = Search()
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'runs.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(SecRetrievalEvaluationRun.__table__.create)
        await connection.run_sync(SecRetrievalQuestionResult.__table__.create)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    dependencies = SimpleNamespace(
        document_repository=SimpleNamespace(),
        chunking_service=None,
        embedding_repository=None,
        embedding_adapter=Adapter(),
        claim_renewer=AsyncMock(),
        search=search,
        read_source=lambda key: _value(b"source"),
    )
    options = dict(
        document_set_path=tmp_path / "documents.yaml",
        scenario_path=tmp_path / "scenario.yaml",
        golden_set_path=tmp_path / "golden.yaml",
        k_values=(2, 7),
    )
    configuration = None
    if configured:
        configuration = SecRetrievalConfiguration.model_validate(
            {
                "configuration_id": "scenario",
                "version": "v1",
                "execution_settings": {
                    **{
                        key: value
                        for key, value in scenario.model_dump(mode="json").items()
                        if key.endswith("_policy")
                    },
                    "keyword_policy": scenario.keyword_policy,
                    "question_set": question_set,
                    "evidence_selection": {"k": 2},
                },
                "provenance": {"source_eval_run_id": str(UUID(int=1))},
            }
        )
        configuration_path = tmp_path / "configuration.yaml"
        configuration_path.write_text(
            yaml.safe_dump(configuration.model_dump(mode="json")), encoding="utf-8"
        )
        for path, model in (
            (options["document_set_path"], documents),
            (options["golden_set_path"], golden),
        ):
            path.write_text(
                yaml.safe_dump(model.model_dump(mode="json")), encoding="utf-8"
            )
        options.update(
            configuration_path=configuration_path, scenario_path=None, k_values=None
        )
    request = loaders.EvaluationRequest(**options)
    async with sessions() as session:
        first = await evaluator.run_evaluation(session, dependencies, request)
        if configuration is not None:
            renamed = configuration.model_dump(mode="json")
            renamed["configuration_id"] = "renamed-private"
            renamed["provenance"]["source_eval_run_id"] = str(UUID(int=99))
            configuration_path.write_text(yaml.safe_dump(renamed), encoding="utf-8")
        repeated = await evaluator.run_evaluation(session, dependencies, request)
        stored_run = await session.get(SecRetrievalEvaluationRun, first.run_id)
        rows = (
            (
                await session.execute(
                    select(SecRetrievalQuestionResult).order_by(
                        SecRetrievalQuestionResult.question_id
                    )
                )
            )
            .scalars()
            .all()
        )
    assert repeated.run_id == first.run_id
    assert stored_run is not None
    assert stored_run.policy_identities["retrieval"] == {
        **scenario_data["retrieval_policy"],
        "mode": "hybrid" if keyword_enabled else "semantic",
        "search_methods": (
            ["semantic", "keyword"] if keyword_enabled else ["semantic"]
        ),
    }
    assert stored_run.inputs["k_values"] == ([2] if configured else [2, 7])
    if configuration is not None:
        assert stored_run.inputs["configuration"] == configuration.model_dump(
            mode="json"
        )
        assert stored_run.inputs["execution_digest"] == configuration.execution_digest
        assert stored_run.policy_identities["evidence_selection"] == {"k": 2}
        assert first.run_id != configuration.provenance.source_eval_run_id
        assert stored_run.inputs["scenario"]["retrieval_policy"]["rrf_k"] == 17
        # Configuration runs hash execution_digest twice; saved runs keep both.
        assert (
            stored_run.identity_digest
            == {
                None: "7682f023d95735a1f86a665897a3d93533ea47a7d845a832f56f09ab4f1b2aa4",
                False: "dfdef135db665b23facf52ff1335473b56ed582c49add27474ab76e7352fed48",
                True: "8f51405da886d299b38c015d254184249e50b9f55bff548c993a8f259517b67d",
            }[keyword_enabled]
        )
    else:
        assert "configuration" not in stored_run.inputs
        assert "execution_digest" not in stored_run.inputs
        # Digests saved by runs before this evaluation called production's rule.
        assert (
            stored_run.identity_digest
            == {
                None: "1cbcb0bbc00c6279713e4b9821ab4f5d680784c5d7f50df56cdfefc08e0754c8",
                False: "0584d1add5a8d951e1d1c9ab2a78371c9fbe8cd13fe27ee081b7373e0eebeca6",
                True: "a35fe5a31327e680f1de78134ccd64ab33f43c3c1a0aaae99ed6ce6da8e6c8c2",
            }[keyword_enabled]
        )
    assert (
        stored_run.inputs["question_set"]["questions"][0]["queries"][0]["keyword_query"]
        == "net sales"
    )
    if keyword_enabled is not None:
        assert (
            stored_run.policy_identities["keyword"] == scenario_data["keyword_policy"]
        )
    else:
        assert "keyword" not in stored_run.policy_identities
    assert len(rows) == 2
    assert len(questions[0].queries) > 1
    assert search.calls == (3 if failed_question is not None else 4)
    assert all(
        len(row.rankings["queries"]) == (4 if keyword_enabled else 2)
        for row in rows
        if row.status == "completed"
    )
    assert len(search.keyword_calls) == (
        (2 if failed_question is not None else 4) if keyword_enabled else 0
    )
    if keyword_enabled:
        assert search.keyword_calls[0]["query_text"] == "net sales"
    for row in rows:
        if row.status == "completed":
            if configured:
                assert row.rankings["selected"] == []
            assert [query["search_method"] for query in row.rankings["queries"]] == (
                ["semantic", "keyword", "semantic", "keyword"]
                if keyword_enabled
                else ["semantic", "semantic"]
            )
    assert first.status == ("failed" if failed_question is not None else "completed")
    assert (first.aggregate_metrics is None) == (failed_question is not None)
    assert sum(row.status == "failed" for row in rows) == (failed_question is not None)
    if keyword_enabled and failed_question is None and not configured:
        scenario_data["keyword_policy"]["enabled"] = False
        scenario = RetrievalScenario.model_validate(scenario_data)
        async with sessions() as session:
            semantic = await evaluator.run_evaluation(session, dependencies, request)
            comparison = await compare_runs(session, semantic.run_id, first.run_id)
        assert semantic.status == "completed"
        assert semantic.run_id != first.run_id
        assert comparison.differing_baseline_fields == ()
        assert comparison.score_deltas is not None
        assert [score["k"] for score in comparison.score_deltas] == [2, 7]
        assert comparison.first.policies["keyword"]["enabled"] is False
        assert comparison.second.policies["keyword"]["enabled"] is True
        assert comparison.first.policies["retrieval"]["mode"] == "semantic"
        assert comparison.second.policies["retrieval"]["mode"] == "hybrid"
    await engine.dispose()


def test_cli_executes_evaluation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    document_set = tmp_path / "documents.yaml"
    scenario = tmp_path / "scenario.yaml"
    golden_set = tmp_path / "golden.yaml"
    question_set = tmp_path / "questions.yaml"
    for path in (document_set, scenario, golden_set, question_set):
        path.write_text("{}\n", encoding="utf-8")

    async def execute(
        request: loaders.EvaluationRequest,
    ) -> evaluator.EvaluationResult:
        assert request.document_set_path == document_set
        assert request.scenario_path == scenario
        assert request.golden_set_path == golden_set
        assert request.question_set_path == question_set
        assert request.k_values is None
        return evaluator.EvaluationResult(UUID(int=1), "completed", [], None)

    monkeypatch.setattr(run_command, "execute", execute)
    result = CliRunner().invoke(
        run_command.cli,
        [
            "--document-set",
            str(document_set),
            "--scenario",
            str(scenario),
            "--golden-set",
            str(golden_set),
            "--question-set",
            str(question_set),
        ],
    )

    assert result.exit_code == 0, result.output
    assert "completed" in result.output


def test_database_session_configures_mappers_in_fresh_process() -> None:
    environment = os.environ.copy()
    environment["PYTHONPATH"] = str(Path(__file__).resolve().parents[2] / "src")
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from database.session import async_session_factory; "
            "from database.research_jobs.models import ResearchJob; "
            "from sqlalchemy.orm import configure_mappers; configure_mappers()",
        ],
        capture_output=True,
        text=True,
        check=False,
        env=environment,
    )
    assert result.returncode == 0, result.stderr


@pytest.fixture
def configuration_cli_args(tmp_path):
    documents = tmp_path / "documents.yaml"
    golden = tmp_path / "golden.yaml"
    for path in (documents, golden):
        path.write_text("{}\n", encoding="utf-8")
    return [
        "--document-set",
        str(documents),
        "--golden-set",
        str(golden),
        "--configuration",
        str(CHAMPION_CONFIGURATION_PATH),
    ]


@pytest.mark.parametrize(
    "option, value",
    [
        ("--scenario", str(CHAMPION_CONFIGURATION_PATH)),
        ("--question-set", str(CHAMPION_CONFIGURATION_PATH)),
        ("--k", "5"),
    ],
)
def test_cli_reports_configuration_conflicts_as_usage_errors_before_database_work(
    monkeypatch, option, value, configuration_cli_args
) -> None:
    async def no_database_work(*args, **kwargs):
        pytest.fail("Conflicting settings must fail before database work")

    monkeypatch.setattr(run_command, "object_storage_from_settings", object)
    monkeypatch.setattr(evaluator, "resolve_pinned_documents", no_database_work)

    result = CliRunner().invoke(
        run_command.cli,
        [*configuration_cli_args, option, value],
    )

    assert result.exit_code == 2, result.output
    assert "configuration" in result.output.lower()


async def _value(value):
    return value


async def _resolved(*args):
    from evaluation.sec_retrieval.resolver import (
        ResolvedPinnedDocument,
    )

    return (
        ResolvedPinnedDocument(
            7,
            "0001652044",
            "0001652044-26-000018",
            "filing.htm",
            "10-K",
            "a" * 64,
            "filing",
            "s3://filing",
        ),
    )


@pytest.mark.asyncio
async def test_completed_configuration_run_saves_the_pinned_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Guards the saved-run format that run reuse and comparisons read."""
    question_payload = load_sec_core_v1_questions().model_dump(
        mode="json", exclude={"content_digest"}
    )
    question_payload["questions"] = question_payload["questions"][:2]
    question_payload["questions"][0]["queries"][0]["keyword_query"] = "net sales"
    question_set = QuestionSet.model_validate(question_payload)
    span = {"document_sha256": "a" * 64, "section_path": "item_1"}
    files = {
        "document_set_path": {
            "document_set_id": "docs",
            "version": "v1",
            "documents": [
                {
                    "cik": "0001652044",
                    "accession_number": "0001652044-26-000018",
                    "document_name": "filing.htm",
                    "document_sha256": "a" * 64,
                }
            ],
        },
        "golden_set_path": {
            "evaluation_set_id": "gold",
            "version": "v1",
            "question_set_id": "sec-core",
            "question_set_version": "v1",
            "document_set_id": "docs",
            "questions": [
                {
                    "question_id": question.question_id,
                    "evidence_requirements": [
                        {
                            "requirement_id": "evidence",
                            "evidence_role": "required",
                            "acceptable_spans": [
                                {
                                    **span,
                                    "start_offset": start,
                                    "end_offset": start + 4,
                                    "text_sha256": "b" * 64,
                                }
                            ],
                        }
                    ],
                }
                for question, start in zip(question_set.questions, (0, 10), strict=True)
            ],
        },
        "configuration_path": {
            "configuration_id": "scenario",
            "version": "v1",
            "execution_settings": {
                "chunking_policy": policies.resolve_chunking_policy(
                    policy_id="sec_document", version="v27"
                ).model_dump(mode="json"),
                "embedding_policy": {
                    "policy_id": "sentence_transformers",
                    "version": "fixture-v1",
                    "model": "mini",
                    "model_revision": "a" * 40,
                    "embedding_dimension": 2,
                    "normalization": True,
                },
                "query_policy": {"policy_id": "fixed", "version": "v1"},
                "retrieval_policy": {"policy_id": "rrf", "version": "v1", "rrf_k": 17},
                "keyword_policy": {
                    "policy_id": "postgres_fts",
                    "version": "v1",
                    "enabled": True,
                    "text_search_config": "english",
                },
                "question_set": question_set.model_dump(mode="json"),
                "evidence_selection": {"k": 2},
            },
            "provenance": {"source_eval_run_id": str(UUID(int=1))},
        },
    }
    paths = {}
    for option, payload in files.items():
        paths[option] = tmp_path / f"{option}.yaml"
        paths[option].write_text(yaml.safe_dump(payload), encoding="utf-8")

    async def prepared(scenario, *args, **kwargs):
        return PreparedRetrievalScenario(
            scenario,
            (7,),
            (UUID(int=1),),
            scenario.embedding_policy,
        )

    def chunk(chunk_id: str) -> policies.RetrievedChunk:
        return policies.RetrievedChunk(
            chunk_id=chunk_id,
            content="text",
            score=0.5,
            document_id=7,
            filing_section=policies.FilingSection.BUSINESS,
            section_heading="Business",
            source_anchor="item-1",
            source_url="https://example.test/filing",
            cik="0001652044",
            accession_number="0001652044-26-000018",
            document_name="filing.htm",
            form_type="10-K",
            filing_date="2026-01-30",
            operation_id=UUID(int=1),
            chunking_policy_id="sec_document",
            chunking_policy_version="v27",
            embedding_policy_id="sentence_transformers",
            embedding_policy_version="fixture-v1",
            embedding_model="mini",
            embedding_model_revision="a" * 40,
            start_offset=0,
            end_offset=4,
            chunk_index=0,
            **span,
        )

    class Search:
        semantic_calls = 0

        async def similarity_search_prepared(self, **kwargs):
            self.semantic_calls += 1
            return [chunk(f"semantic-{self.semantic_calls}")]

        async def keyword_search_prepared(self, **kwargs):
            return [chunk("keyword")]

    class Adapter:
        async def embed(self, texts, *, policy):
            return [[1.0, 0.0]]

    dependencies = SimpleNamespace(
        document_repository=SimpleNamespace(),
        chunking_service=None,
        embedding_repository=None,
        embedding_adapter=Adapter(),
        claim_renewer=AsyncMock(),
        search=Search(),
        read_source=lambda key: _value(b"source"),
    )
    monkeypatch.setattr(evaluator, "resolve_pinned_documents", _resolved)
    monkeypatch.setattr(evaluator, "validate_golden_spans", lambda *args: None)
    monkeypatch.setattr(evaluator, "prepare_retrieval_scenario", prepared)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'runs.db'}")
    async with engine.begin() as connection:
        await connection.run_sync(SecRetrievalEvaluationRun.__table__.create)
        await connection.run_sync(SecRetrievalQuestionResult.__table__.create)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async with sessions() as session:
        result = await evaluator.run_evaluation(
            session, dependencies, loaders.EvaluationRequest(**paths)
        )
    async with sessions() as session:
        run = await session.get(SecRetrievalEvaluationRun, result.run_id)
        rows = (
            await session.execute(
                select(SecRetrievalQuestionResult).order_by(
                    SecRetrievalQuestionResult.question_id
                )
            )
        ).scalars()
        snapshot = json.dumps(
            {
                "run": {
                    column: getattr(run, column)
                    for column in (
                        "identity_digest",
                        "status",
                        "evaluator_version",
                        "matching_policy_id",
                        "matching_policy_version",
                        "inputs",
                        "policy_identities",
                        "aggregate_metrics",
                        "error_detail",
                    )
                },
                "questions": [
                    {
                        column: getattr(row, column)
                        for column in (
                            "question_id",
                            "status",
                            "rankings",
                            "metrics",
                            "error_detail",
                        )
                    }
                    for row in rows
                ],
            }
        )
    await engine.dispose()

    assert (
        hashlib.sha256(snapshot.encode()).hexdigest()
        == "7189d52c45c0ccbd5cba46e794eb305fe79ee203bfafda529bd648fd64b388bf"
    ), snapshot
