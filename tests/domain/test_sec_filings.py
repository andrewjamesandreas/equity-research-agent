"""Every SEC stage agrees on which filing is latest."""

from datetime import datetime, timezone
from unittest.mock import AsyncMock

from app.external_apis.adapters.sec_edgar.acquisition import (
    FilingDocumentIdentity,
    FilingIdentity,
    FilingMetadata,
    SECEdgarAcquisition,
    SelectedFilingDocument,
)
from app.external_apis.adapters.sec_edgar.catalog import FilingPayload
from app.external_apis.adapters.sec_edgar.filing_selection_policy import (
    FilingSelectionPolicy,
)
from app.external_apis.adapters.sec_edgar.http_client import SecEdgarHttpClient
from app.services.documents.sec_edgar.processing import _required_selections
from app.services.research_jobs.sec_evidence.retrieval_configuration import (
    LatestFilingsPolicy,
)
from app.services.research_jobs.sec_evidence.retrieval_scope import (
    RetrievalScopeDocument,
    select_latest_filings,
)

CIK = "0000320193"


def _payload(accession_number: str, filing_date: str, accepted: str) -> FilingPayload:
    return FilingPayload.model_validate(
        {
            "accession_number": accession_number,
            "filing_date": filing_date,
            "report_date": "2024-12-31",
            "acceptance_date_time": accepted,
            "act": "34",
            "form": "10-K",
            "file_number": "001-36743",
            "film_number": "25612345",
            "core_type": "10-K",
            "primary_document": "annual.htm",
            "primary_document_description": "10-K",
            "items": "",
            "is_xbrl": "1",
            "is_in_line_xbrl": "1",
        }
    )


def test_acquisition_scope_and_processing_pick_the_same_latest_filing_when_filing_date_and_acceptance_disagree() -> (
    None
):
    # 000009 has the later filing date, but both newest filings were accepted
    # at the same instant in different formats, so the lower accession wins.
    payloads = {
        FilingIdentity(CIK, f"{CIK}-25-{suffix}"): _payload(
            f"{CIK}-25-{suffix}", filing_date, accepted
        )
        for suffix, filing_date, accepted in [
            ("000001", "2025-01-02", "2025-01-02T16:30:00.000Z"),
            ("000009", "2025-02-04", "2025-02-03T23:00:00.000Z"),
            ("000007", "2025-02-03", "2025-02-03T18:00:00-05:00"),
        ]
    }
    acquisition = SECEdgarAcquisition(
        ticker="aapl",
        client=AsyncMock(spec=SecEdgarHttpClient),
        policy=FilingSelectionPolicy(
            forms=frozenset({"10-K"}), latest_per_form={"10-K": 1}
        ),
    )
    scope_candidates = [
        RetrievalScopeDocument(
            document_id=index,
            cik=identity.cik,
            accession_number=identity.accession_number,
            document_name=payload.primary_document,
            form_type="10-K",
            accepted_at=datetime.fromisoformat(payload.acceptance_date_time),
        )
        for index, (identity, payload) in enumerate(payloads.items(), start=1)
    ]
    processing_selections = [
        SelectedFilingDocument(
            identity=FilingDocumentIdentity(
                identity.cik, identity.accession_number, payload.primary_document
            ),
            filing_metadata=FilingMetadata(
                "10-K", payload.filing_date, payload.model_dump(mode="json")
            ),
        )
        for identity, payload in payloads.items()
    ]

    acquired = acquisition._select_accessions(payloads)
    scope = select_latest_filings(
        scope_candidates,
        policy=LatestFilingsPolicy(per_form={"10-K": 1}),
        cutoff=datetime(2025, 3, 1, tzinfo=timezone.utc),
    )
    required = _required_selections(processing_selections)

    latest = f"{CIK}-25-000007"
    assert [identity.accession_number for identity in acquired] == [latest]
    assert [document.accession_number for document in scope.documents] == [latest]
    assert [selection.identity.accession_number for selection in required] == [latest]
