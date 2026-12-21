# API endpoint groups

`sec.py` owns standalone SEC raw ingestion and SEC processing job routes.
`research_jobs.py` owns investment ResearchJob submission and result routes,
including owned saved memo reads independent of job completion.
New submissions pin `financial_memo/v2` before dispatch. Successful `wait=true`
returns the owned saved memo. A terminal failure or insufficient-evidence outcome
returns its status. A wait timeout returns `202` with running status.
Memo reads include Financial Evidence References and the complete Financial
Analysis Set when that set was selected. Filings-only results use the SEC-only
response shape.
Routes call services, not repositories. Saved job reads and their response
schemas come from [ResearchJob reports](../../services/research_jobs/reports.py);
SEC routes call the [document services](../../services/documents/README.md).
The routes add only status codes and `404` responses.
[`main.py`](../../../main.py) composes both routers without adding a URL prefix.

Both groups use the shared authentication and database dependencies in
`app.api`; SEC raw ingestion stores only immutable primary documents, while
SEC processing jobs may later chunk and embed that evidence.
Standalone submissions additionally require an operator-trusted account.
ResearchJob trial admission accepts only bounded question and filing-count
edits over trusted settings, as described in the [API contract](../../../../docs/api.md#trial-workload-admission).
