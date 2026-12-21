"""Score labelled numeric presence in retained Question Assessment prose."""

import json
import re
from decimal import Context, Decimal, localcontext
from pathlib import Path
from typing import Final, Literal

import click
import yaml
from pydantic import BaseModel, ConfigDict

from app.config.strict_yaml_loader import load_yaml_mapping

from app.domain.contract_types import canonical_content_digest
from evaluation.sec_extraction.records import CaseMeasurement, ExtractionRun
from evaluation.sec_extraction.fixtures import (
    NumericOutputField,
)


_BEFORE_NUMBER = r"(?<![\w.,+/–—$£€-])"
_AFTER_NUMBER = r"(?!\w|[.,/–—-][0-9])"
_PROSE_SPACES = str.maketrans("−\u00a0\u202f", "-  ")
_NUMBER_FORMATTING = str.maketrans("", "", ",$£€")
_SPACED_PREFIX = re.compile(r"(?<=[+$£€-])[ \t]+(?=[0-9.+$£€-])")
_UNSIGNED_AMOUNT = r"(?:(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)(?:\.[0-9]+)?|\.[0-9]+)"
_NUMERIC_TOKEN = re.compile(
    _BEFORE_NUMBER + r"(?:[+-]?[$£€]?|[$£€][+-])" + _UNSIGNED_AMOUNT + _AFTER_NUMBER
)
_CITATION_MARKERS = re.compile(
    r"\[\[[^\]\n]*\]\]|\[(?:\^?[0-9]+(?:,[0-9]{3})*|E[0-9]+(?:-S[0-9]+)?)\]"
)
_LINK_DESTINATIONS = re.compile(r"(?<=\])\((?:[^()\n]|\([^()\n]*\))*\)")
_ACCOUNTING_AMOUNT = re.compile(
    r"\([ \t]*([$£€][ \t]*"
    + _UNSIGNED_AMOUNT
    + r"(?:[ \t]*(?:thousand|million|billion|trillion|[kKmMbBtT]))?)[ \t]*\)"
)
_ACCOUNTING_PERCENTAGE = re.compile(
    r"\([ \t]*(" + _UNSIGNED_AMOUNT + r")[ \t]*(?:%[ \t]*\)|\)[ \t]*%)"
)
_DECREASE_PREFIX = re.compile(
    r"\b(?:(?P<negation>no|not|never)[ \t]+)?"
    r"(?:(?:fell|decreased|declined)[ \t]+by|decrease[ \t]+(?:is|of|was))[ \t]+$",
    re.IGNORECASE,
)
_DECREASE_SUFFIX = re.compile(
    r"(?:[ \t]*%)?[ \t]+(?:(?:thousand|million|billion|trillion)[ \t]+)?"
    r"(?:dollars?[ \t]+)?lower(?![\w-])",
    re.IGNORECASE,
)
_NEGATED_AMOUNT = re.compile(r"\b(?:not|never)[ \t]+$", re.IGNORECASE)
_LIST_MARKERS = re.compile(r"^[ \t]*(?:[-+*]|[0-9]+[.)])[ \t]+", re.MULTILINE)
_OUTPUT_FIELDS: tuple[NumericOutputField, ...] = ("answer", "findings")
NUMERIC_COVERAGE_VERSION: Final = "numeric-coverage/v2"


class NumericCoverageCount(BaseModel):
    """Counts and key IDs for one kind of expectation in one output field."""

    model_config = ConfigDict(frozen=True)

    expected: int
    present: int
    present_ids: tuple[str, ...]
    missing_ids: tuple[str, ...]


class FieldNumericCoverage(BaseModel):
    """Keep transcribed amounts and derived changes separately measurable."""

    model_config = ConfigDict(frozen=True)

    source_amounts: NumericCoverageCount
    derived_deltas: NumericCoverageCount


class CaseNumericCoverage(BaseModel):
    """Repeatable coverage results tied to the exact key and saved output."""

    model_config = ConfigDict(frozen=True)

    scorer_version: Literal["numeric-coverage/v1", "numeric-coverage/v2"] = (
        NUMERIC_COVERAGE_VERSION
    )
    case_id: str
    output_digest: str
    key_version: str | None
    key_digest: str | None
    status: Literal["scored", "assessment_failed", "not_applicable"]
    fields: dict[NumericOutputField, FieldNumericCoverage]


def _normalise_prose(text: str) -> str:
    text = _CITATION_MARKERS.sub(" ", _LINK_DESTINATIONS.sub(" ", text))
    return _normalise_amount_spacing(_LIST_MARKERS.sub("", text))


def _normalise_amount_spacing(text: str) -> str:
    """Canonicalise signs and spacing in prose and accepted numeric forms."""
    text = _SPACED_PREFIX.sub("", text.translate(_PROSE_SPACES))
    text = _ACCOUNTING_PERCENTAGE.sub(r"-\1%", text)
    return _ACCOUNTING_AMOUNT.sub(r"-\1", text)


def _stated_decrease(
    statement: str, number: re.Match[str], *, prefix_start: int
) -> bool:
    """Check adjacent decrease wording for an unsigned token.

    Start at the previous token's end, or at the start of the statement for
    its first number.
    """
    prefix = _DECREASE_PREFIX.search(statement, prefix_start, number.start())
    if prefix is not None:
        return prefix["negation"] is None
    return (
        _DECREASE_SUFFIX.match(statement, number.end()) is not None
        and _NEGATED_AMOUNT.search(statement, prefix_start, number.start()) is None
    )


def _numeric_values(prose: tuple[str, ...]) -> tuple[set[Decimal], set[Decimal]]:
    """Return source and delta values, inferring a sign only for deltas."""
    source_values: set[Decimal] = set()
    delta_values: set[Decimal] = set()
    for statement in prose:
        prefix_start = 0
        for number in _NUMERIC_TOKEN.finditer(statement):
            token = number.group().translate(_NUMBER_FORMATTING)
            value = Decimal(token)
            source_values.add(value)
            if not token.startswith(("+", "-")) and _stated_decrease(
                statement, number, prefix_start=prefix_start
            ):
                value = value.copy_negate()
            delta_values.add(value)
            prefix_start = number.end()
    return source_values, delta_values


def _contains_equivalent(prose: tuple[str, ...], forms: tuple[str, ...]) -> bool:
    for form in forms:
        normalised = _normalise_amount_spacing(form.strip())
        literal = re.escape(normalised)
        if normalised[0] in "0123456789.":
            literal = r"[$£€]?" + literal
        pattern = re.compile(_BEFORE_NUMBER + literal + _AFTER_NUMBER)
        if any(pattern.search(statement) for statement in prose):
            return True
    return False


def _coverage(presence: dict[str, bool]) -> NumericCoverageCount:
    return NumericCoverageCount(
        expected=len(presence),
        present=sum(presence.values()),
        present_ids=tuple(key for key, present in presence.items() if present),
        missing_ids=tuple(key for key, present in presence.items() if not present),
    )


def score_numeric_coverage(measurement: CaseMeasurement) -> CaseNumericCoverage:
    """Compare a saved assessment with its labelled figures without any I/O.

    A match establishes numeric presence only. A number may be described with
    the wrong period, entity, unit, or direction and still appear in the output.
    """
    key = measurement.case.numeric_answer_key
    assessment = measurement.assessment
    status: Literal["scored", "assessment_failed", "not_applicable"] = "scored"
    if assessment is None:
        status = "assessment_failed"
    elif key is None or not (key.source_amounts or key.derived_deltas):
        status = "not_applicable"

    statements: dict[NumericOutputField, tuple[str, ...]] = {
        "answer": (_normalise_prose(assessment.answer),)
        if assessment and assessment.answer
        else (),
        "findings": tuple(
            _normalise_prose(item.statement) for item in assessment.findings
        )
        if assessment
        else (),
    }
    fields: dict[NumericOutputField, FieldNumericCoverage] = {}
    if key is not None:
        amounts = {item.expectation_id: item.value for item in key.source_amounts}
        # The label contract allows 24 digits. One extra carry still fits here.
        with localcontext(Context(prec=28)):
            deltas = {
                item.expectation_id: amounts[item.later_amount_id]
                - amounts[item.earlier_amount_id]
                for item in key.derived_deltas
            }
        for field in _OUTPUT_FIELDS:
            prose = statements[field]
            source_values, delta_values = _numeric_values(prose)
            fields[field] = FieldNumericCoverage(
                source_amounts=_coverage(
                    {
                        item.expectation_id: item.value in source_values
                        or _contains_equivalent(prose, item.equivalent_forms)
                        for item in key.source_amounts
                        if field in item.fields
                    }
                ),
                derived_deltas=_coverage(
                    {
                        item.expectation_id: deltas[item.expectation_id] in delta_values
                        or _contains_equivalent(prose, item.equivalent_forms)
                        for item in key.derived_deltas
                        if field in item.fields
                    }
                ),
            )
    return CaseNumericCoverage(
        case_id=measurement.case.case_id,
        output_digest=measurement.output_digest,
        key_version=key.version if key else None,
        key_digest=canonical_content_digest(key) if key else None,
        status=status,
        fields=fields,
    )


@click.command("numeric-coverage")
@click.argument("path", type=click.Path(path_type=Path, dir_okay=False, exists=True))
def numeric_coverage_command(path: Path) -> None:
    """Score a saved measurement or evaluation report without model calls."""
    try:
        payload = load_yaml_mapping(path)
        if "run" in payload or "cases" in payload:
            cases = ExtractionRun.model_validate(payload.get("run", payload)).cases
        else:
            cases = (CaseMeasurement.model_validate(payload),)
        scores = [
            score_numeric_coverage(case).model_dump(mode="json") for case in cases
        ]
    except (OSError, ValueError, yaml.YAMLError) as error:
        raise click.ClickException(str(error)) from error
    click.echo(json.dumps({"cases": scores}, indent=2, ensure_ascii=False))
