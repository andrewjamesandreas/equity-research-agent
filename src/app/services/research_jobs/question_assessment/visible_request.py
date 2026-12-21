"""What one question model call sends, and the check that a saved copy still matches.

The model sees the batch's prompt followed by the run context and the rendered
passages, the pinned instructions, and the schema of the batch's registered
answer form. Production preflight checks this request against the pinned byte
limit. Evaluation saves it with each case and verifies the saved copy before it
replays, reruns or compares that case.
"""

import json
from collections.abc import Mapping
from dataclasses import dataclass

from pydantic import JsonValue

from app.services.research_jobs.question_assessment.citations import answer_form
from app.services.research_jobs.question_assessment.configuration import (
    AssessmentConfiguration,
)
from app.services.research_jobs.question_assessment.inputs import (
    QuestionAssessmentInput,
    ResearchJobContext,
)
from app.services.research_jobs.question_assessment.span_manifest import (
    PreparedCitationInput,
    recover_span_input,
    saved_span_input,
)


@dataclass(frozen=True)
class ModelVisibleRequest:
    """Everything one question call shows the model, built from pinned snapshots."""

    prompt: str
    instructions: str
    output_schema: dict[str, JsonValue]
    prepared: PreparedCitationInput

    @property
    def byte_size(self) -> int:
        """Return the UTF-8 size that the pinned input byte limit applies to."""
        return input_byte_size(self.prompt, self.instructions, self.output_schema)

    def snapshot(self) -> dict[str, JsonValue]:
        """Return the request as evaluation saves it with each case."""
        return {
            "prompt": self.prompt,
            "instructions": self.instructions,
            "output_schema": self.output_schema,
            "prepared_input": saved_span_input(self.prepared),
        }


def input_byte_size(
    prompt: str, instructions: str, output_schema: Mapping[str, JsonValue]
) -> int:
    """Return the UTF-8 size of a model call's prompt, instructions and schema."""
    return (
        len(prompt.encode("utf-8"))
        + len(instructions.encode("utf-8"))
        + len(json.dumps(output_schema).encode("utf-8"))
    )


def model_visible_request(
    *,
    context: ResearchJobContext,
    configuration: AssessmentConfiguration,
    prepared: PreparedCitationInput,
) -> ModelVisibleRequest:
    """Build the request one question call sends, without current defaults.

    Raises:
        ValueError: The configuration's answer form is not registered, or its
            saved schema differs from the registered form.
    """
    form = answer_form(configuration)
    prompt = (
        configuration.prompt
        + "\n"
        + json.dumps(
            {
                "run_context": context.model_dump(mode="json"),
                "question_input": json.loads(prepared.model_visible_input),
            },
            ensure_ascii=False,
        )
    )
    return ModelVisibleRequest(
        prompt=prompt,
        instructions=configuration.instructions,
        output_schema=form.schema,
        prepared=prepared,
    )


def verify_saved_request(
    saved: object,
    question_input: QuestionAssessmentInput,
    configuration: AssessmentConfiguration,
    *,
    manifest_digest: str | None = None,
) -> PreparedCitationInput:
    """Check that a saved request is exactly what its pinned snapshots send.

    Recovers the saved span input without current segmentation, then rebuilds
    the request in the question input's own context and compares its prompt,
    instructions and answer-form schema with the saved copy.

    Args:
        saved: The saved request, as `ModelVisibleRequest.snapshot` wrote it.
        question_input: The question input the request was built from.
        configuration: The pinned assessment configuration.
        manifest_digest: When given, the digest the saved span manifest must
            have, such as an evaluation fixture's pin.

    Returns:
        The recovered span input, ready to resolve saved responses against.

    Raises:
        ValueError: The request is missing or malformed, its span input or
            manifest differs, the answer form is not registered, or a rebuilt
            field differs from the saved copy.
    """
    if not isinstance(saved, Mapping):
        raise ValueError("Saved model request is missing")
    prepared_input = saved.get("prepared_input")
    if not isinstance(prepared_input, dict):
        raise ValueError("Saved model request has no prepared span input")
    prepared = recover_span_input(
        prepared_input, question_input, manifest_digest=manifest_digest
    )
    rebuilt = model_visible_request(
        context=question_input.context,
        configuration=configuration,
        prepared=prepared,
    )
    differences = [
        field
        for field, value in (
            ("prompt", rebuilt.prompt),
            ("instructions", rebuilt.instructions),
            ("output_schema", rebuilt.output_schema),
        )
        if saved.get(field) != value
    ]
    if differences:
        raise ValueError(
            "Saved model request differs from its pinned configuration "
            f"({', '.join(differences)})"
        )
    return prepared
