"""Integration tests for durable SEC Filing Processing Job bookkeeping."""

import uuid

import httpx
import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.external_apis.adapters.sec_edgar.acquisition import (
    FilingDocumentIdentity,
    FilingMetadata,
    SelectedFilingDocument,
)
from app.services.documents.regulatory_filings.policies import (
    CURRENT_SEC_PARSER_RELEASE,
    resolve_embedding_policy,
)
from database.crud.documents.sec_filing_processing_jobs import (
    SecFilingProcessingJobRepository,
)
from database.documents.models import (
    SecFilingProcessingJob,
    SecFilingProcessingJobDocument,
    SecFilingProcessingJobStatus,
)
from database.accounts.models import UserTable


CHUNKING_POLICY = CURRENT_SEC_PARSER_RELEASE.policy
LEGACY_EMBEDDING_POLICY = resolve_embedding_policy(
    policy_id="sentence_transformers", version="v1"
)


async def _pending_job(
    session: AsyncSession, repository: SecFilingProcessingJobRepository
) -> SecFilingProcessingJob:
    user = UserTable(
        username=f"sec-job-{uuid.uuid4().hex[:8]}",
        email=f"sec-job-{uuid.uuid4().hex[:8]}@example.com",
        hashed_password="test-password-hash",
    )
    session.add(user)
    await session.flush()
    return await repository.create_pending_job(
        "AAPL",
        filing_selection_policy={"forms": ["10-K"]},
        chunking_policy=CHUNKING_POLICY,
        embedding_policy=LEGACY_EMBEDDING_POLICY,
        owner_user_id=user.id,
    )


async def test_selected_set_survives_failure_before_document_ingestion(
    get_session: AsyncSession,
) -> None:
    repository = SecFilingProcessingJobRepository(get_session)
    job = await _pending_job(get_session, repository)
    await repository.claim_pending_job(job.id)
    selection = SelectedFilingDocument(
        identity=FilingDocumentIdentity(
            "0000320193", "0000320193-24-000001", "aapl-2024.htm"
        ),
        filing_metadata=FilingMetadata("10-K", "2024-11-01"),
    )

    await repository.record_selected(job.id, [selection])
    failed = await repository.fail(job.id, "SEC download failed")
    rows = list(
        (
            await get_session.execute(
                select(SecFilingProcessingJobDocument).where(
                    SecFilingProcessingJobDocument.processing_job_id == job.id
                )
            )
        ).scalars()
    )

    assert failed.status is SecFilingProcessingJobStatus.FAILED
    assert failed.selected_document_count == 1
    assert failed.failure_detail == "SEC download failed"
    assert [(row.document_name, row.filing_document_id) for row in rows] == [
        ("aapl-2024.htm", None)
    ]


async def test_unavailable_filing_leaves_the_selected_set_and_is_recorded_on_the_job(
    get_session: AsyncSession,
) -> None:
    repository = SecFilingProcessingJobRepository(get_session)
    job = await _pending_job(get_session, repository)
    await repository.claim_pending_job(job.id)
    kept, unavailable = (
        SelectedFilingDocument(
            identity=FilingDocumentIdentity("0001063761", accession, name),
            filing_metadata=FilingMetadata(form, "2026-02-12"),
        )
        for accession, name, form in (
            ("0001104659-26-019419", "spg-20251231x10k.htm", "10-K"),
            ("0001104659-26-010999", "tm265229d2_8k.htm", "8-K"),
        )
    )
    await repository.record_selected(job.id, [kept, unavailable])

    await repository.exclude_unavailable(job.id, [(unavailable, "HTTP 502")])
    rows = list(
        (
            await get_session.execute(
                select(SecFilingProcessingJobDocument.document_name).where(
                    SecFilingProcessingJobDocument.processing_job_id == job.id
                )
            )
        ).scalars()
    )

    assert rows == ["spg-20251231x10k.htm"]
    assert job.selected_document_count == 1
    assert job.unavailable_filings == [
        {
            "cik": "0001063761",
            "accession_number": "0001104659-26-010999",
            "document_name": "tm265229d2_8k.htm",
            "form_type": "8-K",
            "reason": "HTTP 502",
        }
    ]


async def test_duplicate_task_delivery_claims_one_pending_job_only_once(
    get_session: AsyncSession,
) -> None:
    """A Taskiq redelivery cannot start a second execution of the same job."""

    repository = SecFilingProcessingJobRepository(get_session)
    job = await _pending_job(get_session, repository)

    current_parser = CURRENT_SEC_PARSER_RELEASE.parser_id
    assert (
        job.required_parser_version == current_parser
        and job.worker_parser_version is None
    )
    with pytest.raises(IntegrityError, match="ck_sec_processing_job_parser_claim"):
        async with get_session.begin_nested():
            await get_session.execute(
                text(
                    "UPDATE sec_filing_processing_jobs SET status='running' WHERE id=:id"
                ),
                {"id": job.id},
            )
    first_delivery = await repository.claim_pending_job(job.id)
    duplicate_delivery = await repository.claim_pending_job(job.id)

    assert first_delivery is not None
    assert first_delivery.status is SecFilingProcessingJobStatus.RUNNING
    assert first_delivery.worker_parser_version == current_parser
    assert duplicate_delivery is None


async def test_delivery_of_a_job_pinned_to_a_retired_parser_fails_it_without_claiming(
    get_session: AsyncSession,
) -> None:
    repository = SecFilingProcessingJobRepository(get_session)
    job = await _pending_job(get_session, repository)
    job.required_parser_version = "linked-quarterly/v26"

    claimed = await repository.claim_pending_job(job.id)

    assert claimed is None
    assert job.status is SecFilingProcessingJobStatus.FAILED
    assert job.worker_parser_version is None
    assert job.failure_detail == (
        "SEC parser linked-quarterly/v26 is retired; submit a new job"
    )


async def test_pending_job_records_a_dispatch_failure_without_nul_characters(
    get_session: AsyncSession,
) -> None:
    """A queue outage leaves a queryable terminal outcome rather than a pending job."""

    repository = SecFilingProcessingJobRepository(get_session)
    job = await _pending_job(get_session, repository)

    failed = await repository.fail(job.id, "Task dispatch failed: \x00OSError")

    assert failed.status is SecFilingProcessingJobStatus.FAILED
    assert failed.failure_detail == "Task dispatch failed: OSError"


async def test_failure_detail_from_a_provider_http_error_omits_the_api_key(
    get_session: AsyncSession,
) -> None:
    repository = SecFilingProcessingJobRepository(get_session)
    job = await _pending_job(get_session, repository)
    request = httpx.Request(
        "GET", "https://provider.example/filings?symbol=AAPL&apikey=SECRET"
    )
    with pytest.raises(httpx.HTTPStatusError) as raised:
        httpx.Response(403, request=request).raise_for_status()

    failed = await repository.fail(job.id, f"HTTPStatusError: {raised.value}")

    assert "SECRET" not in failed.failure_detail
    assert "filings?symbol=AAPL&apikey=[REDACTED]'" in failed.failure_detail
