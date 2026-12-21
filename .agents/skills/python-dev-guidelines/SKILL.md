---
name: python-dev-guidelines
description: Apply modern Python engineering guidelines whenever creating, editing, reviewing, testing, or refactoring Python code, including .py files, Python tests, packages, and pyproject.toml configuration. Covers readability, API design, typing, errors, state, architecture, and validation.
---

# Python Development Guidelines

Apply this guide to production Python. It adapts the [Google Python Style Guide](https://google.github.io/styleguide/pyguide.html) into project-neutral guidance for modern Python; it does not enforce Google-only choices such as a particular linter or module-only import style.

## Establish the Local Contract

Before changing code:

1. Read the repository instructions and nearby code.
2. Determine the supported Python version, package layout, public API, formatter, linter, type checker, and test framework from project configuration.
3. Preserve established conventions unless they cause a concrete defect or the task explicitly changes them.
4. Keep the change proportional to the request. Do not combine feature work with unrelated cleanup.

When the project is silent, use the defaults below.

## Core Defaults

### Readability and structure

- Prefer direct, unsurprising code over compressed or clever code.
- Give modules, functions, variables, and types names that describe their role. Use standard Python naming conventions.
- Keep each module and callable cohesive. Extract code when it creates a meaningful concept, reusable boundary, or independently testable unit—not to meet an arbitrary line count.
- Keep control flow shallow with guard clauses where they make the main path clearer.
- Use a comprehension only when it remains immediately readable. Use an explicit loop for multiple clauses, complex filtering, state changes, or error handling.
- Use a conditional expression only for a simple value choice.
- Use lambdas only for short, local expressions; use a named function when behavior deserves a name or useful traceback.
- Do not place multiple statements on one line.
- Build a multi-step function from small, well-named functions so a reader understands what it does from its body alone.
- Name each helper for everything it does, including how it can fail or change state.
- Extract a step when its purpose can be named at a higher level than its body; leave one- or two-line steps inline.
- Keep control flow that decides the whole operation's outcome in the top-level function: transactions and commits, retries, locking, and try/except blocks that decide success or failure.

Read [references/function-structure.md](references/function-structure.md) when writing a multi-step function, splitting an existing one, or laying out a module.

### Imports and modules

- Use absolute package imports by default. Follow the repository's chosen package-relative convention if it is consistent and unambiguous.
- Never use wildcard imports.
- When importing from another of the project's packages, import the module rather than its names (`from database.crud import claims`, then `claims.ClaimLostError`), so each call site shows where the name comes from. Each subpackage counts as its own package. Within one package, and from the standard library or third-party packages, import names. Alias a module only when its name clashes with a local module or variable (`contracts as qa_contracts`). Apply this to the files a change touches; do not convert untouched files.
- Import these by name even across packages, because a module prefix adds nothing or changes behaviour:
  - shared objects named like their module (`from app.config.settings import settings`, not `settings.settings`);
  - small, common domain types and helpers in `app.domain.contract_types`, such as `NonBlankText` and `canonical_content_digest`;
  - `async_session_factory` from `database.session`: tests patch each importer's copy to isolate that module's database sessions;
  - an enum or type that a file uses throughout as its working vocabulary, which may also take a short alias (`FinancialAcquisitionCategory as Category`).
- Keep imports at module scope unless a local import solves a demonstrated optional-dependency, startup-cost, or cycle problem. Explain non-obvious local imports.
- Do not manipulate `sys.path` in application modules.
- Avoid import-time I/O, registration, environment mutation, and other hidden side effects.
- Keep public exports deliberate; use `__all__` only when it clarifies a supported module API.

### Functions and classes

- Design functions around one coherent responsibility and make side effects clear in their names or boundaries.
- Do not use mutable or dynamically evaluated default arguments. Prefer an immutable default or `None` plus initialization in the body.
- Prefer keyword-only parameters when several same-typed values, flags, or optional controls would be ambiguous at a call site.
- Avoid boolean-flag APIs when the flag selects materially different behavior. Prefer separate functions, a strategy, or a semantic enum.
- Return one stable conceptual shape. Do not make callers infer success from unrelated sentinel types.
- Prefer functions and ordinary data structures until an object needs identity, invariants, polymorphism, or cohesive stateful behavior.
- Prefer composition to inheritance. Use inheritance for a genuine substitutable relationship, not merely to reuse code.
- Properties must be cheap, unsurprising, and free of significant I/O or mutation.
- Do not add getters and setters around attributes without validation, transformation, compatibility, or invariant enforcement.

### State, resources, and iteration

- Avoid mutable global state. Module-level immutable constants are acceptable and use uppercase names.
- Make mutation local and ownership clear. Do not mutate caller-owned inputs unless the API explicitly promises in-place behavior.
- Use context managers for files, locks, transactions, sessions, network clients, and other resources with a lifecycle.
- Prefer iterator protocols and membership operators to manual indexing or materialization.
- Use generators for streaming or large results, but ensure any resource they own can be closed deterministically.
- Do not mutate a collection while iterating over it unless iterating over an intentional snapshot.

### Errors

- Raise exceptions for exceptional failure; do not return ambiguous error sentinels.
- Use a precise built-in exception when it communicates the contract. Introduce domain exceptions only when callers need a stable domain-level distinction.
- Keep `try` blocks narrow and catch only exceptions the code can handle or translate meaningfully.
- Never use bare `except`. Catching `Exception` is reserved for an explicit isolation boundary that records the failure, or for immediate re-raising after adding context.
- Preserve causes with `raise NewError(...) from exc` when translating an error.
- Never use `assert` for input validation, authorization, or required application logic. Assertions may express internal invariants and test expectations.
- Put cleanup in a context manager or `finally` when a context manager is not available.

Read [references/exceptions.md](references/exceptions.md) for exception hierarchies, boundary translation, retries, HTTP APIs, or worker failure semantics.

### Types

- Type public APIs and important internal boundaries. Type complex local values when inference is not clear.
- Use syntax supported by the project's minimum Python version; otherwise prefer modern built-in generics and `X | None`.
- Accept the least restrictive useful abstraction and return the strongest useful guarantee: for example, accept `Iterable[T]` when only iteration is required, but return `list[T]` when a concrete list is promised.
- Prefer `collections.abc` for runtime collection abstractions.
- Avoid `Any` crossing important boundaries. Validate untyped external data before treating it as domain data.
- Use `Protocol` for structural capabilities when multiple implementations are expected; do not create an interface for a single speculative implementation.
- Keep ignores and casts narrow, tool-specific, and justified. They must not conceal a real mismatch.

Read [references/typing.md](references/typing.md) for generics, protocols, overloads, narrowing, variance, aliases, forward references, or non-trivial API typing.

### Strings, logging, and messages

- Prefer f-strings for ordinary interpolation.
- For logging, pass values as arguments rather than eagerly formatting the message when supported: `logger.info("Loaded %d rows", count)`.
- Log at ownership boundaries. Do not log and re-raise the same failure at every layer.
- Never log credentials, tokens, personal data, or full sensitive payloads.
- Make error messages actionable and include safe identifying context. Do not rely on exact message text as an application protocol.

### Comments and documentation

- Write comments for intent, constraints, and non-obvious trade-offs—not a narration of syntax.
- Keep comments accurate when code changes. Remove obsolete commented-out code.
- Mark temporary work with a specific issue, owner, or removal condition where the repository convention supports it.
- Use docstrings where they establish a public contract or explain behavior not evident from the signature.

Read [references/docstrings.md](references/docstrings.md) when adding or reviewing public APIs, packages, abstract interfaces, or documentation-heavy code.

### Dependencies and boundaries

- Keep policy and domain decisions independent of frameworks, databases, queues, and external APIs where practical.
- Make I/O visible at module or service boundaries.
- Depend on a narrow capability rather than a concrete adapter when the application must support substitution or isolated testing.
- Place shared request/result types and protocols in the lowest coherent owner, not in an infrastructure implementation or an unrelated consumer.
- Avoid circular imports by correcting ownership or dependency direction rather than relying on widespread local imports or `TYPE_CHECKING` as an architectural patch.

Read [references/architecture.md](references/architecture.md) for service boundaries, ports and adapters, dependency injection, repositories, or module placement.

## Validate the Change

- Run the narrowest relevant formatter, linter, type checker, and tests defined by the repository.
- Cover changed observable behavior, meaningful error paths, and regressions by extending or replacing existing tests first, and remove tests the change supersedes. Do not test private implementation details without a concrete reason.
- Report what was validated and any checks that could not be run.
- During review, distinguish correctness defects from maintainability risks and optional style preferences.

Read [references/testing.md](references/testing.md) whenever adding tests, changing behavior, designing a test seam, or working across an external API, database, queue, or async boundary.

## Conditional Guidance

Load only the references relevant to the current work:

| Situation | Reference |
| --- | --- |
| Writing a multi-step function, splitting one, or laying out a module | [function-structure.md](references/function-structure.md) |
| Tests, fixtures, mocks, external APIs, databases | [testing.md](references/testing.md) |
| Public API or non-trivial documentation | [docstrings.md](references/docstrings.md) |
| Advanced or ambiguous type design | [typing.md](references/typing.md) |
| Choosing a data or domain representation | [data-modeling.md](references/data-modeling.md) |
| Error taxonomy, translation, retries, worker failures | [exceptions.md](references/exceptions.md) |
| Async I/O, tasks, cancellation, concurrency | [async.md](references/async.md) |
| Module ownership and application architecture | [architecture.md](references/architecture.md) |
| Refactoring or broad code review for recurring smells | [antipatterns.md](references/antipatterns.md) |

Do not load every reference by default.
