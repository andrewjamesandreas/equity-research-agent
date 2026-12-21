"""Preflight and repeat a saved evaluation as a new, parent-linked experiment."""

import asyncio
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import UUID
from urllib.parse import quote

import click
import httpx

from app.config.settings import settings
from evaluation.sec_extraction.checkpoint import AssessmentEvaluationCheckpoint
from evaluation.sec_extraction.configuration import (
    AssessmentEvaluationEnvelope,
)
from evaluation.sec_extraction.records import ExtractionReport
from evaluation.sec_extraction.frozen_run import (
    open_frozen_run,
)
from evaluation.sec_extraction.plan import (
    EvaluationPlan,
    EvaluationRequest,
    plan_evaluation,
)
from evaluation.sec_extraction.run import (
    evaluate_extraction,
)
from app.services.research_jobs.question_assessment.configuration import (
    ModelConfiguration,
)
from evaluation.sec_extraction.evaluation_store import SavedAssessmentEvaluation
from database.session import get_db


def preflight_rerun(saved: SavedAssessmentEvaluation) -> EvaluationPlan:
    """Plan the repeat from saved values; reject missing or unsupported ones.

    Runs before network access. No current YAML or agent default is consulted.

    Raises:
        FrozenRunError: The saved run is corrupt or lacks a rerun prerequisite.
        ValueError: The saved settings no longer pass the new-run bounds.
    """
    frozen = open_frozen_run(saved, purpose="rerun")
    snapshot = frozen.snapshot
    fixtures = snapshot.benchmark
    prepared = {
        case.case_id: case.prepared
        for case in frozen.cases
        if case.prepared is not None
    }
    budget = snapshot.budget
    envelope = AssessmentEvaluationEnvelope(
        envelope_id=f"rerun-{saved.run.id}",
        version="v1",
        benchmark_id=fixtures.fixture_id,
        benchmark_digest=fixtures.digest,
        case_ids=tuple(case.case_id for case in fixtures.cases),
        assessment=snapshot.assessment_configuration,
        reviewer=snapshot.review_configuration,
        **budget.model_dump(),
    )
    return plan_evaluation(
        EvaluationRequest(
            fixtures=fixtures,
            assessment=snapshot.assessment_configuration,
            prices=snapshot.prices,
            envelope=envelope,
            prepared_inputs=prepared,
            source_documents=dict(snapshot.source_documents),
        )
    )


async def verify_model_routes(
    configurations: tuple[ModelConfiguration, ...],
) -> None:
    """Verify gateway registration and upstream account access without generating tokens."""
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(
                f"{settings.litellm_base_url.rstrip('/')}/v1/models",
                headers={
                    "Authorization": f"Bearer {settings.litellm_master_key.get_secret_value()}"
                },
            )
            response.raise_for_status()
            available = {item["id"] for item in response.json()["data"]}
            verified_upstream = set()
            for configuration in configurations:
                if configuration.model_alias not in available:
                    raise ValueError(
                        f"Saved model route is unavailable: {configuration.model_alias}"
                    )
                identity = configuration.resolved_model_identity
                if not identity:
                    raise ValueError("Saved upstream model identity is missing")
                if identity in verified_upstream:
                    continue
                upstream = await client.get(
                    f"https://api.openai.com/v1/models/{quote(identity, safe='')}",
                    headers={
                        "Authorization": f"Bearer {settings.openai_api_key.get_secret_value()}"
                    },
                )
                upstream.raise_for_status()
                if upstream.json().get("id") != identity:
                    raise ValueError("Saved upstream model identity is unavailable")
                verified_upstream.add(identity)
    except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
        raise ValueError(
            "Saved model route or upstream account access could not be verified"
        ) from exc


async def rerun_saved_evaluation(
    run_id: UUID,
    output: Path,
    *,
    checkpoint: AssessmentEvaluationCheckpoint,
    check_routes: Callable[
        [tuple[ModelConfiguration, ...]], Awaitable[None]
    ] = verify_model_routes,
) -> ExtractionReport:
    """Use saved values for a fresh paid experiment; preserve its parent unchanged."""
    saved = await checkpoint.load(run_id)
    if saved is None:
        raise ValueError(f"Assessment evaluation run {run_id} was not found")
    plan = preflight_rerun(saved)
    await check_routes((plan.assessment, plan.reviewer))
    return await evaluate_extraction(
        plan,
        output,
        checkpoint=checkpoint,
        parent_run_id=run_id,
        rerun_provenance={
            "parent_run_id": str(run_id),
            "method_version": "saved-rerun/v1",
            "parent_configuration_digest": saved.run.configuration_digest,
            "parent_benchmark_digest": saved.run.benchmark_digest,
            "requested_models": [
                plan.assessment.model_alias,
                plan.reviewer.model_alias,
            ],
            "moving_alias_limitation": "Requested and reported model names do not pin provider weights.",
            "semantic_review": "New paid review experiment; saved verdicts are not reused.",
        },
    )


@click.command("rerun")
@click.argument("run_id", type=click.UUID)
@click.option(
    "--output", type=click.Path(path_type=Path, dir_okay=False), required=True
)
@click.option(
    "--live", is_flag=True, help="Authorize this new assessment and review experiment."
)
def rerun_command(run_id: UUID, output: Path, live: bool) -> None:
    """Create a new linked evaluation from RUN_ID's frozen settings."""
    if not live:
        raise click.ClickException("Rerun makes new provider calls; --live is required")
    checkpoint = AssessmentEvaluationCheckpoint(asynccontextmanager(get_db))
    try:
        report = asyncio.run(
            rerun_saved_evaluation(run_id, output, checkpoint=checkpoint)
        )
    except (ValueError, KeyError) as exc:
        raise click.ClickException(str(exc)) from exc
    click.echo(str(report.run_id))
