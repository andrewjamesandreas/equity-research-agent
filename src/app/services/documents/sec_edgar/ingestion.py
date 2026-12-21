"""SEC filing-document ingestion into Bronze object and relational storage."""

from datetime import date
from hashlib import sha256

from sqlalchemy.ext.asyncio import AsyncSession

from app.external_apis.adapters.sec_edgar.acquisition import (
    FilingDocumentIdentity,
    RetrievedDocument,
    SECEdgarAcquisition,
)
from app.external_apis.adapters.sec_edgar.filing_selection_policy import (
    FilingSelectionPolicy,
)
from app.external_apis.adapters.sec_edgar.http_client import SecEdgarHttpClient
from app.domain.sec_filings import (
    CanonicalFilingDocumentIdentity,
    CreateSecFilingDocument,
    DurableSecFilingDocument,
    FilingDocumentConflictError,
    validate_filing_document_identity,
)
from app.external_apis.adapters.object_storage import ObjectStorage
from database.crud.documents.sec_filing_documents import (
    SecFilingDocumentRepository,
)
from database.documents.models import SecFilingDocument


async def ingest_filings(
    ticker: str,
    policy: FilingSelectionPolicy,
    *,
    storage: ObjectStorage,
    session: AsyncSession,
) -> list[DurableSecFilingDocument]:
    """Store the ticker's selected documents, downloading only those not held."""
    ingestion = SecFilingIngestionService(
        storage, SecFilingDocumentRepository(session), session=session
    )
    async with SecEdgarHttpClient() as client:
        acquisition = SECEdgarAcquisition(ticker, client, policy)
        selections = await acquisition.select()
        existing = await ingestion.find_existing(
            [selection.identity for selection in selections]
        )
        held = {filing_document_identity(document) for document in existing}
        reused = await ingestion.reuse_existing(existing)
        retrieved = await acquisition.retrieve_documents(
            [selection for selection in selections if selection.identity not in held]
        )
        created = await ingestion.ingest(retrieved)
    by_identity = {
        filing_document_identity(document): document for document in [*reused, *created]
    }
    return [by_identity[selection.identity] for selection in selections]


def filing_document_identity(
    document: SecFilingDocument | DurableSecFilingDocument,
) -> FilingDocumentIdentity:
    """Return the canonical SEC identity of a saved or snapshot Document."""
    return FilingDocumentIdentity(
        cik=document.cik,
        accession_number=document.accession_number,
        document_name=document.document_name,
    )


class SecFilingIngestionService:
    """Persist acquired SEC documents with their stable identity and lineage."""

    def __init__(
        self,
        storage: ObjectStorage,
        document_repository: SecFilingDocumentRepository,
        *,
        session: AsyncSession,
    ) -> None:
        """Bind storage, the document repository and the session it stages in.

        Each ingested document commits on `session` once stored and verified,
        so a later failure keeps the documents already persisted.
        """
        self.storage = storage
        self.document_repository = document_repository
        self._session = session

    async def ingest(
        self, documents: list[RetrievedDocument]
    ) -> list[DurableSecFilingDocument]:
        """Store, verify, and reuse raw documents by immutable SEC identity."""

        persisted_documents = []
        for document in documents:
            validate_filing_document_identity(
                cik=document.identity.cik,
                accession_number=document.identity.accession_number,
                document_name=document.identity.document_name,
            )
            stored_document = await self.document_repository.get_by_identity(
                document.identity.cik,
                document.identity.accession_number,
                document.identity.document_name,
            )
            verified_object_key: str | None = None
            if stored_document is None:
                object_key = self.construct_raw_object_key(document)
                put_result = await self.storage.write_if_absent(
                    object_key,
                    document.content,
                )
                if not put_result.created:
                    persisted_content = await self.storage.read(object_key)
                    self._raise_if_content_conflicts(
                        document,
                        sha256(persisted_content).hexdigest(),
                        len(persisted_content),
                    )
                    verified_object_key = object_key
                request = self.create_document_request(
                    document,
                    object_key,
                    put_result.uri,
                )
                stored_document = await self.document_repository.create_or_get(request)
            else:
                self._raise_if_content_conflicts(
                    document,
                    stored_document.content_sha256,
                    stored_document.content_length,
                )

            if stored_document.object_key != verified_object_key:
                persisted_content = await self.storage.read(stored_document.object_key)
                self._raise_if_content_conflicts(
                    document,
                    sha256(persisted_content).hexdigest(),
                    len(persisted_content),
                )

            await self._session.commit()
            persisted_documents.append(
                DurableSecFilingDocument.model_validate(stored_document)
            )

        return persisted_documents

    async def find_existing(
        self, identities: list[FilingDocumentIdentity]
    ) -> list[SecFilingDocument]:
        """Look up selected canonical identities with one repository query."""

        for identity in identities:
            validate_filing_document_identity(
                cik=identity.cik,
                accession_number=identity.accession_number,
                document_name=identity.document_name,
            )
        return await self.document_repository.get_by_identities(
            [
                CanonicalFilingDocumentIdentity(
                    cik=identity.cik,
                    accession_number=identity.accession_number,
                    document_name=identity.document_name,
                )
                for identity in identities
            ]
        )

    async def reuse_existing(
        self, documents: list[SecFilingDocument]
    ) -> list[DurableSecFilingDocument]:
        """Verify already-held immutable SEC evidence."""

        reused = []
        for document in documents:
            persisted_content = await self.storage.read(document.object_key)
            actual_checksum = sha256(persisted_content).hexdigest()
            if (
                actual_checksum != document.content_sha256
                or len(persisted_content) != document.content_length
            ):
                raise FilingDocumentConflictError(
                    cik=document.cik,
                    accession_number=document.accession_number,
                    document_name=document.document_name,
                    existing_checksum=document.content_sha256,
                    incoming_checksum=actual_checksum,
                    existing_length=document.content_length,
                    incoming_length=len(persisted_content),
                )
            reused.append(DurableSecFilingDocument.model_validate(document))
        return reused

    @staticmethod
    def _raise_if_content_conflicts(
        document: RetrievedDocument,
        existing_checksum: str,
        existing_length: int,
    ) -> None:
        if (
            existing_checksum != document.sha256
            or existing_length != document.content_length
        ):
            raise FilingDocumentConflictError(
                cik=document.identity.cik,
                accession_number=document.identity.accession_number,
                document_name=document.identity.document_name,
                existing_checksum=existing_checksum,
                incoming_checksum=document.sha256,
                existing_length=existing_length,
                incoming_length=document.content_length,
            )

    def construct_raw_object_key(self, document: RetrievedDocument) -> str:
        """Return the relative Document-layer object key for one SEC document."""

        return (
            "documents/sec_edgar/"
            f"cik={document.identity.cik}/"
            f"accession={document.identity.accession_number}/"
            f"{document.identity.document_name}"
        )

    def create_document_request(
        self,
        document: RetrievedDocument,
        object_key: str,
        object_uri: str,
    ) -> CreateSecFilingDocument:
        """Build the database-independent persistence request for a document."""

        return CreateSecFilingDocument(
            cik=document.identity.cik,
            accession_number=document.identity.accession_number,
            document_name=document.identity.document_name,
            form_type=document.filing_metadata.form_type,
            filing_date=date.fromisoformat(document.filing_metadata.filing_date),
            object_key=object_key,
            object_uri=object_uri,
            content_sha256=document.sha256,
            content_length=document.content_length,
            content_type=document.content_type,
            source_url=document.source_url,
            downloaded_at=document.downloaded_at,
            submission_metadata=document.filing_metadata.submission_metadata,
        )
