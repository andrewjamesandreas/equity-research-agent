"""Immutable ResearchJob retrieval scope, distinct from its prepared filing set."""

from collections.abc import Sequence
from datetime import datetime
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.domain import sec_filings
from app.domain.contract_types import canonical_content_digest
from app.services.research_jobs.sec_evidence.retrieval_configuration import (
    LatestFilingsPolicy,
)


class RetrievalScopeDocument(sec_filings.CanonicalFilingDocumentIdentity):
    """Saved canonical identity and SEC availability of one chosen document."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    document_id: int = Field(strict=True, gt=0)
    form_type: sec_filings.SecFormType
    accepted_at: datetime

    @field_validator("accepted_at")
    @classmethod
    def normalize_acceptance(cls, value: datetime) -> datetime:
        """Normalize SEC availability to UTC, including legacy naive timestamps.

        Args:
            value: Parsed SEC acceptance timestamp.

        Returns:
            The acceptance instant with a UTC timezone.
        """
        return sec_filings.as_utc(value)


class RetrievalScopeSnapshot(BaseModel):
    """Complete selection and cutoff; identity excludes only its own digest."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    cutoff: datetime
    documents: tuple[RetrievalScopeDocument, ...] = Field(min_length=1)
    content_digest: str = ""

    @field_validator("cutoff")
    @classmethod
    def normalize_cutoff(cls, value: datetime) -> datetime:
        """Normalize the saved submission boundary to UTC.

        Args:
            value: Saved ResearchJob submission timestamp.

        Returns:
            The cutoff instant with a UTC timezone.
        """
        return sec_filings.as_utc(value)

    @model_validator(mode="after")
    def validate_snapshot(self) -> Self:
        """Validate unique eligible documents and bind their complete content digest.

        Returns:
            This snapshot with its verified or computed digest.

        Raises:
            ValueError: Documents are duplicated, accepted after cutoff, or do
                not match the supplied snapshot digest.
        """
        if any(document.accepted_at > self.cutoff for document in self.documents):
            raise ValueError(
                "Retrieval scope contains a document accepted after cutoff"
            )
        if len({document.document_id for document in self.documents}) != len(
            self.documents
        ):
            raise ValueError("Retrieval scope contains duplicate document identities")
        digest = canonical_content_digest(self)
        if self.content_digest and self.content_digest != digest:
            raise ValueError("Retrieval scope snapshot digest mismatch")
        object.__setattr__(self, "content_digest", digest)
        return self

    @property
    def document_ids(self) -> tuple[int, ...]:
        """Saved document IDs in stable scope order."""
        return tuple(document.document_id for document in self.documents)


def select_latest_filings(
    candidates: Sequence[RetrievalScopeDocument],
    *,
    policy: LatestFilingsPolicy,
    cutoff: datetime,
) -> RetrievalScopeSnapshot:
    """Choose each form's latest filings by the shared filing order.

    Missing forms contribute nothing; a short group contributes all eligible
    documents. An empty scope is a preparation failure, not an empty search.

    Args:
        candidates: Validated documents from the authoritative Selected Filing Set.
        policy: Frozen positive counts for supported forms.
        cutoff: Saved ResearchJob submission timestamp.

    Returns:
        The complete, nonempty selection with its normalized cutoff and digest.

    Raises:
        ValueError: No configured document was publicly available at cutoff.
    """
    cutoff = sec_filings.as_utc(cutoff)
    eligible = sec_filings.latest_first(
        (document for document in candidates if document.accepted_at <= cutoff),
        _document_recency,
    )
    chosen = []
    for form, count in sorted(policy.per_form.items()):
        chosen.extend(
            [document for document in eligible if document.form_type == form][:count]
        )
    if not chosen:
        raise ValueError(
            "Insufficient filing coverage: pinned retrieval scope is empty"
        )
    return RetrievalScopeSnapshot(cutoff=cutoff, documents=tuple(chosen))


def _document_recency(document: RetrievalScopeDocument) -> sec_filings.FilingRecency:
    return sec_filings.FilingRecency(
        accepted_at=document.accepted_at,
        cik=document.cik,
        accession_number=document.accession_number,
        document_name=document.document_name,
    )
