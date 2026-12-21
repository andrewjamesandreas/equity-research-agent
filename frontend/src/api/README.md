# Browser API client

[client.ts](client.ts) sends relative, same-origin requests with cookies and
validates identity and history responses before exposing typed data. Browser
code never reads or saves the protected session credential. The browser supplies
the mutation's `Origin` header.

`ApiError` retains the HTTP status, any safe string detail, and the optional
`Research-Rejection-Reason` header. That header carries stable reasons for
submission refusals. Requests disable browser caching. History reads accept
an abort signal so navigation can discard an in-flight response. An unfamiliar
status string leaves the job in history with a neutral status. Submission
acknowledgements still require a recognised lifecycle status.

[research.ts](research.ts) validates allowance, accepted submission identity,
custom defaults and limits, and saved memo responses. It sends an explicit `Idempotency-Key` and uses
`wait=false` for asynchronous submission. Custom requests carry an immutable JSON
string containing the displayed baseline, questions, and counts; hidden execution
settings are built on the server. Opaque citation evidence is retained
for the citation viewer to validate at its owning boundary.

[evidence.ts](evidence.ts) indexes the memo's cited arrays without fetching more
data. It validates SEC excerpt coordinates as Unicode code points and checks
financial references against the response's selected Financial Analysis Set.
Malformed or duplicate identities remain inactive. It preserves saved values
and units, validates source-link protocols, and excludes foreign-job acquisition
records from displayed provenance.

[charts.ts](charts.ts) accepts saved chart series only when their fiscal periods
line up and every point links to an owned financial citation. Invalid or duplicate
chart entries are omitted independently of the report.

Follow the backend [API contract](../../../docs/api.md) when adding requests.

[Browser API prefixes](routes.ts) constrain request paths and configure Vite.
Add a new prefix to the deployment proxy’s browser matcher in the same change.
The [proxy check](../../tests/proxy-routes.test.mjs) compares roots and subpaths
before the browser suite starts. Operator endpoints have their own matcher.
