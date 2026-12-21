"""Validation, error-message, and digest helpers shared by service contracts."""

import hashlib
import json
from collections.abc import Mapping, Set as AbstractSet
from typing import Annotated

from pydantic import AfterValidator, BaseModel, StringConstraints, ValidationError


def _nonblank(value: str) -> str:
    """Preserve text only when it contains a non-whitespace character.

    Args:
        value: Contract text to validate without rewriting it.

    Returns:
        The original text.

    Raises:
        ValueError: If the text is blank.
    """
    if not value.strip():
        raise ValueError("must not be blank")
    return value


NonBlankText = Annotated[str, AfterValidator(_nonblank)]

Ticker = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, to_upper=True, pattern=r"^[A-Za-z0-9]{1,10}$"
    ),
]
"""Stock ticker of one to ten ASCII letters or digits, stripped and upper-cased.

This checks format only; it does not verify a listing.
"""


def dotted_validation_errors(error: ValidationError) -> str:
    """Join each failure as ``dotted.location: message``, omitting input values.

    For example, ``citations.0.passage_id: Field required``.
    """
    return "; ".join(
        f"{'.'.join(map(str, item['loc']))}: {item['msg']}"
        for item in error.errors(include_input=False, include_url=False)
    )


def canonical_json(value: object) -> bytes:
    """Encode JSON data as the canonical bytes that content digests hash.

    Object keys are sorted, insignificant whitespace is removed, non-ASCII
    text stays unescaped UTF-8, and array order is kept. Saved digests and
    stored artifacts depend on these exact bytes, so do not change them.

    Raises:
        ValueError: If the data contains NaN or an infinity, which JSON cannot
            represent.
        TypeError: If the data contains a value JSON cannot encode.
    """
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode("utf-8")


def canonical_content_digest(
    content: BaseModel | Mapping[str, object],
    *,
    exclude: AbstractSet[str] = frozenset({"content_digest"}),
) -> str:
    """Identify validated content independently of YAML or JSON formatting.

    Use this after Pydantic validation for versioned Question Sets and
    evaluation inputs. Their loaders compare the result with a supplied digest
    to reject stale definitions. A model is dumped in JSON mode without the
    fields in ``exclude``, by default its own ``content_digest``. A mapping,
    such as a saved snapshot, is hashed whole: ``exclude`` applies only to
    models. Either is encoded with `canonical_json`.

    Args:
        content: Validated Pydantic contract, or JSON data already dumped.
        exclude: Model fields left out of the digest, usually the field that
            stores it.

    Returns:
        Lowercase SHA-256 hex digest of the content's canonical JSON bytes.
    """
    data = (
        content.model_dump(mode="json", exclude=set(exclude))
        if isinstance(content, BaseModel)
        else content
    )
    return hashlib.sha256(canonical_json(data)).hexdigest()
