"""The memo evaluation report shared by the runner, the command and the store.

The runner fills one report as an evaluation proceeds. The command saves it as
local JSON, and the store keeps its canonical bytes as a content-addressed
artifact. `recover` reloads a saved report, and a replayed `recover` must
produce the artifact bytes that were recorded. So a report serialises exactly
as it was built or read: `as_json` emits only the fields that were set, and
fields a model does not declare are kept, so a report saved by an older runner
reloads unchanged.

Assign a whole value to a field rather than mutating a field's default in
place; only assigned fields are serialised.
"""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, JsonValue

ReportStatus = Literal["started", "preflight_passed", "accepted", "failed"]
FailureStage = Literal["preflight", "checkpoint", "dispatch", "validation"]


class _SavedJson(BaseModel):
    """Serialize back to the JSON object this value was built or read from."""

    model_config = ConfigDict(extra="allow")

    def as_json(self) -> dict[str, JsonValue]:
        """Return the set fields, and any undeclared ones, as JSON data."""
        return self.model_dump(mode="json", exclude_unset=True)


class Measurement(_SavedJson):
    """The size of one encoded text, in bytes and in estimated input tokens."""

    bytes: int
    estimated_tokens: int


class RequestMeasurement(Measurement):
    """The complete rendered writer request and each of its encoded parts."""

    sha256: str
    components: dict[str, Measurement]
    model: str


class Preflight(_SavedJson):
    """The saved inputs and effective settings that the request was built from.

    The settings fields are set once the saved configuration is read, `request`
    once the request is rendered, and `reasoning_on_wire` only before a live
    dispatch.
    """

    run_id: UUID
    input_digest: str
    config_digest: str
    provider_route: str | None = None
    reasoning: str | None = None
    prompt_version: str | None = None
    limits: dict[str, JsonValue] | None = None
    tokenizer: str | None = None
    schema_version: str | None = None
    validator_version: str | None = None
    request: RequestMeasurement | None = None
    reasoning_on_wire: str | None = None


class Failure(_SavedJson):
    """Why the evaluation failed, and the stage it reached.

    `stage` is unset when the saved inputs could not be read.
    """

    stage: FailureStage | None = None
    type: str
    message: str


class MemoEvaluationReport(_SavedJson):
    """One memo evaluation's outcome, from reservation to the writer's result.

    A report starts as `started` before any model I/O. Offline it ends as
    `preflight_passed` or `failed`; a live dispatch ends as `accepted` or
    `failed`. The submission fields record what the provider returned, even
    when the writer rejected the draft.
    """

    status: ReportStatus
    run_id: UUID | None = None
    research_job_id: UUID | None = None
    attempt_id: UUID | None = None
    live: bool | None = None
    failure: Failure | None = None
    preflight: Preflight | None = None
    known_usage: dict[str, JsonValue] | None = None
    elapsed_seconds: float | None = None
    gateway_call_id: UUID | None = None
    gateway_http_status: int | None = None
    gateway_reported_cost_usd: str | None = None
    """The gateway's cost header, as text."""
    gateway_deployment_id: str | None = None
    provider_response_id: str | None = None
    provider_model: str | None = None
    reasoning_tokens: int | None = None
    raw_draft: JsonValue = None
    """The submitted draft as returned, or its JSON text if it did not parse."""
    resolved_draft: dict[str, JsonValue] | None = None
    citation_review: dict[str, JsonValue] | None = None
