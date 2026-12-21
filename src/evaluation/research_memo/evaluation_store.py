"""Durable writes for memo evaluation live trials, their recovery and their reviews.

Small records live in Postgres; the request, report, draft and review evidence
live in private object storage, each written once under its SHA-256. Every
method commits its own transaction and is safe to replay.
"""

from datetime import UTC, datetime
from hashlib import sha256
from uuid import UUID

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.domain.contract_types import canonical_json
from app.external_apis.adapters.object_storage import ObjectStorage
from app.services.research_jobs.research_memo import request, runs
from database.documents.memo_evaluations import (
    MemoEvaluationAttempt,
    MemoEvaluationReview,
)
from evaluation.research_memo import draft_citations
from evaluation.research_memo.records import GatewayRecord, ReviewRecord
from evaluation.research_memo.report import MemoEvaluationReport, Preflight

# The report fields an attempt row keeps in `result`, null when the report lacks one.
# No runner sets `provider_version`; saved rows keep it as null.
_RESULT_FIELDS = (
    "failure",
    "known_usage",
    "citation_review",
    "elapsed_seconds",
    "provider_response_id",
    "provider_model",
    "provider_version",
    "gateway_call_id",
    "gateway_http_status",
    "gateway_reported_cost_usd",
    "gateway_deployment_id",
    "reasoning_tokens",
)


class EvaluationStore:
    """Commit small records in Postgres and immutable content-addressed private artifacts."""

    def __init__(
        self, sessions: async_sessionmaker[AsyncSession], storage: ObjectStorage
    ) -> None:
        """Use the application database and private artifact store."""
        self.sessions = sessions
        self.storage = storage

    async def artifact(self, source: UUID, content: bytes) -> dict[str, str]:
        """Write once, then verify the stored bytes before publishing their reference."""
        digest = sha256(content).hexdigest()
        key = _artifact_key(source, digest)
        stored = await self.storage.write_if_absent(key, content)
        if sha256(await self.storage.read(key)).hexdigest() != digest:
            raise ValueError(f"Stored artifact checksum mismatch: {key}")
        return {"key": key, "uri": stored.uri, "sha256": digest}

    async def reserve(
        self,
        attempt: UUID,
        source: UUID,
        *,
        started_at: datetime | None,
        revision: str | None,
        baseline: UUID | None = None,
        retry_of: UUID | None = None,
    ) -> bool:
        """Reserve an independent ID before dispatch. Only a new reservation may send."""
        stmt = insert(MemoEvaluationAttempt).values(
            id=attempt,
            source_run_id=source,
            started_at=started_at,
            baseline_id=baseline,
            retry_of=retry_of,
            status="started",
            configuration={"evaluator_commit": revision},
            artifacts={},
            aliases={},
            citations=[],
            result={},
            gateway={},
        )
        async with self.sessions.begin() as session:
            created = await session.scalar(
                stmt.on_conflict_do_nothing(index_elements=["id"]).returning(
                    MemoEvaluationAttempt.id
                )
            )
            if created is None:
                row = await session.get_one(
                    MemoEvaluationAttempt, attempt, with_for_update=True
                )
                if (row.source_run_id, row.baseline_id, row.retry_of) != (
                    source,
                    baseline,
                    retry_of,
                ):
                    raise ValueError(
                        "Existing evaluation has different source or comparison links"
                    )
                known_revision = row.configuration.get("evaluator_commit")
                if revision and known_revision != revision:
                    if known_revision:
                        raise ValueError(
                            "Existing evaluation has a different evaluator commit"
                        )
                    row.configuration = {
                        **row.configuration,
                        "evaluator_commit": revision,
                    }
            return created is not None

    async def checkpoint(
        self,
        attempt: UUID,
        source: UUID,
        wire: bytes,
        preflight: Preflight,
        sec: request.SecProjection,
    ) -> None:
        """Retain the exact request and effective settings before entering the gateway.

        A rejected checkpoint writes nothing to object storage.
        """
        digest = sha256(wire).hexdigest()
        if preflight.request is None or preflight.request.sha256 != digest:
            raise ValueError("Request digest differs from preflight")
        async with self.sessions.begin() as session:
            row = await session.get_one(
                MemoEvaluationAttempt, attempt, with_for_update=True
            )
            recorded = row.artifacts.get("request")
            if row.source_run_id != source or (
                recorded is None and row.status != "started"
            ):
                raise ValueError("Invalid evaluation checkpoint")
            if recorded is not None:
                # A replay passes only for the request already retained; compare
                # digests first so another request is never written.
                if recorded["sha256"] != digest:
                    raise ValueError("Invalid evaluation checkpoint")
                if recorded != await self.artifact(source, wire):
                    raise ValueError("Invalid evaluation checkpoint")
                return
            row.configuration = {**row.configuration, **preflight.as_json()}
            row.artifacts = {
                **row.artifacts,
                "request": await self.artifact(source, wire),
            }
            row.aliases = _aliases(sec)

    async def finish(
        self,
        attempt: UUID,
        source: UUID,
        report: MemoEvaluationReport,
        sec: request.SecProjection,
        saved: runs.SavedResearchMemoRun,
        *,
        finished_at: datetime | None,
    ) -> None:
        """Persist the original result idempotently, including a rejected raw draft.

        A replay passes only when it would retain the artifacts already recorded.
        """
        preflight = _require_terminal_report(attempt, source, report, saved)
        refs = await self._retain_result(source, report)
        citations = draft_citations.citation_index(report.raw_draft, sec, saved.inputs)
        async with self.sessions.begin() as session:
            row = await session.get_one(
                MemoEvaluationAttempt, attempt, with_for_update=True
            )
            if row.source_run_id != source or row.source_run_id != saved.id:
                raise ValueError("Report belongs to another memo")
            if row.status != "started":
                if any(row.artifacts.get(k) != v for k, v in refs.items()):
                    raise ValueError("Terminal result differs from the recorded report")
                return
            _require_checkpointed_request(row, preflight)
            row.status = report.status
            row.finished_at = finished_at
            row.configuration = {**row.configuration, **preflight.as_json()}
            row.result = _result(report, citations)
            row.aliases = _aliases(sec)
            row.citations = citations
            row.draft_digest = refs["draft"]["sha256"] if "draft" in refs else None
            row.artifacts = {**row.artifacts, **refs}

    async def _retain_result(
        self, source: UUID, report: MemoEvaluationReport
    ) -> dict[str, dict[str, str]]:
        """Write the report and any submitted draft, and return their references."""
        refs = {"report": await self.artifact(source, canonical_json(report.as_json()))}
        if report.raw_draft is not None:
            refs["draft"] = await self.artifact(
                source, canonical_json(report.raw_draft)
            )
        return refs

    async def attach_ledger(self, attempt: UUID, ledger: bytes) -> dict[str, str]:
        """Retain a private review ledger under the attempt's source memo run.

        Returns:
            The artifact reference that a review records as its `ledger`.
        """
        async with self.sessions() as session:
            row = await session.get_one(MemoEvaluationAttempt, attempt)
            source = row.source_run_id
        return await self.artifact(source, ledger)

    async def review(
        self, review_id: UUID, attempt: UUID, draft_digest: str, review: ReviewRecord
    ) -> None:
        """Append a review; the database binds it to the exact retained draft."""
        payload = review.model_dump(mode="json")
        stmt = insert(MemoEvaluationReview).values(
            id=review_id,
            attempt_id=attempt,
            draft_digest=draft_digest,
            recorded_at=datetime.now(UTC),
            review=payload,
        )
        async with self.sessions.begin() as session:
            parent = await session.get_one(MemoEvaluationAttempt, attempt)
            if parent.draft_digest != draft_digest:
                raise ValueError("Review draft digest differs from the attempt's draft")
            for ref in review.artifacts.values():
                if ref.key != _artifact_key(parent.source_run_id, ref.sha256):
                    raise ValueError(
                        "Review artifact belongs to a different source or digest"
                    )
                content = await self.storage.read(ref.key)
                if sha256(content).hexdigest() != ref.sha256:
                    raise ValueError("Review artifact digest mismatch")
                canonical = await self.storage.write_if_absent(ref.key, content)
                if canonical.uri != ref.uri:
                    raise ValueError("Review artifact URI mismatch")
            await session.execute(stmt.on_conflict_do_nothing(index_elements=["id"]))
            row = await session.get_one(MemoEvaluationReview, review_id)
            if (row.attempt_id, row.draft_digest, row.review) != (
                attempt,
                draft_digest,
                payload,
            ):
                raise ValueError("Review ID already belongs to a different review")

    async def reconcile(self, attempt: UUID, observation: GatewayRecord) -> None:
        """Attach independently observed gateway usage, including late timeout results."""
        async with self.sessions.begin() as session:
            row = await session.get_one(
                MemoEvaluationAttempt, attempt, with_for_update=True
            )
            gateway = observation.model_dump(mode="json", exclude_none=True)
            expected = row.result.get("provider_response_id")
            if expected and expected not in {
                observation.request_id,
                observation.provider_response_id,
            }:
                raise ValueError("Gateway response identity mismatch")
            if observation.call_id and observation.call_id != str(attempt):
                raise ValueError("Gateway call identity mismatch")
            if not (expected or observation.call_id or observation.linkage_evidence):
                raise ValueError(
                    "A timed-out call needs corroborating gateway linkage evidence"
                )
            if any(
                v != gateway[k]
                for k, v in row.gateway.items()
                if k in gateway and v is not None
            ):
                raise ValueError(
                    "Gateway reconciliation conflicts with an existing observation"
                )
            row.gateway = {**row.gateway, **gateway}


def _require_terminal_report(
    attempt: UUID,
    source: UUID,
    report: MemoEvaluationReport,
    saved: runs.SavedResearchMemoRun,
) -> Preflight:
    """Return the preflight of a terminal report for this attempt and saved input.

    Raises:
        ValueError: The report is not terminal, or belongs to another attempt,
            memo run or saved input.
    """
    if report.run_id != source or report.status not in {"accepted", "failed"}:
        raise ValueError("Invalid terminal report or source")
    if report.attempt_id != attempt:
        raise ValueError("Report attempt ID differs from the reservation")
    preflight = report.preflight
    if preflight is None or preflight.input_digest != saved.input_digest:
        raise ValueError("Report and saved input differ")
    return preflight


def _require_checkpointed_request(
    row: MemoEvaluationAttempt, preflight: Preflight
) -> None:
    """Reject a report whose request differs from the one retained before dispatch."""
    checkpointed = row.artifacts.get("request")
    sent = preflight.request.sha256 if preflight.request else None
    if checkpointed is not None and checkpointed["sha256"] != sent:
        raise ValueError("Report differs from the checkpointed request")


def _artifact_key(source: UUID, digest: str) -> str:
    """Name a private artifact by its source memo run and content digest."""
    return f"evals/memo-writer/{source}/{digest}"


def _aliases(sec: request.SecProjection) -> dict[str, str]:
    """Map each memo-wide citation label to the passage ID it stands for."""
    return {label: str(uid) for label, uid in sec.passage_id_by_label.items()}


def _result(
    report: MemoEvaluationReport, citations: list[draft_citations.Citation]
) -> dict[str, object]:
    """Select the report's result fields and count the draft's citations."""
    saved = report.as_json()
    result: dict[str, object] = {field: saved.get(field) for field in _RESULT_FIELDS}
    result["citation_checker_version"] = draft_citations.CHECKER_VERSION
    if report.raw_draft is None:
        result["reference_counts"] = None
        result["quality_unavailable_reason"] = "No draft was submitted"
    else:
        result["reference_counts"] = draft_citations.reference_counts(citations)
    return result
