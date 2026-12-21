"""Filing selection policy"""

from datetime import datetime

from pydantic import BaseModel, PositiveInt

from app.domain.sec_filings import SUPPORTED_SEC_FORMS


class FilingSelectionPolicy(BaseModel):
    """Filing selection policy

    Attributes:
        forms: SEC form types to select.
        include_amendments: Whether `/A` amendments of those forms are selected.
        as_of: Latest SEC acceptance time a selected filing may have.
        latest_per_form: Optional maximum number of filings kept per form,
            choosing the most recently accepted within `as_of`. Forms absent
            from the mapping, and every form when it is `None`, keep all
            matching filings. Saved policies without this field select fully.
    """

    forms: frozenset[str] = SUPPORTED_SEC_FORMS
    include_amendments: bool = False
    as_of: datetime | None = None
    latest_per_form: dict[str, PositiveInt] | None = None


filing_selection_policy = FilingSelectionPolicy()
