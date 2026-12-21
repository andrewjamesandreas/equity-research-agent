import type { EvidenceRecord, FinancialEvidence } from "../../api/evidence";
import {
  evidenceDisplayUnit,
  record,
  records,
  strings,
} from "../../api/evidence";

function text(value: unknown): string {
  return typeof value === "string" ? value.trim() : "";
}

export function label(value: unknown): string {
  if (/\s/.test(text(value))) return text(value);
  const words = text(value)
    .replace(/\.v\d+$/, "")
    .replace(/[._]/g, " ")
    .trim();
  return words.charAt(0).toUpperCase() + words.slice(1);
}

export function date(value: unknown): string {
  // A fiscal date belongs to the company's calendar, irrespective of reader timezone.
  return text(value).match(/^\d{4}-\d{2}-\d{2}(?=$|T)/)?.[0] ?? "";
}

export function fiscalPeriod(row: EvidenceRecord): string {
  return [text(row.period), row.fiscal_year].filter(Boolean).join(" ");
}

const formulaNames: Record<string, string> = {
  "revenue.cagr.v1": "Compound annual revenue growth",
  "free_cash_flow.ocf_plus_signed_capex.v1": "Reconciled free cash flow",
  "free_cash_flow.reported_minus_reconciled.v1":
    "Reported less reconciled free cash flow",
  "liquidity.current_ratio.v1": "Current ratio",
};
export function financialTitle({
  observation: item,
  evidenceKind,
}: FinancialEvidence): string {
  switch (evidenceKind) {
    case "calculation":
      return (
        formulaNames[text(item.formula_id)] ??
        (label(item.formula_id) || "Financial calculation")
      );
    case "statement": {
      const kind = label(item.kind);
      return kind === "Cash flow"
        ? "Cash flow statement"
        : kind || "Financial statement";
    }
    case "ttm":
      return "Trailing twelve months";
    case "quote":
      return "Market price per share";
    case "peer_metric":
      return [label(item.metric), "peer median"].filter(Boolean).join(" · ");
  }
}

const decimal = new Intl.NumberFormat("en-US", { maximumSignificantDigits: 7 });
const compact = new Intl.NumberFormat("en-US", {
  notation: "compact",
  compactDisplay: "long",
  maximumSignificantDigits: 7,
});
const percent = new Intl.NumberFormat("en-US", {
  style: "percent",
  maximumSignificantDigits: 5,
});

export function formattedValue(
  value: unknown,
  unit: string,
  currency: unknown,
): string {
  if (typeof value !== "number" || !Number.isFinite(value))
    return "Unavailable";
  const amount = decimal.format(value);
  if (unit === "multiple") return amount + "×";
  if (unit === "percent") return percent.format(value);
  if (unit === "percentage_points") return amount + " pp";
  const money = unit === "currency" || unit === "currency_per_share";
  const number =
    (money || unit === "shares") && Math.abs(value) >= 1e6
      ? compact.format(value)
      : amount;
  if (money)
    return [
      text(currency),
      number,
      unit === "currency_per_share" ? "per share" : "",
    ]
      .filter(Boolean)
      .join(" ");
  return [number, unit.replaceAll("_", " ")].filter(Boolean).join(" ");
}

function currencyNotes(
  value: unknown,
  unit: unknown,
  currency: unknown,
): string[] {
  return typeof value === "number" &&
    (unit === "currency" || unit === "currency_per_share") &&
    !text(currency)
    ? ["Currency unavailable."]
    : [];
}

export interface Observation {
  label: string;
  value: string;
  context: EvidenceRecord;
  role?: string;
  notes: string[];
  source: EvidenceRecord;
}

function mappingFor(
  evidence: FinancialEvidence,
  item: EvidenceRecord,
  metric: string,
): EvidenceRecord {
  const metadata = record(item.mapping_metadata) ? item.mapping_metadata : {};
  const field = metadata[metric];
  const info = record(field)
    ? field
    : record(metadata._source)
      ? metadata._source
      : {};
  const payload =
    info.provider_payload_id == null
      ? undefined
      : evidence.payloads.find(
          (entry) => entry.id === info.provider_payload_id,
        );
  return {
    provider: info.provider ?? payload?.provider,
    dataset: info.dataset ?? payload?.dataset,
    source_key:
      info.source_key ?? (typeof field === "string" ? field : undefined),
    source_index: info.source_index,
    provider_payload_id: info.provider_payload_id,
    source_provider_payload_id:
      info.source_provider_payload_id ??
      payload?.source_provider_payload_id ??
      (metric === "market_price"
        ? metadata.source_provider_payload_id
        : undefined),
    observed_at: payload?.observed_at,
    ...(metric === "capital_expenditure"
      ? {
          sign: metadata.capital_expenditure_sign,
          definition_source: metadata.capital_expenditure_definition_source,
        }
      : {}),
  };
}

function snapshotMapping(snapshot: EvidenceRecord): EvidenceRecord {
  return {
    provider: snapshot.provider,
    dataset: snapshot.dataset,
    bronze_snapshot_id: snapshot.bronze_snapshot_id,
    source_row_index: snapshot.source_row_index,
    catalog_version: snapshot.catalog_version,
    source_observed_at: snapshot.source_observed_at,
  };
}

function measureRow(
  evidence: FinancialEvidence,
  measure: EvidenceRecord,
  snapshot: EvidenceRecord,
): Observation {
  return {
    label: label(measure.metric ?? measure.source_field) || "Measure",
    value: formattedValue(
      measure.value,
      evidenceDisplayUnit(
        evidence,
        measure.unit,
        measure.metric ?? measure.source_field,
      ),
      snapshot.currency,
    ),
    context: snapshot,
    notes: [
      ...currencyNotes(measure.value, measure.unit, snapshot.currency),
      text(measure.definition),
      label(measure.reason),
      label(measure.comparison_reason),
    ].filter(Boolean),
    source: {
      ...snapshotMapping(snapshot),
      source_field: measure.source_field,
      definition_source: measure.definition_source,
    },
  };
}

// A statement or TTM reference covers the whole saved record, even if no measures were available.
export function wholeRecordMapping(
  evidence: FinancialEvidence,
): EvidenceRecord {
  const item = evidence.observation;
  if (evidence.evidenceKind === "statement") {
    const metadata = record(item.mapping_metadata) ? item.mapping_metadata : {};
    return {
      ...mappingFor(evidence, item, ""),
      fields: Object.fromEntries(
        Object.entries(metadata).filter(
          ([key]) =>
            record(item.key_line_items) &&
            Object.hasOwn(item.key_line_items, key),
        ),
      ),
      sign: metadata.capital_expenditure_sign,
      definition_source: metadata.capital_expenditure_definition_source,
      source_observed_at: item.source_observed_at,
    };
  }
  return {
    ...snapshotMapping(item),
    fields: Object.fromEntries(
      records(item.measures).flatMap((measure) =>
        typeof measure.source_field === "string"
          ? [
              [
                text(measure.metric) || measure.source_field,
                measure.source_field,
              ],
            ]
          : [],
      ),
    ),
  };
}

export function financialObservations(
  evidence: FinancialEvidence,
): Observation[] {
  const item = evidence.observation;
  switch (evidence.evidenceKind) {
    case "calculation":
      return records(item.inputs).map((input) => ({
        label: label(input.metric) || "Observation",
        value: formattedValue(
          input.value,
          evidenceDisplayUnit(evidence, input.unit, input.metric),
          input.currency,
        ),
        context: input,
        notes: [
          ...currencyNotes(input.value, input.unit, input.currency),
          ...strings(input.exclusion_reasons).map(label),
        ],
        source: mappingFor(evidence, input, text(input.metric)),
      }));
    case "statement": {
      const units = record(item.metric_units) ? item.metric_units : {};
      return Object.entries(
        record(item.key_line_items) ? item.key_line_items : {},
      ).map(([metric, value]) => ({
        label: label(metric),
        value: formattedValue(
          value,
          evidenceDisplayUnit(evidence, units[metric], metric),
          item.currency,
        ),
        context: item,
        notes: currencyNotes(value, units[metric], item.currency),
        source: mappingFor(evidence, item, metric),
      }));
    }
    case "ttm":
      return records(item.measures).map((measure) =>
        measureRow(evidence, measure, item),
      );
    case "peer_metric": {
      const subject = record(item.subject) ? [item.subject] : [];
      return [...subject, ...records(item.peers)].map((peer) => {
        const snapshot =
          peer.bronze_snapshot_id == null
            ? undefined
            : evidence.snapshots.find(
                (entry) =>
                  entry.bronze_snapshot_id === peer.bronze_snapshot_id &&
                  entry.symbol === peer.symbol,
              );
        const context = snapshot ?? {
          symbol: peer.symbol,
          bronze_snapshot_id: peer.bronze_snapshot_id,
        };
        const measure = record(peer.measure)
          ? peer.measure
          : { metric: item.metric };
        const row = measureRow(evidence, measure, context);
        const symbol = text(peer.symbol);
        const role =
          peer === subject[0]
            ? "Subject"
            : strings(item.included_symbols).includes(symbol)
              ? "Included peer"
              : strings(item.excluded_symbols).includes(symbol)
                ? "Excluded peer"
                : "Peer";
        return {
          ...row,
          role,
          notes: [
            ...new Set([
              ...row.notes,
              ...strings(peer.exclusion_reasons).map(label),
            ]),
          ],
        };
      });
    }
    case "quote": {
      const price = {
        label: "Market price per share",
        value: formattedValue(
          item.market_price,
          evidenceDisplayUnit(evidence, "currency_per_share", "market_price"),
          item.currency,
        ),
        context: item,
        notes: [],
        source: mappingFor(evidence, item, "market_price"),
      };
      if (
        !record(item.mapping_metadata) ||
        !record(item.mapping_metadata.currency)
      )
        return [price];

      const currency = mappingFor(evidence, item, "currency");
      const { provider_payload_id: payload, source_index: row } = price.source;
      if (
        typeof payload === "number" &&
        Number.isSafeInteger(payload) &&
        payload > 0 &&
        typeof row === "number" &&
        Number.isSafeInteger(row) &&
        row >= 0 &&
        currency.provider_payload_id === payload &&
        currency.source_index === row
      ) {
        // Both quote fields came from the same identified provider row.
        const source: Record<string, unknown> = {
          ...price.source,
          currency_source_key: currency.source_key,
        };
        for (const [key, value] of Object.entries(currency)) {
          if (key !== "source_key") source[key] ??= value;
        }
        return [{ ...price, source }];
      }
      return [
        price,
        {
          ...price,
          label: "Currency",
          value: text(item.currency),
          source: currency,
        },
      ];
    }
  }
}
