"""SEC filing contracts shared by acquisition, persistence and every SEC stage.

Sections:

- Filing order: the one rule for which SEC filing is latest. Acquisition, the
  Pinned Retrieval Scope and processing all ask which filing of a form is
  newest. They must agree, or processing can require a filing the scope never
  selects. Each stage therefore orders filings with `latest_first`.
- Filing Document identity: the canonical SEC identity of one Filing Document
  and the database-independent requests and snapshots that carry it.
"""

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Literal, TypeGuard, get_args

from pydantic import BaseModel, ConfigDict, Field, field_validator

SecFormType = Literal["10-K", "10-Q", "8-K"]
SUPPORTED_SEC_FORMS: frozenset[str] = frozenset(get_args(SecFormType))


def is_supported_sec_form(form_type: str) -> TypeGuard[SecFormType]:
    """Return whether a form type is one the SEC stages select and search."""
    return form_type in SUPPORTED_SEC_FORMS


@dataclass(frozen=True)
class FilingRecency:
    """What decides a filing's place in latest-first order.

    Attributes:
        accepted_at: SEC acceptance time, the filing's public availability.
        cik: Canonical ten-digit CIK.
        accession_number: Hyphenated SEC accession number.
        document_name: Document within the filing.
    """

    accepted_at: datetime
    cik: str
    accession_number: str
    document_name: str


def latest_first[T](
    filings: Iterable[T], recency: Callable[[T], FilingRecency]
) -> list[T]:
    """Order filings newest first by UTC acceptance time, then by identity.

    Ties on acceptance time are broken by ascending (CIK, accession number,
    document name), so every stage picks the same filing.

    Args:
        filings: Filings of any representation.
        recency: Reads one filing's acceptance time and identity.

    Returns:
        The filings in latest-first order.
    """
    ranked = sorted(
        filings,
        key=lambda filing: _identity(recency(filing)),
    )
    ranked.sort(key=lambda filing: as_utc(recency(filing).accepted_at), reverse=True)
    return ranked


def _identity(recency: FilingRecency) -> tuple[str, str, str]:
    return (recency.cik, recency.accession_number, recency.document_name)


def parse_acceptance_time(value: object) -> datetime:
    """Parse an SEC acceptance timestamp to UTC.

    SEC writes `2025-02-01T16:30:00.000Z`. Naive timestamps represent UTC.

    Args:
        value: The `acceptanceDateTime` value from SEC submission metadata.

    Returns:
        The acceptance instant with a UTC timezone.

    Raises:
        ValueError: The value is missing, not a string, or lacks a time.
    """
    if not isinstance(value, str) or "T" not in value:
        raise ValueError("SEC acceptance timestamp must include date and time")
    return as_utc(datetime.fromisoformat(value.replace("Z", "+00:00")))


def submission_acceptance_time(metadata: Mapping[str, Any]) -> datetime:
    """Parse the acceptance time stored in a filing's submission metadata.

    Saved metadata uses `acceptance_date_time`; older rows keep SEC's
    original `acceptanceDateTime` key.

    Args:
        metadata: Saved SEC submission-row metadata for one filing.

    Returns:
        The acceptance instant with a UTC timezone.

    Raises:
        ValueError: The acceptance timestamp is missing or invalid.
    """
    return parse_acceptance_time(
        metadata.get("acceptance_date_time", metadata.get("acceptanceDateTime"))
    )


def as_utc(value: datetime) -> datetime:
    """Normalize a timestamp to UTC, treating naive values as UTC.

    Args:
        value: SEC acceptance, cutoff or caller boundary timestamp.

    Returns:
        The same instant with a UTC timezone.
    """
    return (
        value.replace(tzinfo=timezone.utc)
        if value.tzinfo is None
        else value.astimezone(timezone.utc)
    )


class CanonicalFilingDocumentIdentity(BaseModel):
    """The immutable SEC identity of one Filing Document."""

    cik: str
    accession_number: str
    document_name: str

    @field_validator("cik")
    @classmethod
    def validate_cik(cls, cik: str) -> str:
        if len(cik) != 10 or not cik.isascii() or not cik.isdecimal():
            raise ValueError("CIK must be a canonical ten-digit SEC CIK")
        return cik

    @field_validator("accession_number")
    @classmethod
    def validate_accession_number(cls, accession_number: str) -> str:
        if (
            len(accession_number) != 20
            or accession_number[10] != "-"
            or accession_number[13] != "-"
            or not accession_number.replace("-", "").isascii()
            or not accession_number.replace("-", "").isdecimal()
        ):
            raise ValueError("accession number must be canonical and hyphenated")
        return accession_number

    @field_validator("document_name")
    @classmethod
    def validate_document_name(cls, document_name: str) -> str:
        if (
            not document_name.strip()
            or document_name != document_name.strip()
            or document_name in {".", ".."}
            or "/" in document_name
            or "\\" in document_name
        ):
            raise ValueError("document name must be a plain SEC document name")
        return document_name


class CreateSecFilingDocument(CanonicalFilingDocumentIdentity):
    """Database-independent request to persist one acquired SEC Document."""

    form_type: str
    filing_date: date
    object_key: str
    object_uri: str
    content_sha256: str
    content_length: int
    content_type: str | None
    source_url: str
    downloaded_at: datetime
    submission_metadata: dict[str, Any] = Field(
        description=(
            "Validated SEC submission-row metadata used to select the document; "
            "not the raw document bytes."
        )
    )


class DurableSecFilingDocument(CreateSecFilingDocument):
    """Database-independent snapshot of reusable SEC Document evidence."""

    model_config = ConfigDict(from_attributes=True)

    id: int


class FilingDocumentConflictError(ValueError):
    """One immutable Filing Document identity has incompatible evidence."""

    def __init__(
        self,
        *,
        cik: str,
        accession_number: str,
        document_name: str,
        existing_checksum: str,
        incoming_checksum: str,
        existing_length: int | None = None,
        incoming_length: int | None = None,
    ) -> None:
        self.identity = (cik, accession_number, document_name)
        self.existing_checksum = existing_checksum
        self.incoming_checksum = incoming_checksum
        self.existing_length = existing_length
        self.incoming_length = incoming_length
        identity = f"{cik}/{accession_number}/{document_name}"
        if existing_checksum != incoming_checksum:
            message = (
                f"SEC filing-document checksum conflict for {identity}: "
                f"existing={existing_checksum}, incoming={incoming_checksum}"
            )
        else:
            message = (
                f"SEC filing-document content-length conflict for {identity}: "
                f"existing={existing_length}, incoming={incoming_length}"
            )
        super().__init__(message)


def validate_filing_document_identity(
    *, cik: str, accession_number: str, document_name: str
) -> None:
    """Reject malformed canonical SEC identity before any persistence write."""

    CanonicalFilingDocumentIdentity.model_validate(
        {
            "cik": cik,
            "accession_number": accession_number,
            "document_name": document_name,
        }
    )
