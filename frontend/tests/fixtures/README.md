# Browser API fixture

[api.py](api.py) builds a test-only FastAPI application with production
authentication, admission, allowance, reconciliation, and owned-history handlers.
Each run owns a disposable PostgreSQL container, migrated with
`alembic upgrade head`.
The real trial provisioning service creates synthetic credentials.

Test-control routes provision accounts, expire sessions, and set controlled worker
outcomes. Dispatch is acknowledged without running a queue or pipeline. Owned
history comes from the real submission service. Job outcomes use the worker's
own lifecycle functions, so database rules such as the parser claim stay in the
backend. A transition the backend refuses, such as running a completed job,
returns 409. Completion is the exception: real publication needs saved
evidence, so the fixture marks the job complete through `ResearchJobRepository`
and serves fixed memo content. The memo
read fixture checks real database ownership before returning fixed saved content.
These controls exist only here, which the production application never imports.
No storage, provider, or model client is constructed or called.

[citations.ts](citations.ts) supplies saved response variants for the browser
citation checks. Their SEC excerpt includes a Unicode character before its
code-point range. Financial examples retain reported zero, signed expenditure,
unknown quote metadata, TTM semantics, and an unavailable peer median with its
contributors and exclusions. The tests substitute only the owned memo response;
authentication and the surrounding owned ResearchJob remain real fixture reads.

[memo-charts.ts](memo-charts.ts) uses the AAPL FY 2025 and FY 2026 cash-flow
figures in the chart ticket to exercise chart placement and source navigation.
