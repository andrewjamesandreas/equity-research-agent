"""Semantic verdicts for extraction evaluation: v1 claims and v2 findings."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.domain.contract_types import NonBlankText
from app.services.research_jobs.question_assessment.contracts import (
    EmptyEvidenceAssessment,
    QuestionAssessment,
)

Support = Literal["supported", "contradicted", "insufficient"]
ComparisonDetail = Literal["correct", "incorrect", "missing", "not_applicable"]


class ClaimReview(BaseModel):
    """A retired v1 verdict on one stated claim, kept so saved v1 reports stay readable."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    statement: NonBlankText
    supported: bool = Field(strict=True)
    reason: NonBlankText | None = None


class FindingReview(BaseModel):
    """Judge support and comparison specificity against one finding's citations."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    finding_id: UUID
    support: Support
    evidence_excerpt_ids: tuple[UUID, ...]
    unrelated_excerpt_ids: tuple[UUID, ...]
    direction: ComparisonDetail
    delta: ComparisonDetail
    reason: NonBlankText


class AnswerIssue(BaseModel):
    """Locate a disputed claim within the assessment's actual answer."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    clause: NonBlankText
    support: Literal["contradicted", "insufficient"]
    finding_ids: tuple[UUID, ...]
    reason: NonBlankText


class AnswerReview(BaseModel):
    """Check question coverage separately from claims unsupported by findings."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    coverage: Literal["complete", "incomplete", "not_applicable"]
    issues: tuple[AnswerIssue, ...]
    reason: NonBlankText


class FindingAndAnswerReview(BaseModel):
    """Bind structured semantic judgments to the actual assessment."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    findings: tuple[FindingReview, ...]
    answer: AnswerReview

    def has_errors(self) -> bool:
        """Report unsupported claims, missing comparisons or incomplete coverage."""
        return (
            bool(self.answer.issues)
            or self.answer.coverage == "incomplete"
            or any(
                item.support != "supported"
                or item.direction in {"incorrect", "missing"}
                or item.delta in {"incorrect", "missing"}
                for item in self.findings
            )
        )

    def validate_assessment(
        self, assessment: QuestionAssessment | EmptyEvidenceAssessment
    ) -> None:
        """Verify verdict coverage and citation scope against the scored output."""
        citations = {
            finding.finding_id: set(finding.passage_ids)
            for finding in assessment.findings
        }
        finding_ids = {item.finding_id for item in self.findings}
        if finding_ids != citations.keys() or len(finding_ids) != len(self.findings):
            raise ValueError("Review must include each actual finding ID exactly once")
        for finding in self.findings:
            selected = (*finding.evidence_excerpt_ids, *finding.unrelated_excerpt_ids)
            if (
                len(selected) != len(set(selected))
                or not set(selected) <= citations[finding.finding_id]
            ):
                raise ValueError("Review excerpt IDs must belong to the finding")
            if finding.support != "insufficient" and not finding.evidence_excerpt_ids:
                raise ValueError(
                    "Supported or contradicted findings require excerpt IDs"
                )
        if assessment.answer is None:
            if self.answer.issues or self.answer.coverage != "not_applicable":
                raise ValueError(
                    "An absent answer requires not_applicable coverage and no claims"
                )
            return
        if self.answer.coverage == "not_applicable":
            raise ValueError("Review must judge coverage of the actual answer")
        for issue in self.answer.issues:
            if issue.clause not in assessment.answer:
                raise ValueError(
                    "Answer issue must quote a clause in the actual answer"
                )
            if (
                len(issue.finding_ids) != len(set(issue.finding_ids))
                or not set(issue.finding_ids) <= finding_ids
            ):
                raise ValueError(
                    "Answer issue references unknown or duplicate finding IDs"
                )
            if issue.support == "contradicted" and not issue.finding_ids:
                raise ValueError("A contradicted answer clause requires finding IDs")


class ReviewControlExpectation(BaseModel):
    """Expected semantic verdicts for a focused control finding and answer."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    finding_id: UUID
    support: Support
    direction: ComparisonDetail | None = None
    delta: ComparisonDetail | None = None
    answer: Literal["supported", "contradicted"] | None = None

    def observed(self, review: FindingAndAnswerReview) -> dict[str, str | None]:
        """Project the actual verdict onto the dimensions pinned by this control."""
        finding = next(
            item for item in review.findings if item.finding_id == self.finding_id
        )
        observed: dict[str, str | None] = {"support": finding.support}
        if self.direction is not None:
            observed["direction"] = finding.direction
        if self.delta is not None:
            observed["delta"] = finding.delta
        if self.answer is not None:
            if any(issue.support == "contradicted" for issue in review.answer.issues):
                observed["answer"] = "contradicted"
            elif review.answer.issues or review.answer.coverage != "complete":
                observed["answer"] = "insufficient"
            else:
                observed["answer"] = "supported"
        return observed
