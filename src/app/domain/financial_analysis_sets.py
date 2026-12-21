"""Versioned financial readiness and scoped evidence reference contracts."""

import hashlib
import json
from datetime import datetime
from typing import Literal, Self
from uuid import UUID, uuid5

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from app.domain.financial_analysis.peer_results import (
    PeerComparisonSet,
    PeerMetricComparison,
)
from app.domain.financial_analysis.results import CalculationInput, CalculationResult
from app.domain.standardized_facts.drafts import (
    FinancialFactDraft,
    StandardizedFactDraft,
)
from app.domain.standardized_facts.memo import MemoFactInputs, QuoteFactDraft
from app.domain.standardized_facts.metrics import FinancialFactKind
from app.domain.standardized_facts.ttm import (
    SavedTtmFactSnapshot,
    TtmFactSnapshotDraft,
    TtmMetric,
)
from app.domain.financial_acquisitions import SavedFinancialAcquisitions
from app.domain.financial_payloads import DurableProviderPayload, PeerSet

EvidenceKind = Literal["statement", "quote", "ttm", "calculation", "peer_metric"]

# Symbol, kind, fiscal year, period and period end of one selected statement.
_StatementIdentity = tuple[str, FinancialFactKind, int, str, datetime]


class FinancialPreparation(BaseModel):
    """Detached neutral inputs and the exact durable outcomes behind them."""

    model_config = ConfigDict(frozen=True)

    selections: SavedFinancialAcquisitions
    inputs: MemoFactInputs
    peer_set: PeerSet | None
    ttm_snapshots: tuple[TtmFactSnapshotDraft, ...]


class FinancialAnalysisSources(StandardizedFactDraft):
    """Exact selected acquisition state and retained statement/quote responses."""

    selections: SavedFinancialAcquisitions
    payloads: tuple[DurableProviderPayload, ...]


class FinancialAnalysisContent(StandardizedFactDraft):
    """Full saved inputs, formula versions, outcomes, contributors and gaps."""

    schema_version: Literal["financial_analysis/v1"] = "financial_analysis/v1"
    sources: FinancialAnalysisSources
    preparation: FinancialPreparation
    ttm_snapshots: tuple[SavedTtmFactSnapshot, ...]
    calculations: tuple[CalculationResult, ...]
    peer_comparison: PeerComparisonSet | None
    gaps: tuple[str, ...]

    @model_validator(mode="after")
    def validate_complete_manifest(self) -> Self:
        """Check retained ownership and full input manifests without recalculation."""
        if self.preparation.selections != self.sources.selections:
            raise ValueError("Financial preparation differs from retained selections")
        self._check_calculation_inputs()
        self._check_source_payloads()
        self._check_ttm_manifest()
        self._check_peer_comparison()
        return self

    def _check_calculation_inputs(self) -> None:
        """Require each calculation input to copy its selected statement exactly."""
        statements: dict[_StatementIdentity, FinancialFactDraft] = {}
        for fact in self.preparation.inputs.financial_drafts:
            identity = (
                fact.symbol,
                fact.kind,
                fact.fiscal_year,
                fact.period,
                fact.fiscal_period_end,
            )
            statements.setdefault(identity, fact)
        for result in self.calculations:
            for item in result.inputs:
                fact = statements.get(
                    (
                        item.symbol,
                        item.kind,
                        item.fiscal_year,
                        item.period,
                        item.fiscal_period_end,
                    )
                )
                if (
                    fact is None
                    or CalculationInput.from_fact(fact, item.metric) != item
                ):
                    raise ValueError(
                        "Financial calculation input differs from selected statement"
                    )

    def _check_source_payloads(self) -> None:
        """Require exactly the selected statement and quote payloads of this job."""
        selected = self.sources.selections
        if selected.statement_history is None or selected.quote is None:
            raise ValueError("Financial analysis lacks required selected evidence")
        expected_ids = {
            *selected.statement_history.payload_ids,
            *selected.quote.payload_ids,
        }
        if {item.id for item in self.sources.payloads} != expected_ids:
            raise ValueError("Financial source payload manifest differs")
        if any(
            item.research_job_id != selected.research_job_id
            for item in self.sources.payloads
        ):
            raise ValueError("Financial source payload belongs to another job")

    def _check_ttm_manifest(self) -> None:
        """Require saved TTM snapshots to match their prepared drafts and outcomes."""
        selected = self.sources.selections
        if any(
            item.research_job_id != selected.research_job_id
            for item in self.ttm_snapshots
        ):
            raise ValueError("Financial TTM snapshot belongs to another job")
        if (
            tuple(
                TtmFactSnapshotDraft.model_validate(
                    item.model_dump(exclude={"id", "research_job_id"})
                )
                for item in self.ttm_snapshots
            )
            != self.preparation.ttm_snapshots
        ):
            raise ValueError("Financial TTM interpretation manifest differs")
        selected_ttm = {
            item.outcome.id
            for item in selected.ttm_companies
            if item.outcome is not None
        }
        if {
            item.bronze_snapshot_id for item in self.ttm_snapshots
        } != selected_ttm or any(
            item.outcome is None for item in selected.ttm_companies
        ):
            raise ValueError("Financial analysis lacks selected final TTM outcomes")

    def _check_peer_comparison(self) -> None:
        """Require a complete peer comparison or an explicit Peer Set failure."""
        selected = self.sources.selections
        if self.preparation.peer_set is None:
            if selected.peer_set_failure is None or self.peer_comparison is not None:
                raise ValueError(
                    "Financial analysis lacks an explicit Peer Set failure"
                )
            return
        if self.peer_comparison is None:
            raise ValueError("Financial analysis lacks the complete peer comparison")
        if (
            self.peer_comparison.peer_set.evidence != selected.peer_set
            or self.peer_comparison.peer_set.peer_set != self.preparation.peer_set
            or self.peer_comparison.snapshots != self.ttm_snapshots
            or tuple(item.metric for item in self.peer_comparison.metrics)
            != tuple(TtmMetric)
        ):
            raise ValueError("Financial peer comparison manifest differs")

    def evidence_items(self) -> tuple[tuple[EvidenceKind, int], ...]:
        """Return the complete ordered locator manifest without copying content."""
        return (
            *(
                ("statement", i)
                for i in range(len(self.preparation.inputs.financial_drafts))
            ),
            ("quote", 0),
            *(("ttm", i) for i in range(len(self.ttm_snapshots))),
            *(("calculation", i) for i in range(len(self.calculations))),
            *(
                ("peer_metric", i)
                for i in range(
                    len(self.peer_comparison.metrics) if self.peer_comparison else 0
                )
            ),
        )


class FinancialEvidenceLocator(StandardizedFactDraft):
    """An application-owned identity resolving one item inside its selected set."""

    id: UUID
    kind: EvidenceKind
    position: int = Field(ge=0)


def evidence_locators(
    set_id: UUID, content: FinancialAnalysisContent
) -> tuple[FinancialEvidenceLocator, ...]:
    """Derive retry-stable reference identities from the selected publication."""
    return tuple(
        FinancialEvidenceLocator(
            id=uuid5(set_id, f"{kind}:{position}"), kind=kind, position=position
        )
        for kind, position in content.evidence_items()
    )


FinancialObservation = (
    FinancialFactDraft
    | QuoteFactDraft
    | SavedTtmFactSnapshot
    | CalculationResult
    | PeerMetricComparison
)


class FinancialAnalysisSet(StandardizedFactDraft):
    """One immutable selected readiness identity for an owned ResearchJob."""

    id: UUID
    research_job_id: UUID
    published_at: datetime
    content: FinancialAnalysisContent
    references: tuple[FinancialEvidenceLocator, ...]

    def locate_observation(
        self, reference_id: UUID
    ) -> tuple[FinancialEvidenceLocator, FinancialObservation]:
        """Find the saved observation without copying unrelated acquisition payloads."""
        locator = next(
            (item for item in self.references if item.id == reference_id), None
        )
        if locator is None:
            raise ValueError("Financial evidence reference does not belong to this set")
        content = self.content
        match locator.kind:
            case "statement":
                observation = content.preparation.inputs.financial_drafts[
                    locator.position
                ]
            case "quote":
                observation = content.preparation.inputs.quote
            case "ttm":
                observation = content.ttm_snapshots[locator.position]
            case "calculation":
                observation = content.calculations[locator.position]
            case "peer_metric":
                if content.peer_comparison is None:
                    raise ValueError("Financial peer comparison is missing")
                observation = content.peer_comparison.metrics[locator.position]
        return locator, observation

    def resolve_evidence(self, reference_id: UUID) -> "FinancialEvidenceReference":
        """Return a detached selected observation together with its retained sources."""
        locator, observation = self.locate_observation(reference_id)
        content = self.content
        return FinancialEvidenceReference(
            id=locator.id,
            set_id=self.id,
            kind=locator.kind,
            observation=observation,
            sources=content.sources,
            ttm_snapshots=content.ttm_snapshots,
        )


class FinancialEvidenceReference(StandardizedFactDraft):
    """Detached reported observation or result and its full retained sources."""

    id: UUID
    set_id: UUID
    kind: EvidenceKind
    observation: FinancialObservation
    sources: FinancialAnalysisSources
    ttm_snapshots: tuple[SavedTtmFactSnapshot, ...]


def content_digest(value: JsonValue) -> str:
    """Hash canonical JSON without losing signed values or original timestamps."""
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest()
