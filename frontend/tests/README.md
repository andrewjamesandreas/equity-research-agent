# Browser checks

[session.spec.ts](session.spec.ts) exercises real HTTP authentication through the
interface: provisioning, password replacement, reload, logout revocation, account
isolation, expiry, retry states, mobile layout, and rejected public registration.

[research.spec.ts](research.spec.ts) checks real default admission, allowance
charges, saved lifecycle reads, rendered memo tables, assumptions, and ranked
backlog. It covers fresh attempts after failure, lost-response recovery across
refresh and session expiry, preservation of a newer request across tabs, account
isolation, rejected replay, foreign memos, unfamiliar statuses alongside known
outcomes, and slow status reads spanning
multiple polling intervals.

[custom-research.spec.ts](custom-research.spec.ts) checks current defaults,
add/edit/remove/reset, filing counts, saved custom snapshots, response-loss
recovery, explicit stale-default reload, and custom retry without falling back
to default settings. The fixture exposes a test-only snapshot reader.

[citations.spec.ts](citations.spec.ts) opens saved SEC and all five financial
evidence forms without new work. It checks Unicode excerpts and source context,
zero versus unavailable values, tables, lineage steps and views, previous and
next citations, repeated references, code and malicious Markdown, malformed and
foreign evidence, historical responses, focus return, logout, narrow layouts,
and late status reads while a panel is open.

The citation suite also reopens a saved memo with line and grouped bar charts,
checks the fiscal values, and opens a chart point’s financial source.

[mobile.spec.ts](mobile.spec.ts) opens every route at 390 px, including the
public memo and questions, both citation kinds, sign-in, password change, not
found, the workspace, custom research, running, failed and saved jobs. Each
must fit without horizontal scrolling, and an open citation fills the width.

[playwright.config.ts](../playwright.config.ts) starts a test-only API and HTTPS
Vite process. Both reject existing listeners. Each API run owns a disposable
PostgreSQL container, each test provisions separate accounts, and each browser
test has a fresh context. Docker is required. No production data or paid services are used.

Use `FRONTEND_TEST_PORT` and `FRONTEND_API_TEST_PORT` to select two distinct
free ports when running worktrees concurrently. Defaults are `4173` and `8102`.
Run the commands in the [frontend guide](../README.md#validate-changes).

The [test API](fixtures/README.md) uses production auth, admission, configuration
registration, allowance, reconciliation, and history handlers. It creates jobs
and changes their status through the backend's submission and lifecycle code.
The dispatcher and owned saved memo content are controlled fixtures, so no worker
or model runs.
Real memo persistence, migrations, and concurrent transactions remain covered by
the backend [test suite](../../tests/README.md). Browser traces and screenshots
are written under ignored `test-results/`; failures retain a trace for diagnosis.
