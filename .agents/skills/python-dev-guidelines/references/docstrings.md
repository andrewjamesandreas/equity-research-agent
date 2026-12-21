# Python Docstrings

Read this reference for public APIs, packages, abstract interfaces, framework hooks, or behavior whose contract is not evident from code and types.

Use the repository's established docstring format. When none exists, use Google-style sections consistently.

## When to Write One

Write a docstring for:

- public modules, functions, classes, and methods;
- protocols, abstract methods, and extension points;
- behavior with non-obvious constraints, side effects, units, ordering, lifecycle, or error semantics;
- code consumed by generated documentation.

A docstring is usually unnecessary for:

- an obvious private helper whose name and signature state the behavior;
- trivial test functions;
- overridden methods whose contract is unchanged and already documented;
- accessors that add no semantics.

## Content Rules

- Start with a concise imperative or descriptive summary that stands alone.
- Explain the contract and why a caller should care, not the implementation sequence.
- State units, accepted ranges, mutation, ordering, idempotency, blocking/I/O behavior, and lifecycle obligations when relevant.
- Do not restate types already clear from annotations.
- Document only exceptions intentionally exposed as part of the API.
- Keep examples short and executable in spirit. Add them only when they clarify a subtle contract.

## Function or Method Shape

```python
def load_filing(accession: str, *, refresh: bool = False) -> Filing:
    """Load a filing, optionally bypassing the local cache.

    Args:
        accession: SEC accession number in canonical dashed form.
        refresh: Whether to fetch a fresh immutable source document.

    Returns:
        The parsed filing with source provenance attached.

    Raises:
        FilingNotFoundError: If the accession does not exist.
        FilingIntegrityError: If the retrieved bytes fail verification.
    """
```

Omit a section when it adds no information. For generators use `Yields:` rather than `Returns:`. For async functions, document cancellation or timeout semantics only when the caller needs to manage them.

## Modules and Classes

Module docstrings should explain the module's responsibility, boundary, or important usage—not repeat its filename.

Class docstrings should explain the abstraction, important invariants, lifecycle, and caller-visible attributes. Document constructor arguments in the constructor or class docstring according to the repository's consistent convention, not both.

For dataclasses and models, explain semantic constraints not expressed by field names and types. Do not duplicate every field mechanically.

## Overrides and Properties

- An override with unchanged semantics can use an inheritance marker or no new docstring, following the project's documentation tool.
- Document an override when it strengthens, weakens, or otherwise changes the inherited contract.
- A property docstring describes the attribute as a noun phrase and mentions computation, caching, or possible errors only if surprising.

## Review Checklist

- Does the docstring still match the implementation?
- Could a caller use the API correctly from the signature and docstring alone?
- Are side effects and failure semantics explicit where material?
- Is any sentence merely repeating a name, type, or obvious operation? Remove it.
