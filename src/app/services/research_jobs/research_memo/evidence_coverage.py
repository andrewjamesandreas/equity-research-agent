"""Use saved SEC and financial coverage to constrain the memo's disclosures."""

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from typing import Self
from uuid import UUID

from markdown_it import MarkdownIt
from markdown_it.token import Token
from pydantic import BaseModel, ConfigDict

from app.domain.financial_analysis import peers, results
from app.domain.standardized_facts import drafts, ttm
from app.domain import financial_analysis_sets
from app.services.research_jobs.research_memo.charts import (
    ResolvedMemoChart,
    markdown_source_lines,
)
from app.services.research_jobs.research_memo.inputs import ResearchMemoInput

_MARKDOWN = MarkdownIt("commonmark").enable("strikethrough")
_CONTAINER_PREFIX = re.compile(
    r"[ \t]*(?:>|(?P<item>[-+*]|\d{1,9}[.)])(?=[ \t]))[ \t]*"
)
_VALUATION_GAP = (
    "The selected financial evidence did not supply a comparable trading multiple "
    "for both the company and a named peer."
)


@dataclass(frozen=True)
class StatementPeriod:
    fiscal_year: int
    period: str
    fiscal_period_end: date

    @classmethod
    def from_observation(
        cls, observation: drafts.FinancialFactDraft | results.CalculationInput
    ) -> Self:
        """Copy the actual fiscal period from one saved statement or formula input."""
        return cls(
            observation.fiscal_year,
            observation.period,
            observation.fiscal_period_end.date(),
        )

    def label(self) -> str:
        """Use the reporting label and fiscal year recorded by the statement."""
        separator = "" if self.period == "FY" else " "
        return f"{self.period}{separator}{self.fiscal_year}"


@dataclass(frozen=True)
class TradingMultipleCoverage:
    metric: ttm.TtmMetric
    eligible_peers: tuple[str, ...]
    saved_median: int | float | None


class MemoEvidenceCoverage(BaseModel):
    """Writer-facing facts describing the usable evidence for this request."""

    model_config = ConfigDict(frozen=True)

    citable_sec_passage_count: int
    statement_periods: tuple[StatementPeriod, ...]
    relative_valuation: tuple[TradingMultipleCoverage, ...]

    def complete_memo(
        self,
        text: str,
        financial: financial_analysis_sets.FinancialAnalysisSet | None,
        *,
        cited_ids: tuple[UUID, ...] = (),
        charts: tuple[ResolvedMemoChart, ...] = (),
    ) -> str:
        """Add the saved coverage disclosures and reject an unsupported section."""
        if self.citable_sec_passage_count and self.relative_valuation:
            return text

        tokens = _MARKDOWN.parse(text)
        headings = [
            (token, _inline_text(tokens[index + 1]))
            for index, token in enumerate(tokens)
            if token.type == "heading_open"
        ]
        if not self.relative_valuation:
            if any(heading.startswith("relative valuation") for _, heading in headings):
                raise ValueError(
                    "Relative Valuation needs an eligible trading multiple"
                )
            notes = next(
                (
                    token
                    for token, heading in headings
                    if token.level == 0 and heading == "supporting notes"
                ),
                None,
            )
            text = _place_valuation_gap(text, tokens, notes)

        if self.citable_sec_passage_count:
            return text

        if financial is None:
            raise ValueError(
                "Memo coverage requires SEC passages or financial evidence"
            )
        disclosure = self._financial_disclosure(financial, cited_ids, charts)
        first = tokens[0] if tokens else None
        if first is None or first.tag != "h1" or first.map is None:
            return f"{disclosure}\n\n{text}"
        return _insert_after_line(text, first.map[1], disclosure)

    def _financial_disclosure(
        self,
        financial: financial_analysis_sets.FinancialAnalysisSet,
        cited_ids: tuple[UUID, ...],
        charts: tuple[ResolvedMemoChart, ...],
    ) -> str:
        ids = set(cited_ids)
        ids.update(item for chart in charts for item in chart.evidence_ids)
        periods = set()
        kinds = set()
        for reference_id in ids:
            locator, observation = financial.locate_observation(reference_id)
            kinds.add(locator.kind)
            if isinstance(observation, drafts.FinancialFactDraft):
                periods.add(StatementPeriod.from_observation(observation))
            elif isinstance(observation, results.CalculationResult):
                periods.update(
                    StatementPeriod.from_observation(item)
                    for item in observation.inputs
                )

        if periods:
            basis = f"The memo uses reported financial statements for {_period_labels(periods)}."
        else:
            context = []
            if "quote" in kinds:
                context.append("market quote")
            if kinds.intersection({"ttm", "peer_metric"}):
                context.append("trailing-twelve-month")
            context_sentence = (
                f"The memo cites {' and '.join(context)} observations. "
                if context
                else ""
            )
            basis = (
                f"{context_sentence}Saved statements are available for "
                f"{_period_labels(self.statement_periods)}."
            )
        return f"{basis} Analysis of the filings produced no citable evidence."


def _period_labels(periods: set[StatementPeriod] | tuple[StatementPeriod, ...]) -> str:
    ordered = sorted(
        periods, key=lambda p: (p.fiscal_period_end, p.fiscal_year, p.period)
    )
    return ", ".join(dict.fromkeys(period.label() for period in ordered))


def _inline_text(inline: Token) -> str:
    """Normalize visible text after the Markdown parser removes formatting."""
    content = "".join(
        child.content if child.type in {"text", "code_inline"} else " "
        for child in inline.children or ()
        if child.type in {"text", "code_inline", "softbreak", "hardbreak"}
    )
    return " ".join(content.casefold().split())


def _insert_after_line(text: str, line: int, paragraph: str) -> str:
    lines = markdown_source_lines(text)
    before = "".join(lines[:line]).rstrip("\r\n")
    after = "".join(lines[line:]).lstrip("\r\n")
    return f"{before}\n\n{paragraph}\n\n{after}".rstrip("\r\n")


def _place_valuation_gap(text: str, tokens: list[Token], notes: Token | None) -> str:
    """Keep one application-owned gap paragraph in the supporting notes."""
    lines = markdown_source_lines(text)
    gaps = {
        block.map[0]: block.map[1]
        for block, inline in zip(tokens, tokens[1:])
        if (
            block.type == "paragraph_open"
            and block.map is not None
            and _inline_text(inline) == _VALUATION_GAP.casefold()
        )
    }
    removed = {line for start, end in gaps.items() for line in range(start, end)}
    _retain_list_markers(lines, tokens, gaps, removed)
    text = "".join(line for i, line in enumerate(lines) if i not in removed)
    if notes is not None and notes.map is not None:
        notes_line = notes.map[1] - sum(i < notes.map[1] for i in removed)
        return _insert_after_line(text, notes_line, _VALUATION_GAP)
    text = text.rstrip("\r\n")
    return f"{text}\n\n## Supporting notes\n\n{_VALUATION_GAP}"


def _retain_list_markers(
    lines: list[str], tokens: list[Token], gaps: dict[int, int], removed: set[int]
) -> None:
    """Keep a list item open when its gap paragraph precedes surviving content."""
    items: dict[int, list[int]] = defaultdict(list)
    for token in tokens:
        if token.type == "list_item_open" and token.map is not None:
            start, end = token.map
            if start in gaps:
                items[start].append(end)
    for start, ends in items.items():
        after_gap = gaps[start]
        marker_count = 0
        next_content = after_gap
        for end in ends:
            remaining = next(
                (
                    i
                    for i in range(after_gap, end)
                    if i not in removed and lines[i].strip(" \t\r\n>")
                ),
                None,
            )
            if remaining is None:
                break
            marker_count += 1
            next_content = remaining
        if not marker_count:
            continue

        offset = 0
        for prefix in _CONTAINER_PREFIX.finditer(lines[start]):
            if prefix.start() != offset:
                break
            offset = prefix.end()
            if prefix["item"] is not None:
                marker_count -= 1
                if not marker_count:
                    lines[start] = lines[start][:offset] + "\n"
                    removed.discard(start)
                    removed.update(range(after_gap, next_content))
                    break


def project_memo_evidence_coverage(
    assessments: ResearchMemoInput,
    financial: financial_analysis_sets.FinancialAnalysisSet | None,
) -> MemoEvidenceCoverage:
    """Derive source coverage without recalculating comparisons or dates."""
    if financial is None:
        return MemoEvidenceCoverage(
            citable_sec_passage_count=len(assessments.allowed_passages),
            statement_periods=(),
            relative_valuation=(),
        )
    content = financial.content
    periods = {
        StatementPeriod.from_observation(fact)
        for fact in content.preparation.inputs.financial_drafts
    }
    valuation = []
    if content.peer_comparison is not None:
        for comparison in content.peer_comparison.metrics:
            subject = comparison.subject
            if (
                comparison.metric not in peers.VALUATION_MULTIPLES
                or comparison.unit != ttm.TtmUnit.MULTIPLE
                or subject.measure is None
                or not subject.measure.comparison_eligible
                or set(subject.exclusion_reasons) - {"subject_company"}
                or not comparison.included_symbols
            ):
                continue
            valuation.append(
                TradingMultipleCoverage(
                    metric=comparison.metric,
                    eligible_peers=comparison.included_symbols,
                    saved_median=comparison.median
                    if comparison.valid_count >= 3
                    else None,
                )
            )
    return MemoEvidenceCoverage(
        citable_sec_passage_count=len(assessments.allowed_passages),
        statement_periods=tuple(
            sorted(
                periods, key=lambda p: (p.fiscal_period_end, p.fiscal_year, p.period)
            )
        ),
        relative_valuation=tuple(valuation),
    )
