"""ResearchJobs, submission control and research allowances."""

import uuid
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, ClassVar

from sqlalchemy import (
    String,
    UUID,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    UniqueConstraint,
    func,
    Integer,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from database.base import Base, CreatedAtMixin

if TYPE_CHECKING:
    from database.accounts.models import UserTable
    from database.manifest.manifest import Manifest
    from database.financial.provider_payloads import BronzeProviderPayload
    from database.financial.standardized_facts import (
        SilverKeyMetrics,
        SilverIncomeStatement,
        SilverBalanceSheet,
        SilverCashFlowStatement,
        SilverEconomic,
        SilverMarketData,
    )
    from database.documents.models import SecFilingProcessingJob


class Status(StrEnum):
    """ResearchJob lifecycle status and the groupings callers decide by.

    Attributes:
        ACTIVE: The job can still run and accept new publications.
        TERMINAL: The job has ended; workers skip its execution.
        UNSUCCESSFUL: Terminal outcomes without a memo, reported with a
            message.
    """

    PENDING = "pending"
    RUNNING = "running"
    FAILED = "failed"
    COMPLETED = "completed"
    INSUFFICIENT_EVIDENCE = "insufficient_evidence"

    ACTIVE: ClassVar[frozenset["Status"]]
    TERMINAL: ClassVar[frozenset["Status"]]
    UNSUCCESSFUL: ClassVar[frozenset["Status"]]


Status.ACTIVE = frozenset({Status.PENDING, Status.RUNNING})
Status.TERMINAL = frozenset(
    {Status.FAILED, Status.COMPLETED, Status.INSUFFICIENT_EVIDENCE}
)
Status.UNSUCCESSFUL = frozenset({Status.FAILED, Status.INSUFFICIENT_EVIDENCE})


class ResearchJobFailureCause(StrEnum):
    """Why a ResearchJob failed, saved with the failure.

    Research job reports map each cause to the message its owner reads.

    Attributes:
        UNSUPPORTED_LEGACY_JOB: Startup refused an unfinished job with a retired
            workflow or no pinned SEC retrieval configuration.
        DISPATCH_FAILED: An upload or queue dispatch failed after acceptance.
        SEC_UNAVAILABLE: SEC did not serve a required filing.
        SEC_FILING_UNSEARCHABLE: A required filing could not be prepared for search.
        SEC_PREPARATION_FAILED: The job's SEC Filing Processing Job failed for
            another reason or selected no filings.
        WORKER_STOPPED: An operator failed the job's SEC Filing Processing Job
            after confirming its worker stopped.
        PREPARATION_FAILED: Financial, SEC evidence or assessment preparation
            failed for another reason.
        RETIRED_RESEARCH_FORMAT: The job's memo needs a retired writer.
        MEMO_FAILED: The memo writer's failure was recorded under its claim.
    """

    UNSUPPORTED_LEGACY_JOB = "unsupported_legacy_job"
    DISPATCH_FAILED = "dispatch_failed"
    SEC_UNAVAILABLE = "sec_unavailable"
    SEC_FILING_UNSEARCHABLE = "sec_filing_unsearchable"
    SEC_PREPARATION_FAILED = "sec_preparation_failed"
    WORKER_STOPPED = "worker_stopped"
    PREPARATION_FAILED = "preparation_failed"
    RETIRED_RESEARCH_FORMAT = "retired_research_format"
    MEMO_FAILED = "memo_failed"


FAILURE_DETAIL_MAX_LENGTH = 2000
"""Longest internal failure detail kept on a ResearchJob; longer text is cut."""


@dataclass(frozen=True)
class UnsearchableFiling:
    """The safe identifiers of a filing a ResearchJob's SEC job could not use.

    Attributes:
        accession: The filing's SEC accession number.
        policy_name: The requested chunking policy as `policy_id/version`, or
            "the requested policy" when the saved identifiers are not safe to show.
    """

    accession: str
    policy_name: str


class ResearchJobWorkflowVersion(StrEnum):
    """Persisted execution contracts, independent of current submission defaults."""

    LEGACY_GRAPH_V1 = "legacy_graph/v1"
    FINANCIAL_MEMO_V1 = "financial_memo/v1"
    FINANCIAL_MEMO_V2 = "financial_memo/v2"


MEMO_WORKFLOW_VERSIONS = frozenset(
    (
        ResearchJobWorkflowVersion.FINANCIAL_MEMO_V1,
        ResearchJobWorkflowVersion.FINANCIAL_MEMO_V2,
    )
)
"""Workflows whose saved memos remain readable, including historical v1 memos."""

EXECUTABLE_WORKFLOW_VERSION = ResearchJobWorkflowVersion.FINANCIAL_MEMO_V2
"""The only workflow a worker starts, resumes or restarts; others are refused."""


class ResearchJob(Base, CreatedAtMixin):
    """Table to track an individual investment research job lifecycle."""

    __tablename__ = "research_job"
    __table_args__ = (
        CheckConstraint(
            "workflow_version IN ('legacy_graph/v1', 'financial_memo/v1', 'financial_memo/v2')",
            name="ck_research_job_workflow_version",
        ),
        ForeignKeyConstraint(
            ["id", "sec_filing_processing_job_id"],
            [
                "sec_filing_processing_jobs.research_job_id",
                "sec_filing_processing_jobs.id",
            ],
            name="fk_research_job_own_sec_processing_job",
            use_alter=True,
        ),
        UniqueConstraint(
            "sec_filing_processing_job_id", name="uq_research_job_sec_processing_job"
        ),
        UniqueConstraint(
            "id", "sec_filing_processing_job_id", name="uq_research_job_id_sec_job"
        ),
        UniqueConstraint(
            "id",
            "sec_retrieval_configuration_id",
            name="uq_research_job_id_sec_configuration",
        ),
        CheckConstraint(
            "status <> 'running' OR required_parser_version IS NULL OR worker_parser_version IS NOT DISTINCT FROM required_parser_version",
            name="ck_research_job_parser_claim",
        ),
        UniqueConstraint(
            "user_id", "submission_id", name="uq_research_job_owned_submission"
        ),
        CheckConstraint(
            "(submission_id IS NULL) = (submission_digest IS NULL)",
            name="ck_research_job_submission_identity",
        ),
        CheckConstraint(
            "failure_cause IN ("
            + ", ".join(f"'{cause.value}'" for cause in ResearchJobFailureCause)
            + ")",
            name="ck_research_job_failure_cause",
        ),
        # Jobs failed before causes were recorded keep both columns null.
        CheckConstraint(
            "(failure_cause IS NULL) = (failure_detail IS NULL) "
            "AND (failure_cause IS NULL OR status = 'failed')",
            name="ck_research_job_failure_record",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )

    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("user.id"), index=True)
    submission_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    submission_digest: Mapped[str | None] = mapped_column(String(64))
    required_parser_version: Mapped[str | None] = mapped_column(String(80))
    worker_parser_version: Mapped[str | None] = mapped_column(String(80))
    status: Mapped[Status] = mapped_column(String, default=Status.PENDING)
    failure_cause: Mapped[ResearchJobFailureCause | None] = mapped_column(String(40))
    failure_detail: Mapped[str | None] = mapped_column(
        String(FAILURE_DETAIL_MAX_LENGTH)
    )
    workflow_version: Mapped[ResearchJobWorkflowVersion] = mapped_column(
        String(40),
        default=EXECUTABLE_WORKFLOW_VERSION,
        # Raw SQL inserts keep the historical default, which workers refuse.
        server_default=ResearchJobWorkflowVersion.FINANCIAL_MEMO_V1.value,
    )
    ticker: Mapped[str] = mapped_column(String(10), index=True)
    prompt: Mapped[str | None] = mapped_column(String)
    doc_upload: Mapped[bool] = mapped_column(Boolean, default=False)
    sec_filing_processing_job_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    sec_retrieval_configuration_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey(
            "sec_retrieval_configurations.id",
            name="fk_research_job_sec_retrieval_configuration",
            ondelete="RESTRICT",
        ),
        nullable=True,
    )
    graph_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_updated: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

    # Relationship back to the owner
    user: Mapped["UserTable"] = relationship(
        "UserTable", back_populates="research_jobs"
    )
    sec_filing_processing_job: Mapped["SecFilingProcessingJob | None"] = relationship(
        "SecFilingProcessingJob",
        foreign_keys=[sec_filing_processing_job_id],
        primaryjoin="ResearchJob.sec_filing_processing_job_id == SecFilingProcessingJob.id",
    )

    # Relationship to metadata
    api_calls: Mapped[list["Manifest"]] = relationship(
        "Manifest", back_populates="research_job", cascade="all, delete-orphan"
    )

    # Automated research-job-based relationships to Bronze layer
    bronze_provider_payloads: Mapped[list["BronzeProviderPayload"]] = relationship(
        "BronzeProviderPayload",
        back_populates="research_job",
        cascade="all, delete-orphan",
    )

    # Automated research-job-based relationships to Silver layer
    silver_key_metrics: Mapped[list["SilverKeyMetrics"]] = relationship(
        "SilverKeyMetrics", back_populates="research_job", cascade="all, delete-orphan"
    )
    silver_income_statements: Mapped[list["SilverIncomeStatement"]] = relationship(
        "SilverIncomeStatement",
        back_populates="research_job",
        cascade="all, delete-orphan",
    )
    silver_balance_sheets: Mapped[list["SilverBalanceSheet"]] = relationship(
        "SilverBalanceSheet",
        back_populates="research_job",
        cascade="all, delete-orphan",
    )
    silver_cash_flow_statements: Mapped[list["SilverCashFlowStatement"]] = relationship(
        "SilverCashFlowStatement",
        back_populates="research_job",
        cascade="all, delete-orphan",
    )
    silver_economic: Mapped[list["SilverEconomic"]] = relationship(
        "SilverEconomic", back_populates="research_job", cascade="all, delete-orphan"
    )
    silver_market_data: Mapped[list["SilverMarketData"]] = relationship(
        "SilverMarketData", back_populates="research_job", cascade="all, delete-orphan"
    )


class ResearchSubmissionControl(Base):
    """Singleton operator switch for admitting new ResearchJobs.

    Releases pause admission, wait for accepted work to finish, and resume.
    Submissions hold a shared lock on this row, so a pause commits only after
    in-flight acceptances have become visible as active jobs.
    """

    __tablename__ = "research_submission_control"
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_research_submission_control_singleton"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    paused: Mapped[bool] = mapped_column(Boolean, default=False)
    reason: Mapped[str | None] = mapped_column(String(500))
    changed_by: Mapped[str | None] = mapped_column(String(100))
    changed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class UserRunQuota(Base, CreatedAtMixin):
    """Granted allowance and total accepted jobs, independent of job outcomes."""

    __tablename__ = "trial_user_usage"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("user.id"), primary_key=True
    )
    run_limit: Mapped[int] = mapped_column(Integer(), default=2)
    runs_consumed: Mapped[int] = mapped_column(Integer(), default=0, server_default="0")
    runs_reserved: Mapped[int] = mapped_column(Integer(), default=0)
    runs_completed: Mapped[int] = mapped_column(Integer(), default=0)
    runs_failed: Mapped[int] = mapped_column(Integer(), default=0)


class ResearchAllowanceEvent(Base, CreatedAtMixin):
    """Durable charges and trusted operator adjustments."""

    __tablename__ = "research_allowance_events"
    __table_args__ = (
        CheckConstraint("delta != 0", name="ck_allowance_event_nonzero"),
        CheckConstraint(
            "(research_job_id IS NULL) OR delta = -1", name="ck_allowance_event_charge"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("user.id"), index=True)
    research_job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("research_job.id"), unique=True
    )
    delta: Mapped[int] = mapped_column(Integer)
    reason: Mapped[str] = mapped_column(String(500))
    operator: Mapped[str] = mapped_column(String(100))
