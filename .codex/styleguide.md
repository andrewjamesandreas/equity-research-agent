---
description: Style guide for python code
globs: *.py
alwaysApply: false
---

# Architectural Patterns

## Adapter Pattern (External APIs)

Follow the [provider adapter guide](../src/app/external_apis/adapters/README.md).
`ProviderResolver` in `app.external_apis.adapters.resolver` composes providers;
each provider facade owns its HTTP behavior, native datasets and interpretation.
Services consume provider-neutral contracts. Document workflows use narrow ports
in `app.services.documents.contracts`.

## Repository Pattern (Database Access)

**Use the Repository Pattern to decouple business logic from data access**
- All database interactions must go through a repository in `database/crud/`
- Inherit from `SqlAlchemyBaseRepository` for generic CRUD operations (get, create, list)
- For logic shared by several repositories of one layer, use an intermediate base repository with constrained generics (`TypeVar(bound=...)`)
- Application services own short sessions and transaction boundaries, while
  repositories own SQL and persistence rules. Close sessions before provider calls
  and claim-contention waits. Agents receive narrow evidence-read capabilities.

**Avoid duplicate code as much as possible**
- Identify duplicate code that you are creating, and consider refactoring it into a reusable function

## Documentation

**Always write module level docstrings**
- Every module should have a docstring at the top explaining its purpose and functionality
- Include any important details about usage, dependencies, or side effects
- Always keep it as concise as possible
- Start the docstring with a one-line summary with a full stop at the end, then a line break.

**README and documentation writing style**
- Avoid marketing language and buzzwords (e.g., "modern", "streamlined", "powerful", "cutting-edge")
- Use direct, factual language that describes what the tool/code does
- Be concise and technical without unnecessary adjectives
- Don't mention what something replaces or compares to - just state what it is
- Focus on what we have, not alternatives or what could have been done differently, unless we specifically ask for it
- Never use emojis in documentation, READMEs, or any technical writing

**Write Google-style docstrings for all functions**
- Include brief description on the first line
- Use `Args:`, `Returns:`, and `Raises:` sections as needed
- Be concise but complete - describe what the function does, not how
- Example format:
  ```python
  def calculate_area(radius: float) -> float:
      """Calculate the area of a circle.

      Args:
          radius: The radius of the circle in meters.

      Returns:
          The area in square meters.

      Raises:
          ValueError: If radius is negative.

      """
  ```

## Constants and Configuration

Use the [data-modeling guidelines](../.agents/skills/python-dev-guidelines/references/data-modeling.md)
to choose enums, mappings, dataclasses or validated configuration models for the
actual contract. Preserve the owning service's saved configuration and digest rules.

## Python and test guidance

Apply the [Python development guidelines](../.agents/skills/python-dev-guidelines/SKILL.md)
for functions, classes, imports, typing and error handling.

- Use pytest when writing tests
- Avoid complicated classes when writing tests, please try and just use small functions instead
- Avoid implementing logic in python tests; we should try to just give an example input and an expected output and assert that they match
- Please use pytest.mark.parametrize when testing multiple cases of the same function
- Use the existing pytest fixtures and `monkeypatch` for controlled substitutions;
  follow the [test guide](../tests/README.md) for scope and isolation.
