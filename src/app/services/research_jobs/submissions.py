"""Owner requests that change a ResearchJob: submit one, or resume its memo.

Each request commits at its top level, then enqueues worker delivery through
the dispatcher it is given.
"""

import asyncio
import hashlib
import json
import logging
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass

import yaml
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession
from taskiq import AsyncTaskiqTask

from app.services.research_jobs.sec_evidence import admission, retrieval_configuration
from app.external_apis.adapters import object_storage
from app.services.documents.regulatory_filings import policies
from app.domain.contract_types import dotted_validation_errors
from database.accounts import models as account_models
from database.research_jobs import models as job_models
from database.crud.research_jobs import (
    allowances as crud_allowances,
    jobs,
    lifecycle,
    submission_control,
)
from database.crud.research_memo import memo_interruptions
from database.crud.documents import sec_retrieval_configurations

logger = logging.getLogger(__name__)

AnalysisDispatcher = Callable[[uuid.UUID], Awaitable[AsyncTaskiqTask]]
MemoResumeDispatcher = Callable[[uuid.UUID, uuid.UUID], Awaitable[AsyncTaskiqTask]]


class InvalidPrivateConfiguration(ValueError):
    """Private YAML cannot be resolved or registered for a new ResearchJob."""


class SubmissionIdentityConflict(ValueError):
    """An owned submission identity was already accepted for different input."""


class MemoResumeDispatchFailed(RuntimeError):
    """A memo resume was reserved but could not be queued; the owner may retry."""


@dataclass(frozen=True)
class SubmittedResearchJob:
    """A submitted ResearchJob and the task that will execute its pipeline."""

    job: job_models.ResearchJob
    task: AsyncTaskiqTask | None
    replayed: bool = False


@dataclass(frozen=True)
class UploadedDocument:
    """Document content supplied to a ResearchJob submission."""

    filename: str
    content: bytes


@dataclass(frozen=True)
class _SubmissionRequest:
    """The client input for one submission, with its fingerprint taken before the lock."""

    ticker: str
    prompt: str | None
    has_documents: bool
    configuration: str | None
    custom_research: str | None
    submission_id: uuid.UUID
    fingerprint: dict[str, object]

    @property
    def supplies_configuration(self) -> bool:
        """Whether the client supplied private YAML or custom research."""
        return self.configuration is not None or self.custom_research is not None


async def submit(
    dispatch_analysis: AnalysisDispatcher,
    *,
    db: AsyncSession,
    user: account_models.UserTable,
    ticker: str,
    prompt: str | None,
    documents: list[UploadedDocument] | None,
    storage: object_storage.ObjectStorage,
    configuration: str | None = None,
    submission_id: uuid.UUID | None = None,
    custom_research: str | None = None,
) -> SubmittedResearchJob:
    """Persist configuration and workflow pins before uploading and dispatching.

    New jobs pin the executable workflow; a replay keeps the saved job's pin.

    A failed upload or dispatch does not raise: acceptance and the charge are
    already durable, so the job is failed and returned without a task. Compare
    ``resume_memo``, which raises instead.
    """
    identity = submission_id or uuid.uuid4()
    fingerprint = await asyncio.to_thread(
        _submission_fingerprint,
        ticker,
        prompt,
        documents,
        configuration,
        custom_research,
    )
    job, replayed = await _create_job(
        db,
        user,
        _SubmissionRequest(
            ticker=ticker,
            prompt=prompt,
            has_documents=bool(documents),
            configuration=configuration,
            custom_research=custom_research,
            submission_id=identity,
            fingerprint=fingerprint,
        ),
    )
    if replayed:
        return SubmittedResearchJob(job=job, task=None, replayed=True)

    try:
        if documents:
            await _upload_documents(job, documents, storage)
        task = await dispatch_analysis(job.id)
    except Exception as error:
        # Acceptance is already durable. Return that identity even when an
        # external write fails; replay must never repeat uploads or charge.
        logger.exception("Post-acceptance delivery failed for ResearchJob %s", job.id)
        await lifecycle.ResearchJobLifecycle(db).fail_dispatch(job.id, error)
        await db.commit()
        await db.refresh(job)
        return SubmittedResearchJob(job=job, task=None)
    return SubmittedResearchJob(job=job, task=task)


async def resume_memo(
    dispatch_resume: MemoResumeDispatcher,
    *,
    db: AsyncSession,
    research_job_id: uuid.UUID,
    user_id: uuid.UUID,
) -> None:
    """Queue one memo-only delivery for an owned job with a verified interruption.

    Does nothing more when a delivery is already queued. Unlike ``submit``, a
    failed dispatch leaves no accepted work to report: the reservation is
    cleared so the owner can retry, and the failure is raised.

    Raises:
        ResearchSubmissionsPaused: Submissions are paused for a release.
        PermissionError: The account does not own the job.
        MemoResumeUnavailable: The job's memo cannot be resumed.
        MemoResumeDispatchFailed: The reserved delivery could not be queued.
    """
    token = await _reserve_memo_resume(db, research_job_id, user_id)
    if token is None:
        return
    try:
        await dispatch_resume(research_job_id, token)
    except Exception as error:
        logger.exception(
            "Memo recovery dispatch failed for ResearchJob %s", research_job_id
        )
        await _clear_failed_memo_resume(db, research_job_id, token)
        raise MemoResumeDispatchFailed("Could not queue memo recovery") from error


async def _create_job(
    db: AsyncSession, user: account_models.UserTable, request: _SubmissionRequest
) -> tuple[job_models.ResearchJob, bool]:
    """Accept a new job, or return the job this submission already created.

    Registration, the job pin and the charge become durable together, before
    any I/O that can expose the job to a worker. Upload or queue failures
    keep a fully configured failed job for the existing failure handling.
    """
    async with _account_transaction(db, user) as allowances:
        if (
            replay := await _replayed_job_or_raise_conflict(db, user, request)
        ) is not None:
            return replay, True
        await _require_open_with_allowance(db, allowances, user)
        resolved = await _resolve_configuration(user, request)
        job = await _register_and_create(db, allowances, user, request, resolved)
        return job, False


async def _replayed_job_or_raise_conflict(
    db: AsyncSession, user: account_models.UserTable, request: _SubmissionRequest
) -> job_models.ResearchJob | None:
    """Return the job already accepted for this submission identity, if any.

    Raises:
        SubmissionIdentityConflict: The identity was used for different input.
    """
    existing = await jobs.ResearchJobRepository(db).get_by_submission_private(
        request.submission_id, user.id
    )
    if existing is None:
        return None
    if existing.submission_digest != _submission_digest(
        request.fingerprint, existing.workflow_version
    ):
        raise SubmissionIdentityConflict(
            "Submission identity was used for different input"
        )
    return existing


async def _require_open_with_allowance(
    db: AsyncSession,
    allowances: crud_allowances.ResearchAllowanceRepository,
    user: account_models.UserTable,
) -> None:
    """Require open submissions and remaining allowance before registration."""
    # Held until commit, so a release pause waits for this acceptance.
    await submission_control.ResearchSubmissionControlRepository(db).require_open()
    # The charge follows in this same transaction, once the new job exists.
    if (await allowances.get(user.id)).remaining == 0:
        raise crud_allowances.ResearchAllowanceExhausted(
            "No research allowance remaining"
        )


async def _resolve_configuration(
    user: account_models.UserTable, request: _SubmissionRequest
) -> retrieval_configuration.SecRetrievalConfiguration:
    """Resolve the configuration this job will pin, applying trial policy."""
    with _private_configuration_errors(request.supplies_configuration):
        admission.check_trial_submission_shape(
            trial=user.has_trial_limits,
            prompt=request.prompt,
            has_documents=request.has_documents,
        )
        limits = admission.configured_trial_limits()
        if user.has_trial_limits and request.configuration is not None:
            _check_raw_configuration_size(request.configuration, limits)
        if request.custom_research is not None:
            return await _build_custom_research(
                request.custom_research, request, limits
            )
        resolved = await _load_configuration(request.configuration)
        if user.has_trial_limits:
            baseline = await asyncio.to_thread(admission.load_trial_baseline)
            resolved = admission.admit_trial_configuration(
                resolved, baseline=baseline, limits=limits
            )
        return resolved


async def _register_and_create(
    db: AsyncSession,
    allowances: crud_allowances.ResearchAllowanceRepository,
    user: account_models.UserTable,
    request: _SubmissionRequest,
    resolved: retrieval_configuration.SecRetrievalConfiguration,
) -> job_models.ResearchJob:
    """Register the configuration, then create and charge the pinned job."""
    with _private_configuration_errors(request.supplies_configuration):
        registered = (
            await sec_retrieval_configurations.SecRetrievalConfigurationRepository(
                db
            ).register(
                resolved,
                owner_user_id=user.id if request.supplies_configuration else None,
            )
        )
    chunking_policy = resolved.execution_settings.chunking_policy
    job = job_models.ResearchJob(
        id=uuid.uuid4(),
        user_id=user.id,
        ticker=request.ticker.upper(),
        prompt=request.prompt,
        doc_upload=request.has_documents,
        sec_retrieval_configuration_id=registered.id,
        required_parser_version=policies.expected_filing_parser_version(
            chunking_policy.policy_id, chunking_policy.version
        ),
        workflow_version=job_models.EXECUTABLE_WORKFLOW_VERSION,
        submission_id=request.submission_id,
        submission_digest=_submission_digest(
            request.fingerprint, job_models.EXECUTABLE_WORKFLOW_VERSION
        ),
    )
    await jobs.ResearchJobRepository(db).create(job)
    await allowances.charge(user.id, job.id)
    return job


async def _upload_documents(
    job: job_models.ResearchJob,
    documents: list[UploadedDocument],
    storage: object_storage.ObjectStorage,
) -> None:
    for document in documents:
        path = f"{job.user_id}/{job.ticker}/{job.id}/uploads/{document.filename}"
        await storage.write(key=path, content=document.content)


@asynccontextmanager
async def _account_transaction(
    db: AsyncSession, user: account_models.UserTable
) -> AsyncIterator[crud_allowances.ResearchAllowanceRepository]:
    """Lock the account, commit on success, and roll back on any error."""
    try:
        allowances = crud_allowances.ResearchAllowanceRepository(db)
        await allowances.lock_account(user.id)
        yield allowances
        await db.commit()
    except Exception:
        await db.rollback()
        raise


def _check_raw_configuration_size(
    configuration: str, limits: admission.TrialWorkloadLimits
) -> None:
    """Bound the uploaded configuration bytes before they are parsed.

    admit_trial_configuration separately bounds the re-serialised configuration.
    """
    if len(configuration.encode("utf-8")) > limits.max_configuration_bytes:
        raise admission.TrialWorkloadViolation(
            "Configuration payload exceeds the trial limit"
        )


async def _build_custom_research(
    custom_research: str,
    request: _SubmissionRequest,
    limits: admission.TrialWorkloadLimits,
) -> retrieval_configuration.SecRetrievalConfiguration:
    """Build a configuration from the custom research form over the baseline."""
    if (
        request.configuration is not None
        or request.prompt is not None
        or request.has_documents
    ):
        raise admission.TrialWorkloadViolation(
            "Custom research supports questions and filing counts only"
        )
    baseline = await asyncio.to_thread(admission.load_trial_baseline)
    return admission.build_custom_configuration(
        admission.CustomResearchInput.model_validate_json(custom_research),
        baseline=baseline,
        limits=limits,
    )


async def _load_configuration(
    configuration: str | None,
) -> retrieval_configuration.SecRetrievalConfiguration:
    """Load private YAML text, or the champion configuration."""
    if configuration is None:
        return await asyncio.to_thread(
            retrieval_configuration.load_retrieval_configuration,
            retrieval_configuration.CHAMPION_CONFIGURATION_PATH,
        )
    return await asyncio.to_thread(
        retrieval_configuration.load_retrieval_configuration_text, configuration
    )


@contextmanager
def _private_configuration_errors(supplies_configuration: bool) -> Iterator[None]:
    """Report client configuration failures as InvalidPrivateConfiguration.

    Trial violations always become client errors. StaleResearchBaseline, and any
    failure of the champion configuration, propagate unchanged.
    """
    try:
        yield
    except admission.StaleResearchBaseline:
        raise
    except admission.TrialWorkloadViolation as error:
        raise InvalidPrivateConfiguration(str(error)) from error
    except (OSError, ValueError, yaml.YAMLError) as error:
        if not supplies_configuration:
            raise
        raise InvalidPrivateConfiguration(_configuration_error_detail(error)) from error


def _configuration_error_detail(error: OSError | ValueError | yaml.YAMLError) -> str:
    """Describe a private configuration failure as the client-facing detail."""
    if isinstance(error, ValidationError):
        return dotted_validation_errors(error)
    if isinstance(error, OSError):
        return "Configuration or referenced Question Set cannot be read"
    if isinstance(error, yaml.YAMLError):
        detail = (
            "Invalid YAML; use one document with unique mapping keys and no aliases"
        )
        if isinstance(error, yaml.MarkedYAMLError) and error.problem_mark:
            mark = error.problem_mark
            detail += f" (line {mark.line + 1}, column {mark.column + 1})"
        return detail
    return str(error)


def _submission_fingerprint(
    ticker: str,
    prompt: str | None,
    documents: list[UploadedDocument] | None,
    configuration: str | None,
    custom_research: str | None = None,
) -> dict[str, object]:
    """Hash request content before taking the account lock."""
    payload: dict[str, object] = {
        "ticker": ticker.upper(),
        "prompt": prompt,
        "documents": [
            {
                "filename": document.filename,
                "sha256": hashlib.sha256(document.content).hexdigest(),
            }
            for document in documents or []
        ],
        "configuration": hashlib.sha256(configuration.encode("utf-8")).hexdigest()
        if configuration is not None
        else None,
    }
    if custom_research is not None:
        payload["custom_research"] = hashlib.sha256(
            custom_research.encode("utf-8")
        ).hexdigest()
    return payload


def _submission_digest(fingerprint: dict[str, object], workflow_version: str) -> str:
    """Bind request content to a workflow using the original persisted format."""
    payload = {**fingerprint, "workflow_version": workflow_version}
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


async def _reserve_memo_resume(
    db: AsyncSession, research_job_id: uuid.UUID, user_id: uuid.UUID
) -> uuid.UUID | None:
    """Commit a new resume token, or return None when one is already queued."""
    # Held until commit, so a release pause waits for this reservation.
    await submission_control.ResearchSubmissionControlRepository(db).require_open()
    token = await memo_interruptions.MemoInterruptionRepository(db).reserve(
        research_job_id, user_id
    )
    await db.commit()
    return token


async def _clear_failed_memo_resume(
    db: AsyncSession, research_job_id: uuid.UUID, token: uuid.UUID
) -> None:
    """Return the reserved memo to its interrupted state, logging any failure."""
    try:
        await memo_interruptions.MemoInterruptionRepository(db).clear_dispatch(
            research_job_id,
            token,
            memo_interruptions.InterruptionReason.DISPATCH_FAILED,
        )
        await db.commit()
    except Exception:
        logger.exception(
            "Memo recovery reservation could not be cleared for ResearchJob %s",
            research_job_id,
        )
