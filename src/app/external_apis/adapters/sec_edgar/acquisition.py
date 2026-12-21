"""SEC EDGAR HTTP acquisition and validated raw-document provenance."""

from asyncio import sleep
import json
import logging
import random
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from enum import Enum
from hashlib import sha256
from time import monotonic
from typing import Any

from httpx import (
    HTTPStatusError,
    NetworkError,
    RemoteProtocolError,
    Response,
    TimeoutException,
)

from app.domain.sec_filings import (
    FilingRecency,
    as_utc,
    latest_first,
    parse_acceptance_time,
)
from app.external_apis.adapters.sec_edgar.catalog import FilingPayload
from app.external_apis.adapters.sec_edgar.filing_selection_policy import (
    FilingSelectionPolicy,
)
from app.external_apis.adapters.sec_edgar.http_client import SecEdgarHttpClient

_logger = logging.getLogger(__name__)
# Six attempts with backoff of 1, 2, 4, 8 and 8 seconds plus jitter give a
# transient EDGAR failure about 25 seconds to clear. No attempt starts more
# than _RETRY_BUDGET_SECONDS after the first, however slow each request is.
_MAX_ATTEMPTS = 6
_MAX_BACKOFF_SECONDS = 8
_RETRY_BUDGET_SECONDS = 30
_MAX_RETRY_WAIT_SECONDS = 10
_RETRYABLE_STATUSES = frozenset({429, 502, 503, 504})


def _retry_wait(attempt: int, started: float, *, retry_after: float) -> float | None:
    """Return the wait before the next SEC attempt, or None once retries are spent."""
    if attempt >= _MAX_ATTEMPTS:
        return None
    backoff = min(2 ** (attempt - 1), _MAX_BACKOFF_SECONDS) + random.random()
    wait = max(backoff, retry_after)
    if monotonic() - started + wait > _RETRY_BUDGET_SECONDS:
        return None
    return wait


def _retry_after_seconds(value: str) -> float:
    """Read Retry-After as delay-seconds or an HTTP date, falling back to backoff."""
    value = value.strip()
    if not value:
        return 0
    if value.isascii() and value.isdecimal():
        return float(value)
    try:
        retry_at = parsedate_to_datetime(value)
    except (ValueError, OverflowError):
        return 0
    if retry_at.tzinfo is None:
        retry_at = retry_at.replace(tzinfo=timezone.utc)
    return max(0, (retry_at - datetime.now(timezone.utc)).total_seconds())


class _GiveUpReason(Enum):
    """Why `_request` stopped retrying one SEC resource."""

    RETRIES_EXHAUSTED = "retries_exhausted"
    """A retryable status or network error outlasted every allowed retry."""
    RATE_LIMITED = "rate_limited"
    """SEC asked for a Retry-After wait longer than `_MAX_RETRY_WAIT_SECONDS`."""
    NOT_RETRYABLE = "not_retryable"
    """SEC answered with an error status that retrying cannot fix."""


_TransportError = NetworkError | RemoteProtocolError | TimeoutException


class _RequestGaveUpError(Exception):
    """`_request` gave up on one SEC resource; `cause` is the last failure."""

    def __init__(
        self, reason: _GiveUpReason, cause: HTTPStatusError | _TransportError
    ) -> None:
        super().__init__(f"SEC request gave up ({reason.value}): {cause}")
        self.reason = reason
        self.cause = cause

    @property
    def detail(self) -> str:
        """Short, safe description of the last failure."""
        if isinstance(self.cause, HTTPStatusError):
            return f"HTTP {self.cause.response.status_code}"
        return type(self.cause).__name__


def _checked(response: Response, reason: _GiveUpReason) -> Response:
    """Return a successful response, or give up for `reason` on an error status."""
    try:
        return response.raise_for_status()
    except HTTPStatusError as error:
        raise _RequestGaveUpError(reason, error) from error


@dataclass(frozen=True)
class FilingIdentity:
    cik: str  # canonical, zero-padded, e.g. "0001045810"
    accession_number: str  # e.g. "0001045810-24-000123"

    @property
    def archive_directory_url(self) -> str:
        archive_cik = str(int(self.cik))  # removes leading zeroes
        accession_dir = self.accession_number.replace("-", "")
        return f"https://www.sec.gov/Archives/edgar/data/{archive_cik}/{accession_dir}/"


@dataclass(frozen=True)
class FilingDocumentIdentity:
    """Stable SEC identity for one document within a filing."""

    cik: str
    accession_number: str
    document_name: str

    @property
    def filing_identity(self) -> FilingIdentity:
        """Return the containing filing identity."""

        return FilingIdentity(
            cik=self.cik,
            accession_number=self.accession_number,
        )


@dataclass(frozen=True)
class FilingMetadata:
    """Metadata describing the filing that contains a retrieved document."""

    form_type: str
    filing_date: str
    submission_metadata: dict[str, Any] = field(
        default_factory=dict,
        metadata={
            "description": (
                "Validated SEC submission-row metadata used to select the document."
            )
        },
    )


@dataclass(frozen=True)
class SelectedFilingDocument:
    """Canonical SEC document identity selected from submission metadata."""

    identity: FilingDocumentIdentity
    filing_metadata: FilingMetadata


@dataclass(frozen=True)
class RetrievedDocument:
    """Validated raw SEC document bytes and their retrieval provenance."""

    identity: FilingDocumentIdentity
    filing_metadata: FilingMetadata
    content: bytes
    content_length: int
    content_type: str | None
    downloaded_at: datetime
    sha256: str
    source_url: str


def _payload_recency(item: tuple[FilingIdentity, FilingPayload]) -> FilingRecency:
    identity, payload = item
    return FilingRecency(
        accepted_at=parse_acceptance_time(payload.acceptance_date_time),
        cik=identity.cik,
        accession_number=identity.accession_number,
        document_name=payload.primary_document,
    )


class FilingDocumentUnavailableError(Exception):
    """SEC kept failing to serve one filing document after every retry.

    Raised only for transient failures that outlast every retry: a retryable
    HTTP status (429, 502, 503 or 504) or a network, protocol or timeout error.
    Other failures, such as a 404, an invalid document, or a Retry-After too
    long to wait for, keep their original exception.

    Attributes:
        identity: The filing document SEC did not serve.
        reason: Short, safe description of the last failure.
    """

    def __init__(self, identity: FilingDocumentIdentity, reason: str) -> None:
        super().__init__(
            f"SEC filing document {identity.accession_number}/"
            f"{identity.document_name} is unavailable: {reason}"
        )
        self.identity = identity
        self.reason = reason


class SECEdgarAcquisition:
    """Acquire filing history for a given ticker via their Central Index Key (CIK)"""

    def __init__(
        self, ticker: str, client: SecEdgarHttpClient, policy: FilingSelectionPolicy
    ):
        self.ticker = ticker
        self.client = client
        self.policy = policy

    async def _resolve_cik(self) -> str:
        """Resolve the companies CIK number from the ticker"""

        ticker = self.ticker.strip().upper()
        _TICKER_CIK_MAPPING_URL: str = "https://www.sec.gov/files/company_tickers.json"
        result = await self._get(_TICKER_CIK_MAPPING_URL)

        for payload in result.values():
            if ticker != payload.get("ticker").upper():
                continue
            cik_value = payload.get("cik_str")
            if cik_value is None:
                continue
            cik = str(cik_value).zfill(10)
            _logger.info("Ticker-to-CIK mapping found: %s → %s", ticker, cik)
            return cik

        raise ValueError(f"Unable to find CIK for ticker {ticker}")

    async def _retrieve_sec_submission_metadata(
        self, cik: str
    ) -> dict[FilingIdentity, FilingPayload]:
        """Retrieve the SEC submission metadata for the company"""

        _SEC_METADATA_URL: str = f"https://data.sec.gov/submissions/CIK{cik}.json"
        result = await self._get(_SEC_METADATA_URL)

        filings = result.get("filings")
        recent_filings = filings.get("recent") if isinstance(filings, dict) else None
        if not recent_filings:
            raise ValueError(f"No recent filings for {self.ticker}")

        field_names = tuple(recent_filings.keys())
        rows = (
            dict(zip(field_names, values, strict=True))
            for values in zip(
                *(recent_filings[field] for field in field_names),
                strict=True,
            )
        )

        filing_payload: dict[FilingIdentity, FilingPayload] = {
            FilingIdentity(
                cik=cik, accession_number=row["accessionNumber"]
            ): FilingPayload.model_validate(row)
            for row in rows
        }

        return filing_payload

    async def _retrieve_document(
        self,
        identity: FilingDocumentIdentity,
        filing_metadata: FilingMetadata,
    ) -> RetrievedDocument:
        """Retrieve and validate a filing document without decoding its bytes."""

        url = (
            f"{identity.filing_identity.archive_directory_url}{identity.document_name}"
        )
        try:
            response = await self._request(url)
        except _RequestGaveUpError as failure:
            if failure.reason is not _GiveUpReason.RETRIES_EXHAUSTED:
                raise failure.cause from None
            raise FilingDocumentUnavailableError(
                identity, failure.detail
            ) from failure.cause
        raw_bytes = response.content
        content_type = response.headers.get("content-type")
        response_prefix = raw_bytes[:4_096].lower()
        if not raw_bytes:
            raise ValueError(f"SEC returned an empty document: {url}")

        if content_type and not content_type.lower().startswith(
            ("text/html", "text/plain", "application/xhtml+xml")
        ):
            raise ValueError(f"Unexpected SEC content type {content_type!r}: {url}")

        if any(
            marker in response_prefix
            for marker in (
                b"your request originates from an undeclared automated tool",
                b"request rate threshold exceeded",
            )
        ):
            raise ValueError(f"SEC returned an error document: {url}")

        return RetrievedDocument(
            identity=identity,
            filing_metadata=filing_metadata,
            content=raw_bytes,
            content_length=len(raw_bytes),
            content_type=content_type,
            downloaded_at=datetime.now(timezone.utc),
            sha256=sha256(raw_bytes).hexdigest(),
            source_url=str(response.url),
        )

    def _select_accessions(self, filing_payload: dict[FilingIdentity, FilingPayload]):
        """Filter submissions according to the filing selection policy"""

        selected_docs: dict[FilingIdentity, FilingPayload] = {
            identity: payload
            for identity, payload in filing_payload.items()
            if (
                payload.form in self.policy.forms
                or (
                    self.policy.include_amendments
                    and payload.form.endswith("/A")
                    and payload.form[:-2] in self.policy.forms
                )
            )
        }

        if self.policy.as_of is not None:
            as_of = as_utc(self.policy.as_of)
            selected_docs: dict[FilingIdentity, FilingPayload] = {
                identity: payload
                for identity, payload in selected_docs.items()
                if parse_acceptance_time(payload.acceptance_date_time) <= as_of
            }

        if self.policy.latest_per_form is not None:
            selected_docs = self._keep_latest_per_form(
                selected_docs, self.policy.latest_per_form
            )

        return selected_docs

    @staticmethod
    def _keep_latest_per_form(
        filing_payload: dict[FilingIdentity, FilingPayload],
        limits: Mapping[str, int],
    ) -> dict[FilingIdentity, FilingPayload]:
        """Keep each limited form's latest filings by the shared filing order.

        The Pinned Retrieval Scope uses the same order, so a limit at least as
        large as the scope's count always retains every filing it can choose.
        """
        kept: set[FilingIdentity] = set()
        counts: Counter[str] = Counter()
        for identity, payload in latest_first(filing_payload.items(), _payload_recency):
            limit = limits.get(payload.form)
            if limit is not None and counts[payload.form] >= limit:
                continue
            counts[payload.form] += 1
            kept.add(identity)
        return {
            identity: payload
            for identity, payload in filing_payload.items()
            if identity in kept
        }

    async def _retrieve_selected_documents(
        self, filing_payload: dict[FilingIdentity, FilingPayload]
    ) -> list[RetrievedDocument]:
        """Retrieve each selected filing's primary document."""

        selections = self._select_document_identities(filing_payload)
        return await self.retrieve_documents(selections)

    def _select_document_identities(
        self, filing_payload: dict[FilingIdentity, FilingPayload]
    ) -> list[SelectedFilingDocument]:
        """Resolve policy-selected metadata to canonical document identities."""

        return [
            SelectedFilingDocument(
                identity=FilingDocumentIdentity(
                    cik=identity.cik,
                    accession_number=identity.accession_number,
                    document_name=payload.primary_document,
                ),
                filing_metadata=FilingMetadata(
                    form_type=payload.form,
                    filing_date=payload.filing_date,
                    submission_metadata=payload.model_dump(mode="json"),
                ),
            )
            for identity, payload in self._select_accessions(filing_payload).items()
        ]

    async def select(self) -> list[SelectedFilingDocument]:
        """Select canonical SEC document identities without downloading content."""

        cik = await self._resolve_cik()
        filing_payload = await self._retrieve_sec_submission_metadata(cik)
        return self._select_document_identities(filing_payload)

    async def retrieve_documents(
        self, selections: list[SelectedFilingDocument]
    ) -> list[RetrievedDocument]:
        """Download and validate the content for selected document identities."""

        return [
            await self._retrieve_document(selection.identity, selection.filing_metadata)
            for selection in selections
        ]

    async def acquire(self) -> list[RetrievedDocument]:
        """Acquire selected recent filing primary documents for this ticker."""

        selections = await self.select()
        return await self.retrieve_documents(selections)

    async def _request(self, url: str) -> Response:
        """Fetch one SEC resource, retrying transient failures on the same URL.

        Retries 429, 502, 503 and 504 responses and network, protocol and
        timeout errors with capped exponential backoff. No new attempt starts
        once its wait would pass `_RETRY_BUDGET_SECONDS` since the first
        attempt, so a slow outage cannot hold one URL for minutes.

        Raises:
            _RequestGaveUpError: The request failed and will not be retried.
                Its `reason` says why and its `cause` is the last failure.
        """
        attempt = 1
        started = monotonic()
        while True:
            try:
                response = await self.client.get(url)
            except (NetworkError, RemoteProtocolError, TimeoutException) as error:
                _logger.warning(
                    "SEC GET %s attempt %d failed: %s",
                    url,
                    attempt,
                    type(error).__name__,
                )
                wait = _retry_wait(attempt, started, retry_after=0.0)
                if wait is None:
                    raise _RequestGaveUpError(
                        _GiveUpReason.RETRIES_EXHAUSTED, error
                    ) from error
            else:
                _logger.info(
                    "SEC Edgar Outgoing: %s - %s (attempt %d)",
                    response.request.url.path,
                    response.status_code,
                    attempt,
                )
                if response.status_code not in _RETRYABLE_STATUSES:
                    return _checked(response, _GiveUpReason.NOT_RETRYABLE)
                retry_after = _retry_after_seconds(
                    response.headers.get("Retry-After", "")
                )
                if retry_after > _MAX_RETRY_WAIT_SECONDS:
                    return _checked(response, _GiveUpReason.RATE_LIMITED)
                wait = _retry_wait(attempt, started, retry_after=retry_after)
                if wait is None:
                    return _checked(response, _GiveUpReason.RETRIES_EXHAUSTED)

            await sleep(wait)
            attempt += 1

    async def _get(self, url: str) -> Any:
        """Perform one SEC Edgar request and decode its JSON response."""
        try:
            response = await self._request(url)
        except _RequestGaveUpError as failure:
            # Index and submissions requests fail the job on any give-up reason.
            raise failure.cause from None
        data = json.loads(response.text)
        if data is None:
            raise ValueError(f"Null response from {url}")
        return data
