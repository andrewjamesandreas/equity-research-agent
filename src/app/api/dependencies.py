"""Dependencies for api runs"""

from fastapi import Request

from app.api.filing_tables import FilingTableReader
from app.external_apis.adapters.object_storage import (
    ObjectStorage,
    object_storage_from_settings,
)


def get_object_storage() -> ObjectStorage:
    """Dependency that provides configured object storage."""
    return object_storage_from_settings()


async def get_filing_table_reader(request: Request) -> FilingTableReader:
    """Share one projection cache and download slot within this API worker."""
    if not hasattr(request.app.state, "filing_table_reader"):
        request.app.state.filing_table_reader = FilingTableReader()
    return request.app.state.filing_table_reader
