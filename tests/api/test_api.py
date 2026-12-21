import pytest
import uuid
import yaml
from dataclasses import replace
from hashlib import sha256
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from fastapi import FastAPI
from httpx import AsyncClient, ASGITransport
from taskiq.exceptions import TaskiqResultTimeoutError
from database.accounts.models import UserTable
from database.research_jobs.models import (
    ResearchJob,
    Status,
    UserRunQuota,
)
from database.documents.models import (
    SecFilingDocument,
    SecFilingProcessingJob,
    SecFilingProcessingJobStatus,
)
from app.services.research_jobs.research_memo.configuration_defaults import (
    initial_filings_only_configuration,
)
from app.api.endpoints.research_jobs import router
from app.api.endpoints.sec import router as sec_router
from app.api.auth import get_current_user
from app.api.dependencies import get_object_storage
from app.services.research_jobs.sec_evidence.retrieval_configuration import (
    load_retrieval_configuration,
)
from app.services.research_jobs.question_assessment.contracts import CitedPassage
from app.services.research_jobs.question_assessment.inputs import (
    ResearchJobContext,
    SelectedEvidenceSource,
)
from app.services.research_jobs.research_memo.output import ResearchMemoOutput
from app.services.research_jobs.research_memo.inputs import (
    MemoQuestionAssessment,
    ResearchMemoInput,
)
from app.services.research_jobs.research_memo.runs import (
    ResearchMemoFailure,
    SavedResearchMemoRun,
)
from app.external_apis.adapters.object_storage import ObjectStorage
from database.crud.research_memo.research_memos import ResearchMemoRepository
from database.crud.research_jobs.jobs import ResearchJobRepository
from database.crud.documents.sec_retrieval_configurations import (
    SecRetrievalConfigurationRepository,
)
from database.session import get_db


@pytest.fixture
async def mock_user(get_session):
    user = UserTable(
        id=uuid.uuid4(),
        username="test_user",
        email="test@example.com",
        hashed_password="test-password-hash",
        is_trial=False,
    )
    get_session.add(user)
    await get_session.flush()
    get_session.add(UserRunQuota(user_id=user.id, run_limit=100))
    await get_session.flush()
    return user


@pytest.fixture
def test_app(mock_user):
    _app = FastAPI()
    _app.include_router(router)
    _app.include_router(sec_router)
    # Mock current user dependency
    _app.dependency_overrides[get_current_user] = lambda: mock_user
    return _app


async def test_analyze_uploads_private_configuration_separately_from_documents(
    test_app, get_session, mock_user
):
    test_app.dependency_overrides[get_db] = lambda: get_session
    storage = AsyncMock(spec=ObjectStorage)
    test_app.dependency_overrides[get_object_storage] = lambda: storage
    payload = load_retrieval_configuration().model_dump(
        mode="json", exclude={"execution_digest"}
    )
    payload["execution_settings"]["evidence_selection"]["k"] = 4
    with patch(
        "app.api.endpoints.research_jobs.run_analysis_task.kiq", new_callable=AsyncMock
    ) as dispatch:
        async with AsyncClient(
            transport=ASGITransport(app=test_app), base_url="http://test"
        ) as client:
            response = await client.post(
                "/analyze",
                data={"ticker": "aapl"},
                files=[
                    (
                        "sec_retrieval_configuration",
                        ("private.yaml", yaml.safe_dump(payload), "application/yaml"),
                    ),
                    ("files", ("research.pdf", b"evidence", "application/pdf")),
                ],
            )
    assert response.status_code == 200
    job_id = uuid.UUID(response.json()["research_job_id"])
    job = await ResearchJobRepository(get_session).get_by_id_private(
        job_id, mock_user.id
    )
    recovered = await SecRetrievalConfigurationRepository(
        get_session
    ).get_for_research_job(job.sec_retrieval_configuration_id, job_id, mock_user.id)
    assert recovered.scope == "user_private"
    assert recovered.configuration.execution_settings.evidence_selection.k == 4
    assert job.doc_upload is True
    storage.write.assert_awaited_once_with(
        key=f"{mock_user.id}/AAPL/{job_id}/uploads/research.pdf", content=b"evidence"
    )
    dispatch.assert_awaited_once_with(job_id)


@pytest.mark.parametrize(
    "invalid, message",
    [
        ("yaml", "YAML"),
        ("encoding", "UTF-8"),
        ("reference", "inline Question Set"),
        ("owner", "Extra inputs"),
    ],
)
async def test_analyze_invalid_private_yaml_creates_no_job_or_external_work(
    test_app, get_session, mock_user, invalid, message
):
    test_app.dependency_overrides[get_db] = lambda: get_session
    storage = AsyncMock(spec=ObjectStorage)
    test_app.dependency_overrides[get_object_storage] = lambda: storage
    payload = load_retrieval_configuration().model_dump(mode="json")
    if invalid == "yaml":
        content = b"configuration_id: ["
    elif invalid == "encoding":
        content = b"\xff"
    else:
        if invalid == "reference":
            payload["execution_settings"]["question_set"] = {"path": "/etc/passwd"}
        else:
            payload[invalid] = "untrusted"
        content = yaml.safe_dump(payload).encode()
    with patch(
        "app.api.endpoints.research_jobs.run_analysis_task.kiq", new_callable=AsyncMock
    ) as dispatch:
        async with AsyncClient(
            transport=ASGITransport(app=test_app), base_url="http://test"
        ) as client:
            response = await client.post(
                "/analyze",
                data={"ticker": "aapl"},
                files=[
                    (
                        "sec_retrieval_configuration",
                        ("private.yaml", content, "application/yaml"),
                    ),
                    ("files", ("research.pdf", b"evidence", "application/pdf")),
                ],
            )
    assert response.status_code == 422
    assert message in response.json()["detail"]
    if invalid == "yaml":
        assert "configuration_id" not in response.json()["detail"]
        assert "line 1" in response.json()["detail"]
    assert await ResearchJobRepository(get_session).get_by_user(mock_user.id) == []
    dispatch.assert_not_awaited()
    storage.write.assert_not_awaited()


async def test_analyze_private_identity_conflict_returns_client_error(
    test_app, get_session, mock_user
):
    test_app.dependency_overrides[get_db] = lambda: get_session
    storage = AsyncMock(spec=ObjectStorage)
    test_app.dependency_overrides[get_object_storage] = lambda: storage
    payload = load_retrieval_configuration().model_dump(
        mode="json", exclude={"execution_digest"}
    )
    with patch(
        "app.api.endpoints.research_jobs.run_analysis_task.kiq", new_callable=AsyncMock
    ) as dispatch:
        async with AsyncClient(
            transport=ASGITransport(app=test_app), base_url="http://test"
        ) as client:
            first = await client.post(
                "/analyze",
                data={"ticker": "aapl"},
                files={
                    "sec_retrieval_configuration": (
                        "private.yaml",
                        yaml.safe_dump(payload),
                    )
                },
            )
            assert first.status_code == 200
            payload["execution_settings"]["evidence_selection"]["k"] = 4
            conflict = await client.post(
                "/analyze",
                data={"ticker": "aapl"},
                files={
                    "sec_retrieval_configuration": (
                        "private.yaml",
                        yaml.safe_dump(payload),
                    )
                },
            )
    assert conflict.status_code == 422
    assert "conflicting execution settings" in conflict.json()["detail"]
    dispatch.assert_awaited_once_with(uuid.UUID(first.json()["research_job_id"]))
    storage.write.assert_not_awaited()


@pytest.mark.asyncio
async def test_submit_sec_filing_processing_job_persists_then_dispatches(
    test_app, get_session, mock_user, tmp_path, monkeypatch
):
    """An accepted SEC request has a durable, user-owned identity immediately.

    Non-default policies prove the job pins the loaded configuration, which the
    dispatch removes before the task could reread it.
    """
    test_app.dependency_overrides[get_db] = lambda: get_session
    path = tmp_path / "champion.yaml"
    payload = load_retrieval_configuration().model_dump(
        mode="json", exclude={"execution_digest"}
    )
    payload["execution_settings"]["chunking_policy"].update(
        version="private-v1", max_tokens=300, overlap_tokens=20
    )
    payload["execution_settings"]["embedding_policy"].update(
        version="private-v1", batch_size=16
    )
    path.write_text(yaml.safe_dump(payload))
    configuration = load_retrieval_configuration(path)
    monkeypatch.setattr(
        "app.api.endpoints.sec.load_retrieval_configuration",
        lambda: load_retrieval_configuration(path),
    )

    async def dispatch(job_id):
        job = await get_session.get(SecFilingProcessingJob, job_id)
        assert (
            job.chunking_policy
            == configuration.execution_settings.chunking_policy.model_dump(mode="json")
        )
        assert (
            job.embedding_policy
            == configuration.execution_settings.embedding_policy.model_dump(mode="json")
        )
        path.unlink()

    with patch(
        "app.api.endpoints.sec.run_sec_filing_processing_task.kiq",
        new_callable=AsyncMock,
        side_effect=dispatch,
    ) as mock_kiq:
        async with AsyncClient(
            transport=ASGITransport(app=test_app), base_url="http://test"
        ) as client:
            response = await client.post(
                "/sec-filing-processing-jobs", json={"ticker": " aapl "}
            )

    assert response.status_code == 202
    body = response.json()
    assert body["ticker"] == "AAPL"
    assert body["status"] == "pending"
    job = await get_session.get(SecFilingProcessingJob, body["job_id"])
    assert job is not None
    assert job.user_id == mock_user.id
    assert job.status is SecFilingProcessingJobStatus.PENDING
    assert (
        job.chunking_policy
        == configuration.execution_settings.chunking_policy.model_dump(mode="json")
    )
    assert (
        job.embedding_policy
        == configuration.execution_settings.embedding_policy.model_dump(mode="json")
    )
    mock_kiq.assert_awaited_once_with(job.id)


@pytest.mark.asyncio
async def test_sec_filing_processing_status_is_private_and_database_backed(
    test_app, get_session, mock_user
):
    """A user's result remains readable after task-result expiry, but not by others."""
    test_app.dependency_overrides[get_db] = lambda: get_session
    job = SecFilingProcessingJob(
        ticker="AAPL",
        user_id=mock_user.id,
        filing_selection_policy={"forms": ["10-K"]},
        chunking_policy={"policy_id": "document", "version": "1"},
        embedding_policy={"policy_id": "embedding", "version": "1"},
        status=SecFilingProcessingJobStatus.FAILED,
        selected_document_count=3,
        processed_document_count=1,
        chunk_count=11,
        embedding_count=7,
        failure_detail="RuntimeError: SEC unavailable",
    )
    other_user = UserTable(
        username=f"other-{uuid.uuid4().hex[:8]}",
        email=f"other-{uuid.uuid4().hex[:8]}@example.com",
        hashed_password="test-password-hash",
    )
    get_session.add_all([job, other_user])
    await get_session.flush()

    async with AsyncClient(
        transport=ASGITransport(app=test_app), base_url="http://test"
    ) as client:
        response = await client.get(f"/sec-filing-processing-jobs/{job.id}")

    assert response.status_code == 200
    assert response.json() == {
        "job_id": str(job.id),
        "ticker": "AAPL",
        "status": "failed",
        "selected_document_count": 3,
        "processed_document_count": 1,
        "chunk_count": 11,
        "embedding_count": 7,
        "failure_detail": "RuntimeError: SEC unavailable",
        "parse_reviews": [],
    }

    test_app.dependency_overrides[get_current_user] = lambda: other_user
    async with AsyncClient(
        transport=ASGITransport(app=test_app), base_url="http://test"
    ) as client:
        forbidden_response = await client.get(f"/sec-filing-processing-jobs/{job.id}")

    assert forbidden_response.status_code == 404


@pytest.mark.asyncio
async def test_list_research_jobs_returns_only_the_users_jobs(
    test_app,
    get_session,
    mock_user,
):
    test_app.dependency_overrides[get_db] = lambda: get_session
    other_user = UserTable(
        username=f"other-{uuid.uuid4().hex[:8]}",
        email=f"other-{uuid.uuid4().hex[:8]}@example.com",
        hashed_password="test-password-hash",
    )
    get_session.add(other_user)
    await get_session.flush()
    older_update = datetime.now(timezone.utc) - timedelta(hours=1)
    newer_update = datetime.now(timezone.utc)
    own_older_job = ResearchJob(
        user_id=mock_user.id,
        ticker="AAPL",
        status=Status.COMPLETED,
        last_updated=older_update,
    )
    own_newer_job = ResearchJob(
        user_id=mock_user.id,
        ticker="MSFT",
        status=Status.RUNNING,
        last_updated=newer_update,
    )
    other_job = ResearchJob(
        user_id=other_user.id,
        ticker="NVDA",
        status=Status.COMPLETED,
    )
    get_session.add_all([own_older_job, own_newer_job, other_job])
    await get_session.flush()

    async with AsyncClient(
        transport=ASGITransport(app=test_app),
        base_url="http://test",
    ) as client:
        response = await client.get("/research-jobs")

    assert response.status_code == 200
    assert response.json() == [
        {
            "research_job_id": str(own_newer_job.id),
            "ticker": "MSFT",
            "status": "running",
            "last_updated": newer_update.isoformat().replace("+00:00", "Z"),
            "custom_configuration": False,
        },
        {
            "research_job_id": str(own_older_job.id),
            "ticker": "AAPL",
            "status": "completed",
            "last_updated": older_update.isoformat().replace("+00:00", "Z"),
            "custom_configuration": False,
        },
    ]


@pytest.mark.asyncio
async def test_result_reads_do_not_reveal_missing_or_cross_user_jobs(
    test_app,
    get_session,
    mock_user,
):
    test_app.dependency_overrides[get_db] = lambda: get_session
    other_user = UserTable(
        username=f"isolated-{uuid.uuid4().hex[:8]}",
        email=f"isolated-{uuid.uuid4().hex[:8]}@example.com",
        hashed_password="test-password-hash",
    )
    get_session.add(other_user)
    await get_session.flush()
    other_job = ResearchJob(
        user_id=other_user.id,
        ticker="NVDA",
        status=Status.COMPLETED,
    )
    get_session.add(other_job)
    await get_session.flush()
    missing_job_id = uuid.uuid4()

    async with AsyncClient(
        transport=ASGITransport(app=test_app),
        base_url="http://test",
    ) as client:
        responses = [
            await client.get(f"/research-jobs/{job_id}/memo")
            for job_id in (other_job.id, missing_job_id)
        ]

    assert [response.status_code for response in responses] == [404] * 2
    assert [response.json() for response in responses] == [
        {"detail": "Research job result not found"}
    ] * 2


@pytest.mark.asyncio
async def test_analyze_stock_unauthorized(test_app):
    """Verify that a protected endpoint rejects a missing Bearer token."""
    # Remove the dependency override to test the real JWT dependency.
    test_app.dependency_overrides = {}

    async with AsyncClient(
        transport=ASGITransport(app=test_app), base_url="http://test"
    ) as ac:
        response = await ac.post("/analyze", data={"ticker": "AAPL"})
        assert response.status_code == 401
        assert response.headers["www-authenticate"] == "Bearer"


@pytest.fixture
async def saved_memo(get_session, mock_user, sec_retrieval_configuration):
    job = ResearchJob(user_id=mock_user.id, ticker="AAPL", status=Status.RUNNING)
    get_session.add(job)
    await get_session.flush()
    context = ResearchJobContext(
        research_job_id=job.id,
        owner_user_id=mock_user.id,
        ticker=job.ticker,
        packet_id=uuid.uuid4(),
        assessment_batch_id=uuid.uuid4(),
    )
    content = "USD millions. Revenue grew 20%; excludes acquisitions."
    excerpt = "Revenue grew 20%"
    source = SelectedEvidenceSource(
        chunk_id="revenue-chunk",
        operation_id=uuid.uuid4(),
        content=content,
        chunk_content_sha256=sha256(content.encode()).hexdigest(),
        document_id=1,
        document_sha256="a" * 64,
        source_url="https://www.sec.gov/source.htm",
        cik="0000320193",
        accession_number="0000320193-25-000001",
        document_name="source.htm",
        form_type="10-K",
        filing_date="2025-02-01",
        reporting_period="2024-12-31",
        filing_section="business",
        section_path="item_1",
        section_heading="Business",
        source_anchor="item-1",
        part=None,
        item="1",
        document_pages=(12,),
        start_offset=0,
        end_offset=len(content),
        chunk_index=0,
        chunking_policy=sec_retrieval_configuration.execution_settings.chunking_policy,
    )
    passage = CitedPassage(
        passage_id=uuid.uuid4(),
        assessment_id=uuid.uuid4(),
        packet_id=context.packet_id,
        evidence_ref="E1",
        exact_excerpt=excerpt,
        start_offset=content.index(excerpt),
        end_offset=content.index(excerpt) + len(excerpt),
        source=source,
    )
    inputs = ResearchMemoInput(
        assessment_set_id=uuid.uuid4(),
        context=context,
        question_set_digest="b" * 64,
        configuration_digest="c" * 64,
        assessments=(
            MemoQuestionAssessment(
                assessment_id=passage.assessment_id,
                question=sec_retrieval_configuration.execution_settings.question_set.questions[
                    0
                ],
                status="partial",
                answer="Revenue grew 20%.",
                assessment_rationale="Growth was disclosed.",
                findings=(
                    {
                        "finding_id": uuid.uuid4(),
                        "assessment_id": passage.assessment_id,
                        "statement": "Revenue grew 20%.",
                        "passage_ids": (passage.passage_id,),
                    },
                ),
                conflicts=(),
                missing_information=("Growth drivers are unclear.",),
                limitations=(),
                passage_ids=(passage.passage_id,),
            ),
        ),
        passages=(passage,),
    )
    marker = f"[[passage:{passage.passage_id}]]"
    output = ResearchMemoOutput(
        research_memo=f"## Business\nRevenue grew 20%. {marker}\n\nDrivers remain unclear.",
        assumptions=[
            {
                "premise": "Growth persists.",
                "basis": f"Reported growth {marker}",
                "uncertainty": "Limited history.",
                "implications": "Durability remains uncertain.",
            }
        ],
        ranked_research_backlog=[
            {
                "question": "What drove growth?",
                "impact": "high",
                "uncertainty": "medium",
                "rationale": "Understand durability.",
                "evidence_needed": "Segment growth.",
                "possible_implications": "May change the business outlook.",
            }
        ],
    )
    return job, SavedResearchMemoRun(
        id=uuid.uuid4(),
        inputs=inputs,
        input_digest=inputs.content_digest,
        configuration=initial_filings_only_configuration(),
        status="completed",
        created_at=datetime(2026, 10, 12, 10, tzinfo=timezone.utc),
        completed_at=datetime(2026, 10, 12, 10, 1, tzinfo=timezone.utc),
        output=output,
        cited_passages=(passage,),
        failure=None,
    )


@pytest.mark.parametrize(
    "job_status", [Status.RUNNING, Status.COMPLETED, Status.FAILED]
)
async def test_memo_read_returns_exact_saved_content_independently_of_job_status(
    test_app, get_session, saved_memo, job_status
):
    job, saved = saved_memo
    job.status = job_status
    await get_session.flush()
    test_app.dependency_overrides[get_db] = lambda: get_session
    with patch.object(
        ResearchMemoRepository, "get_for_research_job", return_value=saved
    ):
        async with AsyncClient(
            transport=ASGITransport(app=test_app), base_url="http://test"
        ) as client:
            response = await client.get(f"/research-jobs/{job.id}/memo")
    assert response.status_code == 200
    assert response.json() == {
        "memo_id": str(saved.id),
        "research_job_id": str(job.id),
        "ticker": "AAPL",
        "assessment_set_id": str(saved.inputs.assessment_set_id),
        "assessment_batch_id": str(saved.inputs.context.assessment_batch_id),
        **saved.output.model_dump(mode="json"),
        "cited_passages": [saved.cited_passages[0].model_dump(mode="json")],
        "created_at": "2026-10-12T10:00:00Z",
        "completed_at": "2026-10-12T10:01:00Z",
    }


@pytest.mark.parametrize(
    ("citation_reader", "route"),
    [
        ("read_published_memo_citation", "memo/citations"),
        ("read_question_passage", "questions/citations"),
    ],
)
async def test_owned_citation_returns_tables_from_saved_filing(
    test_app, get_session, saved_memo, citation_reader, route
):
    job, saved = saved_memo
    (passage,) = saved.cited_passages
    html = (
        b"<h2>Item 1. Business</h2><table>"
        b"<tr><th>Category</th><th>2026</th></tr>"
        b"<tr><td>Revenue</td><td>20</td></tr></table>"
    )
    content = "Category | 2026 | Revenue | 20"
    document = SecFilingDocument(
        object_key="saved/filing.htm",
        object_uri="s3://test/saved/filing.htm",
        content_sha256=sha256(html).hexdigest(),
        content_length=len(html),
        source_url=passage.source.source_url,
        downloaded_at=datetime(2026, 2, 1, tzinfo=timezone.utc),
        cik=passage.source.cik,
        accession_number=passage.source.accession_number,
        document_name=passage.source.document_name,
        form_type="10-K",
        filing_date=date(2026, 2, 1),
        submission_metadata={},
    )
    get_session.add(document)
    await get_session.flush()
    source = passage.source.model_copy(
        update={
            "content": content,
            "chunk_content_sha256": sha256(content.encode()).hexdigest(),
            "document_id": document.id,
            "document_sha256": document.content_sha256,
            "end_offset": len(content),
        }
    )
    citation = passage.model_copy(
        update={
            "source": source,
            "exact_excerpt": "Revenue | 20",
            "start_offset": content.index("Revenue"),
            "end_offset": len(content),
        }
    )
    test_app.dependency_overrides[get_db] = lambda: get_session
    storage = AsyncMock(spec=ObjectStorage)
    storage.read.return_value = html
    test_app.dependency_overrides[get_object_storage] = lambda: storage

    with patch(
        f"app.services.research_jobs.reports.{citation_reader}",
        side_effect=[citation, None],
    ):
        async with AsyncClient(
            transport=ASGITransport(app=test_app), base_url="http://test"
        ) as client:
            url = f"/research-jobs/{job.id}/{route}/{citation.passage_id}/tables"
            response = await client.get(url)
            denied = await client.get(url)

    assert response.status_code == 200
    assert denied.status_code == 404
    (table,) = response.json()
    assert table["header_rows"] == 1
    assert [[cell["text"] for cell in row] for row in table["rows"]] == [
        ["Category", "2026"],
        ["Revenue", "20"],
    ]
    storage.read.assert_awaited_once_with(document.object_key)


async def test_memo_citation_table_read_requires_a_published_citation(
    test_app, get_session, saved_memo
):
    job, _ = saved_memo
    test_app.dependency_overrides[get_db] = lambda: get_session
    storage = AsyncMock(spec=ObjectStorage)
    test_app.dependency_overrides[get_object_storage] = lambda: storage

    async with AsyncClient(
        transport=ASGITransport(app=test_app), base_url="http://test"
    ) as client:
        response = await client.get(
            f"/research-jobs/{job.id}/memo/citations/{uuid.uuid4()}/tables"
        )

    assert response.status_code == 404
    storage.read.assert_not_awaited()


@pytest.mark.parametrize("memo_status", ["pending", "failed"])
async def test_owned_job_without_successful_memo_returns_not_found(
    test_app, get_session, saved_memo, memo_status
):
    job, saved = saved_memo
    failure = (
        ResearchMemoFailure(
            failure_type="provider_failure",
            error_type="ProviderError",
            message="Internal provider diagnostics must stay private.",
            occurred_at=saved.created_at,
        )
        if memo_status == "failed"
        else None
    )
    saved = replace(
        saved, status=memo_status, output=None, cited_passages=(), failure=failure
    )
    test_app.dependency_overrides[get_db] = lambda: get_session
    with patch.object(
        ResearchMemoRepository, "get_for_research_job", return_value=saved
    ):
        async with AsyncClient(
            transport=ASGITransport(app=test_app), base_url="http://test"
        ) as client:
            response = await client.get(f"/research-jobs/{job.id}/memo")
    assert response.status_code == 404
    assert response.json() == {"detail": "Research job result not found"}


async def test_owned_job_without_selected_memo_returns_not_found(
    test_app, get_session, saved_memo
):
    job, _ = saved_memo
    test_app.dependency_overrides[get_db] = lambda: get_session
    async with AsyncClient(
        transport=ASGITransport(app=test_app), base_url="http://test"
    ) as client:
        response = await client.get(f"/research-jobs/{job.id}/memo")
    assert response.status_code == 404
    assert response.json() == {"detail": "Research job result not found"}


@pytest.mark.parametrize(
    "resource",
    [
        "memo",
        "questions",
        "questions/citations/{passage}",
        "questions/citations/{passage}/tables",
    ],
)
async def test_completed_job_reads_require_authentication(resource):
    app = FastAPI()
    app.include_router(router)
    path = resource.format(passage=uuid.uuid4())
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(f"/research-jobs/{uuid.uuid4()}/{path}")
    assert response.status_code == 401


async def test_allowance_api_recovers_failed_acceptance_and_owns_submission_lookup(
    test_app,
    get_session,
    mock_user,
):
    test_app.dependency_overrides[get_db] = lambda: get_session
    storage = AsyncMock(spec=ObjectStorage)
    test_app.dependency_overrides[get_object_storage] = lambda: storage
    identity = uuid.uuid4()
    headers = {"Idempotency-Key": str(identity)}
    with patch(
        "app.api.endpoints.research_jobs.run_analysis_task.kiq", new_callable=AsyncMock
    ) as dispatch:
        dispatch.side_effect = OSError("queue unavailable")
        async with AsyncClient(
            transport=ASGITransport(app=test_app), base_url="http://test"
        ) as client:
            accepted = await client.post(
                "/analyze?wait=true", data={"ticker": "aapl"}, headers=headers
            )
            assert accepted.status_code == 200
            body = accepted.json()
            assert body["accepted"] is True and body["status"] == "failed"
            assert body["submission_id"] == str(identity)
            assert "queue unavailable" not in accepted.text
            recovered = await client.get(f"/research-job-submissions/{identity}")
            replay = await client.post(
                "/analyze", data={"ticker": "aapl"}, headers=headers
            )
            assert recovered.json()["research_job_id"] == body["research_job_id"]
            assert replay.json()["research_job_id"] == body["research_job_id"]
            assert replay.json()["replayed"] is True
            assert (await client.get("/research-allowance")).json() == {
                "run_limit": 100,
                "runs_consumed": 1,
                "remaining": 99,
            }
            mismatch = await client.post(
                "/analyze", data={"ticker": "msft"}, headers=headers
            )
            assert mismatch.status_code == 409
            assert mismatch.json() == {
                "detail": "Submission identity was used for different input"
            }
            assert (
                mismatch.headers["Research-Rejection-Reason"]
                == "submission_identity_conflict"
            )
            other = UserTable(
                username="other-allowance",
                email="other-allowance@example.com",
                hashed_password="hash",
            )
            get_session.add(other)
            await get_session.flush()
            test_app.dependency_overrides[get_current_user] = lambda: other
            assert (
                await client.get(f"/research-job-submissions/{identity}")
            ).status_code == 404
            assert (await client.get("/research-allowance")).json()["remaining"] == 0
    dispatch.assert_awaited_once()
    storage.write.assert_not_awaited()


async def test_exhausted_allowance_api_rejects_without_job_or_dispatch(
    test_app,
    get_session,
    mock_user,
):
    test_app.dependency_overrides[get_db] = lambda: get_session
    storage = AsyncMock(spec=ObjectStorage)
    test_app.dependency_overrides[get_object_storage] = lambda: storage
    quota = await get_session.get(UserRunQuota, mock_user.id)
    quota.run_limit = 0
    await get_session.flush()
    with patch(
        "app.api.endpoints.research_jobs.run_analysis_task.kiq", new_callable=AsyncMock
    ) as dispatch:
        async with AsyncClient(
            transport=ASGITransport(app=test_app), base_url="http://test"
        ) as client:
            response = await client.post("/analyze", data={"ticker": "AAPL"})
    assert response.status_code == 403
    assert response.json() == {"detail": "Research allowance exhausted"}
    assert response.headers["Research-Rejection-Reason"] == "allowance_exhausted"
    assert await ResearchJobRepository(get_session).get_by_user(mock_user.id) == []
    dispatch.assert_not_awaited()
    storage.write.assert_not_awaited()


async def test_analyze_without_wait_acknowledges_pending_job_after_one_dispatch(
    test_app,
    get_session,
    mock_user,
):
    test_app.dependency_overrides[get_db] = lambda: get_session
    test_app.dependency_overrides[get_object_storage] = lambda: AsyncMock(
        spec=ObjectStorage
    )
    with patch(
        "app.api.endpoints.research_jobs.run_analysis_task.kiq", new_callable=AsyncMock
    ) as dispatch:
        async with AsyncClient(
            transport=ASGITransport(app=test_app), base_url="http://test"
        ) as client:
            response = await client.post("/analyze", data={"ticker": "aapl"})

    (job,) = await ResearchJobRepository(get_session).get_by_user(mock_user.id)
    assert response.status_code == 200
    assert response.json() == {
        "research_job_id": str(job.id),
        "submission_id": response.json()["submission_id"],
        "ticker": "AAPL",
        "status": "pending",
        "accepted": True,
        "replayed": False,
        "message": "Research job accepted. Check its saved status and memo.",
    }
    dispatch.assert_awaited_once_with(job.id)
    assert job.status == Status.PENDING


async def test_analyze_wait_timeout_reports_running_and_leaves_queued_job_active(
    test_app,
    get_session,
    mock_user,
):
    test_app.dependency_overrides[get_db] = lambda: get_session
    test_app.dependency_overrides[get_object_storage] = lambda: AsyncMock(
        spec=ObjectStorage
    )
    task = SimpleNamespace(wait_result=AsyncMock(side_effect=TaskiqResultTimeoutError))
    with patch(
        "app.api.endpoints.research_jobs.run_analysis_task.kiq",
        new_callable=AsyncMock,
        return_value=task,
    ):
        async with AsyncClient(
            transport=ASGITransport(app=test_app), base_url="http://test"
        ) as client:
            response = await client.post("/analyze?wait=true", data={"ticker": "aapl"})

    (job,) = await ResearchJobRepository(get_session).get_by_user(mock_user.id)
    assert response.status_code == 202
    assert response.json() == {
        "research_job_id": str(job.id),
        "ticker": "AAPL",
        "status": "running",
        "message": "Analysis is taking longer than expected. Please check status later.",
    }
    task.wait_result.assert_awaited_once()
    assert job.status == Status.PENDING
