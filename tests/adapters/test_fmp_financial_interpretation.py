"""Financial interpretation behavior at the concrete FMP provider seam."""

from datetime import datetime, timezone
from typing import Any, cast
from uuid import UUID

import pytest

from app.external_apis.adapters.fmp import FMPDataset, FMPProvider
from app.domain.financial_payloads import (
    DurableProviderPayload,
    ProviderIdentity,
    ProviderPayloadDomain,
)
from app.domain.standardized_facts import FinancialFactDraft, FinancialFactKind
from app.domain.standardized_facts import ProviderPayloadInterpretationError

_RESEARCH_JOB_ID = UUID("11111111-1111-1111-1111-111111111111")


def _financial_payload(
    dataset: FMPDataset,
    raw_data: object,
    *,
    payload_id: int,
) -> DurableProviderPayload:
    return DurableProviderPayload(
        id=payload_id,
        research_job_id=_RESEARCH_JOB_ID,
        provider=ProviderIdentity.FMP,
        domain=ProviderPayloadDomain.FINANCIAL,
        dataset=dataset,
        request_params={"symbol": "AAPL", "period": "annual", "limit": "10"},
        symbol="AAPL",
        raw_data=raw_data,
    )


def _complete_financial_payloads() -> list[DurableProviderPayload]:
    common = {
        "date": "2023-09-30",
        "symbol": "AAPL",
        "period": "FY",
        "fiscalYear": "2023",
        "filingDate": "2023-11-03",
    }
    return [
        _financial_payload(
            FMPDataset.INCOME_STATEMENT,
            [
                {
                    **common,
                    "revenue": 383_285_000_000,
                    "netIncome": 96_995_000_000,
                    "random_field": "ancillary_value",
                },
                {
                    **common,
                    "fiscalYear": "2022",
                    "date": "2022-09-24",
                    "filingDate": "2022-10-28",
                    "revenue": 394_328_000_000,
                },
            ],
            payload_id=11,
        ),
        _financial_payload(
            FMPDataset.BALANCE_SHEET_STATEMENT,
            [{**common, "totalDebt": 111_088_000_000}],
            payload_id=12,
        ),
        _financial_payload(
            FMPDataset.CASH_FLOW_STATEMENT,
            [{**common, "freeCashFlow": 99_584_000_000}],
            payload_id=13,
        ),
    ]


def test_fmp_interprets_complete_financial_payloads_as_provider_neutral_drafts() -> (
    None
):
    drafts = FMPProvider.interpret_memo_statements(_complete_financial_payloads())

    assert len(drafts) == 4
    assert all(type(draft) is FinancialFactDraft for draft in drafts)
    assert {draft.kind for draft in drafts} == {
        FinancialFactKind.INCOME_STATEMENT,
        FinancialFactKind.BALANCE_SHEET,
        FinancialFactKind.CASH_FLOW,
    }

    income_draft = next(
        draft
        for draft in drafts
        if draft.kind is FinancialFactKind.INCOME_STATEMENT
        and draft.fiscal_year == 2023
    )
    assert income_draft.symbol == "AAPL"
    assert income_draft.period == "FY"
    assert income_draft.fiscal_period_end.isoformat() == "2023-09-30T00:00:00+00:00"
    assert income_draft.filing_date.isoformat() == "2023-11-03T00:00:00+00:00"
    assert income_draft.key_line_items == {
        "revenue": 383_285_000_000,
        "net_income": 96_995_000_000,
    }
    assert income_draft.ancillary_line_items["random_field"] == "ancillary_value"
    assert income_draft.mapping_metadata == {
        "_source": {
            "provider_payload_id": 11,
            "provider": "FMP",
            "dataset": "income-statement",
            "source_index": 0,
        },
        "revenue": "revenue",
        "net_income": "netIncome",
    }


def _duplicate_payload(
    payloads: list[DurableProviderPayload],
) -> list[DurableProviderPayload]:
    return [*payloads, payloads[0]]


def _extra_payload(
    payloads: list[DurableProviderPayload],
) -> list[DurableProviderPayload]:
    return [
        *payloads,
        _financial_payload(
            FMPDataset.QUOTE,
            [],
            payload_id=14,
        ),
    ]


def _wrong_provider(
    payloads: list[DurableProviderPayload],
) -> list[DurableProviderPayload]:
    cast(Any, payloads[0]).provider = "OTHER"
    return payloads


def _wrong_domain(
    payloads: list[DurableProviderPayload],
) -> list[DurableProviderPayload]:
    payloads[0].domain = ProviderPayloadDomain.MARKET
    return payloads


def _mixed_job(
    payloads: list[DurableProviderPayload],
) -> list[DurableProviderPayload]:
    payloads[0].research_job_id = UUID("22222222-2222-2222-2222-222222222222")
    return payloads


def _mixed_symbol(
    payloads: list[DurableProviderPayload],
) -> list[DurableProviderPayload]:
    payloads[0].symbol = "MSFT"
    return payloads


def _missing_payload_id(
    payloads: list[DurableProviderPayload],
) -> list[DurableProviderPayload]:
    cast(Any, payloads[0]).id = None
    return payloads


@pytest.mark.parametrize(
    "make_incompatible",
    [
        pytest.param(_duplicate_payload, id="duplicate"),
        pytest.param(_extra_payload, id="extra"),
        pytest.param(_wrong_provider, id="wrong-provider"),
        pytest.param(_wrong_domain, id="wrong-domain"),
        pytest.param(_mixed_job, id="mixed-job"),
        pytest.param(_mixed_symbol, id="mixed-symbol"),
        pytest.param(_missing_payload_id, id="missing-payload-id"),
    ],
)
def test_fmp_rejects_incompatible_financial_payload_sets(
    make_incompatible,
) -> None:
    payloads = make_incompatible(_complete_financial_payloads())

    with pytest.raises(ProviderPayloadInterpretationError):
        FMPProvider.interpret_memo_statements(payloads)


_VALID_FINANCIAL_ROW = {
    "date": "2023-09-30",
    "symbol": "AAPL",
    "period": "FY",
    "fiscalYear": "2023",
    "filingDate": "2023-11-03",
    "revenue": 383_285_000_000,
}


@pytest.mark.parametrize(
    ("raw_data", "expected_reason"),
    [
        pytest.param({}, "non-empty list", id="malformed-response"),
        pytest.param([None], "record object", id="malformed-row"),
        pytest.param(
            [{**_VALID_FINANCIAL_ROW, "symbol": None}],
            "symbol",
            id="missing-symbol",
        ),
        pytest.param(
            [{**_VALID_FINANCIAL_ROW, "symbol": "MSFT"}],
            "requested symbol",
            id="wrong-row-symbol",
        ),
        pytest.param(
            [{**_VALID_FINANCIAL_ROW, "period": None}],
            "period",
            id="missing-period",
        ),
        pytest.param(
            [{**_VALID_FINANCIAL_ROW, "fiscalYear": None}],
            "fiscal year",
            id="missing-fiscal-year",
        ),
        pytest.param(
            [{**_VALID_FINANCIAL_ROW, "fiscalYear": "not-a-year"}],
            "fiscal year",
            id="malformed-fiscal-year",
        ),
        pytest.param(
            [{**_VALID_FINANCIAL_ROW, "date": None}],
            "fiscal period end date",
            id="missing-fiscal-period-end-date",
        ),
        pytest.param(
            [{**_VALID_FINANCIAL_ROW, "date": "03/11/2023"}],
            "fiscal period end date",
            id="malformed-fiscal-period-end-date",
        ),
        pytest.param(
            [{**_VALID_FINANCIAL_ROW, "filingDate": None}],
            "filing date",
            id="missing-filing-date",
        ),
        pytest.param(
            [{**_VALID_FINANCIAL_ROW, "filingDate": "03/11/2023"}],
            "filing date",
            id="malformed-filing-date",
        ),
        pytest.param(
            [{**_VALID_FINANCIAL_ROW, "revenue": "383285000000"}],
            "finite number",
            id="non-numeric-standardized-metric",
        ),
        pytest.param(
            [{**_VALID_FINANCIAL_ROW, "revenue": float("nan")}],
            "finite number",
            id="nan-standardized-metric",
        ),
        pytest.param(
            [{**_VALID_FINANCIAL_ROW, "revenue": float("inf")}],
            "finite number",
            id="infinite-standardized-metric",
        ),
    ],
)
def test_fmp_financial_interpretation_rejects_invalid_responses_and_rows(
    raw_data: object,
    expected_reason: str,
) -> None:
    payloads = _complete_financial_payloads()
    income_payload = next(
        payload
        for payload in payloads
        if payload.dataset == FMPDataset.INCOME_STATEMENT
    )
    income_payload.raw_data = raw_data

    with pytest.raises(ProviderPayloadInterpretationError) as exc_info:
        FMPProvider.interpret_memo_statements(payloads)

    assert exc_info.value.provider == "FMP"
    assert exc_info.value.domain == ProviderPayloadDomain.FINANCIAL
    assert exc_info.value.dataset == FMPDataset.INCOME_STATEMENT
    assert exc_info.value.provider_payload_id == 11
    assert expected_reason in exc_info.value.reason


def test_fmp_retains_statement_metadata_raw_signs_and_distinct_diluted_shares() -> None:
    payloads = _complete_financial_payloads()
    observed_at = datetime(2026, 10, 10, 12, tzinfo=timezone.utc)
    income_payload = payloads[0]
    income_payload.observed_at = observed_at
    income_payload.source_provider_payload_id = 2
    income_payload.raw_data = [
        {
            **_VALID_FINANCIAL_ROW,
            "reportedCurrency": "EUR",
            "startDate": "2022-10-01",
            "weightedAverageShsOut": 100,
            "weightedAverageShsOutDil": 110,
            "netIncome": 0,
        }
    ]
    payloads[2].raw_data = [
        {
            **_VALID_FINANCIAL_ROW,
            "period": "Q2",
            "capitalExpenditure": -20,
            "freeCashFlow": 0,
        }
    ]

    payloads[2].request_params["period"] = "quarter"

    drafts = FMPProvider.interpret_memo_statements(payloads)
    income = next(d for d in drafts if d.kind is FinancialFactKind.INCOME_STATEMENT)
    cash_flow = next(d for d in drafts if d.kind is FinancialFactKind.CASH_FLOW)
    balance = next(d for d in drafts if d.kind is FinancialFactKind.BALANCE_SHEET)

    assert income.currency == "EUR"
    assert income.period_basis == "annual"
    assert income.duration_start.isoformat() == "2022-10-01T00:00:00+00:00"
    assert income.duration_end.isoformat() == "2023-09-30T00:00:00+00:00"
    assert income.source_observed_at == observed_at
    assert income.mapping_metadata["_source"] == {
        "provider_payload_id": 11,
        "source_provider_payload_id": 2,
        "provider": "FMP",
        "dataset": "income-statement",
        "source_index": 0,
    }
    assert income.key_line_items["shares_outstanding"] == 100
    assert income.key_line_items["diluted_weighted_average_shares"] == 110
    assert income.key_line_items["net_income"] == 0
    assert income.metric_units["revenue"] == "currency"
    assert income.metric_units["diluted_weighted_average_shares"] == "shares"
    assert cash_flow.currency is None
    assert cash_flow.period_basis is None
    assert cash_flow.duration_start is None
    assert cash_flow.duration_end is None
    assert cash_flow.key_line_items["capital_expenditure"] == -20
    assert cash_flow.key_line_items["free_cash_flow"] == 0
    assert balance.period_basis == "point_in_time"


@pytest.mark.parametrize("period", ["FY", "Q1", "Q2", "Q3", "Q4"])
def test_fmp_does_not_infer_currency_or_duration_from_fiscal_period(
    period: str,
) -> None:
    payloads = _complete_financial_payloads()
    payloads[2].raw_data = [{**_VALID_FINANCIAL_ROW, "period": period}]
    payloads[2].request_params["period"] = "annual" if period == "FY" else "quarter"

    draft = next(
        d
        for d in FMPProvider.interpret_memo_statements(payloads)
        if d.kind is FinancialFactKind.CASH_FLOW
    )

    assert draft.currency is None
    assert draft.duration_start is None
    assert draft.duration_end is None
    assert draft.source_observed_at is None
    if period != "FY":
        assert draft.period_basis is None


def test_fmp_missing_diluted_shares_remain_missing_without_changing_basic_shares() -> (
    None
):
    payloads = _complete_financial_payloads()
    payloads[0].raw_data = [
        {
            **_VALID_FINANCIAL_ROW,
            "weightedAverageShsOut": 100,
            "weightedAverageShsOutDil": None,
        }
    ]

    income = next(
        d
        for d in FMPProvider.interpret_memo_statements(payloads)
        if d.kind is FinancialFactKind.INCOME_STATEMENT
    )

    assert income.key_line_items["shares_outstanding"] == 100
    assert "diluted_weighted_average_shares" not in income.key_line_items
    assert "diluted_weighted_average_shares" not in income.mapping_metadata


@pytest.mark.parametrize(
    "metadata",
    [
        {"reportedCurrency": ""},
        {"reportedCurrency": 1},
        {"startDate": "not-a-date"},
        {"startDate": "2024-01-01"},
    ],
)
def test_fmp_rejects_malformed_financial_metadata_with_source_lineage(metadata) -> None:
    payloads = _complete_financial_payloads()
    payloads[0].raw_data = [{**_VALID_FINANCIAL_ROW, **metadata}]

    with pytest.raises(ProviderPayloadInterpretationError) as exc_info:
        FMPProvider.interpret_memo_statements(payloads)

    assert exc_info.value.provider_payload_id == 11
    assert exc_info.value.dataset == FMPDataset.INCOME_STATEMENT


def test_fmp_cash_flow_sample_establishes_signed_capex_but_no_quarter_duration():
    """FMP's annual endpoint sample establishes sign, not a quarterly convention."""
    import json
    from pathlib import Path

    from app.domain.financial_analysis.cash_flow import calculate_fcf_reconciliation

    sample = json.loads(
        (Path(__file__).parents[1] / "fixtures/fmp_cash_flow_sign.json").read_text()
    )
    payloads = _complete_financial_payloads()
    payloads[2].raw_data = sample["response"]
    cash = next(
        d
        for d in FMPProvider.interpret_memo_statements(payloads)
        if d.kind == FinancialFactKind.CASH_FLOW
    )
    assert cash.mapping_metadata["capital_expenditure_sign"] == "outflow_negative"
    reconciled, discrepancy, spending = calculate_fcf_reconciliation(cash)
    assert reconciled.value == 98_767_000_000
    assert discrepancy.value == 0.0
    assert spending.value == 12_715_000_000

    # Synthetic Q2 label variation: neither annual sample nor quarter label
    # establishes whether a future response represents a discrete or YTD flow.
    payloads[2].raw_data = [{**sample["response"][0], "period": "Q2"}]
    payloads[2].request_params["period"] = "quarter"
    quarter = next(
        d
        for d in FMPProvider.interpret_memo_statements(payloads)
        if d.kind == FinancialFactKind.CASH_FLOW
    )
    assert quarter.period_basis is None
    assert quarter.duration_start is None
    for result in calculate_fcf_reconciliation(quarter):
        assert result.value is None
        assert "unknown_period_basis" in result.exclusion_reasons
