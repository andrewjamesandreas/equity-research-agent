"""Owned assessment reconstruction reads exact stored selected chunks."""

from datetime import date
from hashlib import sha256
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from database.crud.documents.sec_question_inputs import (
    QuestionAssessmentInputRepository,
)
from database.documents.models import (
    SecFilingProcessingJob,
)


@pytest.mark.parametrize("published_input", ["full", "pinned"], indirect=True)
async def test_owned_packet_reconstructs_same_input_after_recovery(
    published_input, get_session
):
    repository, job, packet, chunk, document = published_input
    first = await repository.get_for_research_job(
        job.id, job.user_id, "revenue", expected_packet_id=packet.id
    )
    sessions = async_sessionmaker(
        bind=get_session.bind,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    async with sessions() as recovery_session:
        second = await QuestionAssessmentInputRepository(
            recovery_session, sessions
        ).get_for_research_job(job.id, job.user_id, "revenue")
    assert first == second
    assert first.context.ticker == "AAPL"
    assert first.context.packet_id == packet.id
    assert first.evidence[0].source.content == "Revenue grew 20%"
    assert first.evidence[0].source.reporting_period == date(2024, 12, 31)
    assert first.permitted_document_ids == (document.id,)


async def test_unowned_job_does_not_expose_question_input(published_input):
    repository, job, *_ = published_input
    with pytest.raises(PermissionError):
        await repository.get_for_research_job(job.id, uuid4(), "revenue")


@pytest.mark.parametrize(
    "change",
    [
        "text",
        "text_and_checksum",
        "offset",
        "document_checksum",
        "policy",
        "source_url",
    ],
)
async def test_reconstruction_rejects_changed_stored_evidence(
    published_input, get_session, change
):
    repository, job, _, chunk, document = published_input
    if change in {"text", "text_and_checksum"}:
        chunk.chunk_content = "Revenue grew 30%"
        if change == "text_and_checksum":
            chunk.chunk_metadata = {
                **chunk.chunk_metadata,
                "chunk_content_sha256": sha256(
                    chunk.chunk_content.encode()
                ).hexdigest(),
            }
    elif change == "offset":
        chunk.start_offset = 6
    elif change == "document_checksum":
        document.content_sha256 = "b" * 64
    elif change == "policy":
        chunk.chunker_policy_version = "changed"
    else:
        document.source_url = "https://www.sec.gov/other.htm"
    await get_session.flush()
    with pytest.raises(ValueError):
        await repository.get_for_research_job(job.id, job.user_id, "revenue")


@pytest.mark.parametrize(
    "metadata, expected",
    [
        ({}, None),
        ({"report_date": ""}, None),
        ({"reportDate": "2024-09-30"}, date(2024, 9, 30)),
    ],
)
async def test_reporting_period_uses_submission_metadata(
    published_input, get_session, metadata, expected
):
    repository, job, _, _, document = published_input
    document.submission_metadata = metadata
    await get_session.flush()
    result = await repository.get_for_research_job(job.id, job.user_id, "revenue")
    assert result.evidence[0].source.reporting_period == expected
    assert result.evidence[0].source.filing_date == date(2025, 2, 1)


@pytest.mark.parametrize("published_input", ["empty"], indirect=True)
async def test_empty_selection_does_not_read_unselected_chunk(
    published_input, get_session
):
    repository, job, _, chunk, _ = published_input
    chunk.chunk_metadata = {}
    await get_session.flush()
    result = await repository.get_for_research_job(job.id, job.user_id, "revenue")
    assert result.evidence == ()
    assert result.question.answer_guidance == "Describe the reporting period."


@pytest.mark.parametrize("change", ["packet", "question", "ticker", "selection"])
async def test_reconstruction_rejects_scope_and_handoff_mismatches(
    published_input, get_session, change
):
    repository, job, _, _, document = published_input
    kwargs = {}
    question_id = "revenue"
    if change == "packet":
        kwargs["expected_packet_id"] = uuid4()
    elif change == "question":
        question_id = "unknown"
    elif change == "ticker":
        job.ticker = "MSFT"
        await get_session.flush()
    else:
        processing = await get_session.get(
            SecFilingProcessingJob, job.sec_filing_processing_job_id
        )
        processing.selected_document_count = 2
        await get_session.flush()
    with pytest.raises(ValueError):
        await repository.get_for_research_job(
            job.id, job.user_id, question_id, **kwargs
        )


@pytest.mark.parametrize(
    "metadata", [["2024-12-31"], {"report_date": True}, {"report_date": "invalid"}]
)
async def test_invalid_reporting_metadata_rejects_reconstruction(
    published_input, get_session, metadata
):
    repository, job, _, _, document = published_input
    document.submission_metadata = metadata
    await get_session.flush()
    with pytest.raises(ValueError):
        await repository.get_for_research_job(job.id, job.user_id, "revenue")
