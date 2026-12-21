# Saved memo reader

[MemoViewer.tsx](MemoViewer.tsx) displays saved Research Memo Markdown, assumptions,
and the Research Backlog in the server's ranked order. The [memo outline](memo-outline.ts)
links to the saved Markdown headings in both public and owned reports. Reading never submits
research or invokes a model.

[MemoMarkdown.tsx](MemoMarkdown.tsx) renders every authored text field through
`react-markdown` and `remark-gfm`. Raw HTML is disabled, unsafe link schemes are
removed, external links use an isolated tab, and remote images render as text
without fetching their URLs. Tables scroll within the reading column.

[citation-markers.ts](citation-markers.ts) transforms ordinary Markdown text
nodes into citation controls for `[[passage:<uuid>]]` and
`[[financial:<uuid>]]`. It leaves code, links, images, and raw HTML contexts inert.
The renderer preserves surrounding text, tables, assumptions, and backlog order.
Unknown, malformed, or ambiguous references stay readable as literal markers.

[CitationWorkspace.tsx](CitationWorkspace.tsx) resolves controls only through the
owned response's cited arrays, validated by the [evidence boundary](../../api/evidence.ts).
Historical SEC-only responses work with their saved evidence. Invalid excerpt
ranges and financial references outside the response's selected publication remain
inactive.

[EvidencePanel.tsx](EvidencePanel.tsx) titles each panel with the citation number
and kind, and has **Close**. SEC citations offer **Lineage**, **Filing table**
when a verified table contains the citation, and **Context** for the filing
details and source link. Financial citations show **Lineage** only.
[CitationLineage.tsx](CitationLineage.tsx) lists only the steps that the saved
data supports: the claim in the memo, the source passage, table, statement or
inputs, and the calculation for calculated and peer values. The panel shows no
quote check because the API doesn't report one yet (`investment-agent-21sx`).
[citation-lineage.ts](citation-lineage.ts) reads the claim sentence, its
section and paragraph, and the previous and next memo citations from the
rendered report. Chart values and question citations have no claim step and
no previous or next links.

[FilingContext.tsx](FilingContext.tsx) opens the full SEC chunk at the cited passage.
Highlighting follows the saved Unicode range, including when the same wording
appears elsewhere in the chunk. The viewer requests table layout when the chunk
contains table separators. Verified tables retain source rows and headers. If
the layout is unavailable or incomplete, the viewer shows the exact saved text.
Select **Context** to see the filing metadata.

[Financial citations](FinancialCitation.tsx) show the reported observation or
calculated value with its saved period. Statements and trailing twelve month
snapshots show their measures. Calculations list their inputs, and peer
comparisons identify the subject, eligible peers and exclusions. The reader
uses the [API display units](../../../../docs/api.md#financial-evidence-and-historical-responses)
for cited values and charts. Older responses without those fields use a shared
fallback. Missing values keep their saved reasons.

Open **Saved source mappings** at the end of the panel to trace each input to
its available provider field, payload or snapshot. A provider period alone
doesn’t establish a verified SEC filing link.

The main report can include a saved line or grouped bar chart between paragraphs.
[SavedChart.tsx](SavedChart.tsx) displays the caption, fiscal periods and units.
Line charts space observations by their fiscal period-end dates.
Open **Values and sources**, then select a value to inspect its financial
evidence in the citation panel. A chart appears only when its standalone
marker, saved comparison and owned financial sources resolve unambiguously.
Memos without charts use the same reading view.

The evidence panel scrolls independently to the right of the memo on desktop and
tablet. Opening a citation keeps the cited sentence at the same reading position
and focuses the evidence heading. If the panel starts too low to show the
excerpt below its lineage, the page scrolls just enough to reveal it.
Links at the foot of the panel open the previous and next memo citations.
If the split narrows a report table, the table scrolls horizontally to show the
cited cell, or its marker if the cell is too wide to fit. On phones, evidence
opens in a full-screen modal dialog with its own scroll area. Close or Escape returns focus to the exact opening
button, including repeated references. Memo identity changes and account
transitions discard selected evidence. Same-job status refreshes preserve the
reading state.

## Memo landing

[MemoLanding.tsx](MemoLanding.tsx) lays out the public memo as board R1. Each
component takes saved memo data as props, so a saved job can reuse them.

| Component | Contents |
| --- | --- |
| `MemoHero` | The headline, the central question as the lede, filing periods and question count, **Read the memo** and **See the questions**, and the first saved chart's last two periods. `meta` and `actions` replace the meta line and the two actions. Phones show the headline, lede and a full-width **Read the memo**, plus a supplied `meta`. |
| `MemoRail` | The memo outline and source filings. |
| `CoverageColumn` | The compact [question tracker](../../components/README.md#question-tracker) linking to **Questions**, and how the memo was checked. `children` replaces both panels. |

[memo-landing.ts](memo-landing.ts) reads the central question from the saved
Markdown and the key figures from saved financial evidence: the latest annual
revenue and operating cash flow, and saved calculations of operating margin
change and diluted earnings per share. A change appears only when a saved
calculation or statement supplies it. Missing figures are left out.

Run the [browser checks](../../../tests/README.md) for evidence, Markdown safety,
keyboard and mobile behaviour, privacy, and reading without new work.
