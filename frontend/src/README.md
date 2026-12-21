# Frontend application

[App.tsx](App.tsx) owns routes and the authentication gate. Public routes are
`/` and `/sign-in`. `/change-password` requires a session whose password must
change. `/workspace` and `/workspace/jobs/:jobId` require an authenticated account
with that requirement cleared.

[main.tsx](main.tsx) installs the router and session provider. Pages compose
[features](features/README.md) and [shared components](components/README.md).
The protected outlet is keyed by account identity so account changes discard
the previous account's private component state. The research provider retains
account-scoped polling and submission recovery across protected navigation.

Use the [frontend guide](../README.md) for commands and the
[pages guide](pages/README.md) for screen ownership.
