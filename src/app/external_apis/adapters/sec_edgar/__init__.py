"""Public SEC Edgar provider interface."""

from app.external_apis.adapters.sec_edgar.acquisition import (
    FilingDocumentIdentity,
    FilingMetadata,
    RetrievedDocument,
)


__all__ = [
    "FilingDocumentIdentity",
    "FilingMetadata",
    "RetrievedDocument",
]
