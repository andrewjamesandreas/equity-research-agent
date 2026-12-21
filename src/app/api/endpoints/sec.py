"""Standalone SEC ingestion and processing endpoints."""

import asyncio
import uuid
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import get_current_user, get_trusted_user
from app.api.dependencies import get_object_storage
from app.api.errors import RequestRejection
from app.external_apis.adapters.sec_edgar.filing_selection_policy import (
    filing_selection_policy,
)
from app.domain.sec_filings import FilingDocumentConflictError
from app.domain.contract_types import Ticker
from app.services.documents.sec_edgar.ingestion import ingest_filings
from app.services.documents.sec_edgar import processing
from app.services.research_jobs.sec_evidence.retrieval_configuration import (
    load_retrieval_configuration,
)
from app.external_apis.adapters.object_storage import ObjectStorage
from app.task_queue.worker import run_sec_filing_processing_task
from database.accounts.models import UserTable
from database.crud.research_jobs.submission_control import ResearchSubmissionsPaused
from database.documents.models import (
    SecFilingProcessingJob,
    SecFilingProcessingJobStatus,
)
from database.session import get_db

router = APIRouter()


class SecFilingProcessingSubmissionSchema(BaseModel):
    """Authenticated request for independently prepared SEC filing evidence."""

    ticker: Ticker


class SecFilingIngestionSubmissionSchema(BaseModel):
    """Request raw SEC primary documents using the default filing scope."""

    ticker: Ticker
    as_of: datetime | None = None


class SecFilingIngestedDocumentSchema(BaseModel):
    cik: str
    accession_number: str
    document_name: str
    content_sha256: str


class SecFilingIngestionSchema(BaseModel):
    ticker: str
    selection_policy: dict[str, Any]
    documents: list[SecFilingIngestedDocumentSchema]


class SecFilingProcessingJobSchema(BaseModel):
    """Durable API view of an independently submitted SEC processing job."""

    job_id: uuid.UUID
    ticker: str
    status: SecFilingProcessingJobStatus
    selected_document_count: int
    processed_document_count: int
    chunk_count: int
    embedding_count: int
    failure_detail: str | None = None
    parse_reviews: list[str] = Field(default_factory=list)


@router.post("/sec-filings/ingest", response_model=SecFilingIngestionSchema)
async def ingest_sec_filings(
    request: SecFilingIngestionSubmissionSchema,
    db: AsyncSession = Depends(get_db),
    user: UserTable = Depends(get_trusted_user),
    storage: ObjectStorage = Depends(get_object_storage),
) -> SecFilingIngestionSchema:
    """Store selected SEC primary documents without creating a processing job."""

    policy = filing_selection_policy.model_copy(update={"as_of": request.as_of})
    try:
        documents = await ingest_filings(
            request.ticker, policy, storage=storage, session=db
        )
    except FilingDocumentConflictError as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except ValueError as error:
        status = 404 if str(error).startswith("Unable to find CIK for ticker") else 502
        raise HTTPException(status_code=status, detail=str(error)) from error
    return SecFilingIngestionSchema(
        ticker=request.ticker,
        selection_policy=policy.model_dump(mode="json"),
        documents=[
            SecFilingIngestedDocumentSchema.model_validate(
                document.model_dump(
                    include={
                        "cik",
                        "accession_number",
                        "document_name",
                        "content_sha256",
                    }
                )
            )
            for document in documents
        ],
    )


@router.post(
    "/sec-filing-processing-jobs",
    status_code=202,
    response_model=SecFilingProcessingJobSchema,
)
async def submit_sec_filing_processing_job(
    request: SecFilingProcessingSubmissionSchema,
    db: AsyncSession = Depends(get_db),
    user: UserTable = Depends(get_trusted_user),
) -> SecFilingProcessingJobSchema:
    """Durably submit one user's independent SEC evidence preparation job."""

    configuration = await asyncio.to_thread(load_retrieval_configuration)
    settings = configuration.execution_settings
    try:
        job = await processing.submit_sec_filing_processing_job(
            run_sec_filing_processing_task.kiq,
            session=db,
            ticker=request.ticker,
            owner_user_id=user.id,
            chunking_policy=settings.chunking_policy,
            embedding_policy=settings.embedding_policy,
        )
    except ResearchSubmissionsPaused as error:
        raise RequestRejection(
            status_code=503,
            detail="SEC filing processing is paused while the service is updated. Try again in a few minutes.",
            reason="submissions_paused",
        ) from error
    except processing.SecFilingProcessingDispatchFailed as error:
        raise HTTPException(
            status_code=500, detail="SEC filing processing job dispatch failed."
        ) from error
    return _sec_filing_processing_job_schema(job)


@router.get(
    "/sec-filing-processing-jobs/{job_id}",
    response_model=SecFilingProcessingJobSchema,
)
async def get_sec_filing_processing_job(
    job_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: UserTable = Depends(get_current_user),
) -> SecFilingProcessingJobSchema:
    """Read durable SEC processing outcome without querying Taskiq state."""

    saved = await processing.read_sec_filing_processing_job(db, job_id, user.id)
    if saved is None:
        raise HTTPException(
            status_code=404, detail="SEC filing processing job not found"
        )
    job, parse_reviews = saved
    return _sec_filing_processing_job_schema(job, parse_reviews)


def _sec_filing_processing_job_schema(
    job: SecFilingProcessingJob,
    parse_reviews: list[str] | None = None,
) -> SecFilingProcessingJobSchema:
    """Project only durable SEC processing outcome fields into the API response."""

    return SecFilingProcessingJobSchema(
        job_id=job.id,
        ticker=job.ticker,
        status=job.status,
        selected_document_count=job.selected_document_count,
        processed_document_count=job.processed_document_count,
        chunk_count=job.chunk_count,
        embedding_count=job.embedding_count,
        failure_detail=job.failure_detail,
        parse_reviews=parse_reviews or [],
    )
