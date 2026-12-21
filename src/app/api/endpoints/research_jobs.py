"""Research job submission and result endpoints."""

import logging
import uuid
import asyncio
from dataclasses import dataclass
from typing import Annotated

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Header,
    Query,
    Response,
    UploadFile,
)
from sqlalchemy.ext.asyncio import AsyncSession
from taskiq import AsyncTaskiqTask
from taskiq.exceptions import TaskiqResultTimeoutError

from app.api.auth import get_current_user
from app.api.errors import RejectionReason, RequestRejection
from app.api.dependencies import get_filing_table_reader, get_object_storage
from app.api.filing_tables import FilingTableReader
from app.config.settings import settings
from app.domain.contract_types import Ticker
from app.services.documents.sec_edgar.filing_display import FilingTableDisplay
from app.services.research_jobs import reports
from app.services.research_jobs.question_assessment.contracts import CitedPassage
from app.services.research_jobs.sec_evidence.admission import (
    MAX_TRIAL_CONFIGURATION_UPLOAD_BYTES,
    ResearchDefaults,
    StaleResearchBaseline,
    TrialWorkloadViolation,
    check_trial_submission_shape,
    configured_trial_limits,
    load_trial_baseline,
    research_defaults,
)
from app.services.research_jobs import submissions
from app.services.research_jobs.submissions import (
    InvalidPrivateConfiguration,
    MemoResumeDispatchFailed,
    SubmissionIdentityConflict,
    UploadedDocument,
)
from app.external_apis.adapters.object_storage import ObjectStorage
from app.task_queue.worker import resume_memo_task, run_analysis_task
from database.accounts.models import UserTable
from database.research_jobs import models as research_job_models
from database.crud.research_memo.memo_interruptions import MemoResumeUnavailable
from database.crud.research_jobs.allowances import (
    ResearchAllowance,
    ResearchAllowanceExhausted,
)
from database.crud.research_jobs.submission_control import ResearchSubmissionsPaused
from database.session import get_db

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/research-jobs/defaults")
async def get_research_defaults(
    user: UserTable = Depends(get_current_user),
) -> ResearchDefaults:
    """Load current editable defaults and limits for the authenticated account."""
    baseline = await asyncio.to_thread(load_trial_baseline)
    return research_defaults(baseline, configured_trial_limits())


@router.get("/research-allowance")
async def get_research_allowance(
    db: AsyncSession = Depends(get_db),
    user: UserTable = Depends(get_current_user),
) -> ResearchAllowance:
    """Read only the authenticated account's remaining submission allowance."""
    return await reports.read_allowance(db, user.id)


@router.get("/research-job-submissions/{submission_id}")
async def get_research_job_submission(
    submission_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: UserTable = Depends(get_current_user),
) -> reports.ResearchJobAcceptedSchema:
    """Reconcile acceptance after a response is lost, without repeating work."""
    acknowledgement = await reports.read_submission(db, submission_id, user.id)
    if acknowledgement is None:
        raise HTTPException(status_code=404, detail="Research submission not found")
    return acknowledgement


_STILL_RUNNING_MESSAGE = (
    "Analysis is taking longer than expected. Please check status later."
)


async def _wait_for_analysis_outcome(
    db: AsyncSession,
    task: AsyncTaskiqTask,
    research_job_id: uuid.UUID,
    user_id: uuid.UUID,
) -> reports.SavedMemoSchema | reports.ResearchJobStatusSchema | None:
    """Wait for queued work, then read the job's saved outcome, if it has one.

    Raises:
        HTTPException: 404 when the job or its completed memo cannot be read.
    """
    try:
        await task.wait_result(timeout=settings.task_timeout)
    except TaskiqResultTimeoutError:
        logger.warning("Timeout waiting for job %s to complete.", research_job_id)
        return None
    try:
        return await reports.read_research_job_outcome(db, research_job_id, user_id)
    except LookupError as error:
        raise HTTPException(
            status_code=404, detail="Research job result not found"
        ) from error


@router.get("/research-jobs")
async def list_research_jobs(
    db: AsyncSession = Depends(get_db),
    user: UserTable = Depends(get_current_user),
) -> list[reports.ResearchJobListItemSchema]:
    """List the current user's ResearchJobs, newest first."""
    return await reports.list_research_jobs(db, user.id)


@router.post("/research-jobs/{research_job_id}/memo/resume", status_code=202)
async def resume_research_job_memo(
    research_job_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: UserTable = Depends(get_current_user),
) -> dict[str, uuid.UUID]:
    """Queue one memo-only delivery for an owned job with a verified interruption."""
    try:
        await submissions.resume_memo(
            resume_memo_task.kiq,
            db=db,
            research_job_id=research_job_id,
            user_id=user.id,
        )
    except ResearchSubmissionsPaused as error:
        raise RequestRejection(
            status_code=503,
            detail="Memo recovery is paused while the service is updated. Try again in a few minutes.",
            reason="submissions_paused",
        ) from error
    except PermissionError as error:
        raise HTTPException(status_code=404, detail="Research job not found") from error
    except MemoResumeUnavailable as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except MemoResumeDispatchFailed as error:
        raise HTTPException(
            status_code=503, detail="Could not queue memo recovery. Try again."
        ) from error
    return {"research_job_id": research_job_id}


@router.get("/research-jobs/{research_job_id}/memo")
async def get_research_job_memo(
    research_job_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: UserTable = Depends(get_current_user),
) -> reports.ResearchJobFinancialMemoSchema | reports.ResearchJobMemoSchema:
    """Read an owned saved memo independently of the job lifecycle."""
    memo = await reports.read_saved_memo(db, research_job_id, user.id)
    if memo is None:
        raise HTTPException(status_code=404, detail="Research job result not found")
    return memo


@router.get("/research-jobs/{research_job_id}/questions")
async def get_research_job_questions(
    research_job_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: UserTable = Depends(get_current_user),
) -> list[reports.SavedQuestionSchema]:
    """Return the question assessments behind an owned, completed job's saved memo."""
    questions = await reports.read_questions(db, research_job_id, user.id)
    if questions is None:
        raise HTTPException(status_code=404, detail="Research job result not found")
    return questions


@router.get("/research-jobs/{research_job_id}/questions/citations/{passage_id}")
async def get_question_citation(
    research_job_id: uuid.UUID,
    passage_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: UserTable = Depends(get_current_user),
) -> CitedPassage:
    """Open an assessment citation even when the memo does not reference it."""
    passage = await reports.read_question_passage(
        db, research_job_id, user.id, passage_id
    )
    if passage is None:
        raise HTTPException(status_code=404, detail="Question citation not found")
    return passage


@router.get(
    "/research-jobs/{research_job_id}/questions/citations/{passage_id}/tables",
    response_model=tuple[FilingTableDisplay, ...],
)
async def get_question_filing_tables(
    passage: CitedPassage = Depends(get_question_citation),
    db: AsyncSession = Depends(get_db),
    storage: ObjectStorage = Depends(get_object_storage),
    reader: FilingTableReader = Depends(get_filing_table_reader),
) -> Response:
    """Read the table layout for a citation in the completed job's assessment set."""
    payload = await reader.read_citation(db, passage, storage)
    return Response(payload, media_type="application/json")


@router.get(
    "/research-jobs/{research_job_id}/memo/citations/{passage_id}/tables",
    response_model=tuple[FilingTableDisplay, ...],
)
async def get_cited_filing_tables(
    research_job_id: uuid.UUID,
    passage_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: UserTable = Depends(get_current_user),
    storage: ObjectStorage = Depends(get_object_storage),
    reader: FilingTableReader = Depends(get_filing_table_reader),
) -> Response:
    """Read display structure from the saved HTML of an owned memo citation."""
    passage = await reports.read_published_memo_citation(
        db, research_job_id, user.id, passage_id
    )
    if passage is None:
        raise HTTPException(status_code=404, detail="Memo citation not found")
    payload = await reader.read_citation(db, passage, storage)
    return Response(payload, media_type="application/json")


@dataclass(frozen=True)
class _SubmissionRejection:
    """The HTTP response for one expected submission failure.

    Without a detail the response reports the exception's message; without a
    reason it carries no rejection-reason header.
    """

    status_code: int
    detail: str | None = None
    reason: RejectionReason | None = None

    def to_http(self, error: Exception) -> HTTPException:
        detail = self.detail or str(error)
        if self.reason is None:
            return HTTPException(status_code=self.status_code, detail=detail)
        return RequestRejection(
            status_code=self.status_code, detail=detail, reason=self.reason
        )


_SUBMISSION_REJECTIONS: dict[type[Exception], _SubmissionRejection] = {
    ResearchSubmissionsPaused: _SubmissionRejection(
        503,
        detail="New research is paused while the service is updated. Try again in a few minutes.",
        reason="submissions_paused",
    ),
    ResearchAllowanceExhausted: _SubmissionRejection(
        403, detail="Research allowance exhausted", reason="allowance_exhausted"
    ),
    StaleResearchBaseline: _SubmissionRejection(409, reason="stale_defaults"),
    SubmissionIdentityConflict: _SubmissionRejection(
        409, reason="submission_identity_conflict"
    ),
    InvalidPrivateConfiguration: _SubmissionRejection(422),
    TrialWorkloadViolation: _SubmissionRejection(422),
}
"""Expected submission failures, matched in order, and their responses."""


def _submission_rejection(error: Exception) -> HTTPException:
    """Map a submission failure to its response; log and hide unexpected ones.

    Call only while handling ``error``, so an unexpected failure logs its traceback.
    """
    for error_type, rejection in _SUBMISSION_REJECTIONS.items():
        if isinstance(error, error_type):
            return rejection.to_http(error)
    logger.exception("ResearchJob submission failed")
    return HTTPException(status_code=500, detail="Research job submission failed.")


@router.post("/analyze")
async def analyze_stock(
    response: Response,
    # Inside Annotated, FastAPI applies the Ticker constraints to the form field.
    ticker: Annotated[Ticker, Form()],
    prompt: str | None = Form(None),
    wait: bool = Query(False),
    files: list[UploadFile] | None = File(None),
    sec_retrieval_configuration: UploadFile | None = File(None),
    custom_research: str | None = Form(None),
    idempotency_key: uuid.UUID | None = Header(None, alias="Idempotency-Key"),
    db: AsyncSession = Depends(get_db),
    user: UserTable = Depends(get_current_user),
    storage: ObjectStorage = Depends(get_object_storage),
):
    """
    Triggers a new investment analysis research job.
    """
    _check_submission_shape(user, prompt=prompt, files=files)
    documents = await _read_documents(files)
    try:
        _check_custom_research_size(custom_research)
        configuration = await _read_configuration_upload(
            user, sec_retrieval_configuration
        )
        submitted = await submissions.submit(
            run_analysis_task.kiq,
            db=db,
            user=user,
            ticker=ticker,
            prompt=prompt,
            documents=documents,
            storage=storage,
            configuration=configuration,
            submission_id=idempotency_key,
            custom_research=custom_research,
        )
    except Exception as error:
        raise _submission_rejection(error) from error

    if wait and submitted.task is not None:
        outcome = await _wait_for_analysis_outcome(
            db, submitted.task, submitted.job.id, user.id
        )
        if outcome is not None:
            return outcome
        # The wait expired or another delivery still owns active work.
        response.status_code = 202
        return reports.ResearchJobStatusSchema(
            research_job_id=submitted.job.id,
            ticker=submitted.job.ticker,
            status=research_job_models.Status.RUNNING,
            message=_STILL_RUNNING_MESSAGE,
        )

    return await reports.acknowledge_submission(
        db, submitted.job, replayed=submitted.replayed
    )


def _check_submission_shape(
    user: UserTable,
    *,
    prompt: str | None,
    files: list[UploadFile] | None,
) -> None:
    """Reject trial-unsupported content before reading uploads."""
    try:
        check_trial_submission_shape(
            trial=user.has_trial_limits, prompt=prompt, has_documents=bool(files)
        )
    except TrialWorkloadViolation as error:
        raise _submission_rejection(error) from error


async def _read_documents(
    files: list[UploadFile] | None,
) -> list[UploadedDocument] | None:
    if not files:
        return None
    return [
        UploadedDocument(
            filename=uploaded_file.filename or "upload",
            content=await uploaded_file.read(),
        )
        for uploaded_file in files
    ]


def _check_custom_research_size(custom_research: str | None) -> None:
    if (
        custom_research is not None
        and len(custom_research.encode("utf-8")) > MAX_TRIAL_CONFIGURATION_UPLOAD_BYTES
    ):
        raise InvalidPrivateConfiguration(
            "Custom research payload exceeds the transport limit"
        )


async def _read_configuration_upload(
    user: UserTable, upload: UploadFile | None
) -> str | None:
    """Read an uploaded configuration as UTF-8 text, bounding trial uploads.

    The trial bound is a fixed transport cap, independent of the configured
    trial limit, so a previously accepted identity can replay after an operator
    lowers the new-work byte limit. Submission applies the configured limit.
    """
    if upload is None:
        return None
    if user.has_trial_limits:
        limit = MAX_TRIAL_CONFIGURATION_UPLOAD_BYTES
        content = await upload.read(limit + 1)
        if len(content) > limit:
            raise InvalidPrivateConfiguration(
                "Configuration payload exceeds the trial limit"
            )
    else:
        content = await upload.read()
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError as error:
        raise InvalidPrivateConfiguration(
            "Configuration YAML must use UTF-8 encoding"
        ) from error
