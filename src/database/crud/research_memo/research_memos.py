"""Owned selected memo publication and validated recovery; caller commits."""

from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
import json
from uuid import UUID, uuid4

from pydantic import JsonValue
from sqlalchemy import cast, func, select
from sqlalchemy.dialects.postgresql import JSONB, JSONPATH
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.domain.financial_acquisitions import FinancialUnavailable
from app.services.research_jobs.research_memo.configuration import (
    MemoConfiguration,
    recover_financial_configuration,
    validate_memo_compatibility,
)
from app.services.research_jobs.research_memo.output import ResearchMemoOutput
from app.services.research_jobs.research_memo.inputs import (
    MemoInput,
    MemoWriter,
    assemble_financial_memo_input,
    assemble_memo_input,
    recover_memo_input,
)
from app.services.research_jobs.research_memo.runs import (
    ActiveMemoClaim,
    EligibleMemoWork,
    MemoClaim,
    MemoClaimResult,
    MemoExecutionDiagnostics,
    MemoFailureOutcome,
    MemoPublication,
    SavedMemoSuccess,
    TerminalMemoJob,
    ResearchMemoFailure,
    SavedResearchMemoRun,
)
from database.crud.claims import ClaimLostError, ResearchJobInactiveError
from database.research_jobs.models import (
    EXECUTABLE_WORKFLOW_VERSION,
    ResearchJob,
    ResearchJobWorkflowVersion,
    Status,
)
from database.crud.question_assessment.question_assessment_sets import (
    QuestionAssessmentSetRepository,
)
from database.crud.question_assessment.question_assessments import (
    QuestionAssessmentRepository,
)
from database.crud.financial.analysis_sets import FinancialAnalysisSetRepository
from database.crud.financial.availability import FinancialAvailabilityRepository
from database.crud.research_memo.memo_interruptions import (
    MemoInterruptionRepository,
    MemoPublications,
)
from database.crud.research_jobs.lifecycle import ResearchJobLifecycle
from database.question_assessment.models import QuestionAssessmentSet
from database.research_memo.models import ResearchMemoAttempt, ResearchMemoRun


@dataclass(frozen=True)
class _WriterWorkflowRule:
    """Where a memo writer may run, and what a new run of it needs saved first.

    Attributes:
        workflow_versions: Job workflows whose memo runs may use the writer.
        requires_financial_unavailability: Whether a new run needs the job's
            saved financial-unavailability record.
    """

    workflow_versions: frozenset[ResearchJobWorkflowVersion]
    requires_financial_unavailability: bool


# The financial writer is unrestricted so saved runs of every workflow stay
# readable; claiming new work is separately limited to the executable workflow.
_WRITER_WORKFLOW_RULES: Mapping[MemoWriter, _WriterWorkflowRule] = {
    MemoWriter.FINANCIAL: _WriterWorkflowRule(
        workflow_versions=frozenset(ResearchJobWorkflowVersion),
        requires_financial_unavailability=False,
    ),
    MemoWriter.FILINGS_ONLY: _WriterWorkflowRule(
        workflow_versions=frozenset({EXECUTABLE_WORKFLOW_VERSION}),
        requires_financial_unavailability=True,
    ),
}


async def read_published_memo_citation(
    session: AsyncSession, research_job_id: UUID, user_id: UUID, passage_id: UUID
) -> JsonValue | None:
    """Read one immutable citation snapshot from an owned completed memo.

    PostgreSQL enforces the citation's original assessment provenance when the memo
    is published. Selecting its snapshot avoids restoring the entire memo inputs.
    """
    citation = cast(
        func.jsonb_path_query_first(
            ResearchMemoRun.cited_passages,
            cast("$[*] ? (@.passage_id == $citation)", JSONPATH),
            cast({"citation": str(passage_id)}, JSONB),
        ),
        JSONB,
    )
    return await session.scalar(
        select(citation)
        .select_from(ResearchMemoRun)
        .join(ResearchJob, ResearchJob.id == ResearchMemoRun.research_job_id)
        .where(
            ResearchJob.id == research_job_id,
            ResearchJob.user_id == user_id,
            ResearchMemoRun.status == "completed",
        )
    )


class ResearchMemoRepository:
    """Persist one selected run per owned job, independently of investment output.

    Writes serialize on the ResearchJob and reject terminal jobs. Only the
    executable workflow's current writers can be claimed, so every publication or
    non-cancellation failure concludes its job. Saved runs of retired writers stay
    readable, and matching saved success remains reusable on terminal jobs.
    Original pins and completed content are immutable. Returned values are
    detached; no method commits.
    """

    def __init__(
        self,
        session: AsyncSession,
        assessment_sets: QuestionAssessmentSetRepository,
        *,
        supported_versions: Collection[tuple[str, str]],
    ) -> None:
        if assessment_sets.session is not session:
            raise ValueError("Memo and assessment repositories must share a session")
        self.session = session
        self._sets = assessment_sets
        self._supported_versions = frozenset(supported_versions)

    @classmethod
    def for_session(
        cls,
        session: AsyncSession,
        publication_sessions: async_sessionmaker[AsyncSession],
        *,
        supported_versions: Collection[tuple[str, str]],
    ) -> "ResearchMemoRepository":
        """Bind memo, assessment-set and assessment repositories to one session.

        ``publication_sessions`` serves the assessment repository's packet
        recovery; it never shares the caller's transaction.
        """
        return cls(
            session,
            QuestionAssessmentSetRepository(
                session, QuestionAssessmentRepository(session, publication_sessions)
            ),
            supported_versions=supported_versions,
        )

    async def ensure_run(
        self,
        research_job_id: UUID,
        user_id: UUID,
        batch_id: UUID,
        *,
        assessment_set_id: UUID,
        financial_analysis_set_id: UUID | None = None,
        configuration_factory: Callable[[], MemoConfiguration] | None = None,
        resume_token: UUID | None = None,
    ) -> SavedResearchMemoRun:
        """Select one run using authoritative owned input, or recover its saved pins.

        Existing runs retain their saved configuration even if new defaults change,
        including a retired writer's. A configuration factory runs only for new
        owned active work, under the job lock. Changing the selected batch or set
        is rejected. The caller commits the selected identity before provider
        work; no execution is wired here.
        """
        job = await self._owned_job(research_job_id, user_id, lock=True)
        await MemoInterruptionRepository(self.session).verify_delivery(
            research_job_id,
            resume_token,
            MemoPublications(batch_id, assessment_set_id, financial_analysis_set_id),
        )
        if (row := await self._row(research_job_id)) is not None:
            return await self._recover_with_same_pins(
                job,
                row,
                user_id,
                batch_id,
                assessment_set_id,
                financial_analysis_set_id,
            )
        self._require_active(job)
        if configuration_factory is None:
            raise ValueError("New memo runs require a configuration factory")
        configuration = recover_financial_configuration(
            configuration_factory().model_dump_json()
        )
        inputs = await self._load_input(
            research_job_id,
            user_id,
            batch_id,
            assessment_set_id,
            financial_analysis_set_id,
        )
        await self._require_new_run_evidence(job, user_id, inputs, configuration)
        row = _new_run_row(
            research_job_id,
            assessment_set_id,
            financial_analysis_set_id,
            inputs,
            configuration,
        )
        async with self.session.begin_nested():
            self.session.add(row)
            await self.session.flush()
        return self._saved_run(row, inputs, configuration)

    async def _recover_with_same_pins(
        self,
        job: ResearchJob,
        row: ResearchMemoRun,
        user_id: UUID,
        batch_id: UUID,
        assessment_set_id: UUID,
        financial_analysis_set_id: UUID | None,
    ) -> SavedResearchMemoRun:
        """Recover an existing run, rejecting a request for other publications.

        Raises:
            ValueError: The saved run fails recovery or workflow checks, or is
                pinned to another assessment set, batch or financial set.
        """
        saved = await self._recover(row, user_id)
        self._require_writer_workflow(job, saved.configuration)
        if (
            saved.inputs.assessment_set_id,
            saved.inputs.context.assessment_batch_id,
        ) != (assessment_set_id, batch_id):
            raise ValueError("Memo run is already pinned to another assessment set")
        if row.financial_analysis_set_id != financial_analysis_set_id:
            raise ValueError("Memo run is already pinned to another financial set")
        return saved

    async def _require_new_run_evidence(
        self,
        job: ResearchJob,
        user_id: UUID,
        inputs: MemoInput,
        configuration: MemoConfiguration,
    ) -> None:
        """Reject a new run whose evidence does not suit its workflow and writer.

        A writer whose rule says so also needs the job's saved financial
        unavailability; today that is the filings-only writer.
        """
        self._require_writer_workflow(job, configuration)
        rule = _WRITER_WORKFLOW_RULES[configuration.writer]
        if rule.requires_financial_unavailability:
            financial_outcome = await FinancialAvailabilityRepository(
                self.session
            ).get_for_research_job(job.id, user_id)
            if not isinstance(financial_outcome, FinancialUnavailable):
                raise ValueError(
                    "Filings-only memo requires saved financial unavailability"
                )
        validate_memo_compatibility(inputs, configuration)

    async def ensure_and_claim_run(
        self,
        research_job_id: UUID,
        user_id: UUID,
        batch_id: UUID,
        *,
        assessment_set_id: UUID,
        financial_analysis_set_id: UUID | None = None,
        configuration_factory: Callable[[], MemoConfiguration],
        observed_claim: MemoClaim | None = None,
        resume_token: UUID | None = None,
    ) -> MemoClaimResult:
        """Select and claim with one authoritative evidence read under the job lock.

        The caller owns this transaction and commits before invoking the writer.
        Existing runs retain their original pins; each new transaction revalidates
        them before checking lifecycle and attempt ownership.
        """
        saved = await self.ensure_run(
            research_job_id,
            user_id,
            batch_id,
            assessment_set_id=assessment_set_id,
            financial_analysis_set_id=financial_analysis_set_id,
            configuration_factory=configuration_factory,
            resume_token=resume_token,
        )
        job = await self._owned_job(research_job_id, user_id, lock=True)
        row = await self._require_run(research_job_id, saved.id)
        work = await self._claim_owned_run(job, row, saved, observed_claim)
        if resume_token is not None and isinstance(work, EligibleMemoWork):
            await MemoInterruptionRepository(self.session).writer_claimed(
                research_job_id
            )
        return work

    async def _claim_owned_run(
        self,
        job: ResearchJob,
        row: ResearchMemoRun,
        saved: SavedResearchMemoRun,
        observed_claim: MemoClaim | None,
    ) -> MemoClaimResult:
        """Change attempt ownership after validating evidence in this transaction.

        Raises:
            ValueError: An active job does not use the executable workflow.
                Saved success and terminal jobs are still returned for reading.
        """
        self._require_writer_workflow(job, saved.configuration)
        if (settled := self._settled_outcome(job, saved)) is not None:
            return settled
        if job.workflow_version != EXECUTABLE_WORKFLOW_VERSION:
            raise ValueError("Only the executable workflow can claim memo work")
        attempts = await self._attempt_rows(row.id)
        if (
            failed := self._observed_failure(attempts, observed_claim, saved)
        ) is not None:
            return failed
        now = await self._database_now()
        if (
            active := self._live_claim_or_expire(row, attempts, saved, now)
        ) is not None:
            return active
        claim = self._start_attempt(row, attempts, saved.configuration, now)
        await self.session.flush()
        return EligibleMemoWork(
            self._saved_run(row, saved.inputs, saved.configuration), claim
        )

    @staticmethod
    def _settled_outcome(
        job: ResearchJob, saved: SavedResearchMemoRun
    ) -> SavedMemoSuccess | TerminalMemoJob | None:
        """Return saved success, then a terminal job, without claiming work."""
        if saved.status == "completed":
            return SavedMemoSuccess(saved)
        if job.status not in Status.ACTIVE:
            return TerminalMemoJob(saved)
        return None

    @staticmethod
    def _observed_failure(
        attempts: list[ResearchMemoAttempt],
        observed_claim: MemoClaim | None,
        saved: SavedResearchMemoRun,
    ) -> MemoFailureOutcome | None:
        """Match a waiting delivery's retained attempt and return its failure."""
        if observed_claim is None:
            return None
        observed = next(
            (
                attempt
                for attempt in attempts
                if attempt.id == observed_claim.attempt_id
            ),
            None,
        )
        if observed is None or observed.token != observed_claim.token:
            raise ValueError("Observed memo claim differs from its retained attempt")
        if observed.status != "failed":
            return None
        return MemoFailureOutcome(
            saved.id,
            ResearchMemoFailure.model_validate(observed.failure_snapshot),
            recorded=True,
        )

    def _live_claim_or_expire(
        self,
        row: ResearchMemoRun,
        attempts: list[ResearchMemoAttempt],
        saved: SavedResearchMemoRun,
        now: datetime,
    ) -> ActiveMemoClaim | None:
        """Return an unexpired claim, or mark the current running attempt expired."""
        if row.claim_token is None:
            return None
        current = self._current_attempt(row, attempts)
        if row.claim_expires_at is not None and row.claim_expires_at > now:
            return ActiveMemoClaim(saved, self._claim(current))
        if current.status == "running":
            current.status = "expired"
            current.completed_at = now
        return None

    def _start_attempt(
        self,
        row: ResearchMemoRun,
        attempts: list[ResearchMemoAttempt],
        configuration: MemoConfiguration,
        now: datetime,
    ) -> MemoClaim:
        """Add the next running attempt and point the run's claim at it."""
        claim = MemoClaim(
            attempt_id=uuid4(),
            token=uuid4(),
            started_at=now,
            expires_at=now
            + timedelta(seconds=configuration.execution_limits.timeout_seconds + 30),
        )
        self.session.add(
            ResearchMemoAttempt(
                id=claim.attempt_id,
                run_id=row.id,
                attempt_number=len(attempts) + 1,
                token=claim.token,
                status="running",
                started_at=claim.started_at,
                expires_at=claim.expires_at,
            )
        )
        row.claim_token = claim.token
        row.claim_expires_at = claim.expires_at
        row.status = "pending"
        row.failure_snapshot = None
        row.completed_at = None
        return claim

    async def _attempt_rows(self, run_id: UUID) -> list[ResearchMemoAttempt]:
        return list(
            await self.session.scalars(
                select(ResearchMemoAttempt)
                .where(ResearchMemoAttempt.run_id == run_id)
                .order_by(ResearchMemoAttempt.attempt_number)
                .execution_options(populate_existing=True)
            )
        )

    @staticmethod
    def _claim(attempt: ResearchMemoAttempt) -> MemoClaim:
        if attempt.token is None or attempt.expires_at is None:
            raise ValueError("Memo attempt has no execution claim")
        return MemoClaim(
            attempt.id, attempt.token, attempt.started_at, attempt.expires_at
        )

    @staticmethod
    def _current_attempt(
        row: ResearchMemoRun, attempts: list[ResearchMemoAttempt]
    ) -> ResearchMemoAttempt:
        if not attempts or attempts[-1].token != row.claim_token:
            raise ValueError("Memo claim differs from its retained attempt")
        return attempts[-1]

    async def get_for_research_job(
        self, research_job_id: UUID, user_id: UUID
    ) -> SavedResearchMemoRun | None:
        """Read original pins and validated output, including for terminal jobs.

        Foreign jobs raise PermissionError. No selected run returns None; corrupt
        snapshots, unsupported versions and source/reference mismatches fail closed.
        Recovery reads no current prompts, defaults, model or retrieval configuration.
        """
        job = await self._owned_job(research_job_id, user_id)
        row = await self._row(research_job_id)
        if row is None:
            return None
        saved = await self._recover(row, user_id)
        self._require_writer_workflow(job, saved.configuration)
        return saved

    async def publish(
        self,
        research_job_id: UUID,
        user_id: UUID,
        run_id: UUID,
        *,
        publication: MemoPublication,
        claim_token: UUID,
        execution: MemoExecutionDiagnostics | None = None,
    ) -> SavedResearchMemoRun:
        """Publish validated output atomically; identical retries reuse the ID.

        The publication must be validated against this run's original pins, so
        its citation provenance comes from the owned input. Conflicting content
        cannot replace saved success. The memo publishes while its job is
        active, then completes the job in this same transaction.
        """
        job, row, saved = await self._locked_saved_run(research_job_id, user_id, run_id)
        if (publication.inputs, publication.configuration) != (
            saved.inputs,
            saved.configuration,
        ):
            raise ValueError("Memo publication was validated against other pins")
        if row.claim_token != claim_token:
            raise ClaimLostError("Memo claim is no longer owned by this worker")
        if saved.status == "completed":
            return _reuse_identical_success(saved, publication.output)
        self._require_active(job)
        now = await self._database_now()
        attempt = await self._require_claim(row, claim_token, now)
        _complete_run(row, attempt, publication, execution, completed_at=now)
        await self.session.flush()
        # The memo guard requires an active job during publication. Flush the
        # memo first, then complete its owner in this same caller transaction.
        await ResearchJobLifecycle(self.session).complete_memo(research_job_id)
        return self._saved_run(row, saved.inputs, saved.configuration)

    async def record_failure(
        self,
        research_job_id: UUID,
        user_id: UUID,
        run_id: UUID,
        *,
        failure: ResearchMemoFailure,
        claim_token: UUID,
        execution: MemoExecutionDiagnostics | None = None,
    ) -> SavedResearchMemoRun:
        """Retain diagnostics and fail the job under current claim authority.

        The same completing token reuses already published success, preserving
        its output and original attempt diagnostics even on a terminal job.
        Cancellation retains an active job for recovery.
        """
        job, row, saved = await self._locked_saved_run(research_job_id, user_id, run_id)
        failure = ResearchMemoFailure.model_validate(failure.model_dump())
        if row.claim_token != claim_token:
            raise ClaimLostError("Memo claim is no longer owned by this worker")
        if saved.status == "completed":
            # Cancellation or a transport error can race a committed publication.
            # Matching ownership reuses it; the stale-token check remains above.
            return saved
        self._require_active(job)
        now = await self._database_now()
        attempt = await self._require_claim(row, claim_token, now)
        row.status = "failed"
        row.failure_snapshot = failure.model_dump(mode="json")
        row.completed_at = now
        attempt.execution_snapshot = (
            None if execution is None else execution.model_dump(mode="json")
        )
        attempt.status = "failed"
        attempt.failure_snapshot = row.failure_snapshot
        attempt.completed_at = row.completed_at
        row.claim_token = None
        row.claim_expires_at = None
        await self.session.flush()
        if failure.failure_type != "cancelled":
            await ResearchJobLifecycle(self.session).fail_memo(
                research_job_id,
                f"Memo run {run_id} {failure.failure_type} "
                f"({failure.error_type}): {failure.message}",
            )
        return self._saved_run(row, saved.inputs, saved.configuration)

    async def _locked_saved_run(
        self, research_job_id: UUID, user_id: UUID, run_id: UUID
    ) -> tuple[ResearchJob, ResearchMemoRun, SavedResearchMemoRun]:
        """Lock the owned job, then recover its selected run for a result write.

        Raises:
            PermissionError: The job is not owned by this user.
            ValueError: The run is not the job's selected run, fails recovery, or
                does not suit the job's workflow.
        """
        job = await self._owned_job(research_job_id, user_id, lock=True)
        row = await self._require_run(research_job_id, run_id)
        saved = await self._recover(row, user_id)
        self._require_writer_workflow(job, saved.configuration)
        return job, row, saved

    async def _database_now(self) -> datetime:
        """Read the database clock that interruption recovery compares claims to.

        Raises:
            ValueError: The database returned no timestamp.
        """
        # clock_timestamp, not now(): transaction-start time is stale after locks.
        now = await self.session.scalar(select(func.clock_timestamp()))
        if not isinstance(now, datetime):
            raise ValueError("Database clock is unavailable")
        return now

    async def _require_claim(
        self, row: ResearchMemoRun, claim_token: UUID, now: datetime
    ) -> ResearchMemoAttempt:
        if (
            row.claim_token != claim_token
            or row.claim_expires_at is None
            or row.claim_expires_at <= now
        ):
            raise ClaimLostError("Memo claim is missing, expired or superseded")
        attempt = self._current_attempt(row, await self._attempt_rows(row.id))
        if attempt.status != "running":
            raise ClaimLostError("Memo attempt is no longer running")
        return attempt

    async def _owned_job(
        self, research_job_id: UUID, user_id: UUID, *, lock: bool = False
    ) -> ResearchJob:
        statement = (
            select(ResearchJob)
            .where(ResearchJob.id == research_job_id, ResearchJob.user_id == user_id)
            .execution_options(populate_existing=True)
        )
        if lock:
            statement = statement.with_for_update()
        job = await self.session.scalar(statement)
        if job is None:
            raise PermissionError("ResearchJob is not owned by this user")
        return job

    @staticmethod
    def _require_writer_workflow(
        job: ResearchJob, configuration: MemoConfiguration
    ) -> None:
        """Raise ValueError unless the job's workflow permits the run's writer.

        Recovery and new-run checks have already matched the input's writer
        to the configuration's.
        """
        writer = configuration.writer
        if job.workflow_version not in _WRITER_WORKFLOW_RULES[writer].workflow_versions:
            raise ValueError(
                f"The {writer} memo writer does not suit the "
                f"{job.workflow_version} workflow"
            )

    @staticmethod
    def _require_active(job: ResearchJob) -> None:
        if job.status not in Status.ACTIVE:
            raise ResearchJobInactiveError(
                "Terminal ResearchJobs cannot write memo results"
            )

    async def _row(self, research_job_id: UUID) -> ResearchMemoRun | None:
        return await self.session.scalar(
            select(ResearchMemoRun)
            .where(ResearchMemoRun.research_job_id == research_job_id)
            .execution_options(populate_existing=True)
        )

    async def _require_run(
        self, research_job_id: UUID, run_id: UUID
    ) -> ResearchMemoRun:
        row = await self._row(research_job_id)
        if row is None or row.id != run_id:
            raise ValueError("Memo run does not belong to this ResearchJob")
        return row

    async def _load_input(
        self,
        research_job_id: UUID,
        user_id: UUID,
        batch_id: UUID,
        assessment_set_id: UUID,
        financial_analysis_set_id: UUID | None = None,
    ) -> MemoInput:
        ready = await self._sets.get_for_research_job(
            research_job_id,
            user_id,
            batch_id,
            supported_versions=self._supported_versions,
        )
        if ready is None:
            raise ValueError("Memo requires a published complete assessment set")
        assessments = assemble_memo_input(
            ready,
            research_job_id=research_job_id,
            user_id=user_id,
            batch_id=batch_id,
            assessment_set_id=assessment_set_id,
        )
        if financial_analysis_set_id is None:
            return assessments
        financial = await FinancialAnalysisSetRepository(
            self.session
        ).get_for_research_job(research_job_id, user_id)
        if financial is None:
            raise ValueError("Memo requires a published Financial Analysis Set")
        return assemble_financial_memo_input(
            assessments, financial, financial_analysis_set_id=financial_analysis_set_id
        )

    async def _recover(
        self, row: ResearchMemoRun, user_id: UUID
    ) -> SavedResearchMemoRun:
        configuration = recover_financial_configuration(
            json.dumps(row.configuration_snapshot)
        )
        if configuration.content_digest != row.configuration_digest:
            raise ValueError("Memo configuration differs from its original digest")
        inputs = recover_memo_input(
            json.dumps(row.input_snapshot),
            expected_digest=row.input_digest,
            writer=configuration.writer,
        )
        validate_memo_compatibility(inputs, configuration)
        publication = await self.session.get(
            QuestionAssessmentSet, row.assessment_set_id
        )
        if publication is None:
            raise ValueError("Memo assessment set is missing")
        original = await self._load_input(
            row.research_job_id,
            user_id,
            publication.batch_id,
            row.assessment_set_id,
            row.financial_analysis_set_id,
        )
        if inputs != original:
            raise ValueError("Memo input differs from its original owned publications")
        return self._saved_run(row, inputs, configuration)

    @staticmethod
    def _saved_run(
        row: ResearchMemoRun,
        inputs: MemoInput,
        configuration: MemoConfiguration,
    ) -> SavedResearchMemoRun:
        """Detach state using pins already validated in the current transaction.

        Lifecycle writes do not change immutable input or configuration. Validate
        changed output here without reconstructing the same evidence again.

        Raises:
            ValueError: Completed output fails validation, or the state is
                unsupported.
        """
        published = None
        failure = None
        if row.status == "completed":
            published = _saved_publication(row, inputs, configuration)
        elif row.status == "failed":
            failure = ResearchMemoFailure.model_validate(row.failure_snapshot)
        elif row.status != "pending":
            raise ValueError("Unsupported memo run state")
        return SavedResearchMemoRun(
            id=row.id,
            inputs=inputs,
            input_digest=row.input_digest,
            configuration=configuration,
            status=row.status,
            created_at=row.created_at,
            completed_at=row.completed_at,
            output=published.output if published else None,
            cited_passages=published.cited_passages if published else (),
            failure=failure,
            cited_financial_evidence=(
                published.cited_financial_evidence if published else ()
            ),
        )


def _saved_publication(
    row: ResearchMemoRun,
    inputs: MemoInput,
    configuration: MemoConfiguration,
) -> MemoPublication:
    """Map a completed row's output and check its stored citation provenance.

    Raises:
        ValueError: The saved output is not canonical or fails validation, or
            its stored citations differ from its references.
    """
    output = ResearchMemoOutput.model_validate(row.output_snapshot)
    if output.model_dump(mode="json") != row.output_snapshot:
        raise ValueError("Saved memo output is not in accepted backlog order")
    published = MemoPublication(inputs, configuration, output)
    if row.cited_financial_evidence != [
        item.model_dump(mode="json") for item in published.cited_financial_evidence
    ]:
        raise ValueError(
            "Saved memo financial citation provenance differs from its references"
        )
    if row.cited_passages != [
        item.model_dump(mode="json") for item in published.cited_passages
    ]:
        raise ValueError("Saved memo citation provenance differs from its references")
    return published


def _new_run_row(
    research_job_id: UUID,
    assessment_set_id: UUID,
    financial_analysis_set_id: UUID | None,
    inputs: MemoInput,
    configuration: MemoConfiguration,
) -> ResearchMemoRun:
    """Build the pending run that pins its publications, input and configuration."""
    return ResearchMemoRun(
        id=uuid4(),
        research_job_id=research_job_id,
        assessment_set_id=assessment_set_id,
        financial_analysis_set_id=financial_analysis_set_id,
        input_digest=inputs.content_digest,
        input_snapshot=inputs.snapshot(),
        configuration_digest=configuration.content_digest,
        configuration_snapshot=configuration.model_dump(mode="json"),
    )


def _reuse_identical_success(
    saved: SavedResearchMemoRun, output: ResearchMemoOutput
) -> SavedResearchMemoRun:
    """Return saved success for an identical retry; reject conflicting output."""
    if saved.output != output:
        raise ValueError("Conflicting memo publication cannot replace saved success")
    return saved


def _complete_run(
    row: ResearchMemoRun,
    attempt: ResearchMemoAttempt,
    publication: MemoPublication,
    execution: MemoExecutionDiagnostics | None,
    *,
    completed_at: datetime,
) -> None:
    """Write the published output and citations, and complete the claimed attempt."""
    row.output_snapshot = publication.output.model_dump(mode="json")
    row.cited_passages = [
        item.model_dump(mode="json") for item in publication.cited_passages
    ]
    row.cited_financial_evidence = [
        item.model_dump(mode="json") for item in publication.cited_financial_evidence
    ]
    row.failure_snapshot = None
    row.status = "completed"
    row.completed_at = completed_at
    attempt.execution_snapshot = (
        None if execution is None else execution.model_dump(mode="json")
    )
    attempt.status = "completed"
    attempt.completed_at = row.completed_at
