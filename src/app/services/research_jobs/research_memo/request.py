"""Build the memo writer's one request from saved, verified evidence.

SEC excerpts come from owned question audits with scoped citations, verified
against the saved memo input and bound to it by digest; financial observations
come from the selected Financial Analysis Set with inline citations.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from pydantic import JsonValue
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.services.research_jobs.question_assessment import citations, contracts
from app.services.research_jobs.research_memo.configuration import MemoConfiguration
from app.services.research_jobs.research_memo.evidence_coverage import (
    MemoEvidenceCoverage,
    project_memo_evidence_coverage,
)
from app.services.research_jobs.research_memo.output import ResearchMemoOutput
from app.services.research_jobs.research_memo.inputs import (
    MemoInput,
    MemoQuestionAssessment,
    ResearchMemoInput,
)

from database.crud.question_assessment import question_assessments


@dataclass(frozen=True)
class SecProjection:
    """Ordered JSON-ready writer entries and the canonical IDs for output validation.

    ``input_digest`` is the ``content_digest`` of the assessment input the
    projection was built from; the writer rejects it for any other input.
    """

    assessments: list[dict[str, JsonValue]]
    passage_id_by_label: dict[str, UUID]
    input_digest: str


@dataclass(frozen=True)
class MemoWriterDeps:
    """Per-call detached evidence and saved policy, with no database session."""

    inputs: MemoInput
    configuration: MemoConfiguration
    sec_labels: Mapping[str, UUID]
    evidence_coverage: MemoEvidenceCoverage | None = None


SecExcerptLoader = Callable[[ResearchMemoInput], Awaitable[SecProjection]]
"""Read the SEC excerpts for the assessment input inside the writer's deadline."""


def preloaded_sec_excerpts(projection: SecProjection) -> SecExcerptLoader:
    """Supply SEC excerpts that the caller has already read."""

    async def load(_: ResearchMemoInput) -> SecProjection:
        return projection

    return load


def session_sec_excerpts(
    sessions: async_sessionmaker[AsyncSession],
) -> SecExcerptLoader:
    """Read the selected batch's verified excerpts in one short session."""

    async def load(inputs: ResearchMemoInput) -> SecProjection:
        async with sessions() as session:
            return await load_sec_projection(
                inputs,
                question_assessments.QuestionAssessmentRepository(session, sessions),
            )

    return load


async def build_writer_request(
    inputs: MemoInput,
    configuration: MemoConfiguration,
    load_sec_excerpts: SecExcerptLoader,
) -> tuple[str, MemoWriterDeps]:
    """Read the SEC excerpts for these inputs, then render the prompt and its deps."""
    assessments = inputs.assessment_input
    sec_projection = await load_sec_excerpts(assessments)
    if sec_projection.input_digest != assessments.content_digest:
        raise ValueError("SEC projection was built for other memo inputs")
    coverage = None
    if configuration.evidence_coverage_version is not None:
        coverage = project_memo_evidence_coverage(
            assessments, inputs.financial_snapshot()
        )
    prompt = (
        configuration.prompt + "\n" + _writer_input(inputs, sec_projection, coverage)
    )
    deps = MemoWriterDeps(
        inputs, configuration, sec_projection.passage_id_by_label.copy(), coverage
    )
    return prompt, deps


def _writer_input(
    inputs: MemoInput,
    sec_projection: SecProjection,
    coverage: MemoEvidenceCoverage | None,
) -> str:
    """Render the one request with inline SEC excerpts and financial evidence."""
    content = inputs.writer_content()
    content["assessment_input"]["assessments"] = sec_projection.assessments
    if coverage is not None:
        content["evidence_coverage"] = coverage.model_dump(mode="json")
    return json.dumps(
        content, ensure_ascii=False, separators=(",", ":"), allow_nan=False
    )


async def load_sec_projection(
    inputs: ResearchMemoInput,
    repository: question_assessments.QuestionAssessmentRepository,
) -> SecProjection:
    """Read the matching validated question audits for an owned, saved memo input.

    Args:
        inputs: Assessment input recovered from the original owned memo run.
        repository: Owned read repository bound to the caller's short read session.

    Returns:
        Detached writer evidence with memo-wide citation labels.

    Raises:
        ValueError: The batch, its published assessments, or the span evidence differs.
        PermissionError: The caller cannot read the batch.
    """
    context = inputs.context
    if context.assessment_batch_id is None:
        raise ValueError("Memo input has no saved assessment batch")
    complete = await repository.get_complete_assessments(
        context.research_job_id,
        context.owner_user_id,
        context.assessment_batch_id,
        supported_versions=citations.SPAN_ASSESSMENT_VERSIONS,
    )
    if complete is None:
        raise ValueError("Saved memo assessment batch is incomplete")
    batch, completed = complete
    if (
        batch.context != context
        or batch.configuration_digest != inputs.configuration_digest
        or batch.question_set.content_digest != inputs.question_set_digest
    ):
        raise ValueError("Question batch differs from the saved memo input")
    return project_sec_evidence(inputs, completed)


def project_sec_evidence(
    inputs: ResearchMemoInput,
    completed: Sequence[question_assessments.CompletedQuestionAssessment],
) -> SecProjection:
    """Attach selected spans from validated audits in the saved memo question order.

    Args:
        inputs: Original memo input including its authoritative passage map.
        completed: Corresponding completed records from the validated, owned batch read.

    Returns:
        Writer evidence and its label-to-UUID lookup.

    Raises:
        ValueError: The audits disagree with the saved input or a selected range is ambiguous.
    """
    view = SecProjection([], {}, inputs.content_digest)
    allowed = inputs.allowed_passages
    for index, (assessment, audit) in enumerate(
        zip(inputs.assessments, completed, strict=True), 1
    ):
        if (
            audit.id != assessment.assessment_id
            or audit.execution.input.question != assessment.question
        ):
            raise ValueError("Question audit differs from the saved memo assessment")
        entry, ids = _assessment_entry(assessment, audit, allowed, f"Q{index}")
        view.assessments.append(entry)
        view.passage_id_by_label.update(ids)
    if set(view.passage_id_by_label.values()) != set(allowed):
        raise ValueError("SEC projection does not cover the permitted passages")
    return view


def _assessment_entry(
    assessment: MemoQuestionAssessment,
    audit: question_assessments.CompletedQuestionAssessment,
    allowed: Mapping[UUID, contracts.CitedPassage],
    prefix: str,
) -> tuple[dict[str, JsonValue], dict[str, UUID]]:
    """Match one question's frozen spans to its saved passages and finding links."""
    result = audit.result
    # The writer prompt is dumped unsorted, so these keys follow the saved fields.
    entry = assessment.model_dump(mode="json", exclude={"passage_ids"})
    entry.update(
        span_excerpts={},
        passage_uuid_by_span_id={},
        passage_groups={},
        citation_label_prefix=prefix,
    )
    if isinstance(result, contracts.EmptyEvidenceAssessment):
        _require_matching_empty_judgement(assessment, result)
        return entry, {}
    call = audit.execution.model_call
    if call is None:
        raise ValueError("Saved question execution lacks its accepted span selection")
    proposal = call.proposal
    _require_matching_result(assessment, result, allowed)
    groups = {g.passage_ref: list(g.span_ids) for g in proposal.passages}
    selected = citations.selected_span_excerpts(
        audit.execution.input, call.prepared_citation, result.passages, groups
    )
    ids = {sid: passage.passage_id for sid, passage in selected.items()}
    _require_saved_group_mapping(call.passage_ref_mapping, groups, ids)
    labels = {pid: f"{prefix}.{sid}" for sid, pid in ids.items()}
    entry["span_excerpts"] = {
        sid: passage.exact_excerpt for sid, passage in selected.items()
    }
    entry["passage_groups"] = groups
    entry["passage_uuid_by_span_id"] = {sid: str(pid) for sid, pid in ids.items()}
    _link_local_groups(entry, assessment, proposal, groups, ids, labels)
    return entry, {label: pid for pid, label in labels.items()}


def _require_matching_empty_judgement(
    assessment: MemoQuestionAssessment, result: contracts.EmptyEvidenceAssessment
) -> None:
    """Raise unless the saved assessment repeats the empty-evidence judgement exactly."""
    if assessment.passage_ids or result.model_dump(
        exclude={"passages"}
    ) != assessment.model_dump(exclude={"assessment_id", "question", "passage_ids"}):
        raise ValueError("Empty evidence judgment differs from the saved assessment")


def _require_matching_result(
    assessment: MemoQuestionAssessment,
    result: contracts.QuestionAssessment,
    allowed: Mapping[UUID, contracts.CitedPassage],
) -> None:
    """Raise unless the saved assessment and its passages match the validated result."""
    if result.assessment_id != assessment.assessment_id or (
        result.model_dump(exclude={"context", "input_digest", "passages"})
        != assessment.model_dump(exclude={"passage_ids"})
    ):
        raise ValueError("Saved memo assessment differs from the validated result")
    passages = result.passages
    if tuple(p.passage_id for p in passages) != assessment.passage_ids or any(
        allowed.get(p.passage_id) != p for p in passages
    ):
        raise ValueError("Published Cited Passages differ from the memo snapshot")


def _require_saved_group_mapping(
    saved: Mapping[str, tuple[str, ...]],
    groups: Mapping[str, list[str]],
    ids: Mapping[str, UUID],
) -> None:
    """Raise unless the selected spans give the execution's saved group-to-UUID mapping."""
    mapping = {
        ref: tuple(dict.fromkeys(str(ids[s]) for s in group))
        for ref, group in groups.items()
    }
    if mapping != saved:
        raise ValueError("Selected spans disagree with the saved passage group mapping")


def _link_local_groups(
    entry: dict[str, Any],
    assessment: MemoQuestionAssessment,
    proposal: contracts.ProposedSpanQuestionAssessment,
    groups: Mapping[str, list[str]],
    ids: Mapping[str, UUID],
    labels: Mapping[UUID, str],
) -> None:
    """Replace entry finding and conflict passage IDs with local refs and labels.

    Each finding also receives its local finding_ref.

    Raises:
        ValueError: A local group resolves to other passages than the published links.
    """
    for field, published, proposed in (
        ("findings", assessment.findings, proposal.findings),
        ("conflicts", assessment.conflicts, proposal.conflicts),
    ):
        for item, saved, local in zip(entry[field], published, proposed, strict=True):
            linked = list(
                dict.fromkeys(ids[s] for ref in local.passage_refs for s in groups[ref])
            )
            if tuple(linked) != saved.passage_ids:
                raise ValueError(
                    "Local group differs from the published citation links"
                )
            item.pop("passage_ids")
            item["passage_refs"] = list(local.passage_refs)
            item["citation_labels"] = [labels[pid] for pid in linked]
    for item, finding in zip(entry["findings"], proposal.findings, strict=True):
        item["finding_ref"] = finding.finding_ref


_SEC_ALIAS = re.compile(r"\[\[passage:(Q\d+\.E\d+-S\d+)\]\]")


def resolve_sec_citations(
    draft: ResearchMemoOutput, labels: Mapping[str, UUID]
) -> ResearchMemoOutput:
    """Replace whole SEC label markers throughout validated memo text fields."""

    def canonical(match: re.Match[str]) -> str:
        """Resolve one scoped alias to its selected passage."""
        passage_id = labels.get(match[1])
        if passage_id is None:
            raise ValueError(f"Unknown SEC citation label {match[1]}")
        return f"[[passage:{passage_id}]]"

    # Schema field names and enum values cannot contain citation syntax. Complete
    # ASCII markers survive JSON encoding, including inside nested prose fields.
    return ResearchMemoOutput.model_validate_json(
        _SEC_ALIAS.sub(canonical, draft.model_dump_json())
    )
