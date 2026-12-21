import {
  evidenceDisplayUnit,
  strings,
  type EvidenceRecord,
  type FinancialEvidence,
} from "../../api/evidence";
import {
  date,
  financialObservations,
  fiscalPeriod,
  financialTitle,
  wholeRecordMapping,
  formattedValue,
  label,
  type Observation,
} from "./financial-display";

function join(values: unknown[]): string {
  return values
    .filter(
      (value) =>
        typeof value === "number" ||
        (typeof value === "string" && value.length),
    )
    .join(" · ");
}

function metadata(rows: [string, unknown][]) {
  return rows.filter(
    ([, value]) => value !== null && value !== undefined && value !== "",
  );
}

function Details({ rows }: { rows: [string, unknown][] }) {
  const saved = metadata(rows);
  return saved.length ? (
    <dl className="evidence-fields">
      {saved.map(([key, value]) => (
        <div key={key}>
          <dt>{key}</dt>
          <dd>
            {typeof value === "object" ? (
              <pre>{JSON.stringify(value, null, 2)}</pre>
            ) : (
              String(value)
            )}
          </dd>
        </div>
      ))}
    </dl>
  ) : null;
}

function period(row: EvidenceRecord) {
  return (
    fiscalPeriod(row) || date(row.fiscal_period_end ?? row.reporting_period_end)
  );
}

function periodSummary(rows: Observation[]) {
  const latestFirst = rows
    .map(({ context }) => context)
    .sort((a, b) =>
      date(b.fiscal_period_end).localeCompare(date(a.fiscal_period_end)),
    );
  const periods = [...new Set(latestFirst.map(period).filter(Boolean))];
  const ordered = latestFirst.every((context) =>
    date(context.fiscal_period_end),
  );
  return periods.join(
    periods.length === 2 && ordered ? " compared with " : ", ",
  );
}

function peerObservationDates(rows: Observation[]): string {
  const included = rows.filter((row) => row.role === "Included peer");
  const dates = included
    .map(({ context }) => date(context.source_observed_at))
    .filter(Boolean)
    .sort();
  if (!dates.length) return "";
  const range =
    dates[0] === dates.at(-1) ? dates[0] : dates[0] + " to " + dates.at(-1);
  return (
    "Peers observed " +
    range +
    (dates.length === included.length
      ? ""
      : ` (${dates.length} of ${included.length} dated)`)
  );
}

function FinancialSummary({
  evidence,
  rows,
}: {
  evidence: FinancialEvidence;
  rows: Observation[];
}) {
  const { observation: item, evidenceKind: kind } = evidence;
  const derived = kind === "calculation" || kind === "peer_metric";
  const provider = rows[0]?.source.provider ?? item.provider;
  const information = [
    derived ? "Calculated" : "Provider observation",
    !derived && provider,
    item.symbol,
    kind === "calculation"
      ? periodSummary(rows)
      : kind === "peer_metric"
        ? peerObservationDates(rows)
        : period(item),
  ];
  if (kind === "ttm" || kind === "quote") {
    const observed = date(item.source_observed_at);
    if (observed) information.push("Observed " + observed);
  }
  const currencyApplies =
    kind === "quote" ||
    item.unit === "currency" ||
    item.unit === "currency_per_share";
  return (
    <>
      {(derived || kind === "quote") && (
        <div className="evidence-value" data-testid="financial-value">
          {kind === "quote"
            ? rows[0].value
            : formattedValue(
                kind === "peer_metric" ? item.median : item.value,
                evidenceDisplayUnit(
                  evidence,
                  item.unit,
                  kind === "peer_metric" ? item.metric : item.formula_id,
                ),
                item.currency,
              )}
        </div>
      )}
      <p className="financial-origin">{join(information)}</p>
      {currencyApplies && !item.currency && (
        <p className="evidence-unavailable">Currency unavailable.</p>
      )}
      {[
        ...strings(item.exclusion_reasons),
        ...strings(item.limitations),
        item.unavailable_reason,
      ]
        .filter(
          (reason): reason is string => typeof reason === "string" && !!reason,
        )
        .map((reason, i) => (
          <p className="evidence-notes" key={i}>
            {label(reason)}
          </p>
        ))}
      {kind === "peer_metric" && (
        <Details rows={[["Eligible peers", item.valid_count]]} />
      )}
      {(kind === "statement" || kind === "ttm") && (
        <PeriodDetails context={item} />
      )}
    </>
  );
}

function PeriodDetails({ context }: { context: EvidenceRecord }) {
  return (
    <Details
      rows={[
        [
          "Period end",
          date(context.fiscal_period_end ?? context.reporting_period_end),
        ],
        ["Period basis", label(context.period_basis)],
        ["Duration start", date(context.duration_start)],
        ["Duration end", date(context.duration_end)],
        ["Filing date", date(context.filing_date)],
      ]}
    />
  );
}

function SourceMappings({
  evidence,
  rows,
}: {
  evidence: FinancialEvidence;
  rows: Observation[];
}) {
  const item = evidence.observation;
  const wholeRecord =
    evidence.evidenceKind === "statement" || evidence.evidenceKind === "ttm";
  const sources = wholeRecord
    ? [
        {
          label: financialTitle(evidence),
          context: item,
          source: wholeRecordMapping(evidence),
        },
      ]
    : rows;
  return (
    <details className="evidence-details">
      <summary>Saved source mappings</summary>
      <ul className="financial-sources">
        {sources.map(({ label: metric, context, source }, index) => {
          const entries = Object.entries(source).filter(
            ([, value]) =>
              value != null &&
              (typeof value !== "object" || Object.keys(value).length > 0),
          );
          const hasMapping = entries.some(([key]) =>
            [
              "provider",
              "dataset",
              "source_key",
              "source_field",
              "provider_payload_id",
              "source_provider_payload_id",
              "bronze_snapshot_id",
              "fields",
            ].includes(key),
          );
          return (
            <li key={index}>
              <strong>
                {join([
                  metric,
                  context.symbol,
                  period(context) || date(context.source_observed_at),
                ])}
              </strong>
              {!hasMapping && <p>Mapping unavailable.</p>}
              {entries.length > 0 && (
                <Details
                  rows={entries.map(([key, value]) => [label(key), value])}
                />
              )}
            </li>
          );
        })}
      </ul>
      {!sources.length && <p>Mapping unavailable.</p>}
      <Details
        rows={[
          ["Formula", item.formula_id],
          ["Annual intervals", item.annual_intervals],
          ["Reference ID", evidence.id],
          ["Financial Analysis Set", evidence.setId],
        ]}
      />
    </details>
  );
}

export function FinancialCitation({
  evidence,
}: {
  evidence: FinancialEvidence;
}) {
  const rows = financialObservations(evidence);
  const kind = evidence.evidenceKind;
  const derived = kind === "calculation" || kind === "peer_metric";
  return (
    <>
      <FinancialSummary evidence={evidence} rows={rows} />
      {kind !== "quote" && (
        <section>
          <h3>{derived ? "Contributing observations" : "Reported measures"}</h3>
          {rows.length ? (
            rows.map((row, index) => (
              <section className="evidence-observation" key={index}>
                <h4>{row.label}</h4>
                <p className="financial-observation-value">{row.value}</p>
                {derived && (
                  <>
                    <p>
                      {join([
                        row.role,
                        row.context.symbol,
                        period(row.context) ||
                          (date(row.context.source_observed_at) &&
                            "Observed " + date(row.context.source_observed_at)),
                        row.source.provider,
                      ])}
                    </p>
                    <PeriodDetails context={row.context} />
                  </>
                )}
                {row.notes.map((note, i) => (
                  <p key={i}>{note}</p>
                ))}
              </section>
            ))
          ) : (
            <p>Observations unavailable.</p>
          )}
        </section>
      )}
      <SourceMappings evidence={evidence} rows={rows} />
    </>
  );
}
