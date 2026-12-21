"""Contract behavior for provider-neutral Standardized Facts."""

from app.domain.standardized_facts import (
    FinancialFactKind,
    ProviderPayloadInterpretationError,
    StandardMetric,
)


def test_contract_exposes_canonical_metrics_and_payload_interpretation_lineage() -> (
    None
):
    error = ProviderPayloadInterpretationError(
        provider="FMP",
        domain="financial",
        dataset="income-statement",
        provider_payload_id=42,
        reason="Missing fiscal year",
    )

    assert FinancialFactKind.INCOME_STATEMENT.value == "income_statement"
    assert StandardMetric.FREE_CASH_FLOW.value == "free_cash_flow"
    assert error.provider == "FMP"
    assert error.domain == "financial"
    assert error.dataset == "income-statement"
    assert error.provider_payload_id == 42
    assert str(error) == (
        "Silver processing failed for provider=FMP domain=financial "
        "dataset=income-statement provider_payload_id=42: Missing fiscal year"
    )
