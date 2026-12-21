"""Contract for shared strict YAML mapping loading."""

from pathlib import Path

import pytest
import yaml

from app.config.strict_yaml_loader import load_yaml_mapping, load_yaml_mapping_text


@pytest.mark.parametrize("source", ["path", "text"])
def test_loads_one_mapping(tmp_path: Path, source: str) -> None:
    path = tmp_path / "input.yaml"
    path.write_text("name: example\nnested:\n  count: 2\n", encoding="utf-8")

    payload = (
        load_yaml_mapping(path)
        if source == "path"
        else load_yaml_mapping_text(path.read_text())
    )
    assert payload == {"name": "example", "nested": {"count": 2}}


@pytest.mark.parametrize(
    "content",
    [
        "name: first\nname: second\n",
        "nested:\n  name: first\n  name: second\n",
        "name: &value example\ncopy: *value\n",
        "name: [unterminated\n",
    ],
)
@pytest.mark.parametrize("source", ["path", "text"])
def test_rejects_ambiguous_or_malformed_yaml(
    tmp_path: Path, content: str, source: str
) -> None:
    path = tmp_path / "input.yaml"
    path.write_text(content, encoding="utf-8")

    with pytest.raises(yaml.YAMLError):
        if source == "path":
            load_yaml_mapping(path)
        else:
            load_yaml_mapping_text(content)


@pytest.mark.parametrize("content", ["- item\n", "plain text\n", ""])
@pytest.mark.parametrize("source", ["path", "text"])
def test_rejects_non_mapping_root(tmp_path: Path, content: str, source: str) -> None:
    path = tmp_path / "input.yaml"
    path.write_text(content, encoding="utf-8")

    with pytest.raises(ValueError, match="must contain a mapping"):
        if source == "path":
            load_yaml_mapping(path)
        else:
            load_yaml_mapping_text(content)
