# Python Antipatterns

Read this reference during broad review or refactoring. Treat each item as a diagnostic prompt, not a mechanical ban; identify the concrete cost before changing code.

| Smell | Why it hurts | Preferred direction |
| --- | --- | --- |
| God class/module | Mixed reasons to change; hard to test | Split by cohesive responsibility and ownership |
| `Utils` class of static methods | Artificial namespace and extension point | Module functions or a real stateful abstraction |
| Generic `BaseService`/`BaseRepository` | Couples unrelated use cases to broad CRUD | Narrow capability or concrete cohesive service |
| Inheritance for reuse | Fragile substitutability and hidden coupling | Composition or extracted function/object |
| Speculative interface | Extra indirection without variation | Add a boundary when a real need appears |
| Boolean parameter explosion | Call sites are opaque; behavior branches multiply | Keyword-only semantic options, enum, or separate operations |
| Heterogeneous return shapes | Callers need defensive type guessing | Stable result type or explicit exception/outcome |
| Stringly typed domain states | Typos and scattered validation | Enum, value object, or centrally owned type |
| Mutable default argument | State leaks across calls | Immutable default or `None` initialization |
| Mutable global/singleton service | Hidden shared state and test interference | Explicit lifecycle and dependency injection |
| Import-time I/O/registration | Order-dependent startup and testing | Explicit application composition/lifespan |
| Hidden I/O in property/helper | Surprising latency and failure | Explicitly named operation at a boundary |
| Broad `except Exception` | Masks defects and cancellation semantics | Specific handling or true isolation boundary |
| Log-and-rethrow at every layer | Duplicate noisy incidents | Log once where ownership/context is sufficient |
| Exception swallowing with fallback | Corrupts semantics silently | Defined fallback with observability or propagate |
| Deep nesting | Main path is hard to see | Guard clauses and extracted coherent decisions |
| Dense comprehension | Concision obscures control/error paths | Named loop or helper |
| Unnecessary lambda | Poor tracebacks and hidden meaning | Named function or `operator` function |
| Excessive `Any` | Removes useful boundary checks | Validate and introduce owned types |
| Broad type ignore | Conceals unrelated failures | Narrow code-specific ignore with reason |
| Duplicate ORM/Pydantic/domain behavior | Conflicting owners and conversions | Give each layer one purpose; translate explicitly |
| ORM model exposed as API schema | Persistence changes leak into contract | Separate schema when boundaries differ |
| Excessive mocking | Tests mirror implementation | Test behavior; fake or integrate at real boundary |
| Patching internal helpers | Refactors break tests without behavior change | Patch external/non-deterministic boundary |
| Giant shared fixture | Hidden setup and coupled tests | Focused factories and explicit values |
| Sleep-based async test | Slow and flaky timing dependency | Event/barrier/fake clock |
| Unbounded task creation | Resource exhaustion | Capacity limit, batching, or worker pool |
| Sync I/O in async code | Blocks all event-loop work | Async client or bounded executor/worker |
| Getter/setter boilerplate | Adds indirection without semantics | Public attribute or meaningful property |
| Comment restating syntax | Noise that becomes stale | Explain intent, constraint, or trade-off |
| Docstring restating signature | Duplicated low-value documentation | Document caller-visible contract only |
| Premature micro-optimization | Complexity without evidence | Measure, then optimize the bottleneck |
| Unrelated cleanup in feature change | Expands risk and review surface | Separate focused change |

## Refactoring Discipline

1. State the observed cost: defect risk, coupling, latency, ambiguity, or test fragility.
2. Preserve observable behavior unless the task explicitly changes it.
3. Add characterization or regression tests when behavior is insufficiently protected.
4. Make the smallest structural change that restores clear ownership.
5. Re-run formatting, typing, and relevant tests.

Do not replace familiar concrete code with a pattern merely because the pattern is available.
