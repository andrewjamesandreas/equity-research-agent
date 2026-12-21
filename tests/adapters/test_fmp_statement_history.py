"""Statement-history acquisition and selection through the FMP facade."""

from datetime import datetime, timezone
from uuid import uuid4

from httpx import AsyncClient, MockTransport, Request, Response
import pytest

from app.external_apis.adapters.fmp import AcquisitionScope, FMPDataset, FMPProvider
from app.external_apis.adapters.fmp.acquisition import FMPAcquisition
from app.domain.standardized_facts import FinancialFactKind
from app.domain.standardized_facts import ProviderPayloadInterpretationError
from app.domain.financial_acquisitions import (
    FinancialAcquisitionCategory,
    FinancialAcquisitionPolicy,
    RawStatementsAcquisition,
)
from app.domain.financial_payloads import (
    DurableProviderPayload,
    ProviderIdentity,
    ProviderPayloadDomain,
)


def _row(year: int, period: str, **overrides: object) -> dict[str, object]:
    month_day = {
        "FY": "12-31",
        "Q1": "03-31",
        "Q2": "06-30",
        "Q3": "09-30",
        "Q4": "12-31",
    }
    return {
        "symbol": "AAPL",
        "period": period,
        "fiscalYear": str(year),
        "date": f"{year}-{month_day[period]}",
        "filingDate": f"{year + 1}-02-01" if period == "FY" else f"{year}-08-01",
        "revenue": year,
        "reportedCurrency": "USD",
        **overrides,
    }


def _history_payloads(
    annual: list[dict[str, object]],
    quarterly: list[dict[str, object]],
    *,
    annual_limit: int = 5,
    quarterly_limit: int = 24,
) -> list[DurableProviderPayload]:
    research_job_id = uuid4()
    return [
        DurableProviderPayload(
            id=index + 1,
            research_job_id=research_job_id,
            provider=ProviderIdentity.FMP,
            domain=ProviderPayloadDomain.FINANCIAL,
            dataset=dataset,
            symbol="AAPL",
            request_params={"symbol": "AAPL", "period": period, "limit": str(limit)},
            raw_data=rows,
            observed_at=datetime(2026, 8, 5, tzinfo=timezone.utc),
        )
        for index, (dataset, period, limit, rows) in enumerate(
            (dataset, period, limit, rows)
            for dataset in (
                FMPDataset.INCOME_STATEMENT,
                FMPDataset.BALANCE_SHEET_STATEMENT,
                FMPDataset.CASH_FLOW_STATEMENT,
            )
            for period, limit, rows in (
                ("annual", annual_limit, annual),
                ("quarter", quarterly_limit, quarterly),
            )
        )
    ]


@pytest.mark.asyncio
async def test_history_acquires_distinct_explicit_annual_and_quarter_requests() -> None:
    requests: list[Request] = []

    def respond(request: Request) -> Response:
        requests.append(request)
        return Response(200, json=[])

    async with AsyncClient(transport=MockTransport(respond)) as client:
        acquisition = FMPAcquisition(apikey="secret", client=client)
        payloads = await acquisition.acquire_statement_history(
            AcquisitionScope(symbol=" aapl ", country="usa")
        )

    assert len(payloads) == 6
    assert {
        (
            payload.dataset,
            payload.request_params["period"],
            payload.request_params["limit"],
        )
        for payload in payloads
    } == {
        (dataset, period, limit)
        for dataset in (
            FMPDataset.INCOME_STATEMENT,
            FMPDataset.BALANCE_SHEET_STATEMENT,
            FMPDataset.CASH_FLOW_STATEMENT,
        )
        for period, limit in (("annual", "5"), ("quarter", "24"))
    }
    assert all(payload.symbol == "AAPL" for payload in payloads)
    assert all(payload.observed_at is not None for payload in payloads)
    assert all("apikey" not in payload.request_params for payload in payloads)
    assert {request.url.params["period"] for request in requests} == {
        "annual",
        "quarter",
    }
    assert all("secret" not in str(request.url) for request in requests)
    assert all(request.headers["apikey"] == "secret" for request in requests)
    assert acquisition.can_reuse_statement_history(
        AcquisitionScope(symbol="aapl", country="usa"), payloads
    )


@pytest.mark.parametrize(
    "overrides,limits",
    [
        ({}, ("5", "5")),
        ({"annual_observations": 8, "quarterly_request_limit": 18}, ("8", "18")),
    ],
    ids=["memo-defaults", "explicit-larger-policy"],
)
async def test_memo_statement_requests_follow_saved_policy(overrides, limits):
    policy = FinancialAcquisitionPolicy(**overrides)
    requests = []

    def respond(request):
        requests.append(request)
        return Response(200, json=[])

    scope = AcquisitionScope(symbol="AAPL", country="USA")
    async with AsyncClient(transport=MockTransport(respond)) as client:
        acquisition = await FMPProvider(
            apikey="secret", client=client
        ).acquire_memo_category(FinancialAcquisitionCategory.STATEMENTS, scope, policy)
    assert len(requests) == 6
    assert {
        (
            request.url.path.rsplit("/", 1)[-1],
            request.url.params["period"],
            request.url.params["limit"],
        )
        for request in requests
    } == {
        (dataset, period, limit)
        for dataset in (
            FMPDataset.INCOME_STATEMENT,
            FMPDataset.BALANCE_SHEET_STATEMENT,
            FMPDataset.CASH_FLOW_STATEMENT,
        )
        for period, limit in zip(("annual", "quarter"), limits, strict=True)
    }
    assert FMPProvider.can_reuse_memo_category(scope, acquisition, policy)


@pytest.mark.parametrize("shallow_index", range(6))
def test_memo_reuse_requires_policy_coverage_for_every_statement_period(shallow_index):
    policy = FinancialAcquisitionPolicy(
        annual_observations=8, quarterly_request_limit=18
    )
    scope = AcquisitionScope(symbol="AAPL", country="USA")
    payloads = _history_payloads([], [], annual_limit=8, quarterly_limit=18)
    assert FMPProvider.can_reuse_memo_category(
        scope,
        RawStatementsAcquisition(payloads=tuple(payloads)),
        policy,
    )
    shallow = payloads[shallow_index]
    payloads[shallow_index] = shallow.model_copy(
        update={
            "request_params": {
                **shallow.request_params,
                "limit": str(int(shallow.request_params["limit"]) - 1),
            }
        }
    )
    assert not FMPProvider.can_reuse_memo_category(
        scope,
        RawStatementsAcquisition(payloads=tuple(payloads)),
        policy,
    )


@pytest.mark.asyncio
async def test_history_duplicate_rows_can_leave_fewer_than_five_annual_observations() -> (
    None
):
    annual_rows = [_row(year, "FY") for year in (2025, 2025, 2024, 2023, 2022, 2021)]

    def respond(request: Request) -> Response:
        rows = annual_rows if request.url.params["period"] == "annual" else []
        return Response(200, json=rows[: int(request.url.params["limit"])])

    async with AsyncClient(transport=MockTransport(respond)) as client:
        raw_payloads = await FMPAcquisition(
            apikey="secret", client=client
        ).acquire_statement_history(AcquisitionScope(symbol="AAPL", country="USA"))
    research_job_id = uuid4()
    payloads = [
        DurableProviderPayload(
            **payload.model_dump(), id=index + 1, research_job_id=research_job_id
        )
        for index, payload in enumerate(raw_payloads)
    ]

    drafts = FMPProvider.interpret_statement_history(payloads)

    for kind in (
        FinancialFactKind.INCOME_STATEMENT,
        FinancialFactKind.BALANCE_SHEET,
        FinancialFactKind.CASH_FLOW,
    ):
        assert {draft.fiscal_year for draft in drafts if draft.kind == kind} == {
            2022,
            2023,
            2024,
            2025,
        }
    assert all(
        len(payload.raw_data) == 5
        for payload in raw_payloads
        if payload.request_params["period"] == "annual"
    )


def test_history_selects_five_annuals_and_interim_prior_year_comparisons() -> None:
    payloads = _history_payloads(
        [_row(year, "FY") for year in (2023, 2020, 2025, 2021, 2024, 2022)],
        [
            _row(year, period)
            for year, period in (
                (2025, "Q3"),
                (2026, "Q2"),
                (2025, "Q1"),
                (2024, "Q2"),
                (2026, "Q1"),
                (2025, "Q2"),
            )
        ],
    )

    drafts = FMPProvider.interpret_statement_history(payloads)

    for kind in (
        FinancialFactKind.INCOME_STATEMENT,
        FinancialFactKind.BALANCE_SHEET,
        FinancialFactKind.CASH_FLOW,
    ):
        assert {
            (draft.fiscal_year, draft.period) for draft in drafts if draft.kind == kind
        } == {
            (2021, "FY"),
            (2022, "FY"),
            (2023, "FY"),
            (2024, "FY"),
            (2025, "FY"),
            (2026, "Q1"),
            (2026, "Q2"),
            (2025, "Q1"),
            (2025, "Q2"),
        }
    selected = next(
        draft
        for draft in drafts
        if draft.kind == FinancialFactKind.INCOME_STATEMENT
        and draft.period == "Q2"
        and draft.fiscal_year == 2026
    )
    assert selected.mapping_metadata["_source"]["provider_payload_id"] == 2
    assert selected.mapping_metadata["_source"]["source_index"] == 1
    assert selected.source_observed_at == datetime(2026, 8, 5, tzinfo=timezone.utc)


def test_latest_annual_report_selects_only_five_annual_observations() -> None:
    payloads = _history_payloads(
        [_row(year, "FY") for year in (2023, 2025, 2021, 2020, 2024, 2022)],
        [_row(2025, "Q4"), _row(2025, "Q2"), _row(2024, "Q2")],
    )

    drafts = FMPProvider.interpret_statement_history(payloads)

    assert len(drafts) == 15
    assert {(draft.fiscal_year, draft.period) for draft in drafts} == {
        (2021, "FY"),
        (2022, "FY"),
        (2023, "FY"),
        (2024, "FY"),
        (2025, "FY"),
    }


@pytest.mark.parametrize("has_annual_baseline", [True, False])
def test_short_history_and_quarterly_only_companies_retain_available_periods(
    has_annual_baseline: bool,
) -> None:
    payloads = _history_payloads(
        [_row(2025, "FY")] if has_annual_baseline else [],
        [_row(2026, "Q2"), _row(2026, "Q1")],
    )

    drafts = FMPProvider.interpret_statement_history(payloads)

    expected = {(2026, "Q1"), (2026, "Q2")}
    if has_annual_baseline:
        expected.add((2025, "FY"))
    for kind in (
        FinancialFactKind.INCOME_STATEMENT,
        FinancialFactKind.BALANCE_SHEET,
        FinancialFactKind.CASH_FLOW,
    ):
        assert {
            (draft.fiscal_year, draft.period) for draft in drafts if draft.kind == kind
        } == expected


def test_duplicate_period_uses_latest_filing_and_preserves_original_source_position() -> (
    None
):
    payloads = _history_payloads(
        [_row(2025, "FY")],
        [
            _row(2026, "Q2", filingDate="2026-08-03", revenue=150),
            _row(2026, "Q1"),
            _row(2026, "Q2", filingDate="2026-08-04", revenue=200),
            _row(2026, "Q2", filingDate="2026-08-01", revenue=100),
        ],
    )

    drafts = FMPProvider.interpret_statement_history(payloads)

    selected = [draft for draft in drafts if draft.period == "Q2"]
    assert len(selected) == 3
    assert all(draft.key_line_items["revenue"] == 200 for draft in selected)
    assert all(
        draft.mapping_metadata["_source"]["source_index"] == 2 for draft in selected
    )


def test_fiscal_year_and_period_end_drive_selection_for_a_noncalendar_company() -> None:
    payloads = _history_payloads(
        [_row(2025, "FY", date="2025-09-27")],
        [
            _row(2026, "Q1", date="2025-12-27"),
            _row(2025, "Q1", date="2024-12-28"),
            _row(2025, "Q4", date="2025-09-27"),
        ],
    )

    drafts = FMPProvider.interpret_statement_history(payloads)

    assert {(draft.fiscal_year, draft.period) for draft in drafts} == {
        (2025, "FY"),
        (2026, "Q1"),
        (2025, "Q1"),
    }


def test_reuse_requires_both_periods_and_sufficient_explicit_request_coverage() -> None:
    provider = FMPProvider()
    scope = AcquisitionScope(symbol="AAPL", country="USA")
    payloads = _history_payloads([_row(2025, "FY")], [])

    assert provider.can_reuse_statement_history(scope, payloads)
    assert not provider.can_reuse_statement_history(
        scope, payloads, annual_observations=6
    )
    assert not provider.can_reuse_statement_history(scope, payloads, quarterly_limit=25)
    assert not provider.can_reuse_statement_history(scope, payloads[::2])
    shallow_annuals = [
        payload.model_copy(
            update={"request_params": {**payload.request_params, "limit": "4"}}
        )
        if payload.request_params["period"] == "annual"
        else payload
        for payload in payloads
    ]
    assert not provider.can_reuse_statement_history(scope, shallow_annuals)
    legacy = [
        payload.model_copy(update={"request_params": {"symbol": "AAPL"}})
        for payload in payloads
    ]
    assert not provider.can_reuse_statement_history(scope, legacy)


@pytest.mark.parametrize(
    "change",
    [
        {"raw_data": [_row(2026, "Q1", symbol="MSFT")]},
        {"research_job_id": uuid4()},
        {"symbol": "MSFT"},
        {"request_params": {"symbol": "MSFT", "period": "quarter", "limit": "24"}},
        {"request_params": {"symbol": "AAPL", "period": "annual", "limit": "5"}},
        {"request_params": {"symbol": "AAPL", "period": "quarter"}},
        {"request_params": {"symbol": "AAPL", "period": "quarter", "limit": "x"}},
        {"raw_data": [_row(2025, "FY")]},
    ],
    ids=[
        "row-symbol",
        "research-job",
        "scope-symbol",
        "request-symbol",
        "duplicate-request",
        "missing-coverage",
        "malformed-coverage",
        "response-period",
    ],
)
def test_history_rejects_mismatched_identity_and_request_metadata(
    change: dict[str, object],
) -> None:
    payloads = _history_payloads([_row(2025, "FY")], [_row(2026, "Q1")])
    payloads[1] = payloads[1].model_copy(update=change)

    with pytest.raises(ProviderPayloadInterpretationError):
        FMPProvider.interpret_statement_history(payloads)


def test_history_rejects_missing_statement_requests() -> None:
    payloads = _history_payloads([_row(2025, "FY")], [_row(2026, "Q1")])

    with pytest.raises(ProviderPayloadInterpretationError):
        FMPProvider.interpret_statement_history(payloads[:-1])


@pytest.mark.parametrize("cadence,period", [("annual", "FY"), ("quarter", "Q3")])
def test_memo_statements_accept_one_cadence_and_ignore_legacy_key_metrics(
    cadence, period
):
    history = _history_payloads([_row(2025, "FY")], [_row(2025, "Q3")])
    available = [item for item in history if item.request_params["period"] == cadence]
    legacy = available[0].model_copy(
        update={"id": 7, "dataset": FMPDataset.KEY_METRICS}
    )

    drafts = FMPProvider.interpret_memo_statements([*available, legacy])

    assert len(drafts) == 3
    assert {draft.period for draft in drafts} == {period}


@pytest.mark.parametrize("has_complete_annual", [False, True])
def test_memo_quarters_use_only_a_complete_annual_as_the_cutoff(has_complete_annual):
    annuals = [_row(2024, "FY")] if has_complete_annual else []
    quarters = [_row(year, "Q3") for year in (2023, 2024, 2025)]
    history = _history_payloads(annuals, quarters)
    income = history[0]
    income.raw_data = [*income.raw_data, _row(2025, "FY")]

    drafts = FMPProvider.interpret_memo_statements(history)

    expected_years = {2024, 2025} if has_complete_annual else {2023, 2024, 2025}
    statement_kinds = (
        FinancialFactKind.INCOME_STATEMENT,
        FinancialFactKind.BALANCE_SHEET,
        FinancialFactKind.CASH_FLOW,
    )
    for kind in statement_kinds:
        assert {
            d.fiscal_year for d in drafts if d.kind == kind and d.period == "Q3"
        } == expected_years
    assert [d.kind for d in drafts if d.fiscal_year == 2025 and d.period == "FY"] == [
        FinancialFactKind.INCOME_STATEMENT
    ]
    expected_annuals = [(FinancialFactKind.INCOME_STATEMENT, 2025, "FY")]
    if has_complete_annual:
        expected_annuals.extend((kind, 2024, "FY") for kind in statement_kinds)
    strict = FMPProvider.interpret_statement_history(history)
    assert sorted((d.kind, d.fiscal_year, d.period) for d in strict) == sorted(
        expected_annuals
    )
