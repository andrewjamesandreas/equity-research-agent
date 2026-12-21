"""Strict loading of repository-owned SEC evidence Question Sets."""

from pathlib import Path

import pytest
import yaml

from app.services.research_jobs.sec_evidence.questions import load_question_set
from retrieval_configuration_test_fixtures import SEC_CORE_V1_PATH


def test_sec_core_v1_loads_with_stable_identity_and_digest() -> None:
    question_set = load_question_set(SEC_CORE_V1_PATH)

    assert question_set.set_id == "sec-core"
    assert question_set.version == "v1"
    assert question_set.content_digest == (
        "ef84e62d22237818006ffdd49581dfaf79e0a94c57259dc7cf3621b269546626"
    )


@pytest.mark.parametrize(
    ("content", "message"),
    [
        (
            "set_id: first\nset_id: second\nversion: v1\nquestions: []\n",
            "duplicate key",
        ),
        (
            "set_id: &id sec-core\nversion: v1\ncopy: *id\nquestions: []\n",
            "aliases are not allowed",
        ),
    ],
)
def test_rejects_ambiguous_yaml(tmp_path: Path, content: str, message: str) -> None:
    path = tmp_path / "question-set.yaml"
    path.write_text(content, encoding="utf-8")

    with pytest.raises(yaml.YAMLError, match=message):
        load_question_set(path)


def test_rejects_non_mapping_document(tmp_path: Path) -> None:
    path = tmp_path / "question-set.yaml"
    path.write_text("- not\n- a\n- question-set\n", encoding="utf-8")

    with pytest.raises(ValueError, match="must contain a mapping"):
        load_question_set(path)
