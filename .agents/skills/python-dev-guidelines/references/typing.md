# Advanced Python Typing

Read this reference when an API needs generics, protocols, overloads, narrowing, aliases, variance, or deliberate interaction with untyped code.

## General Policy

- Target the repository's configured Python and type-checker versions.
- Optimize annotations for the caller's contract, not for maximum cleverness.
- Prefer types that make invalid states harder to express without making ordinary use painful.
- Treat runtime validation and static typing as separate concerns. An annotation does not validate external data.
- Keep annotations near the code. Avoid string annotations unless required by the supported version or an import cycle that cannot yet be removed.

## Collection Abstractions

Choose the narrowest capability the implementation actually needs:

| Need | Parameter type |
| --- | --- |
| Iterate once | `Iterable[T]` |
| Repeated iteration, length, indexing | `Sequence[T]` |
| Key lookup without mutation | `Mapping[K, V]` |
| Mutation through the API | `MutableSequence[T]`, `MutableMapping[K, V]`, or concrete type |
| Callback | `Callable[[...], R]` |

Use a concrete return type when callers may rely on it. Do not annotate a returned list as `Iterable[T]` merely to appear abstract if list behavior is part of the useful contract.

## Aliases and Semantic Types

- Use `type Alias = ...` on Python 3.12+ or `TypeAlias` when the supported version requires it.
- Create an alias for a reused complex shape or domain concept, not for every primitive.
- Use `NewType` when static separation between runtime-identical identifiers prevents real mistakes.
- Use `Literal` for a small closed set used only by static callers. Prefer an enum when values need runtime iteration, parsing, attached behavior, or a stable domain identity.

## Protocols

Use a `Protocol` when application code depends on a small structural capability with multiple plausible implementations.

```python
class FilingStore(Protocol):
    async def get(self, key: str) -> bytes | None: ...
    async def put(self, key: str, content: bytes) -> None: ...
```

- Define the protocol near the policy/application code that owns the need, not beside one concrete adapter by reflex.
- Keep it narrow. Do not mirror an entire implementation.
- Prefer normal structural checking; add `@runtime_checkable` only when runtime `isinstance` checks are genuinely required.
- Do not add a protocol solely to mock one collaborator once.

## Generics and Variance

- Introduce a type parameter when input and output types have a meaningful relationship or one implementation works uniformly across types.
- Prefer the modern parameter syntax when supported; otherwise use `TypeVar` explicitly.
- Do not expose a type variable that appears only once unless it expresses a constraint unavailable with a simpler type.
- Let immutable producers be covariant and consumers contravariant only when the API benefits and the type checker supports the design clearly.
- Use `ParamSpec` for decorators or wrappers that preserve a callable's parameters.
- Use `Self` for fluent or alternative constructors that return the concrete subclass.

## Overloads and Narrowing

- Use `@overload` when return type genuinely depends on argument shape and callers benefit. Keep one runtime implementation.
- Avoid many overloads that encode an overcomplicated API; redesign the API when possible.
- Use ordinary control flow for narrowing first.
- Use `TypeGuard` or `TypeIs` for a reusable predicate that provides real type information. Ensure the predicate is sound for every `True` result.
- Use `Never` for code paths or handlers that cannot return.

## `Any`, Casts, and Ignores

- Confine `Any` to an untyped boundary, then validate or convert immediately.
- Prefer `object` when a value may be anything but must be inspected safely before use.
- A `cast` is an assertion to the type checker, not conversion or validation. Use it only when a runtime invariant already guarantees the type.
- Attach an ignore to the smallest expression and include the diagnostic code and reason where supported.
- Do not silence a category across a whole module to resolve one mismatch.

## Imports and Cycles

- Import typing constructs from `collections.abc` when they are runtime abstractions and supported there.
- Use `TYPE_CHECKING` for legitimately type-only expensive or optional imports, not as the first response to poor module ownership.
- Prefer moving a shared contract to a lower-level owner over maintaining a circular dependency with forward references.

## Typed Boundaries

- Parse JSON and other untrusted mappings into a validated model or explicit conversion layer.
- Use `TypedDict` for dictionary-shaped internal/static payloads when runtime model behavior is unnecessary.
- Preserve library types at infrastructure boundaries, but return application-owned types from adapters when leakage would couple the application to the library.
- Run the project's type checker and resolve the root mismatch rather than annotating around it.
