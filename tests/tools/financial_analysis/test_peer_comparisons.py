"""Pure comparisons retain each peer and its independently eligible measures."""

from datetime import UTC, datetime
from uuid import UUID

import pytest

from app.domain.financial_analysis.peers import compare_peer_ttm
from app.domain.standardized_facts.ttm import (
    SavedTtmFactSnapshot,
    TtmMeasure,
    TtmMeasureStatus,
    TtmMetric,
    TtmUnit,
)
from app.domain.financial_payloads import (
    DurablePeerSetPayload,
    PeerSet,
    ProviderIdentity,
    SavedPeerSet,
    TtmAcquisitionStatus,
)

JOB = UUID("00000000-0000-0000-0000-000000000001")
OBSERVED = datetime(2026, 1, 1, tzinfo=UTC)


def peer_set(*symbols: str) -> SavedPeerSet:
    return SavedPeerSet(
        evidence=DurablePeerSetPayload(
            id=1,
            research_job_id=JOB,
            provider=ProviderIdentity.FMP,
            dataset="stock_peers",
            subject_symbol="SUBJECT",
            request_params={"symbol": "SUBJECT"},
            observed_at=OBSERVED,
            raw_data=[],
        ),
        peer_set=PeerSet(
            subject_symbol="SUBJECT", request_symbols=symbols, exclusions=()
        ),
    )


def measure(
    value: int | float,
    *,
    metric: TtmMetric = TtmMetric.ENTERPRISE_VALUE_TO_REVENUE,
    unit: TtmUnit = TtmUnit.MULTIPLE,
) -> TtmMeasure:
    return TtmMeasure(
        metric=metric,
        source_field=metric.value,
        unit=unit,
        value=value,
        status=TtmMeasureStatus.AVAILABLE,
        reason=None,
        definition=f"Synthetic {metric.value} definition",
        definition_source="synthetic fixture",
        eligibility_rule="finite_same_definition_compatible_units",
        comparison_direction="context_dependent",
        comparison_eligible=True,
        comparison_reason=None,
    )


def snapshot(symbol: str, *measures: TtmMeasure, currency: str | None = "USD"):
    return SavedTtmFactSnapshot(
        id=ord(symbol[0]),
        research_job_id=JOB,
        bronze_snapshot_id=ord(symbol[0]),
        provider=ProviderIdentity.FMP,
        dataset="key_metrics_ttm",
        symbol=symbol,
        catalog_version="synthetic/v1",
        source_row_index=0,
        source_observed_at=OBSERVED,
        acquisition_status=TtmAcquisitionStatus.SUCCESS,
        currency=currency,
        measures=measures,
    )


def test_each_metric_excludes_subject_and_preserves_sources_and_missing_measures():
    result = compare_peer_ttm(
        peer_set("SUBJECT", "A", "B", "C", "A"),
        (
            snapshot("SUBJECT", measure(99)),
            snapshot("A", measure(1)),
            snapshot("B", measure(3)),
            snapshot("C", measure(1000)),
        ),
    )
    assert len(result.metrics) == 42
    multiple = result.metrics[2]
    assert multiple.metric == TtmMetric.ENTERPRISE_VALUE_TO_REVENUE
    assert multiple.median == 3.0
    assert multiple.valid_count == 3
    assert multiple.included_symbols == ("A", "B", "C")
    assert multiple.subject.measure.value == 99
    assert multiple.subject.exclusion_reasons == ("subject_company",)
    assert multiple.peers[2].measure.value == 1000
    assert multiple.peers[2].bronze_snapshot_id == ord("C")
    assert multiple.peers[0].measure.source_field == "enterprise_value_to_revenue"
    assert result.snapshots[0].source_observed_at == OBSERVED
    assert result.peer_set.evidence.id == 1
    assert result.metrics[0].median is None
    assert result.metrics[0].excluded_symbols == ("A", "B", "C")
    assert result.metrics[0].peers[0].exclusion_reasons == ("missing_measure",)


def test_missing_subject_and_partial_peers_keep_per_metric_counts_and_even_median():
    multiple = TtmMetric.ENTERPRISE_VALUE_TO_REVENUE
    signed = TtmMetric.EARNINGS_YIELD
    result = compare_peer_ttm(
        peer_set("A", "B", "C", "D", "E", "F"),
        (
            snapshot("A", measure(1), measure(-0.2, metric=signed, unit=TtmUnit.YIELD)),
            snapshot("B", measure(3), measure(0, metric=signed, unit=TtmUnit.YIELD)),
            snapshot("C", measure(7), measure(0.4, metric=signed, unit=TtmUnit.YIELD)),
            snapshot("D", measure(9)),
            snapshot("E", measure(-5)),
        ),
    )
    by_metric = {item.metric: item for item in result.metrics}
    assert by_metric[multiple].median == 5.0
    assert by_metric[multiple].valid_count == 4
    assert by_metric[multiple].excluded_symbols == ("E", "F")
    assert by_metric[multiple].peers[4].measure.value == -5
    assert by_metric[multiple].peers[4].exclusion_reasons == (
        "nonpositive_valuation_multiple",
    )
    assert "missing_snapshot" in by_metric[multiple].subject.exclusion_reasons
    assert by_metric[signed].median == 0.0
    assert by_metric[signed].valid_count == 3
    assert by_metric[signed].included_symbols == ("A", "B", "C")


def test_missing_subject_does_not_select_arbitrary_incompatible_peer_definitions():
    changed = measure(3).model_copy(update={"definition": "Another denominator"})
    result = compare_peer_ttm(
        peer_set("A", "B", "C", "D"),
        (
            snapshot("A", measure(1)),
            snapshot("B", changed),
            snapshot("C", measure(5)),
            snapshot("D", measure(7)),
        ),
    ).metrics[2]
    assert result.median is None
    assert result.valid_count == 0
    assert all(
        "ambiguous_peer_definition" in peer.exclusion_reasons for peer in result.peers
    )


def test_subject_currency_and_unit_anchor_preserves_incompatible_individual_values():
    metric = TtmMetric.MARKET_CAP

    def amount(value, *, unit=TtmUnit.CURRENCY):
        return measure(value, metric=metric, unit=unit)

    result = compare_peer_ttm(
        peer_set("A", "B", "C", "D", "E", "F"),
        (
            snapshot("SUBJECT", amount(500)),
            snapshot("A", amount(100)),
            snapshot("B", amount(300)),
            snapshot("C", amount(500)),
            snapshot("D", amount(700), currency="EUR"),
            snapshot("E", amount(900), currency=None),
            snapshot("F", amount(1100, unit=TtmUnit.CURRENCY_PER_SHARE)),
        ),
    ).metrics[0]
    assert result.median == 300
    assert result.currency == "USD"
    assert result.valid_count == 3
    assert result.excluded_symbols == ("D", "E", "F")
    assert result.peers[3].measure.value == 700
    assert "incompatible_currency" in result.peers[3].exclusion_reasons
    assert "unknown_currency" in result.peers[4].exclusion_reasons
    assert "incompatible_units" in result.peers[5].exclusion_reasons
    assert "monetary_totals_depend_on_company_size" in result.limitations


def test_every_supported_measure_gets_a_median_and_all_sources_remain_distinct():
    currency_metrics = {
        TtmMetric.MARKET_CAP,
        TtmMetric.ENTERPRISE_VALUE,
        TtmMetric.WORKING_CAPITAL,
        TtmMetric.INVESTED_CAPITAL,
        TtmMetric.AVERAGE_RECEIVABLES,
        TtmMetric.AVERAGE_PAYABLES,
        TtmMetric.AVERAGE_INVENTORY,
        TtmMetric.FREE_CASH_FLOW_TO_EQUITY,
        TtmMetric.FREE_CASH_FLOW_TO_FIRM,
        TtmMetric.TANGIBLE_ASSET_VALUE,
        TtmMetric.NET_CURRENT_ASSET_VALUE,
    }
    per_share = {TtmMetric.GRAHAM_NUMBER, TtmMetric.GRAHAM_NET_NET}
    multiples = {
        TtmMetric.ENTERPRISE_VALUE_TO_REVENUE,
        TtmMetric.ENTERPRISE_VALUE_TO_OPERATING_CASH_FLOW,
        TtmMetric.ENTERPRISE_VALUE_TO_FREE_CASH_FLOW,
        TtmMetric.ENTERPRISE_VALUE_TO_EBITDA,
    }
    days = {
        TtmMetric.DAYS_SALES_OUTSTANDING,
        TtmMetric.DAYS_PAYABLES_OUTSTANDING,
        TtmMetric.DAYS_INVENTORY_OUTSTANDING,
        TtmMetric.OPERATING_CYCLE,
        TtmMetric.CASH_CONVERSION_CYCLE,
    }
    yields = {TtmMetric.EARNINGS_YIELD, TtmMetric.EQUITY_FREE_CASH_FLOW_YIELD}
    units = {metric: TtmUnit.RATIO for metric in TtmMetric}
    for metrics, unit in (
        (currency_metrics, TtmUnit.CURRENCY),
        (per_share, TtmUnit.CURRENCY_PER_SHARE),
        (multiples, TtmUnit.MULTIPLE),
        (days, TtmUnit.DAYS),
        (yields, TtmUnit.YIELD),
    ):
        units.update({metric: unit for metric in metrics})
    sources = tuple(
        snapshot(
            symbol,
            *(
                measure(value, metric=metric, unit=unit)
                for metric, unit in units.items()
            ),
        )
        for symbol, value in (("A", 1), ("B", 5), ("C", 1000))
    )
    result = compare_peer_ttm(peer_set("A", "B", "C"), sources)
    assert len(result.metrics) == 42
    assert all(item.median == 5 and item.valid_count == 3 for item in result.metrics)
    assert {item.unit for item in result.metrics} == set(TtmUnit)
    for metric in (
        TtmMetric.ENTERPRISE_VALUE_TO_FREE_CASH_FLOW,
        TtmMetric.EQUITY_FREE_CASH_FLOW_YIELD,
        TtmMetric.FREE_CASH_FLOW_TO_EQUITY,
        TtmMetric.FREE_CASH_FLOW_TO_FIRM,
    ):
        comparison = next(item for item in result.metrics if item.metric == metric)
        assert comparison.peers[0].measure.source_field == metric.value
        assert comparison.definition == f"Synthetic {metric.value} definition"
    assert (
        "per_share_values_depend_on_share_denomination"
        in next(
            item for item in result.metrics if item.metric == TtmMetric.GRAHAM_NUMBER
        ).limitations
    )


def test_missing_subject_monetary_peers_require_one_known_compatible_currency():
    metric = TtmMetric.GRAHAM_NUMBER
    peers = tuple(
        snapshot(
            symbol,
            measure(value, metric=metric, unit=TtmUnit.CURRENCY_PER_SHARE),
            currency=currency,
        )
        for symbol, value, currency in (
            ("A", 10, "USD"),
            ("B", 20, "USD"),
            ("C", 30, "USD"),
        )
    )
    comparison = compare_peer_ttm(peer_set("A", "B", "C"), peers).metrics[9]
    assert comparison.median == 20
    assert comparison.currency == "USD"
    mixed = (*peers[:2], peers[2].model_copy(update={"currency": "EUR"}))
    comparison = compare_peer_ttm(peer_set("A", "B", "C"), mixed).metrics[9]
    assert comparison.median is None
    assert comparison.valid_count == 0
    assert all(
        "ambiguous_peer_currency" in item.exclusion_reasons for item in comparison.peers
    )
    unknown = tuple(peer.model_copy(update={"currency": None}) for peer in peers)
    comparison = compare_peer_ttm(peer_set("A", "B", "C"), unknown).metrics[9]
    assert comparison.median is None
    assert all(
        "unknown_currency" in item.exclusion_reasons for item in comparison.peers
    )


def test_gap_outcomes_and_unsupported_fields_survive_detached_copying():
    invalid = measure(1).model_copy(
        update={
            "value": None,
            "status": TtmMeasureStatus.INVALID,
            "reason": "invalid_numeric_value",
            "comparison_eligible": False,
            "comparison_reason": "invalid_numeric_value",
        }
    )
    unsupported = measure(1).model_copy(
        update={
            "metric": None,
            "source_field": "futureProviderField",
            "value": None,
            "status": TtmMeasureStatus.UNSUPPORTED,
            "reason": "unsupported_field",
            "comparison_eligible": False,
            "comparison_reason": "unsupported_field",
        }
    )
    failed = snapshot("B").model_copy(
        update={
            "source_row_index": -1,
            "acquisition_status": TtmAcquisitionStatus.REQUEST_FAILED,
            "unavailable_reason": "transport_failure",
        }
    )
    unavailable = snapshot("C").model_copy(
        update={
            "source_row_index": -1,
            "acquisition_status": TtmAcquisitionStatus.UNAVAILABLE,
            "unavailable_reason": "no_ttm_coverage",
        }
    )
    saved = peer_set("A", "B", "C", "D")
    result = compare_peer_ttm(
        saved, (snapshot("A", invalid, unsupported), failed, unavailable)
    )
    comparison = result.metrics[2]
    assert comparison.median is None
    assert comparison.valid_count == 0
    assert comparison.exclusion_reasons == ("fewer_than_three_valid_peers",)
    assert [item.exclusion_reasons for item in comparison.peers] == [
        ("invalid_numeric_value",),
        ("transport_failure",),
        ("no_ttm_coverage",),
        ("missing_snapshot",),
    ]
    assert result.snapshots[0].measures[1].source_field == "futureProviderField"
    assert result.snapshots[1].source_row_index == -1
    assert result.peer_set is not saved
    assert result.snapshots[1] is not failed
    assert comparison.peers[0].measure is not invalid


def test_definitions_and_catalog_versions_require_compatibility_to_subject():
    changed_definition = measure(3).model_copy(
        update={"definition": "Other definition"}
    )
    changed_version = snapshot("C", measure(5)).model_copy(
        update={"catalog_version": "synthetic/v2"}
    )
    comparison = compare_peer_ttm(
        peer_set("A", "B", "C"),
        (
            snapshot("SUBJECT", measure(2)),
            snapshot("A", measure(1)),
            snapshot("B", changed_definition),
            changed_version,
        ),
    ).metrics[2]
    assert comparison.valid_count == 1
    assert comparison.median is None
    assert "incompatible_definition" in comparison.peers[1].exclusion_reasons
    assert "incompatible_catalog_version" in comparison.peers[2].exclusion_reasons
    assert comparison.peers[1].measure.value == 3


def test_empty_peer_set_keeps_subject_values_without_a_benchmark():
    result = compare_peer_ttm(peer_set(), (snapshot("SUBJECT", measure(4)),))
    assert len(result.metrics) == 42
    assert all(
        item.median is None and item.valid_count == 0 and item.peers == ()
        for item in result.metrics
    )
    assert result.metrics[2].subject.measure.value == 4


def test_selected_snapshot_ambiguities_and_ownership_are_rejected():
    original = snapshot("A", measure(1))
    cases = [
        ((original, original), "Duplicate selected TTM snapshot"),
        (
            (original.model_copy(update={"research_job_id": UUID(int=2)}),),
            "ResearchJob",
        ),
        ((snapshot("OUTSIDE", measure(1)),), "outside the saved Peer Set"),
        ((snapshot("A", measure(1), measure(3)),), "Duplicate selected TTM metric"),
    ]
    for snapshots, error in cases:
        with pytest.raises(ValueError, match=error):
            compare_peer_ttm(peer_set("A"), snapshots)


def test_even_median_avoids_intermediate_overflow_and_retains_integer_precision():
    comparison = compare_peer_ttm(
        peer_set("A", "B", "C", "D"),
        tuple(snapshot(symbol, measure(1.6e308)) for symbol in ("A", "B", "C", "D")),
    ).metrics[2]
    assert comparison.median == 1.6e308
    precise = compare_peer_ttm(
        peer_set("A", "B", "C"),
        tuple(
            snapshot(symbol, measure(value))
            for symbol, value in (("A", 2**60), ("B", 2**60 + 1), ("C", 2**60 + 2))
        ),
    ).metrics[2]
    assert precise.median == 2**60 + 1
    assert precise.peers[1].measure.value == 2**60 + 1


def test_missing_subject_reference_comes_from_eligible_peers_not_first_excluded_peer():
    bad = measure(100).model_copy(
        update={"definition": None, "definition_source": None}
    )
    comparison = compare_peer_ttm(
        peer_set("A", "B", "C", "D"),
        (
            snapshot("A", bad),
            snapshot("B", measure(1)),
            snapshot("C", measure(3)),
            snapshot("D", measure(5)),
        ),
    ).metrics[2]
    assert comparison.median == 3
    assert comparison.included_symbols == ("B", "C", "D")
    assert comparison.peers[0].measure.value == 100
    assert "unknown_definition" in comparison.peers[0].exclusion_reasons


def test_blank_membership_and_mismatched_saved_subject_are_rejected():
    with pytest.raises(ValueError, match="nonempty"):
        compare_peer_ttm(peer_set(" "), ())
    saved = peer_set("A")
    changed = saved.model_copy(
        update={
            "peer_set": saved.peer_set.model_copy(update={"subject_symbol": "OTHER"})
        }
    )
    with pytest.raises(ValueError, match="subject"):
        compare_peer_ttm(changed, ())


@pytest.mark.parametrize(
    ("metric", "unit"),
    [
        (TtmMetric.EARNINGS_YIELD, TtmUnit.YIELD),
        (TtmMetric.EQUITY_FREE_CASH_FLOW_YIELD, TtmUnit.YIELD),
        (TtmMetric.RETURN_ON_EQUITY, TtmUnit.RATIO),
        (TtmMetric.RETURN_ON_INVESTED_CAPITAL, TtmUnit.RATIO),
        (TtmMetric.NET_DEBT_TO_EBITDA, TtmUnit.RATIO),
        (TtmMetric.WORKING_CAPITAL, TtmUnit.CURRENCY),
        (TtmMetric.CASH_CONVERSION_CYCLE, TtmUnit.DAYS),
        (TtmMetric.FREE_CASH_FLOW_TO_EQUITY, TtmUnit.CURRENCY),
    ],
)
def test_meaningful_negative_and_zero_measures_remain_eligible(metric, unit):
    result = compare_peer_ttm(
        peer_set("A", "B", "C"),
        tuple(
            snapshot(
                symbol,
                measure(value, metric=metric, unit=unit),
                currency="USD" if unit == TtmUnit.CURRENCY else None,
            )
            for symbol, value in (("A", -10), ("B", -5), ("C", 0))
        ),
    )
    comparison = next(item for item in result.metrics if item.metric == metric)
    assert comparison.median == -5
    assert comparison.valid_count == 3
    assert [item.measure.value for item in comparison.peers] == [-10, -5, 0]


@pytest.mark.parametrize("value", [0, -1])
def test_valuation_multiples_require_positive_values_even_if_mislabelled_as_ratios(
    value,
):
    comparison = compare_peer_ttm(
        peer_set("A", "B", "C"),
        (
            snapshot("A", measure(1)),
            snapshot("B", measure(3)),
            snapshot("C", measure(value, unit=TtmUnit.RATIO)),
        ),
    ).metrics[2]
    assert comparison.median is None
    assert comparison.valid_count == 2
    assert comparison.included_symbols == ("A", "B")
    assert "nonpositive_valuation_multiple" in comparison.peers[2].exclusion_reasons
    assert comparison.peers[2].measure.value == value


def test_direct_membership_construction_cannot_count_case_duplicates_or_subject():
    comparison = compare_peer_ttm(
        peer_set(" subject ", "a", "A", " b ", "B", "c"),
        (
            snapshot("SUBJECT", measure(100)),
            snapshot("A", measure(1)),
            snapshot("B", measure(3)),
            snapshot("C", measure(5)),
        ),
    ).metrics[2]
    assert comparison.median == 3
    assert comparison.valid_count == 3
    assert comparison.included_symbols == ("A", "B", "C")


def test_missing_subject_ambiguous_units_and_catalogs_are_not_resolved_by_majority():
    sources = tuple(
        snapshot(symbol, measure(value))
        for symbol, value in (("A", 1), ("B", 3), ("C", 5), ("D", 7))
    )
    mixed_units = (*sources[:3], snapshot("D", measure(7, unit=TtmUnit.RATIO)))
    comparison = compare_peer_ttm(peer_set("A", "B", "C", "D"), mixed_units).metrics[2]
    assert comparison.median is None
    assert comparison.valid_count == 0
    assert all(
        "ambiguous_peer_units" in item.exclusion_reasons for item in comparison.peers
    )
    mixed_catalogs = (
        *sources[:3],
        sources[3].model_copy(update={"catalog_version": "synthetic/v2"}),
    )
    comparison = compare_peer_ttm(peer_set("A", "B", "C", "D"), mixed_catalogs).metrics[
        2
    ]
    assert comparison.median is None
    assert comparison.valid_count == 0
    assert all(
        "ambiguous_peer_catalog_version" in item.exclusion_reasons
        for item in comparison.peers
    )
