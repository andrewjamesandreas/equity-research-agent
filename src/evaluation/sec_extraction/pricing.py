"""Model-bound token prices and every extraction cost rule."""

from typing import NamedTuple

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from app.domain.contract_types import NonBlankText
from app.services.research_jobs.question_assessment.configuration import (
    ModelConfiguration,
    QuestionExecutionLimits,
)
from app.services.research_jobs.question_assessment.execution_records import (
    QuestionModelAttempt,
)
from app.services.research_jobs.question_assessment import model_call


class ReportedUsage(NamedTuple):
    """An attempt's provider-reported token counts; None means not reported."""

    input_tokens: int | None
    output_tokens: int | None

    @classmethod
    def of(cls, attempt: QuestionModelAttempt) -> "ReportedUsage":
        """Read the saved usage with production's reported-tokens rule."""
        usage = attempt.usage or {}
        return cls(
            _reported_count(usage.get("input_tokens")),
            _reported_count(usage.get("output_tokens")),
        )

    @property
    def complete(self) -> bool:
        return self.input_tokens is not None and self.output_tokens is not None


def _reported_count(value: JsonValue) -> int | None:
    if not isinstance(value, int) or isinstance(value, bool):
        return None
    return model_call.reported_tokens(value)


class TokenPrices(BaseModel):
    """USD per million tokens; estimates exclude gateway markup and cache discounts.

    Every extraction cost, allowance and charge is priced here.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    input_per_million: float = Field(ge=0, allow_inf_nan=False)
    output_per_million: float = Field(ge=0, allow_inf_nan=False)
    source: NonBlankText
    checked_on: NonBlankText
    # Historical reports predate model-bound prices and remain readable.
    model: NonBlankText | None = None

    def validate_model(self, configuration: ModelConfiguration) -> None:
        """Require the caller's prices to identify its exact configured model."""
        if (
            self.model is None
            or self.model != configuration.model_alias
            or (
                configuration.resolved_model_identity is not None
                and self.model != configuration.resolved_model_identity
            )
        ):
            raise ValueError(
                "New measurements require matching model prices: "
                f"configuration={configuration.model_alias!r}, "
                f"resolved_model={configuration.resolved_model_identity!r}, "
                f"prices.model={self.model!r}; change configuration and prices together"
            )

    def cost(self, input_tokens: int, output_tokens: int) -> float:
        """Return the USD cost of these token counts."""
        return (
            input_tokens * self.input_per_million
            + output_tokens * self.output_per_million
        ) / 1_000_000

    def allowance_cost(self, limits: QuestionExecutionLimits) -> float:
        """Return one invocation's worst case, shared across all its attempts."""
        return self.cost(limits.max_input_tokens, limits.max_output_tokens)

    def attempt_cost(
        self,
        attempt: QuestionModelAttempt,
        *,
        reserve: QuestionExecutionLimits | None = None,
    ) -> float:
        """Price an attempt's reported tokens.

        Args:
            attempt: The provider attempt to price.
            reserve: Limits whose allowance is charged for each token count the
                provider did not report. Without it, unreported counts cost
                nothing, so the result is a known-cost subtotal; check
                `ReportedUsage.complete` before presenting it as the full cost.
        """
        usage = ReportedUsage.of(attempt)
        if reserve is None:
            return self.cost(usage.input_tokens or 0, usage.output_tokens or 0)
        return self.cost(
            reserve.max_input_tokens
            if usage.input_tokens is None
            else usage.input_tokens,
            reserve.max_output_tokens
            if usage.output_tokens is None
            else usage.output_tokens,
        )


def estimate_attempt_costs(
    attempts: tuple[QuestionModelAttempt, ...], prices: TokenPrices
) -> tuple[float | None, float]:
    """Return an optional complete estimate and all known token costs separately."""
    known_cost = sum(prices.attempt_cost(attempt) for attempt in attempts)
    complete = all(ReportedUsage.of(attempt).complete for attempt in attempts)
    return (known_cost if complete else None, known_cost)
