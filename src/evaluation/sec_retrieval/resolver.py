"""Read-only resolution of a pinned SEC evaluation document set."""

from dataclasses import dataclass
from collections.abc import Sequence
from typing import Protocol

from app.domain.sec_filings import CanonicalFilingDocumentIdentity
from evaluation.sec_retrieval.contracts import (
    EvaluationDocumentSet,
)


class StoredSecDocument(Protocol):
    id: int
    cik: str
    accession_number: str
    document_name: str
    form_type: str
    content_sha256: str
    object_key: str
    object_uri: str


class PinnedDocumentLookup(Protocol):
    async def get_by_identities(
        self, identities: list[CanonicalFilingDocumentIdentity]
    ) -> Sequence[StoredSecDocument]: ...


class PinnedDocumentResolutionError(ValueError):
    """A manifest entry cannot be matched to verified stored evidence."""


@dataclass(frozen=True, slots=True)
class ResolvedPinnedDocument:
    """Detached evidence identity for later scenario preparation."""

    document_id: int
    cik: str
    accession_number: str
    document_name: str
    form_type: str
    document_sha256: str
    object_key: str
    object_uri: str


async def resolve_pinned_documents(
    manifest: EvaluationDocumentSet,
    repository: PinnedDocumentLookup,
) -> tuple[ResolvedPinnedDocument, ...]:
    """Resolve only existing SEC documents, preserving manifest order.

    Raises:
        PinnedDocumentResolutionError: If an entry is absent or stored evidence
            disagrees with the manifest or lacks immutable storage provenance.
    """
    identities = [
        CanonicalFilingDocumentIdentity(
            cik=entry.cik,
            accession_number=entry.accession_number,
            document_name=entry.document_name,
        )
        for entry in manifest.documents
    ]
    keys = [
        (item.cik, item.accession_number, item.document_name) for item in identities
    ]

    stored = await repository.get_by_identities(identities)
    for document in stored:
        returned_key = (document.cik, document.accession_number, document.document_name)
        if returned_key not in keys:
            raise PinnedDocumentResolutionError(
                f"SEC document {returned_key} has an identity mismatch with the manifest"
            )
    by_key = {
        (item.cik, item.accession_number, item.document_name): item for item in stored
    }
    resolved = []
    for entry, key in zip(manifest.documents, keys, strict=True):
        label = f"{entry.cik}/{entry.accession_number}/{entry.document_name}"
        document = by_key.get(key)
        if document is None:
            raise PinnedDocumentResolutionError(f"SEC document {label} is missing")
        if document.content_sha256 != entry.document_sha256:
            raise PinnedDocumentResolutionError(
                f"SEC document {label} has a SHA-256 mismatch"
            )
        if not document.object_key or not document.object_uri:
            raise PinnedDocumentResolutionError(
                f"SEC document {label} lacks object-storage provenance"
            )
        resolved.append(
            ResolvedPinnedDocument(
                document_id=document.id,
                cik=document.cik,
                accession_number=document.accession_number,
                document_name=document.document_name,
                form_type=document.form_type,
                document_sha256=document.content_sha256,
                object_key=document.object_key,
                object_uri=document.object_uri,
            )
        )
    return tuple(resolved)
