"""Safe, unambiguous loading of one YAML mapping."""

from pathlib import Path
from typing import Any

import yaml
from yaml.composer import ComposerError
from yaml.constructor import ConstructorError
from yaml.events import AliasEvent
from yaml.nodes import MappingNode


class _StrictLoader(yaml.SafeLoader):
    def compose_node(self, parent: Any, index: Any) -> Any:
        if self.check_event(AliasEvent):
            event = self.peek_event()
            raise ComposerError(
                None, None, "YAML aliases are not allowed", event.start_mark
            )
        return super().compose_node(parent, index)

    def construct_mapping(
        self, node: MappingNode, deep: bool = False
    ) -> dict[Any, Any]:
        self.flatten_mapping(node)
        mapping: dict[Any, Any] = {}
        for key_node, value_node in node.value:
            key = self.construct_object(key_node, deep=deep)
            try:
                duplicate = key in mapping
            except TypeError as error:
                raise ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    "found an unhashable key",
                    key_node.start_mark,
                ) from error
            if duplicate:
                raise ConstructorError(
                    "while constructing a mapping",
                    node.start_mark,
                    f"found duplicate key {key!r}",
                    key_node.start_mark,
                )
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


def load_yaml_mapping(path: Path) -> dict[Any, Any]:
    """Read one YAML document whose root is a mapping.

    Raises OSError for unreadable files, yaml.YAMLError for invalid or
    ambiguous YAML, and ValueError for a non-mapping root.
    """
    return load_yaml_mapping_text(path.read_text(encoding="utf-8"))


def load_yaml_mapping_text(content: str) -> dict[Any, Any]:
    """Parse uploaded YAML with the same strict mapping contract as file loading."""
    payload = yaml.load(content, Loader=_StrictLoader)
    if not isinstance(payload, dict):
        raise ValueError("YAML must contain a mapping")
    return payload
