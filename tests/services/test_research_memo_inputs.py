"""Memo input assembly preserves the entire saved evidence judgment."""

import json
from datetime import date, datetime, timezone
from hashlib import sha256
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from app.domain.financial_analysis.income import analyze_income_history
from app.domain.standardized_facts.memo import MemoFactInputs
from app.domain.standardized_facts.ttm import SavedTtmFactSnapshot
from app.external_apis.adapters.resolver import ProviderResolver
from app.domain.financial_acquisitions import (
    FinancialAcquisitionPolicy,
    SavedFinancialAcquisitions,
    SavedPeerSetRequestFailure,
    SelectedFinancialPayloads,
    SelectedTtmCompany,
)
from app.domain.financial_analysis_sets import (
    FinancialAnalysisContent,
    FinancialAnalysisSet,
    FinancialAnalysisSources,
    FinancialPreparation,
    evidence_locators,
)
from app.domain.financial_payloads import (
    DurableProviderPayload,
    DurableTtmSnapshot,
    ProviderIdentity,
    TtmAcquisitionStatus,
)
from app.services.research_jobs.question_assessment.contracts import (
    CompleteAssessmentSet,
    QuestionAssessment,
)
from app.services.research_jobs.question_assessment.inputs import (
    ResearchJobContext,
    SelectedEvidenceSource,
)
from app.services.research_jobs.research_memo import configuration
from app.services.research_jobs.research_memo.configuration import (
    validate_memo_compatibility,
)
from app.services.research_jobs.research_memo.inputs import (
    FinancialResearchMemoInput,
    MemoWriter,
    assemble_financial_memo_input,
    recover_memo_input,
    assemble_memo_input,
)
from app.services.research_jobs.research_memo.configuration_defaults import (
    initial_filings_only_configuration,
    initial_financial_configuration,
    new_run_configuration,
)
from database.crud.research_memo import research_memos


@pytest.fixture
def complete_set(sec_retrieval_configuration):
    context = ResearchJobContext(
        research_job_id=UUID(int=1),
        owner_user_id=UUID(int=2),
        ticker="AAPL",
        packet_id=UUID(int=3),
        assessment_batch_id=UUID(int=4),
    )
    content = "USD millions. Revenue 120; excludes acquisitions. Revenue 90."
    source = SelectedEvidenceSource(
        chunk_id="revenue-chunk",
        operation_id=UUID(int=5),
        content=content,
        chunk_content_sha256=sha256(content.encode()).hexdigest(),
        document_id=1,
        document_sha256="a" * 64,
        source_url="https://www.sec.gov/source.htm",
        cik="0000320193",
        accession_number="0000320193-25-000001",
        document_name="source.htm",
        form_type="10-K",
        filing_date=date(2025, 2, 1),
        reporting_period=date(2024, 12, 31),
        filing_section="business",
        section_path="item_1",
        section_heading="Business",
        source_anchor="item-1",
        part=None,
        item="1",
        document_pages=(12,),
        start_offset=0,
        end_offset=len(content),
        chunk_index=0,
        chunking_policy=sec_retrieval_configuration.execution_settings.chunking_policy,
    )
    first_id, second_id = UUID(int=11), UUID(int=12)
    question = sec_retrieval_configuration.execution_settings.question_set.questions[0]
    conflicting = QuestionAssessment(
        assessment_id=UUID(int=10),
        context=context.model_copy(update={"question_execution_id": UUID(int=6)}),
        question=question,
        input_digest="b" * 64,
        status="conflicting_evidence",
        answer=None,
        assessment_rationale="The disclosures disagree.",
        missing_information=("Comparable periods are missing.",),
        limitations=("Acquisitions are excluded from one figure.",),
        findings=(),
        passages=tuple(
            {
                "passage_id": identity,
                "assessment_id": UUID(int=10),
                "packet_id": context.packet_id,
                "evidence_ref": "E1",
                "exact_excerpt": excerpt,
                "start_offset": content.index(excerpt),
                "end_offset": content.index(excerpt) + len(excerpt),
                "source": source,
            }
            for identity, excerpt in (
                (first_id, "Revenue 120"),
                (second_id, "Revenue 90"),
            )
        ),
        conflicts=(
            {
                "description": "Revenue figures disagree.",
                "passage_ids": (first_id, second_id),
                "resolved": False,
                "explanation": "Comparable periods are missing.",
            },
        ),
    )
    insufficient = QuestionAssessment(
        assessment_id=UUID(int=20),
        context=context,
        question=sec_retrieval_configuration.execution_settings.question_set.questions[
            1
        ],
        input_digest="c" * 64,
        status="insufficient_evidence",
        answer=None,
        assessment_rationale="No ownership evidence was selected.",
        missing_information=("CEO equity ownership is unknown.",),
        limitations=("Missing evidence does not establish no ownership.",),
        findings=(),
        passages=(),
        conflicts=(),
    )
    return CompleteAssessmentSet(
        id=UUID(int=30),
        context=context,
        question_set_digest="d" * 64,
        configuration_digest="e" * 64,
        assessments=(conflicting, insufficient),
    )


def assemble(ready, **overrides):
    return assemble_memo_input(
        ready,
        **{
            "research_job_id": ready.context.research_job_id,
            "user_id": ready.context.owner_user_id,
            "batch_id": ready.context.assessment_batch_id,
            "assessment_set_id": ready.id,
            **overrides,
        },
    )


def test_complete_input_preserves_order_gaps_conflicts_and_passage_map(complete_set):
    result = assemble(complete_set)

    assert result.assessment_set_id == UUID(int=30)
    for saved, visible in zip(
        complete_set.assessments, result.assessments, strict=True
    ):
        assert visible.model_dump(exclude={"passage_ids"}) == saved.model_dump(
            exclude={"context", "input_digest", "passages"}
        )
        assert visible.passage_ids == tuple(p.passage_id for p in saved.passages)
    assert tuple(result.allowed_passages) == (UUID(int=11), UUID(int=12))
    assert (
        result.allowed_passages[UUID(int=11)] == complete_set.assessments[0].passages[0]
    )
    assert "Comparable periods are missing." in result.model_dump_json()
    assert "USD millions." not in result.model_dump_json()
    with pytest.raises(TypeError):
        result.allowed_passages[uuid4()] = complete_set.assessments[0].passages[0]


@pytest.mark.parametrize("field", ["research_job_id", "batch_id", "assessment_set_id"])
def test_input_rejects_an_unexpected_job_batch_or_set(complete_set, field):
    with pytest.raises(ValueError, match="expected"):
        assemble(complete_set, **{field: uuid4()})


def test_input_rejects_foreign_user(complete_set):
    with pytest.raises(PermissionError):
        assemble(complete_set, user_id=uuid4())


@pytest.mark.parametrize(
    "field",
    ["research_job_id", "owner_user_id", "assessment_batch_id", "packet_id", "ticker"],
)
def test_input_rejects_assessments_from_a_different_context(complete_set, field):
    first, second = complete_set.assessments
    foreign = first.model_copy(
        update={
            "context": first.context.model_copy(
                update={field: "MSFT" if field == "ticker" else uuid4()}
            )
        }
    )
    with pytest.raises(ValueError, match="context"):
        assemble(complete_set.model_copy(update={"assessments": (foreign, second)}))


def test_input_rejects_duplicate_assessments(complete_set):
    first = complete_set.assessments[0]
    with pytest.raises(ValueError, match="Duplicate assessment"):
        assemble(complete_set.model_copy(update={"assessments": (first, first)}))


@pytest.mark.parametrize("status", ["answered", "partial"])
def test_input_preserves_supported_answer_and_ordered_finding_references(
    complete_set, status
):
    first, second = complete_set.assessments
    data = first.model_dump()
    data.update(
        status=status,
        answer="Revenue was reported as 120 million.",
        conflicts=(),
        missing_information=("Prior-year comparison is missing.",)
        if status == "partial"
        else (),
        findings=(
            {
                "finding_id": UUID(int=13),
                "assessment_id": first.assessment_id,
                "statement": "Revenue figures were disclosed.",
                "passage_ids": (UUID(int=12), UUID(int=11)),
            },
        ),
    )
    saved = QuestionAssessment.model_validate(data)
    result = assemble(complete_set.model_copy(update={"assessments": (saved, second)}))
    assert result.assessments[0].answer == "Revenue was reported as 120 million."
    assert result.assessments[0].findings == saved.findings
    assert result.assessments[0].status == status


@pytest.fixture
def financial_set(complete_set):

    observed = datetime(2026, 8, 10, tzinfo=timezone.utc)
    job = complete_set.context.research_job_id
    payloads = tuple(
        DurableProviderPayload(
            id=index,
            research_job_id=job,
            provider=ProviderIdentity.FMP,
            domain="market" if index == 4 else "financial",
            dataset=dataset,
            symbol="AAPL",
            request_params={"symbol": "AAPL"}
            if index == 4
            else {"symbol": "AAPL", "period": "quarter", "limit": 12},
            observed_at=observed,
            raw_data=[
                {
                    "symbol": "AAPL",
                    "date": "2026-06-30",
                    "filingDate": "2026-08-01",
                    "period": "Q2",
                    "fiscalYear": "2026",
                    "reportedCurrency": "USD",
                    "revenue": 100,
                    "netIncome": 20,
                    "price": 123,
                    "currency": "USD",
                }
            ],
        )
        for index, dataset in enumerate(
            (
                "income-statement",
                "balance-sheet-statement",
                "cash-flow-statement",
                "quote",
            ),
            start=1,
        )
    )
    raw_ttm = DurableTtmSnapshot(
        id=10,
        research_job_id=job,
        provider=ProviderIdentity.FMP,
        dataset="key-metrics-ttm",
        symbol="AAPL",
        request_params={"symbol": "AAPL"},
        requested_at=observed,
        observed_at=observed,
        status=TtmAcquisitionStatus.UNAVAILABLE,
        http_status=200,
        raw_data=[],
    )
    selections = SavedFinancialAcquisitions(
        id=UUID(int=40),
        research_job_id=job,
        policy=FinancialAcquisitionPolicy(),
        statement_history=SelectedFinancialPayloads(
            id=UUID(int=41), payload_ids=(1, 2, 3)
        ),
        quote=SelectedFinancialPayloads(id=UUID(int=42), payload_ids=(4,)),
        peer_set_failure=SavedPeerSetRequestFailure(
            id=UUID(int=43),
            provider=ProviderIdentity.FMP,
            subject_symbol="AAPL",
            requested_at=observed,
            failure_kind="transport",
            retryable=True,
        ),
        ttm_companies=(
            SelectedTtmCompany(id=UUID(int=44), symbol="AAPL", outcome=raw_ttm),
        ),
    )
    provider = ProviderResolver.for_payloads(ProviderIdentity.FMP)
    ttm = provider.interpret_ttm(raw_ttm)
    inputs = MemoFactInputs(
        financial_drafts=tuple(provider.interpret_memo_statements(payloads[:3])),
        quote=provider.interpret_quote(payloads[3:]),
    )
    content = FinancialAnalysisContent(
        sources=FinancialAnalysisSources(selections=selections, payloads=payloads),
        preparation=FinancialPreparation(
            selections=selections,
            inputs=inputs,
            peer_set=None,
            ttm_snapshots=tuple(ttm),
        ),
        ttm_snapshots=tuple(
            SavedTtmFactSnapshot(
                id=11 + index, research_job_id=job, **draft.model_dump()
            )
            for index, draft in enumerate(ttm)
        ),
        calculations=analyze_income_history(inputs.financial_drafts),
        peer_comparison=None,
        gaps=("peer_set_request_failed", "ttm:AAPL:empty_response"),
    )
    identity = UUID(int=50)
    return FinancialAnalysisSet(
        id=identity,
        research_job_id=job,
        published_at=observed,
        content=content,
        references=evidence_locators(identity, content),
    )


def test_financial_input_keeps_complete_assessments_and_selected_financial_evidence(
    complete_set, financial_set
):

    sec_only = assemble(complete_set)
    inputs = assemble_financial_memo_input(
        sec_only, financial_set, financial_analysis_set_id=financial_set.id
    )

    assert inputs.input_version == "research-memo-input/v2"
    assert inputs.assessment_input == sec_only
    assert tuple(inputs.allowed_passages) == (UUID(int=11), UUID(int=12))
    assert inputs.financial_analysis.read_snapshot() == financial_set
    assert tuple(inputs.allowed_financial_evidence) == tuple(
        ref.id for ref in financial_set.references
    )
    assert inputs.financial_analysis.formula_versions
    assert "peer_set_request_failed" in inputs.model_dump_json()


def _changed_calculation_input(content):
    result = content.calculations[0]
    item = result.inputs[0].model_copy(update={"value": 999})
    return {
        "calculations": (
            result.model_copy(update={"inputs": (item, *result.inputs[1:])}),
            *content.calculations[1:],
        )
    }


def _foreign_source_payload(content):
    payload = content.sources.payloads[0].model_copy(
        update={"research_job_id": uuid4()}
    )
    return {
        "sources": content.sources.model_copy(
            update={"payloads": (payload, *content.sources.payloads[1:])}
        )
    }


def _unexplained_missing_peer_set(content):
    selections = content.sources.selections.model_copy(
        update={"peer_set_failure": None}
    )
    return {
        "sources": content.sources.model_copy(update={"selections": selections}),
        "preparation": content.preparation.model_copy(
            update={"selections": selections}
        ),
    }


@pytest.mark.parametrize(
    ("tamper", "message"),
    [
        (
            _changed_calculation_input,
            "calculation input differs from selected statement",
        ),
        (_foreign_source_payload, "source payload belongs to another job"),
        (lambda content: {"ttm_snapshots": ()}, "TTM interpretation manifest"),
        (_unexplained_missing_peer_set, "explicit Peer Set failure"),
    ],
)
def test_financial_analysis_content_rejects_manifest_differing_from_selected_evidence(
    financial_set, tamper, message
):
    content = financial_set.content
    changed = {**dict(content), **tamper(content)}

    with pytest.raises(ValidationError, match=message):
        FinancialAnalysisContent.model_validate(changed)


@pytest.fixture
def financial_input(complete_set, financial_set):
    return assemble_financial_memo_input(
        assemble(complete_set),
        financial_set,
        financial_analysis_set_id=financial_set.id,
    )


def test_financial_input_round_trip_keeps_digest_and_detached_full_snapshot(
    financial_input,
):
    exported = financial_input.snapshot()
    restored = recover_memo_input(
        json.dumps(exported, indent=2, sort_keys=True),
        expected_digest=financial_input.content_digest,
        writer=MemoWriter.FINANCIAL,
    )
    assert restored == financial_input
    assert restored.snapshot() == exported
    assert "passages" in exported["assessment_input"]
    assert len(exported["assessment_input"]["passages"]) == 2


def test_financial_input_owns_original_and_exported_nested_sources(
    financial_input, financial_set
):
    original_json = financial_input.model_dump_json()
    original_digest = financial_input.content_digest
    financial_set.content.sources.payloads[0].raw_data[0]["revenue"] = 900
    financial_set.content.preparation.inputs.financial_drafts[0].key_line_items[
        "revenue"
    ] = 900
    detached = financial_input.financial_analysis.read_snapshot()
    detached.content.sources.payloads[0].raw_data[0]["revenue"] = 800
    exported = financial_input.snapshot()
    exported["financial_analysis"]["formula_versions"].append("invented.v99")
    exported["assessment_input"]["passages"][0]["source"]["content"] = "changed"
    recovered = recover_memo_input(
        json.dumps(financial_input.snapshot()),
        expected_digest=original_digest,
        writer=MemoWriter.FINANCIAL,
    )
    recovered.financial_analysis.read_snapshot().content.sources.payloads[0].raw_data[
        0
    ]["revenue"] = 700

    assert financial_input.model_dump_json() == original_json
    assert financial_input.content_digest == original_digest
    assert recovered == financial_input
    assert (
        financial_input.financial_analysis.read_snapshot()
        .content.sources.payloads[0]
        .raw_data[0]["revenue"]
        == 100
    )
    with pytest.raises(ValidationError, match="frozen"):
        financial_input.financial_analysis.snapshot_json = "{}"
    with pytest.raises(TypeError):
        financial_input.allowed_financial_evidence[uuid4()] = financial_set.references[
            0
        ]


@pytest.mark.parametrize(
    "field", ["input_version", "schema_version", "validator_version"]
)
@pytest.mark.parametrize("change", ["missing", "unsupported"])
def test_financial_input_recovery_rejects_missing_or_unsupported_versions(
    financial_input, field, change
):
    saved = financial_input.snapshot()
    if change == "missing":
        del saved[field]
    else:
        saved[field] = "future/v99"
    with pytest.raises((ValidationError, ValueError)):
        recover_memo_input(
            json.dumps(saved),
            expected_digest=financial_input.content_digest,
            writer=MemoWriter.FINANCIAL,
        )


@pytest.mark.parametrize(
    "change",
    [
        "set_id",
        "formulas",
        "allowed_evidence",
        "source",
        "missing_defaulted_field",
        "missing_financial_schema",
        "digest",
    ],
)
def test_financial_input_recovery_rejects_modified_selection(financial_input, change):
    saved = financial_input.snapshot()
    financial = saved["financial_analysis"]
    if change == "set_id":
        financial["analysis_set_id"] = str(uuid4())
    elif change == "formulas":
        financial["formula_versions"] = ["invented.formula.v99"]
    elif change == "allowed_evidence":
        financial["allowed_evidence"] = financial["allowed_evidence"][:-1]
    elif change == "digest":
        saved["content_digest"] = "f" * 64
    else:
        snapshot = json.loads(financial["snapshot_json"])
        if change == "source":
            snapshot["content"]["sources"]["payloads"][0]["raw_data"][0]["revenue"] = (
                500
            )
        elif change == "missing_defaulted_field":
            del snapshot["content"]["sources"]["selections"]["policy"]["max_requests"]
        else:
            del snapshot["content"]["schema_version"]
        financial["snapshot_json"] = json.dumps(snapshot)
    with pytest.raises(ValidationError):
        recover_memo_input(
            json.dumps(saved),
            expected_digest=financial_input.content_digest,
            writer=MemoWriter.FINANCIAL,
        )


@pytest.mark.parametrize(
    "field",
    [
        "schema_version",
        "formula_versions",
        "allowed_evidence",
        "snapshot_digest",
        "snapshot_json",
    ],
)
def test_financial_selection_requires_all_saved_pins(financial_input, field):
    saved = financial_input.snapshot()
    del saved["financial_analysis"][field]
    with pytest.raises(ValidationError, match=field):
        recover_memo_input(
            json.dumps(saved),
            expected_digest=financial_input.content_digest,
            writer=MemoWriter.FINANCIAL,
        )


@pytest.mark.parametrize("change", ["unsupported_schema", "missing_quote"])
def test_existing_financial_input_revalidates_copied_nested_selection(
    financial_input, change
):
    assert FinancialResearchMemoInput.model_validate(financial_input) == financial_input
    snapshot = json.loads(financial_input.financial_analysis.snapshot_json)
    if change == "unsupported_schema":
        snapshot["content"]["schema_version"] = "financial_analysis/v99"
    else:
        del snapshot["content"]["preparation"]["inputs"]["quote"]
    selection = financial_input.financial_analysis.model_copy(
        update={"snapshot_json": json.dumps(snapshot)}
    )
    forged = financial_input.model_copy(
        update={"financial_analysis": selection, "content_digest": ""}
    )

    with pytest.raises(ValidationError):
        FinancialResearchMemoInput.model_validate(forged)


def test_financial_input_requires_original_digest(financial_input):
    saved = financial_input.snapshot()
    del saved["content_digest"]
    with pytest.raises(ValidationError, match="digest"):
        recover_memo_input(
            json.dumps(saved),
            expected_digest=financial_input.content_digest,
            writer=MemoWriter.FINANCIAL,
        )
    with pytest.raises(ValueError, match="original digest"):
        recover_memo_input(
            json.dumps(financial_input.snapshot()),
            expected_digest="f" * 64,
            writer=MemoWriter.FINANCIAL,
        )


@pytest.mark.parametrize("change", ["set", "job", "subject", "references"])
def test_financial_input_rejects_unexpected_or_foreign_publication(
    complete_set, financial_set, change
):
    selected_id = financial_set.id
    if change == "set":
        selected_id = uuid4()
    elif change == "job":
        financial_set = financial_set.model_copy(update={"research_job_id": uuid4()})
    elif change == "subject":
        complete_set = complete_set.model_copy(
            update={
                "context": complete_set.context.model_copy(update={"ticker": "MSFT"})
            }
        )
    else:
        financial_set = financial_set.model_copy(
            update={"references": financial_set.references[:-1]}
        )
    with pytest.raises(ValueError):
        assemble_financial_memo_input(
            assemble(complete_set), financial_set, financial_analysis_set_id=selected_id
        )


def test_input_and_configuration_must_name_the_same_writer_without_storing_it(
    financial_input,
):
    filings_only = initial_filings_only_configuration()
    configuration = initial_financial_configuration()
    sec_only = financial_input.assessment_input

    assert (financial_input.writer, configuration.writer) == (
        MemoWriter.FINANCIAL,
        MemoWriter.FINANCIAL,
    )
    assert (sec_only.writer, filings_only.writer) == (
        MemoWriter.FILINGS_ONLY,
        MemoWriter.FILINGS_ONLY,
    )
    assert "writer" not in configuration.model_dump(mode="json")
    validate_memo_compatibility(financial_input, configuration)
    validate_memo_compatibility(financial_input.assessment_input, filings_only)
    for inputs, policy in (
        (financial_input, filings_only),
        (financial_input.assessment_input, configuration),
    ):
        with pytest.raises(ValueError, match="configuration"):
            validate_memo_compatibility(inputs, policy)


def test_every_memo_writer_has_a_workflow_rule_and_an_input_version():
    # A missing row would otherwise surface only as a KeyError at runtime.
    assert set(research_memos._WRITER_WORKFLOW_RULES) == set(MemoWriter)
    assert set(configuration._WRITER_BY_INPUT_VERSION.values()) == set(MemoWriter)


def test_sec_only_input_recovers_its_untagged_snapshot_and_rejects_changes(
    complete_set,
):
    inputs = assemble(complete_set)
    saved = inputs.snapshot()
    digest = inputs.content_digest

    restored = recover_memo_input(
        json.dumps(saved), expected_digest=digest, writer=MemoWriter.FILINGS_ONLY
    )

    assert restored == inputs
    assert "input_version" not in saved
    saved["assessments"][0]["assessment_rationale"] += " changed"
    with pytest.raises(ValueError, match="original digest"):
        recover_memo_input(
            json.dumps(saved), expected_digest=digest, writer=MemoWriter.FILINGS_ONLY
        )


def test_recovery_rejects_a_snapshot_saved_for_the_other_writer(
    complete_set, financial_input
):
    sec_only = assemble(complete_set)
    with pytest.raises(ValidationError):
        recover_memo_input(
            json.dumps(sec_only.snapshot()),
            expected_digest=sec_only.content_digest,
            writer=MemoWriter.FINANCIAL,
        )
    with pytest.raises(ValidationError):
        recover_memo_input(
            json.dumps(financial_input.snapshot()),
            expected_digest=financial_input.content_digest,
            writer=MemoWriter.FILINGS_ONLY,
        )


@pytest.mark.parametrize("writer", list(MemoWriter))
def test_new_run_configuration_selects_the_requested_writer(writer):
    assert new_run_configuration(writer).writer is writer


def test_financial_digest_is_independent_of_json_formatting(financial_input):
    saved = financial_input.snapshot()
    snapshot = json.loads(saved["financial_analysis"]["snapshot_json"])
    saved["financial_analysis"]["snapshot_json"] = json.dumps(
        snapshot, indent=3, sort_keys=False
    )
    recovered = recover_memo_input(
        json.dumps(saved, indent=4),
        expected_digest=financial_input.content_digest,
        writer=MemoWriter.FINANCIAL,
    )
    assert recovered == financial_input


@pytest.mark.parametrize(
    "change", ["selected_identity", "formula_version", "source_provenance"]
)
def test_new_financial_identity_includes_selected_set_formulas_and_provenance(
    complete_set, financial_set, change
):
    original = assemble_financial_memo_input(
        assemble(complete_set),
        financial_set,
        financial_analysis_set_id=financial_set.id,
    )
    saved = financial_set.model_dump(mode="json")
    if change == "selected_identity":
        saved["id"] = str(UUID(int=51))
    elif change == "formula_version":
        saved["content"]["calculations"][0]["formula_id"] += ".retained_variant"
    else:
        saved["content"]["sources"]["payloads"][0]["observed_at"] = (
            "2026-08-11T00:00:00Z"
        )
    snapshot = FinancialAnalysisSet.model_validate_json(json.dumps(saved))
    if change == "selected_identity":
        snapshot = snapshot.model_copy(
            update={"references": evidence_locators(snapshot.id, snapshot.content)}
        )
    changed = assemble_financial_memo_input(
        assemble(complete_set), snapshot, financial_analysis_set_id=snapshot.id
    )
    assert changed.content_digest != original.content_digest
    assert (
        changed.financial_analysis.snapshot_digest
        != original.financial_analysis.snapshot_digest
    )
