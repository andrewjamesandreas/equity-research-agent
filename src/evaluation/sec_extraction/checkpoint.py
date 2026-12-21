"""Committed assessment-evaluation checkpoints outside provider calls."""

import asyncio
import os
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from types import MappingProxyType
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.contract_types import canonical_content_digest
from evaluation.common import db, provenance
from evaluation.sec_extraction.configuration import (
    AssessmentEvaluationEnvelope,
)
from evaluation.sec_extraction.pricing import TokenPrices
from evaluation.sec_extraction.records import (
    CaseMeasurement,
    EvaluationBudget,
    ReviewExecution,
)
from evaluation.sec_extraction.checkpoint_contract import (
    AssessmentEvaluationCheckpointError,
    InvocationBudget,
    OfflineRunCheckpoint,
    Phase,
    RunCheckpoint,
)
from evaluation.sec_extraction.fixtures import (
    ReviewedFixtureSet,
)
from evaluation.sec_extraction.frozen_run import (
    METHOD_VERSION,
    RunSnapshot,
    SourceDocumentSnapshot,
)
from app.services.research_jobs.question_assessment.configuration import (
    AssessmentConfiguration,
    ModelConfiguration,
)
from app.services.research_jobs.question_assessment.execution_records import (
    QuestionBatchRequestReservation,
    QuestionModelAttempt,
)
from app.services.research_jobs.question_assessment.span_manifest import (
    PreparedCitationInput,
)
from app.services.research_jobs.question_assessment import visible_request
from evaluation.sec_extraction.evaluation_store import (
    AssessmentEvaluationRepository,
    SavedAssessmentEvaluation,
)


class AssessmentEvaluationBudget(InvocationBudget):
    """One invocation's durable allowance and visible-response checkpoints."""

    def __init__(
        self,
        store: "AssessmentEvaluationCheckpoint",
        run_id: UUID,
        case_id: str,
        phase: Phase,
    ) -> None:
        self.store = store
        self.run_id = run_id
        self.case_id = case_id
        self.phase = phase
        self.owner_id = uuid4()

    async def reserve_request(
        self, *, input_tokens: int, output_tokens: int
    ) -> QuestionBatchRequestReservation:
        """Commit a token allowance and this owner before dispatching a request."""
        async with self.store.write("reservation") as repository:
            reservation_id = await repository.reserve_request(
                self.run_id,
                self.case_id,
                self.phase,
                self.owner_id,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
            )
        return QuestionBatchRequestReservation(reservation_id, output_tokens)

    async def reconcile_request(
        self,
        reservation_id: UUID,
        *,
        input_tokens: int | None,
        output_tokens: int | None,
    ) -> str | None:
        """Commit known usage; the allowance stays charged for any unknown usage."""
        async with self.store.write("usage") as repository:
            return await repository.reconcile_request(
                self.run_id,
                reservation_id,
                self.owner_id,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
            )

    async def observe(self, attempts: tuple[QuestionModelAttempt, ...]) -> None:
        """Commit visible responses and validation feedback before any retry."""
        async with self.store.write("response observations") as repository:
            await repository.save_observations(
                self.run_id,
                self.case_id,
                self.phase,
                self.owner_id,
                tuple(item.model_dump(mode="json") for item in attempts),
            )


class DurableRunCheckpoint(RunCheckpoint):
    """Commit one saved run's progress, each step in its own short session."""

    def __init__(self, store: "AssessmentEvaluationCheckpoint", run_id: UUID) -> None:
        self.store = store
        self.run_id = run_id

    def budget_for(self, case_id: str, phase: Phase) -> AssessmentEvaluationBudget:
        """Create a fresh owner; previous unknown work cannot inherit it."""
        return AssessmentEvaluationBudget(self.store, self.run_id, case_id, phase)

    async def save_case(self, measurement: CaseMeasurement) -> None:
        """Commit the exact measured output and known attempts before next case."""
        async with self.store.write("case") as repository:
            await repository.save_case(
                self.run_id,
                measurement.case.case_id,
                output_digest=measurement.output_digest,
                snapshot=measurement.model_dump(mode="json"),
                attempts=tuple(
                    attempt.model_dump(mode="json") for attempt in measurement.attempts
                ),
                failed=measurement.failure is not None,
            )

    async def save_review_request(
        self, case_id: str, output_digest: str, request: dict
    ) -> None:
        """Commit the reviewer input bound to the completed case output."""
        async with self.store.write("review request") as repository:
            await repository.save_review_request(
                self.run_id, case_id, output_digest, request
            )

    async def save_review(
        self, execution: ReviewExecution, *, rubric_version: str
    ) -> None:
        """Commit review verdict or failure against the saved output digest."""
        async with self.store.write("review") as repository:
            await repository.save_review(
                self.run_id,
                execution.case_id,
                output_digest=execution.output_digest,
                rubric_version=rubric_version,
                snapshot=execution.model_dump(mode="json"),
                attempts=tuple(
                    attempt.model_dump(mode="json") for attempt in execution.attempts
                ),
                failed=execution.failure is not None,
            )

    async def save_summary(self, summary: dict, *, complete: bool) -> None:
        """Commit aggregate metrics after case and review checkpoints."""
        async with self.store.write("summary") as repository:
            await repository.save_summary(self.run_id, summary, complete=complete)


class AssessmentEvaluationCheckpoint:
    """Create, bind and load saved runs, one short committed session per step."""

    def __init__(
        self, sessions: Callable[[], AbstractAsyncContextManager[AsyncSession]]
    ) -> None:
        self.sessions = sessions

    def bind(self, run_id: UUID) -> DurableRunCheckpoint:
        """Return the checkpoint that saves the progress of an existing run."""
        return DurableRunCheckpoint(self, run_id)

    @asynccontextmanager
    async def write(self, step: str) -> AsyncIterator[AssessmentEvaluationRepository]:
        """Stage one storage step and commit it when the block finishes.

        Raises:
            AssessmentEvaluationCheckpointError: The step failed, timed out or
                was not committed.
        """
        try:
            async with db.bounded_session(self.sessions) as session:
                yield AssessmentEvaluationRepository(session)
                await session.commit()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            raise AssessmentEvaluationCheckpointError(
                f"Assessment evaluation checkpoint {step} was not committed"
            ) from exc

    async def create_run(
        self,
        fixtures: ReviewedFixtureSet,
        assessment: AssessmentConfiguration,
        reviewer: ModelConfiguration,
        prices: TokenPrices,
        budget: EvaluationBudget,
        *,
        envelope: AssessmentEvaluationEnvelope | None = None,
        source_documents: Mapping[str, SourceDocumentSnapshot] | None = None,
        parent_run_id: UUID | None = None,
        comparison_run_id: UUID | None = None,
        prepared_inputs: Mapping[str, PreparedCitationInput] = MappingProxyType({}),
        rerun_provenance: dict | None = None,
        review_controls: dict | None = None,
    ) -> UUID:
        """Commit frozen settings, all cases and source texts before model work.

        `prepared_inputs` must hold each evidence case's input as the plan
        verified it; calibration controls need none.
        """
        cases = []
        for case in fixtures.cases:
            question_input = case.question_input()
            input_snapshot = question_input.model_dump(mode="json")
            request = None
            if question_input.evidence and review_controls is None:
                request = visible_request.model_visible_request(
                    context=question_input.context,
                    configuration=assessment,
                    prepared=prepared_inputs[case.case_id],
                ).snapshot()
            cases.append(
                (
                    case.case_id,
                    canonical_content_digest(
                        request if request is not None else input_snapshot
                    ),
                    {
                        "label": case.model_dump(mode="json"),
                        "input": input_snapshot,
                        "model_visible_request": request,
                        "measurement": None,
                    },
                )
            )
        snapshot = RunSnapshot(
            assessment_configuration=assessment,
            review_configuration=reviewer,
            envelope=envelope,
            benchmark=fixtures,
            prices=prices,
            budget=budget,
            source_documents=dict(source_documents or {}),
            packages=provenance.runtime_packages(),
            code_revision=os.getenv("GIT_COMMIT_SHA"),
            rerun=rerun_provenance,
            review_controls=review_controls,
        )
        async with self.write("run and cases") as repository:
            run_id = await repository.create_run(
                configuration_id=assessment.configuration_id or "legacy-unversioned",
                configuration_version=assessment.version or "unknown",
                configuration_digest=assessment.content_digest,
                benchmark_id=fixtures.fixture_id,
                benchmark_digest=fixtures.digest,
                method_version=METHOD_VERSION,
                method_description=(
                    "Calibrate only the reviewer on frozen, prewritten assessment controls."
                    if review_controls is not None
                    else "Measure the production question assessment path against frozen "
                    "case labels and review its actual output against selected evidence."
                ),
                snapshot=snapshot.model_dump(mode="json"),
                cases=tuple(cases),
                parent_run_id=parent_run_id,
                comparison_run_id=comparison_run_id,
            )
        return run_id

    async def load(self, run_id: UUID) -> SavedAssessmentEvaluation | None:
        """Read a committed run from a fresh session without model calls."""
        try:
            async with db.bounded_session(self.sessions) as session:
                return await AssessmentEvaluationRepository(session).load(run_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            raise AssessmentEvaluationCheckpointError(
                "Assessment evaluation checkpoint load failed"
            ) from exc


def run_checkpoint(
    store: AssessmentEvaluationCheckpoint | None, run_id: UUID | None
) -> RunCheckpoint:
    """Bind the saved run, or save nothing when there is no store or run.

    Raises:
        ValueError: Nothing is saved while external model requests are enabled.
    """
    if store is None or run_id is None:
        return OfflineRunCheckpoint()
    return store.bind(run_id)
