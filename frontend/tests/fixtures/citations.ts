import type { SavedMemo } from "../../src/api/research";

export const passageId = "11111111-1111-4111-8111-111111111111";
export const financialId = "22222222-2222-4222-8222-222222222222";
export const setId = "33333333-3333-4333-8333-333333333333";
export const chunk =
  "Before 🪴 Exact saved excerpt. After the qualification. Exact saved excerpt.";

export function citedMemo(jobId: string): SavedMemo {
  return {
    memo_id: "44444444-4444-4444-8444-444444444444",
    research_job_id: jobId,
    ticker: "AAPL",
    created_at: "2026-11-12T10:00:00Z",
    completed_at: "2026-11-12T10:05:00Z",
    research_memo: `# Saved company view\n\nA precise claim [[passage:${passageId}]].\n\n| Metric | Evidence |\n| --- | --- |\n| Revenue | [[financial:${financialId}]] |\n\nRepeated [[passage:${passageId}]].`,
    assumptions: [
      {
        premise: "A saved premise.",
        basis: `Saved basis [[passage:${passageId}]].`,
        uncertainty: "Demand is uncertain.",
        implications: "Cash flow may change.",
      },
    ],
    ranked_research_backlog: [
      {
        question: "First saved question?",
        impact: "high",
        uncertainty: "high",
        rationale: "Preserved reasoning.",
        evidence_needed: `Saved observation [[financial:${financialId}]].`,
        possible_implications: "Preserved implications.",
      },
    ],
    cited_passages: [
      {
        passage_id: passageId,
        assessment_id: "55555555-5555-4555-8555-555555555555",
        packet_id: "66666666-6666-4666-8666-666666666666",
        evidence_ref: "evidence-1",
        exact_excerpt: "Exact saved excerpt.",
        start_offset: 9,
        end_offset: 29,
        coordinate_space: "stored_chunk_text_unicode_code_points",
        source: {
          chunk_id: "saved-chunk-1",
          operation_id: "77777777-7777-4777-8777-777777777777",
          content: chunk,
          chunk_content_sha256: "a".repeat(64),
          document_id: 41,
          document_sha256: "b".repeat(64),
          source_url: "https://www.sec.gov/Archives/edgar/data/1/example.htm",
          cik: "0000000001",
          accession_number: "0000000001-26-000001",
          document_name: "example.htm",
          form_type: "10-K",
          filing_date: "2026-02-15",
          reporting_period: "2025-12-31",
          filing_section: "item_1",
          section_path: "part_i/item_1",
          section_heading: "Business",
          source_anchor: "business",
          part: "I",
          item: "1",
          document_pages: [4, 5],
          start_offset: 100,
          end_offset: 154,
          chunk_index: 2,
          chunking_policy: { version: "test-policy/v1" },
          coordinate_space: "section_text_unicode_code_points",
        },
      },
    ],
    cited_financial_evidence: [
      {
        id: financialId,
        set_id: setId,
        kind: "calculation",
        observation: {
          formula_id: "revenue.growth.v1",
          value: 0.125,
          unit: "fraction",
          currency: null,
          annual_intervals: 1,
          exclusion_reasons: [],
          inputs: [
            {
              symbol: "AAPL",
              kind: "income_statement",
              metric: "revenue",
              value: 112500000,
              unit: "currency",
              currency: "USD",
              fiscal_year: 2025,
              period: "FY",
              fiscal_period_end: "2025-12-31T00:10:00+14:00",
              period_basis: "annual",
              duration_start: null,
              duration_end: null,
              mapping_metadata: {
                revenue: "totalRevenue",
                _source: { provider_payload_id: 12, source_index: 0 },
              },
              exclusion_reasons: [],
            },
            {
              symbol: "AAPL",
              kind: "income_statement",
              metric: "revenue",
              value: 100000000,
              unit: "currency",
              currency: "USD",
              fiscal_year: 2024,
              period: "FY",
              fiscal_period_end: "2024-12-31T00:00:00Z",
              period_basis: "annual",
              duration_start: null,
              duration_end: null,
              mapping_metadata: {
                revenue: "totalRevenue",
                _source: { provider_payload_id: 12, source_index: 1 },
              },
              exclusion_reasons: [],
            },
          ],
        },
        sources: {
          payloads: [
            {
              id: 12,
              research_job_id: jobId,
              provider: "FMP",
              dataset: "income_statement",
              domain: "financial",
              observed_at: "2026-02-16T08:00:00Z",
            },
          ],
        },
        ttm_snapshots: [],
      },
    ],
    financial_analysis: { id: setId, research_job_id: jobId },
  };
}

export function financialObservation(
  kind: "statement" | "quote" | "ttm" | "peer_metric",
  jobId: string,
) {
  const measure = {
    metric: "return_on_equity",
    source_field: "returnOnEquityTTM",
    unit: "ratio",
    value: 0,
    status: "available",
    reason: null,
    definition: "Provider-reported return on equity",
    definition_source: "Saved provider catalogue",
    comparison_eligible: true,
    comparison_reason: null,
  };
  switch (kind) {
    case "statement":
      return {
        kind: "cash_flow",
        symbol: "AAPL",
        period: "Q2",
        fiscal_year: 2025,
        fiscal_period_end: "2025-06-30T00:00:00Z",
        filing_date: "2025-08-01T00:00:00Z",
        currency: "USD",
        period_basis: "year_to_date",
        duration_start: "2025-01-01T00:00:00Z",
        duration_end: "2025-06-30T00:00:00Z",
        source_observed_at: "2025-08-02T12:00:00Z",
        key_line_items: { operating_cash_flow: 0, capital_expenditure: -5 },
        metric_units: {
          operating_cash_flow: "currency",
          capital_expenditure: "currency",
        },
        mapping_metadata: {
          _source: { provider_payload_id: 12 },
          capital_expenditure_sign: "outflow_negative",
        },
      };
    case "quote":
      return {
        symbol: "AAPL",
        market_price: 123,
        currency: null,
        source_observed_at: null,
        mapping_metadata: {},
      };
    case "ttm":
      return {
        id: 14,
        research_job_id: jobId,
        bronze_snapshot_id: 91,
        provider: "FMP",
        dataset: "key_metrics_ttm",
        symbol: "AAPL",
        catalog_version: "fmp/v1",
        source_row_index: 0,
        source_observed_at: "2026-02-16T09:00:00Z",
        reporting_period_end: null,
        acquisition_status: "available",
        currency: null,
        measures: [
          measure,
          {
            ...measure,
            metric: "market_cap",
            source_field: "marketCapTTM",
            unit: "currency",
            value: 2500000,
            definition: "Provider-reported market capitalisation",
          },
        ],
        unavailable_reason: null,
      };
    case "peer_metric":
      return {
        metric: "return_on_equity",
        formula_id: "peer.unweighted_median.v1",
        unit: "ratio",
        currency: null,
        definition: "Provider-reported return on equity",
        subject: {
          symbol: "AAPL",
          bronze_snapshot_id: 91,
          measure,
          exclusion_reasons: [],
        },
        peers: [
          {
            symbol: "MSFT",
            bronze_snapshot_id: 92,
            measure: { ...measure, value: 0.2 },
            exclusion_reasons: [],
          },
          {
            symbol: "GOOG",
            bronze_snapshot_id: null,
            measure: null,
            exclusion_reasons: ["coverage_unavailable"],
          },
        ],
        included_symbols: ["MSFT"],
        excluded_symbols: ["GOOG"],
        valid_count: 1,
        median: null,
        exclusion_reasons: ["insufficient_eligible_peers"],
        limitations: [
          "Provider membership does not establish economic comparability.",
        ],
      };
  }
}
