"""Atomic writes for evaluation reports, snapshots and downloaded inputs.

A reader never sees a partial file: each write goes to a temporary file in the
destination's directory and replaces the destination only once complete. A failed
write leaves the previous contents in place and removes the temporary file.
"""

import json
from pathlib import Path
from tempfile import NamedTemporaryFile

import yaml
from pydantic import JsonValue
from yaml.nodes import ScalarNode


class _EvaluationDumper(yaml.SafeDumper):
    """Keep multiline instructions and evidence readable without unsafe tags."""


def _represent_text(dumper: _EvaluationDumper, value: str) -> ScalarNode:
    return dumper.represent_scalar(
        "tag:yaml.org,2002:str", value, style="|" if "\n" in value else None
    )


_EvaluationDumper.add_representer(str, _represent_text)


def write_evaluation_yaml(path: Path, payload: dict[str, JsonValue]) -> None:
    """Atomically replace a readable YAML report."""
    text = yaml.dump(
        payload,
        Dumper=_EvaluationDumper,
        sort_keys=False,
        allow_unicode=True,
        width=100,
    )
    write_evaluation_bytes(path, text.encode())


def write_evaluation_json(path: Path, payload: dict[str, JsonValue]) -> None:
    """Atomically replace a readable, indented JSON report."""
    text = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"
    write_evaluation_bytes(path, text.encode())


def write_evaluation_bytes(path: Path, content: bytes) -> None:
    """Atomically replace `path` with `content`, creating its directory if needed."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = None
    try:
        with NamedTemporaryFile(
            dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False
        ) as temporary:
            temporary_path = Path(temporary.name)
            temporary.write(content)
        temporary_path.replace(path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
