"""Short-transaction writes and detached reads for assessment evaluations."""

from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from evaluation.sec_extraction.pricing import TokenPrices
from database.documents.assessment_evaluation_models import (
    AssessmentEvaluationAttempt,
    AssessmentEvaluationCase,
    AssessmentEvaluationReview,
    AssessmentEvaluationRun,
    AssessmentEvaluationSummary,
)


@dataclass(frozen=True)
class SavedAssessmentEvaluation:
    """A detached run with all committed case, attempt, review and summary rows."""

    run: AssessmentEvaluationRun
    cases: tuple[AssessmentEvaluationCase, ...]
    attempts: tuple[AssessmentEvaluationAttempt, ...]
    reviews: tuple[AssessmentEvaluationReview, ...]
    summary: AssessmentEvaluationSummary | None


class AssessmentEvaluationRepository:
    """Persist evaluation records; the caller commits each checkpoint."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def save_review_request(
        self, run_id: UUID, case_id: str, output_digest: str, request: dict
    ) -> None:
        """Commit reviewer-visible input bound to a measured output."""
        case = await self.session.scalar(
            select(AssessmentEvaluationCase)
            .where(
                AssessmentEvaluationCase.run_id == run_id,
                AssessmentEvaluationCase.case_id == case_id,
            )
            .with_for_update()
        )
        if (
            case is None
            or case.status != "completed"
            or case.output_digest != output_digest
        ):
            raise ValueError("Review request is not bound to a completed case")
        prior = case.snapshot.get("review_request")
        if prior is not None and prior != request:
            raise ValueError("Review request differs from its frozen checkpoint")
        case.snapshot = {**case.snapshot, "review_request": request}
        await self.session.flush()

    async def reserve_request(
        self,
        run_id: UUID,
        case_id: str,
        phase: str,
        owner_id: UUID,
        *,
        input_tokens: int,
        output_tokens: int,
    ) -> UUID:
        """Fence one invocation and charge its allowance before dispatch."""
        if phase not in {"assessment", "review"}:
            raise ValueError("Unknown evaluation phase")
        if input_tokens < 0 or output_tokens < 1:
            raise ValueError("Invalid provider allowance")
        run = await self.session.get(
            AssessmentEvaluationRun, run_id, with_for_update=True
        )
        if run is None or run.status not in {"running", "reviewing"}:
            raise ValueError("Evaluation run is unavailable for dispatch")
        case = await self.session.scalar(
            select(AssessmentEvaluationCase)
            .where(
                AssessmentEvaluationCase.run_id == run_id,
                AssessmentEvaluationCase.case_id == case_id,
            )
            .with_for_update()
        )
        expected_status = "pending" if phase == "assessment" else "completed"
        if case is None or case.status != expected_status:
            raise ValueError("Evaluation case is unavailable for dispatch")
        if phase == "review":
            if case.snapshot.get("review_request") is None:
                raise ValueError("Review request must be checkpointed before dispatch")
            completed_review = await self.session.scalar(
                select(AssessmentEvaluationReview.id).where(
                    AssessmentEvaluationReview.case_record_id == case.id,
                    AssessmentEvaluationReview.status == "completed",
                )
            )
            if completed_review is not None:
                raise ValueError(
                    "Completed evaluation review cannot be dispatched again"
                )
        owners = dict(case.snapshot.get("active_invocations") or {})
        if owners.get(phase) not in (None, str(owner_id)):
            raise ValueError(
                "Prior evaluation invocation is unfinished; paid work is unknown"
            )
        attempts = (
            await self.session.scalars(
                select(AssessmentEvaluationAttempt)
                .join(AssessmentEvaluationCase)
                .where(AssessmentEvaluationCase.run_id == run_id)
            )
        ).all()
        if any(
            attempt.case_record_id == case.id
            and attempt.phase == phase
            and attempt.outcome == "reserved"
            for attempt in attempts
        ):
            raise ValueError("Unanswered evaluation reservation cannot be retried")
        budget = run.snapshot["budget"]
        if len(attempts) >= budget["max_requests"]:
            raise ValueError("Evaluation request ceiling is exhausted")
        prices = TokenPrices.model_validate(run.snapshot["prices"])
        charged_cost = sum(
            self._charged_cost(item.snapshot, prices) for item in attempts
        )
        next_cost = prices.cost(input_tokens, output_tokens)
        if charged_cost + next_cost > budget["max_estimated_cost_usd"]:
            raise ValueError("Evaluation cost ceiling is exhausted")
        owners[phase] = str(owner_id)
        case.snapshot = {**case.snapshot, "active_invocations": owners}
        order = (
            max(
                (
                    item.attempt_order
                    for item in attempts
                    if item.case_record_id == case.id and item.phase == phase
                ),
                default=0,
            )
            + 1
        )
        reservation_id = uuid4()
        self.session.add(
            AssessmentEvaluationAttempt(
                case_record_id=case.id,
                phase=phase,
                attempt_order=order,
                invocation_id=reservation_id,
                outcome="reserved",
                snapshot={
                    "reservation": {
                        "owner_id": str(owner_id),
                        "input_tokens": input_tokens,
                        "output_tokens": output_tokens,
                        "actual_input_tokens": None,
                        "actual_output_tokens": None,
                    },
                    "observation": None,
                },
            )
        )
        await self.session.flush()
        return reservation_id

    @staticmethod
    def _charged_cost(snapshot: dict, prices: TokenPrices) -> float:
        reservation = snapshot.get("reservation")
        if reservation is None:
            return 0.0
        # Reconciliation stores None for unreported usage, keeping the allowance.
        input_tokens = reservation["actual_input_tokens"]
        output_tokens = reservation["actual_output_tokens"]
        return prices.cost(
            input_tokens if input_tokens is not None else reservation["input_tokens"],
            output_tokens
            if output_tokens is not None
            else reservation["output_tokens"],
        )

    async def reconcile_request(
        self,
        run_id: UUID,
        reservation_id: UUID,
        owner_id: UUID,
        *,
        input_tokens: int | None,
        output_tokens: int | None,
    ) -> str | None:
        """Record known usage while retaining allowance for unknown usage."""
        run = await self.session.get(
            AssessmentEvaluationRun, run_id, with_for_update=True
        )
        if run is None:
            raise ValueError("Evaluation run is missing")
        attempt = await self.session.scalar(
            select(AssessmentEvaluationAttempt)
            .join(AssessmentEvaluationCase)
            .where(
                AssessmentEvaluationCase.run_id == run_id,
                AssessmentEvaluationAttempt.invocation_id == reservation_id,
            )
            .with_for_update()
        )
        if attempt is None or attempt.snapshot["reservation"]["owner_id"] != str(
            owner_id
        ):
            raise ValueError("Evaluation reservation belongs to another invocation")
        reservation = dict(attempt.snapshot["reservation"])
        if (
            reservation["actual_input_tokens"] is not None
            or reservation["actual_output_tokens"] is not None
        ):
            raise ValueError("Evaluation reservation is already reconciled")
        reservation.update(
            actual_input_tokens=input_tokens, actual_output_tokens=output_tokens
        )
        attempt.snapshot = {**attempt.snapshot, "reservation": reservation}
        await self.session.flush()
        prices = TokenPrices.model_validate(run.snapshot["prices"])
        charged = sum(
            self._charged_cost(item.snapshot, prices)
            for item in (
                await self.session.scalars(
                    select(AssessmentEvaluationAttempt)
                    .join(AssessmentEvaluationCase)
                    .where(AssessmentEvaluationCase.run_id == run_id)
                )
            ).all()
        )
        if charged > run.snapshot["budget"]["max_estimated_cost_usd"]:
            return "Provider-reported usage exceeded the evaluation cost ceiling"
        return None

    async def save_observations(
        self,
        run_id: UUID,
        case_id: str,
        phase: str,
        owner_id: UUID,
        attempts: tuple[dict, ...],
    ) -> None:
        """Checkpoint visible responses and rejection feedback before another call."""
        case = await self.session.scalar(
            select(AssessmentEvaluationCase)
            .where(
                AssessmentEvaluationCase.run_id == run_id,
                AssessmentEvaluationCase.case_id == case_id,
            )
            .with_for_update()
        )
        if case is None or (case.snapshot.get("active_invocations") or {}).get(
            phase
        ) != str(owner_id):
            raise ValueError("Evaluation observation has no current invocation")
        for observation in attempts:
            row = await self.session.scalar(
                select(AssessmentEvaluationAttempt)
                .where(
                    AssessmentEvaluationAttempt.case_record_id == case.id,
                    AssessmentEvaluationAttempt.phase == phase,
                    AssessmentEvaluationAttempt.invocation_id
                    == UUID(observation["attempt_id"]),
                )
                .with_for_update()
            )
            if row is None:
                raise ValueError("Evaluation observation has no durable reservation")
            row.outcome = observation["outcome"]
            row.snapshot = {**row.snapshot, "observation": observation}
        await self.session.flush()

    async def create_run(
        self,
        *,
        configuration_id: str,
        configuration_version: str,
        configuration_digest: str,
        benchmark_id: str,
        benchmark_digest: str,
        method_version: str,
        method_description: str,
        snapshot: dict,
        cases: tuple[tuple[str, str, dict], ...],
        parent_run_id: UUID | None = None,
        comparison_run_id: UUID | None = None,
    ) -> UUID:
        """Create the run and every selected case before provider dispatch."""
        if not cases or len({case_id for case_id, _, _ in cases}) != len(cases):
            raise ValueError("Evaluation requires nonempty, unique case IDs")
        run = AssessmentEvaluationRun(
            parent_run_id=parent_run_id,
            comparison_run_id=comparison_run_id,
            configuration_id=configuration_id,
            configuration_version=configuration_version,
            configuration_digest=configuration_digest,
            benchmark_id=benchmark_id,
            benchmark_digest=benchmark_digest,
            method_version=method_version,
            method_description=method_description,
            snapshot=snapshot,
            status="running",
        )
        self.session.add(run)
        await self.session.flush()
        self.session.add_all(
            AssessmentEvaluationCase(
                run_id=run.id,
                case_id=case_id,
                case_order=order,
                input_digest=input_digest,
                snapshot=case_snapshot,
                status="pending",
            )
            for order, (case_id, input_digest, case_snapshot) in enumerate(cases)
        )
        await self.session.flush()
        return run.id

    async def save_case(
        self,
        run_id: UUID,
        case_id: str,
        *,
        output_digest: str,
        snapshot: dict,
        attempts: tuple[dict, ...],
        failed: bool,
    ) -> None:
        """Save one completed measurement and its known provider attempts."""
        row = await self.session.scalar(
            select(AssessmentEvaluationCase)
            .where(
                AssessmentEvaluationCase.run_id == run_id,
                AssessmentEvaluationCase.case_id == case_id,
            )
            .with_for_update()
        )
        if row is None or row.status != "pending":
            raise ValueError("Case is missing or already checkpointed")
        row.output_digest = output_digest
        owners = dict(row.snapshot.get("active_invocations") or {})
        reserved_owner = owners.get("assessment") is not None
        owners.pop("assessment", None)
        row.snapshot = {
            **row.snapshot,
            "measurement": snapshot,
            "active_invocations": owners,
        }
        row.status = "failed" if failed else "completed"
        row.completed_at = datetime.now(timezone.utc)
        await self._save_attempt_rows(
            row.id, "assessment", attempts, require_existing=reserved_owner
        )
        await self.session.flush()

    async def _save_attempt_rows(
        self,
        case_record_id: UUID,
        phase: str,
        attempts: tuple[dict, ...],
        *,
        require_existing: bool = False,
    ) -> None:
        """Finish reserved attempts or retain historical direct checkpoints."""
        existing = (
            await self.session.scalars(
                select(AssessmentEvaluationAttempt)
                .where(
                    AssessmentEvaluationAttempt.case_record_id == case_record_id,
                    AssessmentEvaluationAttempt.phase == phase,
                )
                .with_for_update()
            )
        ).all()
        by_id = {item.invocation_id: item for item in existing}
        next_order = max((item.attempt_order for item in existing), default=0)
        for attempt in attempts:
            attempt_id = UUID(attempt["attempt_id"])
            row = by_id.get(attempt_id)
            if row is None:
                if require_existing:
                    raise ValueError("Provider attempt has no durable reservation")
                next_order += 1
                self.session.add(
                    AssessmentEvaluationAttempt(
                        case_record_id=case_record_id,
                        phase=phase,
                        attempt_order=next_order,
                        invocation_id=attempt_id,
                        outcome=attempt["outcome"],
                        snapshot=attempt,
                    )
                )
            else:
                row.outcome = attempt["outcome"]
                row.snapshot = {**row.snapshot, "observation": attempt}

    async def save_review(
        self,
        run_id: UUID,
        case_id: str,
        *,
        output_digest: str,
        rubric_version: str,
        snapshot: dict,
        attempts: tuple[dict, ...],
        failed: bool,
    ) -> None:
        """Bind a review to the exact saved measurement digest."""
        case = await self.session.scalar(
            select(AssessmentEvaluationCase)
            .where(
                AssessmentEvaluationCase.run_id == run_id,
                AssessmentEvaluationCase.case_id == case_id,
            )
            .with_for_update()
        )
        if case is None or case.output_digest != output_digest:
            raise ValueError("Review output digest differs from the saved case")
        previous = (
            await self.session.scalars(
                select(AssessmentEvaluationReview.review_order).where(
                    AssessmentEvaluationReview.case_record_id == case.id
                )
            )
        ).all()
        review_order = max(previous, default=0) + 1
        self.session.add(
            AssessmentEvaluationReview(
                case_record_id=case.id,
                review_order=review_order,
                output_digest=output_digest,
                rubric_version=rubric_version,
                status="failed" if failed else "completed",
                snapshot=snapshot,
            )
        )
        owners = dict(case.snapshot.get("active_invocations") or {})
        await self._save_attempt_rows(
            case.id,
            "review",
            attempts,
            require_existing=owners.get("review") is not None,
        )
        owners.pop("review", None)
        case.snapshot = {**case.snapshot, "active_invocations": owners}
        run = await self.session.get(AssessmentEvaluationRun, run_id)
        if run is not None:
            run.status = "reviewing"
        await self.session.flush()

    async def save_summary(
        self, run_id: UUID, snapshot: dict, *, complete: bool
    ) -> None:
        """Publish aggregate metrics and mark the terminal run state."""
        run = await self.session.get(
            AssessmentEvaluationRun, run_id, with_for_update=True
        )
        if run is None or run.status not in ("running", "reviewing"):
            raise ValueError("Run is missing or already terminal")
        summary = await self.session.get(AssessmentEvaluationSummary, run_id)
        if summary is None:
            self.session.add(
                AssessmentEvaluationSummary(run_id=run_id, snapshot=snapshot)
            )
        else:
            summary.snapshot = snapshot
            summary.completed_at = datetime.now(timezone.utc)
        run.status = "complete" if complete else "reviewing"
        run.finished_at = datetime.now(timezone.utc) if complete else None
        await self.session.flush()

    async def load(self, run_id: UUID) -> SavedAssessmentEvaluation | None:
        """Read all records by run ID without original YAML or provider calls."""
        run = await self.session.get(AssessmentEvaluationRun, run_id)
        if run is None:
            return None
        cases = tuple(
            (
                await self.session.scalars(
                    select(AssessmentEvaluationCase)
                    .where(AssessmentEvaluationCase.run_id == run_id)
                    .order_by(AssessmentEvaluationCase.case_order)
                )
            ).all()
        )
        case_ids = [case.id for case in cases]
        attempts = tuple(
            (
                await self.session.scalars(
                    select(AssessmentEvaluationAttempt)
                    .where(AssessmentEvaluationAttempt.case_record_id.in_(case_ids))
                    .order_by(
                        AssessmentEvaluationAttempt.case_record_id,
                        AssessmentEvaluationAttempt.phase,
                        AssessmentEvaluationAttempt.attempt_order,
                    )
                )
            ).all()
        )
        reviews = tuple(
            (
                await self.session.scalars(
                    select(AssessmentEvaluationReview)
                    .where(AssessmentEvaluationReview.case_record_id.in_(case_ids))
                    .order_by(
                        AssessmentEvaluationReview.case_record_id,
                        AssessmentEvaluationReview.review_order,
                    )
                )
            ).all()
        )
        summary = await self.session.get(AssessmentEvaluationSummary, run_id)
        return SavedAssessmentEvaluation(run, cases, attempts, reviews, summary)
