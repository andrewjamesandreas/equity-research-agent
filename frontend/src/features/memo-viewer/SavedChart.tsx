import { useId } from "react";
import type { MemoChart } from "../../api/charts";
import { useCitations } from "./CitationWorkspace";
import { label, formattedValue } from "./financial-display";
import styles from "./memo-chart.module.css";

// Cobalt leads; the rest step through lightness so series stay apart on porcelain.
const colours = [
  "#2448d8",
  "#0b0d12",
  "#8a93a6",
  "#7f98f0",
  "#c8402a",
  "#4a5163",
  "#16308f",
  "#a8823e",
];
const tick = new Intl.NumberFormat("en-US", {
  notation: "compact",
  maximumSignificantDigits: 3,
});
const percentTick = new Intl.NumberFormat("en-US", {
  style: "percent",
  notation: "compact",
  maximumSignificantDigits: 3,
});

function axisLabel(chart: MemoChart) {
  const { displayUnit } = chart;
  if (displayUnit === "multiple") return "Times";
  if (displayUnit === "currency") return chart.currency || "Currency";
  if (displayUnit === "currency_per_share")
    return [chart.currency || "Currency", "per share"].join(" ");
  if (displayUnit === "percent") return "Percent";
  return label(displayUnit);
}

function formatTick(value: number, unit: string): string {
  if (unit === "percent") return percentTick.format(value);
  const amount = tick.format(value);
  return unit === "multiple" ? amount + "×" : amount;
}

function Plot({ chart }: { chart: MemoChart }) {
  const periods = chart.series[0].points;
  const width = Math.max(500, periods.length * 83 + 94);
  const left = 64,
    right = width - 24,
    top = 14,
    bottom = 207;
  const values = chart.series.flatMap((s) => s.points.map((p) => p.value));
  // Scale before subtraction so the axis also works for mixed signs and a zero-only chart.
  const scale = Math.max(...values.map(Math.abs)) || 1;
  const low = Math.min(0, ...values) / scale;
  const high = Math.max(0, ...values) / scale || (low === 0 ? 1 : 0);
  const y = (value: number) =>
    top + ((high - value / scale) * (bottom - top)) / (high - low);
  const step = (right - left) / periods.length;
  const dates = periods.map((point) => Date.parse(point.period_end));
  const elapsed = dates[dates.length - 1] - dates[0];
  const x = (index: number) =>
    chart.type === "line"
      ? left + 16 + ((dates[index] - dates[0]) / elapsed) * (right - left - 32)
      : left + (index + 0.5) * step;
  // Keep the end labels when a long gap squeezes the intermediate fiscal periods together.
  let lastLabel = -Infinity;
  const ticks = periods.map((point, index) => {
    const position = x(index);
    const gap = Math.max(56, point.period.length * 8);
    if (
      index > 0 &&
      index < periods.length - 1 &&
      (position - lastLabel < gap || x(periods.length - 1) - position < gap)
    )
      return null;
    lastLabel = position;
    return (
      <text
        key={point.period_end}
        x={position}
        y={bottom + 24}
        textAnchor="middle"
      >
        {point.period}
      </text>
    );
  });
  const barWidth = (step * 0.7) / chart.series.length;
  return (
    <div className={styles.plot}>
      <svg
        viewBox={`0 0 ${width} 244`}
        role="img"
        aria-label={`${chart.type === "line" ? "Line" : "Grouped bar"} chart, ${axisLabel(chart)}, ${periods[0].period} to ${periods.at(-1)?.period}`}
        style={{ minWidth: Math.max(320, periods.length * 62) }}
      >
        {[0, 1, 2, 3, 4].map((i) => {
          const value = (high - ((high - low) * i) / 4) * scale;
          const height = y(value);
          return (
            <g key={i}>
              <line
                x1={left}
                x2={right}
                y1={height}
                y2={height}
                className={styles.grid}
              />
              <text
                x={left - 9}
                y={height}
                dominantBaseline="middle"
                textAnchor="end"
              >
                {formatTick(value, chart.displayUnit)}
              </text>
            </g>
          );
        })}
        <line
          x1={left}
          x2={right}
          y1={y(0)}
          y2={y(0)}
          className={styles.baseline}
        />
        {ticks}
        {chart.series.map((series, i) => (
          <g key={series.metric} fill={colours[i]}>
            {chart.type === "line" && (
              <polyline
                points={series.points
                  .map((p, j) => `${x(j)},${y(p.value)}`)
                  .join(" ")}
                stroke={colours[i]}
                strokeWidth="2.6"
                fill="none"
                strokeDasharray={i % 2 ? "6 3" : undefined}
              />
            )}
            {series.points.map((point, j) => {
              const description = `${label(series.metric)}, ${point.period}: ${formattedValue(point.value, chart.displayUnit, chart.currency)}`;
              return chart.type === "line" ? (
                <circle key={j} cx={x(j)} cy={y(point.value)} r="4">
                  <title>{description}</title>
                </circle>
              ) : (
                <rect
                  key={j}
                  x={x(j) - step * 0.35 + i * barWidth}
                  width={barWidth * 0.92}
                  y={Math.min(y(0), y(point.value))}
                  height={Math.abs(y(point.value) - y(0))}
                >
                  <title>{description}</title>
                </rect>
              );
            })}
          </g>
        ))}
      </svg>
    </div>
  );
}

export function SavedChart({ id }: { id: unknown }) {
  const citations = useCitations();
  const titleId = useId();
  const chart = typeof id === "string" ? citations?.charts.get(id) : undefined;
  if (!chart || !citations) return null;
  return (
    <figure className={styles.chart} aria-labelledby={titleId}>
      <figcaption id={titleId}>{chart.caption}</figcaption>
      <div className={styles.legend}>
        {chart.series.map((s, i) => (
          <span key={s.metric}>
            <i aria-hidden="true" style={{ backgroundColor: colours[i] }} />
            {label(s.metric)}
          </span>
        ))}
      </div>
      <div className={styles.units}>{axisLabel(chart)}</div>
      <Plot chart={chart} />
      <details className={styles.data}>
        <summary>Values and sources</summary>
        <div className="memo-table-scroll">
          <table aria-label={`Data for ${chart.caption}`}>
            <thead>
              <tr>
                <th scope="col">Fiscal period</th>
                {chart.series.map((s) => (
                  <th key={s.metric} scope="col">
                    {label(s.metric)}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {chart.series[0].points.map((period, i) => (
                <tr key={period.period_end}>
                  <th scope="row">
                    {period.period}{" "}
                    <time dateTime={period.period_end}>
                      {period.period_end}
                    </time>
                  </th>
                  {chart.series.map((s) => {
                    const point = s.points[i];
                    const value = formattedValue(
                      point.value,
                      chart.displayUnit,
                      chart.currency,
                    );
                    return (
                      <td key={s.metric}>
                        <button
                          type="button"
                          className={styles.source}
                          aria-label={`Inspect ${label(s.metric)}, ${period.period}, ${value}`}
                          aria-controls="citation-evidence"
                          aria-expanded={
                            citations.selected?.kind === "financial" &&
                            citations.selected.id === point.evidence.id
                          }
                          onClick={(event) =>
                            citations.open(point.evidence, event.currentTarget)
                          }
                        >
                          {value}
                        </button>
                      </td>
                    );
                  })}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </details>
    </figure>
  );
}
