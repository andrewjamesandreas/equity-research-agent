# Python Application Architecture

Read this reference for changes spanning modules, services, repositories, adapters, or framework boundaries.

## Dependency Direction

Dependencies should point toward stable policy rather than volatile infrastructure.

```text
Delivery (HTTP/CLI/worker) -> Application workflow -> Domain policy
                                      |
                                      v
                               capability contract
                                      ^
                                      |
                         Infrastructure adapter (DB/API/queue)
```

The arrow means “imports or calls.” Infrastructure implements a capability needed by the application; the application does not import the concrete infrastructure adapter to define its policy.

This is a decision tool, not a requirement to create four layers for every feature. Small cohesive applications may need fewer boundaries.

## Ownership

- Put business rules in the domain/application owner, not in route handlers, ORM callbacks, or client adapters.
- Put transport parsing, authentication extraction, and response mapping at the delivery boundary.
- Put SQL, ORM mapping, vendor SDK details, and wire-format translation in infrastructure.
- Put a protocol and its request/result types near the higher-level code that owns the capability when doing so avoids a reverse dependency.
- Put genuinely shared neutral types in a lower-level contracts module only when more than one coherent owner uses them.

Avoid a “shared” package that becomes a dumping ground.

## Application Workflows

- An application service coordinates a use case: authorization/policy checks, loading state, invoking domain logic, and committing effects.
- Keep orchestration explicit; avoid deep chains of services that only forward calls.
- Return application-owned results rather than raw ORM rows or vendor responses when the boundary must remain stable.
- Keep transaction ownership at the use-case level when multiple repository operations must be atomic.

## Ports, Protocols, and Adapters

Introduce a port/protocol when at least one condition holds:

- the application must be independent of a concrete framework or vendor;
- multiple implementations are real or planned;
- isolated tests need a meaningful fake;
- the capability defines an important architectural boundary.

Keep a port small and use-case-oriented. Avoid generic repositories or service bases that expose every CRUD method regardless of need.

Adapters translate between external and application-owned concepts. They may use SQLAlchemy, HTTP clients, cloud SDKs, or queues without leaking those details through the port.

## Dependency Injection

- Prefer constructor or function parameters for required collaborators.
- Compose concrete implementations at the application entry point.
- Framework dependency injection may manage lifecycles, but core application code should remain callable without the framework where practical.
- Avoid service locators and module globals; they hide dependencies and complicate tests.
- Do not inject trivial pure functions or configuration values individually when one cohesive object is clearer.

## Repositories

- Define repository methods around domain/application queries and mutations, not mechanically around tables.
- Do not return a general query builder across the boundary.
- Make transaction/commit ownership explicit. A repository should not commit unexpectedly if the application coordinates a unit of work.
- Keep eager-loading and persistence performance choices inside the adapter while preserving the promised result.

## Cross-Feature Dependencies

When feature A needs a capability implemented in feature B:

1. Identify who owns the business concept.
2. Place the contract with the owner or in a genuinely lower-level contracts module.
3. Let both the consumer and adapter depend on that contract.
4. Keep framework/persistence types out of the shared contract unless they are intentionally part of it.

Do not move code to a generic package solely to eliminate an import cycle; correct the ownership model.

## Review Questions

- Which module owns this policy or concept?
- Can the application logic be exercised without booting the framework?
- Does a low-level module import a higher-level workflow?
- Are database/vendor types leaking across a boundary without intent?
- Is an abstraction supported by a real variation or boundary?
- Is I/O visible and lifecycle ownership clear?
- Would the proposed module remain cohesive if another adapter were added?
