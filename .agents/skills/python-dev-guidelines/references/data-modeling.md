# Python Data Modeling

Read this reference when choosing how to represent data, a domain concept, a payload, or a finite set of values.

## Decision Matrix

| Need | Prefer | Key reason |
| --- | --- | --- |
| Related behavior without stored state | Functions/module | No artificial object identity |
| Mutable object with invariants and behavior | Plain class | Controls lifecycle and mutation |
| Internal record with generated boilerplate | `dataclass` | Explicit fields and value semantics |
| Small immutable value object | `@dataclass(frozen=True, slots=True)` | Stable, hashable-by-design candidate |
| Lightweight immutable tuple API | `NamedTuple` | Tuple compatibility is intentional |
| Dictionary-shaped statically typed data | `TypedDict` | Keeps mapping runtime representation |
| Closed semantic string values at runtime | `StrEnum` | Domain identity plus serialization-friendly values |
| Closed numeric values with integer semantics | `IntEnum` | Integer compatibility is intentional |
| Type-checking-only finite options | `Literal` | No runtime enum behavior needed |
| Structural capability | `Protocol` | Decouples caller from implementation inheritance |
| Validated external/config/API data | Pydantic model or project validator | Runtime parsing and error reporting |
| Persistent entity | ORM model | Identity, relationships, and persistence mapping |

## Separate Responsibilities

Do not force one model to serve every layer.

- API schemas own transport validation, field aliases, and serialization.
- Domain objects own business invariants and domain behavior.
- ORM models own persistence mapping, relationships, and database identity.
- DTOs/application records move data across a boundary without inheriting framework behavior unnecessarily.

Reuse one model across layers only when the semantics truly coincide and the coupling is acceptable. Avoid duplicate models that contain no semantic translation merely to satisfy a diagram.

## Dataclasses and Value Objects

- Use a dataclass when its generated initialization, representation, and equality match the intended semantics.
- Use `frozen=True` for value objects whose identity is their value; remember it prevents normal reassignment but does not make nested mutable values immutable.
- Use `slots=True` when the project supports it and dynamic attributes/weak references are not needed.
- Validate cross-field invariants in a clear constructor, factory, or `__post_init__`; do not leave partially valid instances.
- Do not make an entity a frozen value object when it has lifecycle identity independent of current field values.

## Enums and Literals

- Use `StrEnum` for a stable closed set of string-valued domain states or categories that exist at runtime.
- Give enum members stable explicit values when values are persisted or sent over an API.
- Keep parsing aliases and legacy normalization outside the enum definition when they are input concerns.
- Do not use an enum for values administrators must extend without deployment.
- Avoid `IntEnum` unless interoperability requires integer behavior; ordinary `Enum` prevents accidental arithmetic.
- Use `Literal` for a small local static choice when no runtime enumeration, methods, or central ownership is needed.

```python
from enum import StrEnum

class FilingForm(StrEnum):
    FORM_10_K = "10-K"
    FORM_10_Q = "10-Q"
    FORM_8_K = "8-K"
```

## Pydantic and External Data

- Use a validation model at untrusted boundaries: HTTP requests/responses, configuration, messages, and loosely typed payloads.
- Set coercion/strictness deliberately. Do not rely on accidental coercion for domain correctness.
- Keep persistence operations and network I/O out of validators.
- Convert validated transport data into domain/application types when business behavior or long-term independence justifies it.
- Do not expose database models directly as public API schemas by default.

## Constants and Configuration

- Use module constants for genuinely invariant values.
- Use configuration objects for environment-dependent values.
- Do not create a class containing only constants or static utility methods; a module, enum, or configuration object is usually clearer.
- Avoid stringly typed states and magic strings repeated across modules; give a domain concept one owner.

## Selection Questions

Before choosing a construct, ask:

1. Is the input trusted or must it be validated at runtime?
2. Is the value mutable, and who owns that mutation?
3. Does it have identity independent of its fields?
4. Must it serialize to a stable external representation?
5. Does it carry behavior/invariants or only data?
6. Is the set closed at deployment time?
7. Which layer owns the concept?
