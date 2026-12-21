"""Immutable memo input snapshots: complete assessments and financial selections.

An SEC-only input, which the filings-only writer reads, detaches every saved
assessment and its permitted passage map. A v2 financial input adds one exact
Financial Analysis Set. Both implement ``MemoInput``, and each names the
``MemoWriter`` that reads it, so callers never branch on which input they hold.
These are pure value types; ``ResearchMemoRepository`` loads them when it
claims a run.
"""

from collections.abc import Mapping
from enum import StrEnum
from hashlib import sha256
import json
from types import MappingProxyType
from typing import Any, ClassVar, Literal, Protocol, Self, assert_never
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    ModelWrapValidatorHandler,
    ValidationInfo,
    model_validator,
)

from app.domain import financial_analysis_sets
from app.domain.contract_types import NonBlankText
from app.services.research_jobs.question_assessment import (
    contracts,
    inputs as qa_inputs,
)
from app.services.research_jobs.research_memo.charts import verify_resolved_charts
from app.services.research_jobs.research_memo.output import (
    MemoReferences,
    ResearchMemoOutput,
    validate_filings_only_memo_references,
    validate_memo_references,
)
from app.services.research_jobs.sec_evidence import questions


class MemoWriter(StrEnum):
    """The memo writer a saved input and its configuration select."""

    FINANCIAL = "financial"
    FILINGS_ONLY = "filings_only"


class MemoPins(Protocol):
    """Version pins that a saved memo configuration fixes for its input."""

    @property
    def input_version(self) -> str: ...

    @property
    def schema_version(self) -> str: ...

    @property
    def validator_version(self) -> str: ...


def require_saved_digest(
    value: object, info: ValidationInfo, *, message: str
) -> object:
    """Raise ValueError(message) when JSON recovery lacks the saved digest."""
    if info.mode == "json" and (
        not isinstance(value, dict)
        or not isinstance(value.get("content_digest"), str)
        or not value["content_digest"].strip()
    ):
        raise ValueError(message)
    return value


class MemoQuestionAssessment(BaseModel):
    """All saved question judgments; full passage context is available on demand."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    assessment_id: UUID
    question: questions.EvidenceQuestion
    status: contracts.AssessmentStatus
    answer: NonBlankText | None
    assessment_rationale: NonBlankText
    findings: tuple[contracts.EvidenceFinding, ...]
    conflicts: tuple[contracts.EvidenceConflict, ...]
    missing_information: tuple[NonBlankText, ...]
    limitations: tuple[NonBlankText, ...]
    passage_ids: tuple[UUID, ...]


class ResearchMemoInput(BaseModel):
    """Detached ordered input, with application-only authoritative passages.

    Serialize with model_dump_json for the upfront assessment payload. Retained
    passages are excluded from serialization and exposed as an immutable map
    for reference validation and application-derived citation provenance.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    writer: ClassVar[MemoWriter] = MemoWriter.FILINGS_ONLY

    assessment_set_id: UUID
    context: qa_inputs.ResearchJobContext
    question_set_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    configuration_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    assessments: tuple[MemoQuestionAssessment, ...] = Field(min_length=1)
    passages: tuple[contracts.CitedPassage, ...] = Field(exclude=True)

    @model_validator(mode="after")
    def reject_duplicate_identities(self) -> Self:
        """Require unique assessments, questions and passages in the manifest."""
        if len({a.assessment_id for a in self.assessments}) != len(self.assessments):
            raise ValueError("Duplicate assessment identities in published set")
        if len({a.question.question_id for a in self.assessments}) != len(
            self.assessments
        ):
            raise ValueError("Duplicate questions in published set")
        if len({p.passage_id for p in self.passages}) != len(self.passages):
            raise ValueError("Duplicate passage identities in published set")
        return self

    @property
    def allowed_passages(self) -> Mapping[UUID, contracts.CitedPassage]:
        """Permitted saved IDs and provenance, in assessment and passage order."""
        return MappingProxyType({p.passage_id: p for p in self.passages})

    @property
    def assessment_input(self) -> Self:
        """The complete assessments; an SEC-only input is exactly that."""
        return self

    @property
    def allowed_financial_evidence(
        self,
    ) -> Mapping[UUID, financial_analysis_sets.FinancialEvidenceLocator]:
        """No financial evidence: the filings-only writer cites SEC passages alone."""
        return MappingProxyType({})

    @property
    def content_digest(self) -> str:
        """Identify all saved assessments and provenance; computed on each read."""
        canonical = json.dumps(
            self.snapshot(),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        )
        return sha256(canonical.encode("utf-8")).hexdigest()

    def snapshot(self) -> dict[str, JsonValue]:
        """Retain the entire input, including application-only authoritative passages."""
        return {
            **self.model_dump(mode="json"),
            "passages": [item.model_dump(mode="json") for item in self.passages],
        }

    def financial_snapshot(self) -> None:
        """No Financial Analysis Set is selected for an SEC-only input."""
        return None

    def require_pins(self, pins: MemoPins) -> None:
        """Raise ValueError unless the filings-only writer has owned passages.

        An SEC-only input carries no version tags of its own; the writer match
        already fixes the configuration's input version.
        """
        if not self.allowed_passages:
            raise ValueError("Filings-only writing requires owned SEC passages")

    def check_references(
        self, output: ResearchMemoOutput, *, validator_version: str
    ) -> MemoReferences:
        """Check the output under the filings-only rules: owned passages only."""
        return validate_filings_only_memo_references(
            output, self.allowed_passages.keys(), validator_version=validator_version
        )

    def writer_content(self) -> dict[str, Any]:
        """Return the JSON-ready request body before SEC excerpts are attached."""
        return {"assessment_input": self.model_dump(mode="json")}

    def cited_financial_evidence(
        self,
        output: ResearchMemoOutput,
        cited_financial_ids: tuple[UUID, ...],
        *,
        charts_enabled: bool,
    ) -> tuple[financial_analysis_sets.FinancialEvidenceReference, ...]:
        """Resolve no financial citations; reference checks reject any."""
        return ()


class MemoFinancialSelection(BaseModel):
    """Exact selected publication and manifest, protected from nested mutation.

    The canonical JSON retains the entire publication, including sources,
    reported periods, original formulas, contributors, outcomes and references.
    ``read_snapshot`` returns a new detached object on every read because the
    source contracts contain mutable dictionaries inside otherwise frozen models.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    analysis_set_id: UUID
    research_job_id: UUID
    schema_version: Literal["financial_analysis/v1"]
    snapshot_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    formula_versions: tuple[NonBlankText, ...]
    allowed_evidence: tuple[financial_analysis_sets.FinancialEvidenceLocator, ...]
    snapshot_json: NonBlankText = Field(repr=False)

    @model_validator(mode="after")
    def validate_manifest(self) -> Self:
        """Check explicit identity, versions and the complete allowed reference set."""
        snapshot = self.read_snapshot()
        saved = json.loads(self.snapshot_json)
        if saved != snapshot.model_dump(mode="json"):
            raise ValueError("Financial snapshot must retain every original field")
        canonical = json.dumps(
            saved, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
        object.__setattr__(self, "snapshot_json", canonical)
        if (
            self.analysis_set_id != snapshot.id
            or self.research_job_id != snapshot.research_job_id
            or snapshot.content.sources.selections.research_job_id
            != snapshot.research_job_id
            or self.schema_version != snapshot.content.schema_version
        ):
            raise ValueError(
                "Financial selection identity or schema differs from snapshot"
            )
        if self.snapshot_digest != financial_analysis_sets.content_digest(saved):
            raise ValueError("Financial selection digest does not match snapshot")
        if self.formula_versions != _formula_versions(snapshot):
            raise ValueError(
                "Financial selection formula versions differ from snapshot"
            )
        if (
            self.allowed_evidence != snapshot.references
            or snapshot.references
            != financial_analysis_sets.evidence_locators(snapshot.id, snapshot.content)
        ):
            raise ValueError(
                "Financial selection allowed evidence differs from complete manifest"
            )
        return self

    def read_snapshot(self) -> financial_analysis_sets.FinancialAnalysisSet:
        """Return the complete saved publication without recomputing analysis."""
        return financial_analysis_sets.FinancialAnalysisSet.model_validate_json(
            self.snapshot_json
        )


class FinancialResearchMemoInput(BaseModel):
    """Explicit v2 input: complete assessments and one selected financial set.

    ``model_dump_json`` retains the financial publication as canonical JSON text.
    Use ``snapshot`` for durable export: it also retains the application-only
    passage provenance excluded from the upfront SEC summaries. Every version
    field is required; SEC-only inputs are never upgraded by defaults.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    writer: ClassVar[MemoWriter] = MemoWriter.FINANCIAL

    input_version: Literal["research-memo-input/v2"]
    schema_version: Literal["research-memo/v2"]
    validator_version: Literal["memo-references/v2"]
    assessment_input: ResearchMemoInput
    financial_analysis: MemoFinancialSelection
    content_digest: str = ""

    @model_validator(mode="wrap")
    @classmethod
    def revalidate_existing_input(
        cls, value: object, handler: ModelWrapValidatorHandler[Self]
    ) -> Self:
        """Recheck nested pins when callers validate an existing or copied model."""
        if isinstance(value, cls):
            # Pydantic otherwise skips nested field validation for an instance.
            # Export all provenance so copied inputs use the same trust boundary
            # as ordinary dict/JSON input, without caching parsed publications.
            exported = value.model_dump(mode="python")
            exported["assessment_input"]["passages"] = tuple(
                passage.model_dump(mode="python")
                for passage in value.assessment_input.passages
            )
            value = exported
        return handler(value)

    @model_validator(mode="before")
    @classmethod
    def check_saved_digest(cls, value: object, info: ValidationInfo) -> object:
        """JSON recovery must preserve the original input identity."""
        return require_saved_digest(
            value,
            info,
            message="Saved financial memo input requires its original digest",
        )

    @model_validator(mode="after")
    def validate_selected_evidence(self) -> Self:
        """Reject mixed-job evidence, incomplete passage maps and altered pins.

        The nested SEC input has already rejected duplicate identities.
        """
        assessments = self.assessment_input
        if (
            self.financial_analysis.research_job_id
            != assessments.context.research_job_id
        ):
            raise ValueError("Financial selection belongs to a different ResearchJob")
        # The nested selection validator has already checked every snapshot field,
        # digest and manifest. Reading its canonical quote needs no second full
        # FinancialAnalysisSet validation and retains no parsed mutable state.
        selected = json.loads(self.financial_analysis.snapshot_json)
        if (
            selected["content"]["preparation"]["inputs"]["quote"]["symbol"]
            != assessments.context.ticker
        ):
            raise ValueError("Financial selection belongs to a different subject")
        expected_passages = tuple(
            passage_id
            for item in assessments.assessments
            for passage_id in item.passage_ids
        )
        if expected_passages != tuple(item.passage_id for item in assessments.passages):
            raise ValueError(
                "Financial memo assessment or passage manifest is incomplete"
            )
        for assessment in assessments.assessments:
            for passage_id in assessment.passage_ids:
                passage = assessments.allowed_passages[passage_id]
                if (
                    passage.assessment_id != assessment.assessment_id
                    or passage.packet_id != assessments.context.packet_id
                ):
                    raise ValueError(
                        "Financial memo passage ownership differs from assessment"
                    )
        digest = financial_analysis_sets.content_digest(
            self._snapshot(include_digest=False)
        )
        if self.content_digest and self.content_digest != digest:
            raise ValueError("Financial memo input digest does not match content")
        object.__setattr__(self, "content_digest", digest)
        return self

    @property
    def assessment_set_id(self) -> UUID:
        """Expose the original complete assessment selection to saved-run callers."""
        return self.assessment_input.assessment_set_id

    @property
    def context(self) -> qa_inputs.ResearchJobContext:
        """Retain the selected assessment owner and ResearchJob execution context."""
        return self.assessment_input.context

    @property
    def allowed_passages(self) -> Mapping[UUID, contracts.CitedPassage]:
        """Fixed passage namespace from the complete selected assessments."""
        return self.assessment_input.allowed_passages

    @property
    def allowed_financial_evidence(
        self,
    ) -> Mapping[UUID, financial_analysis_sets.FinancialEvidenceLocator]:
        """Fixed financial namespace from the complete selected publication."""
        return MappingProxyType(
            {item.id: item for item in self.financial_analysis.allowed_evidence}
        )

    def snapshot(self) -> dict[str, JsonValue]:
        """Export detached complete inputs, including authoritative SEC provenance."""
        return self._snapshot(include_digest=True)

    def _snapshot(self, *, include_digest: bool) -> dict[str, JsonValue]:
        result = self.model_dump(mode="json", exclude={"content_digest"})
        result["assessment_input"] = self.assessment_input.snapshot()
        if include_digest:
            result["content_digest"] = self.content_digest
        return result

    def financial_snapshot(self) -> financial_analysis_sets.FinancialAnalysisSet:
        """Return the selected publication, parsed again on each call."""
        return self.financial_analysis.read_snapshot()

    def require_pins(self, pins: MemoPins) -> None:
        """Raise ValueError unless this input recovers and matches the version pins."""
        recover_memo_input(
            json.dumps(self.snapshot()),
            expected_digest=self.content_digest,
            writer=self.writer,
        )
        if (
            self.input_version != pins.input_version
            or self.schema_version != pins.schema_version
            or self.validator_version != pins.validator_version
        ):
            raise ValueError("Memo input and configuration versions are incompatible")

    def check_references(
        self, output: ResearchMemoOutput, *, validator_version: str
    ) -> MemoReferences:
        """Check the output's passage and financial citations against this input."""
        return validate_memo_references(
            output,
            permitted_passage_ids=self.allowed_passages.keys(),
            permitted_financial_ids=self.allowed_financial_evidence.keys(),
            validator_version=validator_version,
        )

    def writer_content(self) -> dict[str, Any]:
        """Return the JSON-ready request body before SEC excerpts are attached.

        The financial publication is replaced by its projected observations.
        """
        content = self.model_dump(mode="json", exclude={"financial_analysis"})
        content["financial_analysis"] = project_financial_evidence(self)
        return content

    def cited_financial_evidence(
        self,
        output: ResearchMemoOutput,
        cited_financial_ids: tuple[UUID, ...],
        *,
        charts_enabled: bool,
    ) -> tuple[financial_analysis_sets.FinancialEvidenceReference, ...]:
        """Verify any charts, then resolve prose and chart-only financial citations.

        Prose citations keep their order; a chart-only source follows them
        once, in chart order.
        """
        financial = self.financial_snapshot()
        if charts_enabled:
            verify_resolved_charts(output.charts, financial, output.research_memo)
        chart_ids = (item for chart in output.charts for item in chart.evidence_ids)
        financial_ids = dict.fromkeys((*cited_financial_ids, *chart_ids))
        return tuple(financial.resolve_evidence(item) for item in financial_ids)


class MemoInput(Protocol):
    """What every memo input offers, whichever writer reads it."""

    @property
    def writer(self) -> MemoWriter:
        """The writer this input's saved configuration must select."""
        ...

    @property
    def assessment_set_id(self) -> UUID: ...

    @property
    def context(self) -> qa_inputs.ResearchJobContext: ...

    @property
    def assessment_input(self) -> ResearchMemoInput:
        """The complete assessments and their authoritative passages."""
        ...

    @property
    def allowed_passages(self) -> Mapping[UUID, contracts.CitedPassage]: ...

    @property
    def allowed_financial_evidence(
        self,
    ) -> Mapping[UUID, financial_analysis_sets.FinancialEvidenceLocator]: ...

    @property
    def content_digest(self) -> str:
        """The saved input digest that recovery compares."""
        ...

    def snapshot(self) -> dict[str, JsonValue]:
        """The durable JSON export saved with the run."""
        ...

    def financial_snapshot(
        self,
    ) -> financial_analysis_sets.FinancialAnalysisSet | None:
        """The selected Financial Analysis Set, or None when there is none."""
        ...

    def require_pins(self, pins: MemoPins) -> None:
        """Raise ValueError unless the saved version pins suit this input."""
        ...

    def check_references(
        self, output: ResearchMemoOutput, *, validator_version: str
    ) -> MemoReferences:
        """Check the output's citations against the evidence this input permits."""
        ...

    def writer_content(self) -> dict[str, Any]:
        """The JSON-ready request body, whose ``assessment_input`` takes the excerpts."""
        ...

    def cited_financial_evidence(
        self,
        output: ResearchMemoOutput,
        cited_financial_ids: tuple[UUID, ...],
        *,
        charts_enabled: bool,
    ) -> tuple[financial_analysis_sets.FinancialEvidenceReference, ...]:
        """Verify charts and resolve the financial evidence the output cites."""
        ...


def assemble_memo_input(
    ready: contracts.CompleteAssessmentSet,
    *,
    research_job_id: UUID,
    user_id: UUID,
    batch_id: UUID,
    assessment_set_id: UUID,
) -> ResearchMemoInput:
    """Preserve every saved assessment after checking the expected owned set.

    This pure boundary consumes an already published owned repository result.
    Poor coverage and conflicting evidence are valid, complete inputs; no
    questions or passages are selected, searched, or dropped.

    Raises:
        PermissionError: The set belongs to another user.
        ValueError: Job, batch, set or retained assessment identities disagree.
    """
    context = ready.context
    if context.owner_user_id != user_id:
        raise PermissionError("Assessment set is not owned by this user")
    if (context.research_job_id, context.assessment_batch_id, ready.id) != (
        research_job_id,
        batch_id,
        assessment_set_id,
    ):
        raise ValueError("Assessment set differs from the expected job, batch or set")
    assessments = []
    passages = []
    for assessment in ready.assessments:
        owned = assessment.context
        if (
            owned.owner_user_id,
            owned.research_job_id,
            owned.assessment_batch_id,
            owned.packet_id,
            owned.ticker,
        ) != (
            user_id,
            research_job_id,
            batch_id,
            context.packet_id,
            context.ticker,
        ):
            raise ValueError("Assessment context differs from its published set")
        assessments.append(
            MemoQuestionAssessment(
                **assessment.model_dump(
                    exclude={"context", "input_digest", "passages"}
                ),
                passage_ids=tuple(p.passage_id for p in assessment.passages),
            )
        )
        passages.extend(assessment.passages)
    return ResearchMemoInput(
        assessment_set_id=ready.id,
        context=context,
        question_set_digest=ready.question_set_digest,
        configuration_digest=ready.configuration_digest,
        assessments=tuple(assessments),
        passages=tuple(passages),
    )


def assemble_financial_memo_input(
    assessments: ResearchMemoInput,
    financial_analysis: financial_analysis_sets.FinancialAnalysisSet,
    *,
    financial_analysis_set_id: UUID,
) -> FinancialResearchMemoInput:
    """Combine already-owned detached reads after checking the selected identity.

    Ownership authorization remains with the repositories/loaders. This pure
    boundary checks matching job and subject identities and copies retained data.
    """
    if financial_analysis.id != financial_analysis_set_id:
        raise ValueError("Financial Analysis Set differs from expected selection")
    snapshot = financial_analysis.model_dump_json()
    formulas = _formula_versions(financial_analysis)
    # Validate the complete raw composition once. Preconstructing nested models
    # would run their after-validators again when the parent accepts them.
    return FinancialResearchMemoInput.model_validate(
        {
            "input_version": "research-memo-input/v2",
            "schema_version": "research-memo/v2",
            "validator_version": "memo-references/v2",
            "assessment_input": assessments.snapshot(),
            "financial_analysis": {
                "analysis_set_id": financial_analysis.id,
                "research_job_id": financial_analysis.research_job_id,
                "schema_version": financial_analysis.content.schema_version,
                "snapshot_digest": financial_analysis_sets.content_digest(
                    json.loads(snapshot)
                ),
                "formula_versions": formulas,
                "allowed_evidence": financial_analysis.references,
                "snapshot_json": snapshot,
            },
        }
    )


def recover_memo_input(
    saved_json: str, *, expected_digest: str, writer: MemoWriter
) -> MemoInput:
    """Recover the saved input of a run whose configuration selects ``writer``.

    The expected digest and writer come from the immutable selected run. A saved
    SEC-only input has no version tag, so a snapshot of the other writer's shape
    or with an unknown version tag fails. No provider reads, current settings or
    formula calculations participate in recovery.

    Raises:
        ValueError: The snapshot is not an object, does not suit ``writer``, or
            differs from its original digest.
    """
    saved = json.loads(saved_json)
    if not isinstance(saved, dict):
        raise ValueError("Saved memo input must be an object")
    match writer:
        case MemoWriter.FILINGS_ONLY:
            sec_only = ResearchMemoInput.model_validate(saved)
            if sec_only.content_digest != expected_digest:
                raise ValueError("Memo input differs from its original digest")
            return sec_only
        case MemoWriter.FINANCIAL:
            recovered = FinancialResearchMemoInput.model_validate_json(saved_json)
            if recovered.content_digest != expected_digest:
                raise ValueError(
                    "Financial memo input differs from its original digest"
                )
            return recovered
        case _:
            assert_never(writer)


def project_financial_evidence(
    inputs: FinancialResearchMemoInput,
) -> dict[str, JsonValue]:
    """Render all financial references and their exact observations in saved order.

    Args:
        inputs: Verified detached inputs from the owned financial memo run.

    Returns:
        JSON-ready data with shared acquisition context and copyable citations.
        TTM observations carry the original snapshot IDs used by peer metrics.
    """
    snapshot = inputs.financial_snapshot()
    observations: list[JsonValue] = []
    for reference_id in inputs.allowed_financial_evidence:
        evidence = snapshot.resolve_evidence(reference_id)
        observations.append(
            {
                "reference_id": str(evidence.id),
                "citation": f"[[financial:{evidence.id}]]",
                "kind": evidence.kind,
                "observation": evidence.observation.model_dump(mode="json"),
            }
        )
    return {**_shared_financial_context(snapshot), "observations": observations}


def _shared_financial_context(
    snapshot: financial_analysis_sets.FinancialAnalysisSet,
) -> dict[str, JsonValue]:
    """Expose source records and membership once for all observations in the set."""
    context = snapshot.model_dump(
        mode="json", include={"id", "research_job_id", "published_at"}
    )
    content = snapshot.content
    context.update(
        schema_version=content.schema_version,
        sources=content.sources.model_dump(mode="json"),
        peer_set=(
            content.preparation.peer_set.model_dump(mode="json")
            if content.preparation.peer_set is not None
            else None
        ),
        gaps=list(content.gaps),
    )
    return context


def _formula_versions(
    snapshot: financial_analysis_sets.FinancialAnalysisSet,
) -> tuple[str, ...]:
    content = snapshot.content
    versions = {item.formula_id for item in content.calculations}
    if content.peer_comparison is not None:
        versions.update(item.formula_id for item in content.peer_comparison.metrics)
    return tuple(sorted(versions))
