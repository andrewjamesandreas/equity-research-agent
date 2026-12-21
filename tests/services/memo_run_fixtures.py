"""A synthetic saved memo run and its SEC projection, shared by memo tests.

`synthetic_run` requests the `financial_input` fixture, which each importing
test module binds from `test_research_memo_inputs`.
"""

from datetime import datetime, timezone
from uuid import UUID

import pytest

from app.services.research_jobs.research_memo.configuration import (
    MemoConfiguration,
)
from app.services.research_jobs.research_memo.configuration_defaults import (
    initial_financial_configuration,
)
from app.services.research_jobs.research_memo.request import SecProjection
from app.services.research_jobs.research_memo.runs import SavedResearchMemoRun


def span_projection(assessment_input):
    """Project each saved assessment's passages as labelled span excerpts."""
    entries, labels = [], {}
    for i, assessment in enumerate(assessment_input.assessments, 1):
        entry = assessment.model_dump(mode="json", exclude={"passage_ids"})
        spans = {f"E1-S{n}": pid for n, pid in enumerate(assessment.passage_ids, 1)}
        entry.update(
            citation_label_prefix=f"Q{i}",
            passage_groups={"P1": list(spans)} if spans else {},
            span_excerpts={
                s: assessment_input.allowed_passages[p].exact_excerpt
                for s, p in spans.items()
            },
            passage_uuid_by_span_id={s: str(p) for s, p in spans.items()},
        )
        for conflict in entry["conflicts"]:
            conflict.pop("passage_ids")
            conflict.update(
                passage_refs=["P1"], citation_labels=[f"Q{i}.{s}" for s in spans]
            )
        entries.append(entry)
        labels.update({f"Q{i}.{s}": p for s, p in spans.items()})
    return SecProjection(entries, labels, assessment_input.content_digest)


@pytest.fixture
def synthetic_run(financial_input):
    """Return a saved synthetic financial run and a projection over its two passages."""
    policy = initial_financial_configuration().model_dump(exclude={"content_digest"})
    policy.update(provider_route="litellm/openai", model_alias="test-model")
    config = MemoConfiguration.model_validate(policy)
    run = SavedResearchMemoRun(
        UUID(int=1234),
        financial_input,
        financial_input.content_digest,
        config,
        "pending",
        datetime.now(timezone.utc),
        None,
        None,
        (),
        None,
    )
    return run, span_projection(financial_input.assessment_input)
