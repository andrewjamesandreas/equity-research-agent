"""Behaviour tests for SEC EDGAR recent-filing acquisition."""

from datetime import datetime, timezone
from hashlib import sha256
from unittest.mock import AsyncMock, call

import pytest
from httpx import ConnectTimeout, HTTPStatusError, Request, Response

from app.external_apis.adapters.sec_edgar import acquisition as acquisition_module
from app.external_apis.adapters.sec_edgar.acquisition import (
    FilingDocumentIdentity,
    FilingDocumentUnavailableError,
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


def _response(
    url: str,
    *,
    json: object | None = None,
    content: bytes = b"",
    content_type: str | None = None,
) -> Response:
    if json is not None:
        return Response(200, json=json, request=Request("GET", url))

    headers = {"content-type": content_type} if content_type else {}
    return Response(
        200,
        content=content,
        headers=headers,
        request=Request("GET", url),
    )


def _recent_filings(
    *, form: str = "10-K", filing_date: str = "2025-02-01"
) -> dict[str, list[str]]:
    return {
        "accessionNumber": ["0000320193-25-000001"],
        "filingDate": [filing_date],
        "reportDate": ["2024-12-31"],
        "acceptanceDateTime": ["2025-02-01T16:30:00.000Z"],
        "act": ["34"],
        "form": [form],
        "fileNumber": ["001-36743"],
        "filmNumber": ["25612345"],
        "core_type": [form],
        "primaryDocument": ["aapl-20241228.htm"],
        "primaryDocDescription": ["10-K"],
        "items": [""],
        "isXBRL": ["1"],
        "isInlineXBRL": ["1"],
    }


def _acquisition(
    client: AsyncMock,
    policy: FilingSelectionPolicy | None = None,
) -> SECEdgarAcquisition:
    return SECEdgarAcquisition(
        ticker="aapl",
        client=client,
        policy=policy or FilingSelectionPolicy(),
    )


def _filing_payload(
    accession_number: str,
    *,
    filing_date: str,
    form: str,
    primary_document: str,
    acceptance_date_time: str | None = None,
) -> FilingPayload:
    return FilingPayload.model_validate(
        {
            "accession_number": accession_number,
            "filing_date": filing_date,
            "report_date": "2024-12-31",
            "acceptance_date_time": acceptance_date_time
            or f"{filing_date}T16:30:00.000Z",
            "act": "34",
            "form": form,
            "file_number": "001-36743",
            "film_number": "25612345",
            "core_type": form,
            "primary_document": primary_document,
            "primary_document_description": form,
            "items": "",
            "is_xbrl": "1",
            "is_in_line_xbrl": "1",
        }
    )


@pytest.mark.asyncio
async def test__resolve_cik_returns_canonical_cik() -> None:
    client = AsyncMock(spec=SecEdgarHttpClient)
    client.get.return_value = _response(
        "https://www.sec.gov/files/company_tickers.json",
        json={"0": {"ticker": "AAPL", "cik_str": 320193}},
    )
    acquisition = _acquisition(client)

    cik = await acquisition._resolve_cik()

    assert cik == "0000320193"
    client.get.assert_awaited_once_with(
        "https://www.sec.gov/files/company_tickers.json"
    )


@pytest.mark.asyncio
async def test__resolve_cik_rejects_an_unknown_ticker() -> None:
    client = AsyncMock(spec=SecEdgarHttpClient)
    client.get.return_value = _response(
        "https://www.sec.gov/files/company_tickers.json",
        json={"0": {"ticker": "MSFT", "cik_str": 789019}},
    )

    with pytest.raises(ValueError, match="Unable to find CIK for ticker AAPL"):
        await _acquisition(client)._resolve_cik()


@pytest.mark.asyncio
async def test__retrieve_sec_submission_metadata_builds_filing_payloads_from_recent_sec_rows() -> (
    None
):
    client = AsyncMock(spec=SecEdgarHttpClient)
    acquisition = _acquisition(client)
    client.get.return_value = _response(
        "https://data.sec.gov/submissions/CIK0000320193.json",
        json={"filings": {"recent": _recent_filings()}},
    )

    filings = await acquisition._retrieve_sec_submission_metadata("0000320193")

    identity = FilingIdentity("0000320193", "0000320193-25-000001")
    assert set(filings) == {identity}
    assert filings[identity].form == "10-K"
    assert filings[identity].primary_document == "aapl-20241228.htm"


@pytest.mark.asyncio
@pytest.mark.parametrize("payload", [{"filings": {}}, {}])
async def test__retrieve_sec_submission_metadata_rejects_a_response_without_recent_filings(
    payload: dict[str, object],
) -> None:
    client = AsyncMock(spec=SecEdgarHttpClient)
    acquisition = _acquisition(client)
    client.get.return_value = _response(
        "https://data.sec.gov/submissions/CIK0000320193.json",
        json=payload,
    )

    with pytest.raises(ValueError, match="No recent filings for aapl"):
        await acquisition._retrieve_sec_submission_metadata("0000320193")


@pytest.mark.asyncio
async def test__retrieve_sec_submission_metadata_still_503_after_retries_raises_the_http_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(acquisition_module, "sleep", AsyncMock())
    url = "https://data.sec.gov/submissions/CIK0000320193.json"
    client = AsyncMock(spec=SecEdgarHttpClient)
    client.get.return_value = Response(503, request=Request("GET", url))

    with pytest.raises(HTTPStatusError):
        await _acquisition(client)._retrieve_sec_submission_metadata("0000320193")

    assert client.get.await_count == 6


@pytest.mark.asyncio
async def test__retrieve_document_returns_validated_bytes_and_document_identity() -> (
    None
):
    client = AsyncMock(spec=SecEdgarHttpClient)
    identity = FilingDocumentIdentity(
        cik="0000320193",
        accession_number="0000320193-25-000001",
        document_name="aapl-20241228.htm",
    )
    url = (
        "https://www.sec.gov/Archives/edgar/data/320193/"
        "000032019325000001/aapl-20241228.htm"
    )
    client.get.return_value = _response(
        url,
        content=b"<html>annual report</html>",
        content_type="text/html; charset=utf-8",
    )

    filing_metadata = FilingMetadata(form_type="10-K", filing_date="2025-02-01")

    document = await _acquisition(client)._retrieve_document(
        identity,
        filing_metadata,
    )

    assert document.identity == identity
    assert document.filing_metadata == filing_metadata
    assert document.content == b"<html>annual report</html>"
    assert document.content_length == 26
    assert document.content_type == "text/html; charset=utf-8"
    assert document.sha256 == sha256(document.content).hexdigest()
    assert document.source_url == url
    assert document.downloaded_at.tzinfo is not None
    client.get.assert_awaited_once_with(url)


@pytest.mark.asyncio
async def test_download_retries_the_same_filing_after_a_gateway_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    identity = FilingDocumentIdentity(
        "0001652044", "0001652044-26-000043", "goog-20260429.htm"
    )
    filing = SelectedFilingDocument(identity, FilingMetadata("8-K", "2026-04-29"))
    url = "https://www.sec.gov/Archives/edgar/data/1652044/000165204426000043/goog-20260429.htm"
    client = AsyncMock(spec=SecEdgarHttpClient)
    client.get.side_effect = [
        Response(504, request=Request("GET", url)),
        _response(url, content=b"<html>filing</html>", content_type="text/html"),
    ]
    monkeypatch.setattr(
        "app.external_apis.adapters.sec_edgar.acquisition.sleep", AsyncMock()
    )

    documents = await _acquisition(client).retrieve_documents([filing])

    assert [document.content for document in documents] == [b"<html>filing</html>"]
    assert client.get.await_args_list == [call(url), call(url)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("content", "content_type", "message"),
    [
        (b"", "text/html", "SEC returned an empty document"),
        (b"pdf", "application/pdf", "Unexpected SEC content type"),
        (
            b"Your request originates from an undeclared automated tool",
            "text/html",
            "SEC returned an error document",
        ),
    ],
)
async def test__retrieve_document_rejects_invalid_sec_responses(
    content: bytes,
    content_type: str,
    message: str,
) -> None:
    client = AsyncMock(spec=SecEdgarHttpClient)
    identity = FilingDocumentIdentity(
        cik="0000320193",
        accession_number="0000320193-25-000001",
        document_name="aapl-20241228.htm",
    )
    url = (
        "https://www.sec.gov/Archives/edgar/data/320193/"
        "000032019325000001/aapl-20241228.htm"
    )
    client.get.return_value = _response(
        url,
        content=content,
        content_type=content_type,
    )

    with pytest.raises(ValueError, match=message):
        await _acquisition(client)._retrieve_document(
            identity,
            FilingMetadata(form_type="10-K", filing_date="2025-02-01"),
        )


def test__select_accessions_applies_form_and_as_of_policy() -> None:
    client = AsyncMock(spec=SecEdgarHttpClient)
    policy = FilingSelectionPolicy(
        forms=frozenset({"10-K"}),
        as_of=datetime(2025, 2, 1, 23, 59, tzinfo=timezone.utc),
    )
    acquisition = _acquisition(client, policy)
    included = FilingIdentity("0000320193", "0000320193-25-000001")
    after_as_of = FilingIdentity("0000320193", "0000320193-25-000002")
    wrong_form = FilingIdentity("0000320193", "0000320193-25-000003")
    accepted_after_cutoff = FilingIdentity("0000320193", "0000320193-25-000004")
    payloads = {
        included: _filing_payload(
            included.accession_number,
            filing_date="2025-02-01",
            form="10-K",
            primary_document="included.htm",
        ),
        after_as_of: _filing_payload(
            after_as_of.accession_number,
            filing_date="2025-02-02",
            form="10-K",
            primary_document="later.htm",
        ),
        wrong_form: _filing_payload(
            wrong_form.accession_number,
            filing_date="2025-02-01",
            form="8-K",
            primary_document="event.htm",
        ),
        accepted_after_cutoff: _filing_payload(
            accepted_after_cutoff.accession_number,
            filing_date="2025-02-01",
            acceptance_date_time="2025-02-02T00:00:01.000Z",
            form="10-K",
            primary_document="after-cutoff.htm",
        ),
    }

    assert acquisition._select_accessions(payloads) == {included: payloads[included]}


def _payloads_by_identity(
    *filings: tuple[str, str, str],
) -> dict[FilingIdentity, FilingPayload]:
    """Build payloads from (accession suffix, form, acceptance time) tuples."""
    return {
        FilingIdentity("0000320193", f"0000320193-25-{suffix}"): _filing_payload(
            f"0000320193-25-{suffix}",
            filing_date=accepted[:10],
            acceptance_date_time=accepted,
            form=form,
            primary_document=f"doc-{suffix}.htm",
        )
        for suffix, form, accepted in filings
    }


def _selected_accession_suffixes(
    selected: dict[FilingIdentity, FilingPayload],
) -> set[str]:
    return {identity.accession_number[-6:] for identity in selected}


def test__select_accessions_keeps_only_the_latest_filings_of_each_limited_form() -> (
    None
):
    policy = FilingSelectionPolicy(
        forms=frozenset({"10-K", "8-K"}), latest_per_form={"10-K": 2}
    )
    payloads = _payloads_by_identity(
        ("000001", "10-K", "2023-02-01T16:30:00.000Z"),
        ("000002", "10-K", "2024-02-01T16:30:00.000Z"),
        ("000003", "10-K", "2025-02-01T16:30:00.000Z"),
        ("000004", "8-K", "2022-05-01T16:30:00.000Z"),
        ("000005", "8-K", "2025-05-01T16:30:00.000Z"),
    )

    selected = _acquisition(
        AsyncMock(spec=SecEdgarHttpClient), policy
    )._select_accessions(payloads)

    assert _selected_accession_suffixes(selected) == {
        "000002",
        "000003",
        "000004",
        "000005",
    }


def test__select_accessions_counts_latest_filings_only_within_as_of() -> None:
    policy = FilingSelectionPolicy(
        forms=frozenset({"10-Q"}),
        as_of=datetime(2025, 6, 1, tzinfo=timezone.utc),
        latest_per_form={"10-Q": 2},
    )
    payloads = _payloads_by_identity(
        ("000001", "10-Q", "2024-11-01T16:30:00.000Z"),
        ("000002", "10-Q", "2025-05-01T16:30:00.000Z"),
        ("000003", "10-Q", "2025-08-01T16:30:00.000Z"),
        ("000004", "10-Q", "2024-08-01T16:30:00.000Z"),
    )

    selected = _acquisition(
        AsyncMock(spec=SecEdgarHttpClient), policy
    )._select_accessions(payloads)

    assert _selected_accession_suffixes(selected) == {"000001", "000002"}


def test__select_accessions_with_saved_policy_lacking_limit_selects_every_filing() -> (
    None
):
    saved_policy = FilingSelectionPolicy.model_validate(
        {"forms": ["10-K"], "include_amendments": False, "as_of": None}
    )
    payloads = _payloads_by_identity(
        ("000001", "10-K", "2023-02-01T16:30:00.000Z"),
        ("000002", "10-K", "2024-02-01T16:30:00.000Z"),
        ("000003", "10-K", "2025-02-01T16:30:00.000Z"),
    )

    selected = _acquisition(
        AsyncMock(spec=SecEdgarHttpClient), saved_policy
    )._select_accessions(payloads)

    assert _selected_accession_suffixes(selected) == {"000001", "000002", "000003"}


@pytest.mark.asyncio
async def test__retrieve_selected_documents_builds_document_identities() -> None:
    client = AsyncMock(spec=SecEdgarHttpClient)
    filing_identity = FilingIdentity("0000320193", "0000320193-25-000001")
    document_url = (
        "https://www.sec.gov/Archives/edgar/data/320193/"
        "000032019325000001/aapl-20241228.htm"
    )
    client.get.return_value = _response(
        document_url,
        content=b"<html>annual report</html>",
        content_type="text/html",
    )
    payloads = {
        filing_identity: _filing_payload(
            filing_identity.accession_number,
            filing_date="2025-02-01",
            form="10-K",
            primary_document="aapl-20241228.htm",
        )
    }

    documents = await _acquisition(client)._retrieve_selected_documents(payloads)

    assert [document.identity for document in documents] == [
        FilingDocumentIdentity(
            cik="0000320193",
            accession_number="0000320193-25-000001",
            document_name="aapl-20241228.htm",
        )
    ]
    assert documents[0].filing_metadata.form_type == "10-K"
    assert documents[0].filing_metadata.filing_date == "2025-02-01"
    assert documents[0].filing_metadata.submission_metadata["accession_number"] == (
        "0000320193-25-000001"
    )


@pytest.mark.asyncio
async def test_acquire_returns_selected_recent_primary_documents() -> None:
    client = AsyncMock(spec=SecEdgarHttpClient)
    document_url = (
        "https://www.sec.gov/Archives/edgar/data/320193/"
        "000032019325000001/aapl-20241228.htm"
    )
    client.get.side_effect = [
        _response(
            "https://www.sec.gov/files/company_tickers.json",
            json={"0": {"ticker": "AAPL", "cik_str": 320193}},
        ),
        _response(
            "https://data.sec.gov/submissions/CIK0000320193.json",
            json={"filings": {"recent": _recent_filings()}},
        ),
        _response(
            document_url,
            content=b"<html>annual report</html>",
            content_type="text/html",
        ),
    ]

    documents = await _acquisition(client).acquire()

    assert [document.identity for document in documents] == [
        FilingDocumentIdentity(
            cik="0000320193",
            accession_number="0000320193-25-000001",
            document_name="aapl-20241228.htm",
        )
    ]
    assert documents[0].filing_metadata.form_type == "10-K"
    assert documents[0].filing_metadata.filing_date == "2025-02-01"
    assert documents[0].filing_metadata.submission_metadata["accession_number"] == (
        "0000320193-25-000001"
    )
    assert [call.args[0] for call in client.get.await_args_list] == [
        "https://www.sec.gov/files/company_tickers.json",
        "https://data.sec.gov/submissions/CIK0000320193.json",
        document_url,
    ]


_DOCUMENT_URL = (
    "https://www.sec.gov/Archives/edgar/data/1063761/"
    "000110465926010999/tm265229d2_8k.htm"
)
_DOCUMENT_IDENTITY = FilingDocumentIdentity(
    "0001063761", "0001104659-26-010999", "tm265229d2_8k.htm"
)


def _selected_document() -> SelectedFilingDocument:
    return SelectedFilingDocument(
        identity=_DOCUMENT_IDENTITY,
        filing_metadata=FilingMetadata(form_type="8-K", filing_date="2026-02-12"),
    )


@pytest.mark.asyncio
async def test_retrieve_documents_reports_a_filing_still_502_after_retries_as_unavailable(
    monkeypatch,
) -> None:
    sleep = AsyncMock()
    monkeypatch.setattr(acquisition_module, "sleep", sleep)
    client = AsyncMock(spec=SecEdgarHttpClient)
    client.get.return_value = Response(502, request=Request("GET", _DOCUMENT_URL))

    with pytest.raises(FilingDocumentUnavailableError) as raised:
        await _acquisition(client).retrieve_documents([_selected_document()])

    assert raised.value.identity == _DOCUMENT_IDENTITY
    assert raised.value.reason == "HTTP 502"
    assert client.get.await_count == 6
    waits = [wait.args[0] for wait in sleep.await_args_list]
    assert [int(wait) for wait in waits] == [1, 2, 4, 8, 8]
    assert 23 <= sum(waits) < 28


@pytest.mark.asyncio
async def test_retrieve_documents_reports_a_filing_still_timing_out_after_retries_as_unavailable(
    monkeypatch,
) -> None:
    monkeypatch.setattr(acquisition_module, "sleep", AsyncMock())
    client = AsyncMock(spec=SecEdgarHttpClient)
    client.get.side_effect = ConnectTimeout("timed out")

    with pytest.raises(FilingDocumentUnavailableError) as raised:
        await _acquisition(client).retrieve_documents([_selected_document()])

    assert raised.value.reason == "ConnectTimeout"


@pytest.mark.asyncio
async def test_retrieve_documents_fails_fast_when_sec_asks_for_a_long_rate_limit_wait() -> (
    None
):
    client = AsyncMock(spec=SecEdgarHttpClient)
    client.get.return_value = Response(
        429, headers={"Retry-After": "600"}, request=Request("GET", _DOCUMENT_URL)
    )

    with pytest.raises(HTTPStatusError):
        await _acquisition(client).retrieve_documents([_selected_document()])


@pytest.mark.asyncio
async def test_retrieve_documents_keeps_a_missing_filing_as_an_http_error() -> None:
    client = AsyncMock(spec=SecEdgarHttpClient)
    client.get.return_value = Response(404, request=Request("GET", _DOCUMENT_URL))

    with pytest.raises(HTTPStatusError):
        await _acquisition(client).retrieve_documents([_selected_document()])


@pytest.mark.asyncio
async def test_retrieve_documents_starts_no_retry_after_the_30_second_budget(
    monkeypatch,
) -> None:
    monkeypatch.setattr(acquisition_module, "sleep", AsyncMock())
    # Each attempt hangs for 20 s before timing out.
    clock = iter(range(0, 200, 20))
    monkeypatch.setattr(acquisition_module, "monotonic", lambda: next(clock))
    client = AsyncMock(spec=SecEdgarHttpClient)
    client.get.side_effect = ConnectTimeout("timed out")

    with pytest.raises(FilingDocumentUnavailableError):
        await _acquisition(client).retrieve_documents([_selected_document()])

    assert client.get.await_count == 2
