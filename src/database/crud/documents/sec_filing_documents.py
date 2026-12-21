"""Repository for joined SEC Filing Documents."""

from collections.abc import Collection

from sqlalchemy import select, tuple_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.sec_filings import (
    CanonicalFilingDocumentIdentity,
    CreateSecFilingDocument,
    FilingDocumentConflictError,
)
from database.crud.base import SqlAlchemyBaseRepository
from database.documents.models import SecFilingDocument


class SecFilingDocumentRepository(SqlAlchemyBaseRepository[SecFilingDocument]):
    """Persist joined Documents by their stable SEC identity."""

    def __init__(self, session: AsyncSession):
        super().__init__(model=SecFilingDocument, session=session)

    async def get_by_identity(
        self,
        cik: str,
        accession_number: str,
        document_name: str,
    ) -> SecFilingDocument | None:
        """Return the SEC Filing Document matching its canonical identity."""

        statement = select(self.model).where(
            self.model.cik == cik,
            self.model.accession_number == accession_number,
            self.model.document_name == document_name,
        )
        result = await self.session.execute(statement)
        return result.scalar_one_or_none()

    async def get_by_ids(self, ids: Collection[int]) -> list[SecFilingDocument]:
        """Return the SEC Filing Documents found for the given database IDs."""
        statement = select(self.model).where(self.model.id.in_(ids))
        return list(await self.session.scalars(statement))

    async def get_by_identities(
        self,
        identities: list[CanonicalFilingDocumentIdentity],
    ) -> list[SecFilingDocument]:
        """Return all SEC Filing Documents matching canonical identities in bulk."""

        if not identities:
            return []
        statement = select(self.model).where(
            tuple_(
                self.model.cik,
                self.model.accession_number,
                self.model.document_name,
            ).in_(
                [
                    (identity.cik, identity.accession_number, identity.document_name)
                    for identity in identities
                ]
            )
        )
        result = await self.session.execute(statement)
        return list(result.scalars().all())

    async def create_or_get(
        self,
        request: CreateSecFilingDocument,
    ) -> SecFilingDocument:
        """Create immutable evidence, or return the matching held document."""

        async with self.session.begin_nested():
            document = await self.get_by_identity(
                request.cik,
                request.accession_number,
                request.document_name,
            )
            if document is None:
                try:
                    async with self.session.begin_nested():
                        document = SecFilingDocument(**request.model_dump())
                        self.session.add(document)
                        await self.session.flush()
                except IntegrityError:
                    document = await self.get_by_identity(
                        request.cik,
                        request.accession_number,
                        request.document_name,
                    )
                    if document is None:
                        raise

            if (
                document.content_sha256 != request.content_sha256
                or document.content_length != request.content_length
            ):
                raise FilingDocumentConflictError(
                    cik=request.cik,
                    accession_number=request.accession_number,
                    document_name=request.document_name,
                    existing_checksum=document.content_sha256,
                    incoming_checksum=request.content_sha256,
                    existing_length=document.content_length,
                    incoming_length=request.content_length,
                )

        return document
