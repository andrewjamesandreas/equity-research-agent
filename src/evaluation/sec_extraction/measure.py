"""Measure each planned case through the production assessment path."""

from datetime import datetime, timezone
from time import perf_counter
from typing import Literal

from evaluation.common import provenance
from evaluation.sec_extraction.checkpoint_contract import (
    RunCheckpoint,
    checkpoint_cause,
)
from evaluation.sec_extraction.plan import EvaluationPlan
from evaluation.sec_extraction.pricing import estimate_attempt_costs
from evaluation.sec_extraction.records import (
    CaseMeasurement,
    ExtractionRun,
    provider_attempts,
)
from app.services.research_jobs.question_assessment.agent import run_question_agent
from app.services.research_jobs.question_assessment.contracts import (
    assess_empty_evidence,
)
from app.services.research_jobs.question_assessment.execution_records import (
    QuestionExecutionError,
)


async def measure_extraction(
    plan: EvaluationPlan,
    *,
    mode: Literal["live", "fake"],
    checkpoint: RunCheckpoint,
) -> ExtractionRun:
    """Run every planned case sequentially through the actual assessment path.

    The plan has already passed preflight, so no case is oversized. Labels never
    enter the question input. Empty evidence uses the production deterministic
    path. Each measurement is saved to `checkpoint` before the next case.
    """
    fixtures, configuration, prices = plan.fixtures, plan.assessment, plan.prices
    results = []
    for case in fixtures.cases:
        question_input = case.question_input()
        started = perf_counter()
        audit = None
        failure = None
        assessment = None
        reported_models: tuple[str, ...] = ()
        if not question_input.evidence:
            assessment = assess_empty_evidence(question_input)
        else:
            try:
                invocation_budget = checkpoint.budget_for(case.case_id, "assessment")
                call = await run_question_agent(
                    question_input=question_input,
                    context=question_input.context,
                    configuration=configuration,
                    batch_budget=invocation_budget,
                    observation_sink=(
                        invocation_budget.observe if invocation_budget else None
                    ),
                    prepared_input=plan.prepared_inputs[case.case_id],
                )
                assessment, audit = call.assessment, call.audit
                reported_models = tuple(
                    sorted(
                        {
                            str(message["model_name"])
                            for message in audit.model_messages
                            if message.get("kind") == "response"
                            and message.get("model_name")
                        }
                    )
                )
            except QuestionExecutionError as error:
                checkpoint_error = checkpoint_cause(error)
                if checkpoint_error is not None:
                    raise checkpoint_error from error
                failure = error.failure
        cost, _ = estimate_attempt_costs(provider_attempts(audit or failure), prices)
        measurement = CaseMeasurement(
            case=case,
            input=question_input,
            assessment=assessment,
            audit=audit,
            failure=failure,
            elapsed_ms=(perf_counter() - started) * 1000,
            estimated_cost_usd=cost,
            reported_models=reported_models,
        )
        await checkpoint.save_case(measurement)
        results.append(measurement)
    return ExtractionRun(
        mode=mode,
        created_at=datetime.now(timezone.utc),
        configuration=configuration,
        fixture_id=fixtures.fixture_id,
        fixture_digest=fixtures.digest,
        fixture_review_identity=fixtures.review_identity,
        prices=prices,
        packages=provenance.runtime_packages(),
        cases=tuple(results),
    )
