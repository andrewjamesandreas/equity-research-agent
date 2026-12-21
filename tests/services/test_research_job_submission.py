"""Observable outcomes of ResearchJob submission."""

from unittest.mock import AsyncMock
from pathlib import Path
from uuid import uuid4

import pytest
import yaml

# Register the financial-acquisition foreign-key target for isolated module runs.
import database.financial.peer_sets  # noqa: F401
from pydantic import BaseModel, ValidationError

from retrieval_configuration_test_fixtures import build_small_retrieval_configuration
from sqlalchemy import delete, select, text, update
from sqlalchemy.exc import DataError, IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.services.research_jobs.sec_evidence import retrieval_configuration
from app.services.documents.regulatory_filings.policies import (
    CURRENT_SEC_PARSER_RELEASE,
)
from app.services.research_jobs import submissions
from app.services.research_jobs.sec_evidence.retrieval_configuration import (
    load_retrieval_configuration,
    load_retrieval_configuration_text,
)
from app.services.research_jobs.submissions import (
    InvalidPrivateConfiguration,
    UploadedDocument,
)
from app.domain.contract_types import dotted_validation_errors
from app.external_apis.adapters.object_storage import ObjectStorage
from database.accounts.models import UserTable
from database.research_jobs.models import (
    ResearchJob,
    ResearchJobFailureCause,
    ResearchJobWorkflowVersion,
    Status,
    UserRunQuota,
    ResearchAllowanceEvent,
)
from database.crud.research_jobs.jobs import ResearchJobRepository
from database.crud.documents.sec_retrieval_configurations import (
    SecRetrievalConfigurationRepository,
)
from database.documents.models import SecRetrievalConfiguration as ConfigurationRow


SEC_CONFIGURATION_FIXTURE = (
    Path(__file__).resolve().parents[1]
    / "fixtures"
    / "sec_evidence"
    / "champion-v2.yaml"
)


@pytest.fixture(scope="module")
def submission_configuration_yaml(sec_retrieval_configuration):
    """Cache immutable YAML; mutation cases each receive their own file."""
    configuration = build_small_retrieval_configuration(sec_retrieval_configuration)
    return yaml.safe_dump(configuration.model_dump(mode="json"))


@pytest.fixture(autouse=True)
def use_submission_configuration_fixture(
    monkeypatch, tmp_path, submission_configuration_yaml
):
    """Keep submissions independent of the live application champion YAML."""
    path = tmp_path / "default.yaml"
    path.write_text(submission_configuration_yaml, encoding="utf-8")
    monkeypatch.setattr(retrieval_configuration, "CHAMPION_CONFIGURATION_PATH", path)
    return path


@pytest.fixture
async def committed_submission(
    get_engine, tmp_path, monkeypatch, request, use_submission_configuration_fixture
):
    """Use real commits so a separate dispatcher session observes durable state."""
    source = getattr(request, "param", use_submission_configuration_fixture)
    payload = load_retrieval_configuration(source).model_dump(mode="json")
    payload["configuration_id"] = f"submission-{uuid4()}"
    path = tmp_path / "champion.yaml"
    path.write_text(yaml.safe_dump(payload))
    monkeypatch.setattr(retrieval_configuration, "CHAMPION_CONFIGURATION_PATH", path)
    sessions = async_sessionmaker(get_engine, expire_on_commit=False)
    async with sessions() as session:
        user = UserTable(
            username=f"submit-{uuid4().hex[:12]}",
            email=f"submit-{uuid4()}@example.com",
            hashed_password="hash",
            is_trial=False,
        )
        session.add(user)
        await session.flush()
        session.add(UserRunQuota(user_id=user.id, run_limit=100))
        await session.commit()
        user_id = user.id
        try:
            yield session, user, sessions, path
        finally:
            await session.rollback()
            await session.execute(
                delete(ResearchAllowanceEvent).where(
                    ResearchAllowanceEvent.user_id == user_id
                )
            )
            await session.execute(
                delete(UserRunQuota).where(UserRunQuota.user_id == user_id)
            )
            await session.execute(
                delete(ResearchJob).where(ResearchJob.user_id == user_id)
            )
            await session.execute(
                delete(ConfigurationRow).where(
                    ConfigurationRow.configuration_id == payload["configuration_id"]
                )
            )
            await session.execute(delete(UserTable).where(UserTable.id == user_id))
            await session.commit()


def test_validation_errors_render_as_dotted_locations_without_input():
    class Citation(BaseModel):
        passage_id: str

    class Answer(BaseModel):
        citations: list[Citation]

    with pytest.raises(ValidationError) as raised:
        Answer.model_validate({"citations": [{"secret": "value"}]})

    assert (
        dotted_validation_errors(raised.value)
        == "citations.0.passage_id: Field required"
    )


# Keep one full-catalog submission and independent committed recovery path.
@pytest.mark.parametrize(
    "committed_submission",
    [SEC_CONFIGURATION_FIXTURE],
    indirect=True,
    ids=["full-champion"],
)
async def test_dispatcher_can_recover_committed_configuration(committed_submission):
    session, user, sessions, path = committed_submission
    champion = load_retrieval_configuration(path)
    assert len(champion.execution_settings.question_set.questions) == 104

    async def dispatch(job_id):
        async with sessions() as worker_session:
            job = await ResearchJobRepository(worker_session).get_by_id_internal(job_id)
            assert job is not None
            assert job.sec_retrieval_configuration_id is not None
            assert job.workflow_version == ResearchJobWorkflowVersion.FINANCIAL_MEMO_V2
            assert job.required_parser_version == CURRENT_SEC_PARSER_RELEASE.parser_id
            assert job.worker_parser_version is None
            with pytest.raises(IntegrityError, match="ck_research_job_parser_claim"):
                async with worker_session.begin_nested():
                    await worker_session.execute(
                        text("UPDATE research_job SET status='running' WHERE id=:id"),
                        {"id": job_id},
                    )
            configuration = await SecRetrievalConfigurationRepository(
                worker_session
            ).get_for_research_job(job.sec_retrieval_configuration_id, job.id, user.id)
            assert configuration is not None
            assert configuration.configuration == champion
            assert configuration.scope == "application_default"
        return object()

    submitted = await submissions.submit(
        dispatch,
        db=session,
        user=user,
        ticker="aapl",
        prompt=None,
        documents=None,
        storage=AsyncMock(spec=ObjectStorage),
    )
    assert submitted.job.sec_retrieval_configuration_id is not None
    assert (
        submitted.job.workflow_version == ResearchJobWorkflowVersion.FINANCIAL_MEMO_V2
    )


async def test_private_submission_pins_owned_overrides_before_dispatch(
    committed_submission,
):
    session, user, sessions, path = committed_submission
    champion = load_retrieval_configuration(path)
    payload = champion.model_dump(mode="json", exclude={"execution_digest"})
    payload["provenance"]["source_eval_run_id"] = str(uuid4())
    execution = payload["execution_settings"]
    execution["chunking_policy"].update(
        version="private-v1", max_tokens=300, overlap_tokens=20
    )
    execution["embedding_policy"].update(version="private-v1", batch_size=16)
    execution["retrieval_policy"]["rrf_k"] = 40
    execution["keyword_policy"]["enabled"] = False
    execution["evidence_selection"]["k"] = 4
    private_yaml = yaml.safe_dump(payload)
    private = load_retrieval_configuration_text(private_yaml)

    async def dispatch(job_id):
        async with sessions() as worker_session:
            job = await ResearchJobRepository(worker_session).get_by_id_internal(job_id)
            recovered = await SecRetrievalConfigurationRepository(
                worker_session
            ).get_for_research_job(job.sec_retrieval_configuration_id, job_id, user.id)
            assert recovered.configuration == private
            assert recovered.scope == "user_private"
            assert recovered.owner_user_id == user.id
            assert job.ticker == "AAPL" and job.user_id == user.id
        return object()

    submitted = await submissions.submit(
        dispatch,
        db=session,
        user=user,
        ticker="aapl",
        prompt=None,
        documents=None,
        storage=AsyncMock(spec=ObjectStorage),
        configuration=private_yaml,
    )
    assert load_retrieval_configuration(path) == champion
    repository = SecRetrievalConfigurationRepository(session)
    assert (
        await repository.get_by_id_private(
            submitted.job.sec_retrieval_configuration_id, uuid4()
        )
        is None
    )
    default = await submissions.submit(
        AsyncMock(),
        db=session,
        user=user,
        ticker="aapl",
        prompt=None,
        documents=None,
        storage=AsyncMock(spec=ObjectStorage),
    )
    assert (
        default.job.sec_retrieval_configuration_id
        != submitted.job.sec_retrieval_configuration_id
    )


@pytest.mark.parametrize("invalid", ["question_set_reference", "conflict"])
async def test_invalid_private_text_preserves_existing_job_and_skips_external_work(
    committed_submission, invalid
):
    session, user, sessions, path = committed_submission
    user_id = user.id
    private_yaml = path.read_text()
    first = await submissions.submit(
        AsyncMock(),
        db=session,
        user=user,
        ticker="aapl",
        prompt=None,
        documents=None,
        storage=AsyncMock(spec=ObjectStorage),
        configuration=private_yaml,
    )
    job_id = first.job.id
    pin = first.job.sec_retrieval_configuration_id
    payload = yaml.safe_load(private_yaml)
    if invalid == "question_set_reference":
        payload["execution_settings"]["question_set"] = {"path": "questions.yaml"}
    else:
        payload.pop("execution_digest")
        payload["execution_settings"]["evidence_selection"]["k"] = 4
    storage = AsyncMock(spec=ObjectStorage)
    dispatch = AsyncMock()
    with pytest.raises(InvalidPrivateConfiguration):
        await submissions.submit(
            dispatch,
            db=session,
            user=user,
            ticker="aapl",
            prompt=None,
            documents=[UploadedDocument(filename="evidence.pdf", content=b"evidence")],
            storage=storage,
            configuration=yaml.safe_dump(payload),
        )
    async with sessions() as observer:
        jobs = await ResearchJobRepository(observer).get_by_user(user_id)
        assert len(jobs) == 1 and jobs[0].id == job_id
        assert jobs[0].sec_retrieval_configuration_id == pin
        assert jobs[0].status == Status.PENDING
    dispatch.assert_not_awaited()
    storage.write.assert_not_awaited()


@pytest.mark.parametrize("replacement", [None, "another_configuration"])
async def test_submitted_configuration_cannot_be_replaced(
    committed_submission, replacement
):
    session, user, _, path = committed_submission
    submitted = await submissions.submit(
        AsyncMock(),
        db=session,
        user=user,
        ticker="aapl",
        prompt=None,
        documents=None,
        storage=AsyncMock(spec=ObjectStorage),
    )
    if replacement is not None:
        payload = load_retrieval_configuration(path).model_dump(mode="json")
        payload["version"] = f"{payload['version']}-changed"
        path.write_text(yaml.safe_dump(payload))
        other = await submissions.submit(
            AsyncMock(),
            db=session,
            user=user,
            ticker="aapl",
            prompt=None,
            documents=None,
            storage=AsyncMock(spec=ObjectStorage),
        )
        replacement = other.job.sec_retrieval_configuration_id
    with pytest.raises(IntegrityError, match="configuration.*immutable"):
        async with session.begin_nested():
            await session.execute(
                update(ResearchJob)
                .where(ResearchJob.id == submitted.job.id)
                .values(sec_retrieval_configuration_id=replacement)
            )


async def test_equivalent_defaults_reuse_pin_and_changed_defaults_affect_new_jobs_only(
    committed_submission,
):
    session, user, sessions, path = committed_submission
    payload = yaml.safe_load(path.read_text())
    questions_path = path.with_name("questions.yaml")
    questions_path.write_text(
        yaml.safe_dump(payload["execution_settings"]["question_set"])
    )
    payload["execution_settings"]["question_set"] = {"path": "questions.yaml"}
    path.write_text(yaml.safe_dump(payload))
    original = load_retrieval_configuration(path)

    async def submit():
        return await submissions.submit(
            AsyncMock(),
            db=session,
            user=user,
            ticker="aapl",
            prompt=None,
            documents=None,
            storage=AsyncMock(spec=ObjectStorage),
        )

    first = await submit()
    # Mapping order and inline versus file references have no execution identity.
    equivalent = original.model_dump(mode="json")
    path.write_text(
        yaml.safe_dump(dict(reversed(list(equivalent.items()))), sort_keys=False)
    )
    second = await submit()
    assert (
        first.job.sec_retrieval_configuration_id
        == second.job.sec_retrieval_configuration_id
    )

    payload["version"] = f"{payload['version']}-changed"
    payload.pop("execution_digest")
    payload["execution_settings"]["evidence_selection"]["k"] = 9
    path.write_text(yaml.safe_dump(payload))
    third = await submit()
    assert (
        third.job.sec_retrieval_configuration_id
        != first.job.sec_retrieval_configuration_id
    )
    questions_path.write_text("invalid: question set")
    path.unlink()
    questions_path.unlink()
    async with sessions() as worker_session:
        repository = SecRetrievalConfigurationRepository(worker_session)
        recovered = await repository.get_for_research_job(
            first.job.sec_retrieval_configuration_id, first.job.id, user.id
        )
        changed = await repository.get_for_research_job(
            third.job.sec_retrieval_configuration_id, third.job.id, user.id
        )
        assert recovered is not None and recovered.configuration == original
        assert changed is not None
        assert changed.configuration.execution_settings.evidence_selection.k == 9


@pytest.mark.parametrize(
    "invalid_default,expected_error",
    [
        ("yaml", yaml.YAMLError),
        ("missing_file", FileNotFoundError),
        ("missing_questions", FileNotFoundError),
        ("limit", ValidationError),
    ],
)
async def test_invalid_default_creates_no_job_and_skips_upload_and_dispatch(
    committed_submission, invalid_default, expected_error
):
    session, user, sessions, path = committed_submission
    user_id = user.id
    if invalid_default == "yaml":
        path.write_text("configuration_id: [")
    elif invalid_default == "missing_file":
        path.unlink()
    else:
        payload = yaml.safe_load(path.read_text())
        if invalid_default == "missing_questions":
            payload["execution_settings"]["question_set"] = {"path": "absent.yaml"}
        else:
            payload["execution_settings"]["evidence_selection"]["k"] = 0
        path.write_text(yaml.safe_dump(payload))
    dispatch = AsyncMock()
    storage = AsyncMock(spec=ObjectStorage)
    with pytest.raises(expected_error):
        await submissions.submit(
            dispatch,
            db=session,
            user=user,
            ticker="aapl",
            prompt=None,
            documents=[UploadedDocument(filename="evidence.pdf", content=b"evidence")],
            storage=storage,
        )
    async with sessions() as observer:
        assert await ResearchJobRepository(observer).get_by_user(user_id) == []
    dispatch.assert_not_awaited()
    storage.write.assert_not_awaited()


async def test_conflicting_default_skips_dispatch_and_preserves_existing_job(
    committed_submission,
):
    session, user, sessions, path = committed_submission
    user_id = user.id
    submitted = await submissions.submit(
        AsyncMock(),
        db=session,
        user=user,
        ticker="aapl",
        prompt=None,
        documents=None,
        storage=AsyncMock(spec=ObjectStorage),
    )
    job_id = submitted.job.id
    pin = submitted.job.sec_retrieval_configuration_id
    payload = yaml.safe_load(path.read_text())
    payload.pop("execution_digest")
    payload["execution_settings"]["evidence_selection"]["k"] = 9
    path.write_text(yaml.safe_dump(payload))
    dispatch = AsyncMock()
    with pytest.raises(ValueError, match="conflicting execution settings"):
        await submissions.submit(
            dispatch,
            db=session,
            user=user,
            ticker="aapl",
            prompt=None,
            documents=None,
            storage=AsyncMock(spec=ObjectStorage),
        )
    async with sessions() as observer:
        jobs = await ResearchJobRepository(observer).get_by_user(user_id)
        assert len(jobs) == 1 and jobs[0].id == job_id
        assert jobs[0].status == Status.PENDING
        assert jobs[0].sec_retrieval_configuration_id == pin
    dispatch.assert_not_awaited()


async def test_job_creation_failure_rolls_back_configuration_registration(
    committed_submission,
):
    session, user, sessions, path = committed_submission
    user_id = user.id
    configuration_id = load_retrieval_configuration(path).configuration_id
    dispatch = AsyncMock()
    with pytest.raises(DataError):
        await submissions.submit(
            dispatch,
            db=session,
            user=user,
            ticker="TICKER-TOO-LONG",
            prompt=None,
            documents=None,
            storage=AsyncMock(spec=ObjectStorage),
        )
    async with sessions() as observer:
        assert await ResearchJobRepository(observer).get_by_user(user_id) == []
        assert (
            await observer.scalar(
                select(ConfigurationRow.id).where(
                    ConfigurationRow.configuration_id == configuration_id
                )
            )
            is None
        )
    dispatch.assert_not_awaited()


@pytest.fixture
async def submitting_user(get_session) -> UserTable:
    user = UserTable(
        username="submission-user",
        email="submission-user@example.com",
        hashed_password="test-password-hash",
        is_trial=False,
    )
    get_session.add(user)
    await get_session.flush()
    get_session.add(UserRunQuota(user_id=user.id, run_limit=100))
    await get_session.flush()
    return user


async def test_identical_private_submissions_reuse_only_within_the_same_owner(
    get_session, submitting_user, submission_configuration_yaml
):
    other = UserTable(
        username="other-submission-user",
        email="other-submission@example.com",
        hashed_password="hash",
        is_trial=False,
    )
    get_session.add(other)
    await get_session.flush()
    get_session.add(UserRunQuota(user_id=other.id, run_limit=100))
    await get_session.flush()
    content = submission_configuration_yaml

    async def submit(user):
        return await submissions.submit(
            AsyncMock(),
            db=get_session,
            user=user,
            ticker="aapl",
            prompt=None,
            documents=None,
            storage=AsyncMock(spec=ObjectStorage),
            configuration=content,
        )

    first = await submit(submitting_user)
    repeated = await submit(submitting_user)
    second = await submit(other)
    first_pin = first.job.sec_retrieval_configuration_id
    second_pin = second.job.sec_retrieval_configuration_id
    assert repeated.job.sec_retrieval_configuration_id == first_pin
    assert first_pin != second_pin
    repository = SecRetrievalConfigurationRepository(get_session)
    assert await repository.get_by_id_private(first_pin, other.id) is None
    assert await repository.get_by_id_private(second_pin, submitting_user.id) is None
    assert (
        await repository.get_for_research_job(first_pin, first.job.id, other.id) is None
    )


@pytest.mark.asyncio
async def test_submission_creates_uploads_and_dispatches_one_research_job(
    get_session,
    submitting_user,
):
    storage = AsyncMock(spec=ObjectStorage)
    storage.write.return_value = "s3://documents/research.pdf"
    dispatch = AsyncMock(return_value=object())
    document = UploadedDocument(filename="research.pdf", content=b"evidence")

    submitted = await submissions.submit(
        dispatch,
        db=get_session,
        user=submitting_user,
        ticker="aapl",
        prompt="Focus on cash flow",
        documents=[document],
        storage=storage,
    )

    assert submitted.job.user_id == submitting_user.id
    assert submitted.job.ticker == "AAPL"
    assert submitted.job.prompt == "Focus on cash flow"
    assert submitted.job.doc_upload is True
    assert submitted.job.sec_retrieval_configuration_id is not None
    storage.write.assert_awaited_once_with(
        key=(f"{submitting_user.id}/AAPL/{submitted.job.id}/uploads/research.pdf"),
        content=b"evidence",
    )
    dispatch.assert_awaited_once_with(submitted.job.id)


@pytest.mark.asyncio
async def test_submission_fails_job_and_skips_dispatch_when_upload_fails(
    get_session,
    submitting_user,
):
    storage = AsyncMock(spec=ObjectStorage)
    storage.write.side_effect = OSError("storage unavailable")
    dispatch = AsyncMock()
    document = UploadedDocument(filename="research.pdf", content=b"evidence")

    submitted = await submissions.submit(
        dispatch,
        db=get_session,
        user=submitting_user,
        ticker="aapl",
        prompt=None,
        documents=[document],
        storage=storage,
    )

    assert submitted.task is None
    jobs = await ResearchJobRepository(get_session).get_by_user(submitting_user.id)
    assert len(jobs) == 1
    assert jobs[0].status == Status.FAILED
    assert jobs[0].sec_retrieval_configuration_id is not None
    dispatch.assert_not_awaited()


@pytest.mark.asyncio
async def test_submission_fails_job_when_analysis_dispatch_fails(
    get_session,
    submitting_user,
):
    storage = AsyncMock(spec=ObjectStorage)
    dispatch = AsyncMock(side_effect=OSError("queue unavailable"))

    submitted = await submissions.submit(
        dispatch,
        db=get_session,
        user=submitting_user,
        ticker="aapl",
        prompt=None,
        documents=None,
        storage=storage,
    )

    assert submitted.task is None
    jobs = await ResearchJobRepository(get_session).get_by_user(submitting_user.id)
    assert len(jobs) == 1
    assert jobs[0].status == Status.FAILED
    assert jobs[0].failure_cause == ResearchJobFailureCause.DISPATCH_FAILED
    assert jobs[0].failure_detail == "OSError: queue unavailable"
    assert jobs[0].sec_retrieval_configuration_id is not None
