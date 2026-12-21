# Minimal frontend design

Use this note as the agreed first-release specification for the invited-user
frontend and its supporting API work. Product decisions are agreed; contract
clarifications from review and deferred deployment choices are listed below.
Browser sessions, allowance accounting, and trial workload enforcement are
implemented by tickets `investment-agent-vet.1`, `investment-agent-vet.4`, and
`investment-agent-vet.5`. The remaining frontend and deployment work is tracked
in Beads under `investment-agent-vet`. The [API guide](api.md) describes current
endpoint behaviour.

The [frontend application](../frontend/README.md) implements landing, sign-in,
required password replacement, logout, owned history, default and custom memo
submission, allowance and status updates, and saved Markdown with assumptions,
ranked backlog, and interactive citation evidence.
The [container bundle](../deploy/README.md) packages the frontend, API, and worker.

## Agreed user flow

Visitors enter through the public Apple Research Memo. Invited users can sign in
from its header to reach their research workspace.
The workspace presents their previous ResearchJobs and two creation actions:

| Action | Behaviour |
| --- | --- |
| **Generate memo** | Submit a ticker using the application's default research configuration. |
| **Custom research job** | Submit a ticker with editable research questions and filing counts, initially populated with defaults. |

Both paths produce a saved Research Memo. One viewer opens previous memos and
newly completed results. Each user sees only their own jobs and results in the
shared workspace interface. The workspace and completed reports share the
landing page’s masthead, typography, and responsive layout. See
[Agreed visual design](#agreed-visual-design).

Raw filing ingestion and Securities and Exchange Commission (SEC) evidence
preparation run behind the scenes. The frontend has no separate
**Advanced tools** action.

### Public Apple memo

The landing page opens the completed Apple Research Memo on **Memo**. Its hero
shows the memo headline, the central question, and the filing periods, beside
the memo's first saved chart. Key figures and the question count come from the
saved financial evidence and assessments; a figure the saved data lacks is
left out. The source links open the annual filing for 26 September 2026 and
the quarterly filing for 27 June 2026.
[Agreed visual design](#agreed-visual-design) sets the layout, colours,
typography, and reading order.

The **Questions** tab contains all 104 saved assessments. Its tracker shows
one square per question. Selecting a square shows that answer in the panel
beside it and updates the link. Each collapsed row below shows the question,
coverage status, and an answer summary or evidence gap.
Expanding the row reveals the full saved answer, cited findings, missing
information, conflicts, and assessment details. Readers can share a link to a
tab, memo section, or question. A memo passage can link to the assessment
identified on that saved passage. Public financial citations open the same
financial evidence panel as signed-in citations, including calculation inputs,
reported measures, and saved source mappings.

Public access applies to one fixed Apple example. Reading it requires no
account or new research run. **Sign in** takes provisioned users to the
workspace, where their own jobs retain the existing access checks.

## Agreed visual design

The interface reads as an institutional research tool: a light ground, ink
text, one cobalt accent, and hairline rules. It avoids decorative effects so
figures and citations carry the page.

### Colour tokens

`frontend/src/styles.css` defines the palette as CSS variables in `:root`.
Components use the tokens rather than literal colours.

| Token | Value | Use |
| --- | --- | --- |
| `--paper` | `#f5f6f8` | Page background |
| `--surface` | `#ffffff` | Panels, headers, and inputs |
| `--ink` | `#0b0d12` | Text and the primary button |
| `--soft`, `--muted` | `#3d424c`, `#5f6572` | Body copy and secondary labels |
| `--line`, `--line-strong` | `#dfe2e8`, `#c4c9d3` | Hairline rules and input borders |
| `--cobalt` | `#2448d8` | Accent, links, citations, and answered status |
| `--cobalt-dim` | `#b9c5f0` | Partial status and in-progress markers |
| `--signal` | `#c8402a` | Failure and conflicting status |

### Typography

- Use Schibsted Grotesk for all text, at weights 400, 500, and 600.
- Set headings at 600 with -0.02 em tracking, and balance their line breaks.
- Use no monospace face, including for figures. Slashed or dotted zeros are
  not acceptable.
- Use tabular figures only where numbers align, such as tables, dates, and the
  question tracker. Prose keeps proportional figures because the face's
  tabular full stop leaves a visible gap.
- Use sentence case. Do not use all-caps labels or wide letter-spacing.

### Components

- Show status as plain text beside an 8 px square marker. Do not use tinted
  badge backgrounds.
- Use 1 px hairlines instead of shadows, and corner radii of 3 px or less.
- Do not use glows, grid backgrounds, or status pills.
- Show question coverage as a tracker grouped by category, with one square per
  question that links to its assessment.

### Page layouts

The [frontend mock-ups](frontend-mockups/README.md) show each page as boards
R1 to R12. The project owner keeps the editable versions on a private design
canvas.

| Page | Board | Layout |
| --- | --- | --- |
| Public memo | R1 | White hero with the memo title and a net-sales-by-line chart, a key figures strip, then memo outline, article, and question-coverage panel. |
| Public questions | R2 | Hero, the category tracker beside a selected-answer panel, then category navigation and the question list. |
| Citation evidence | R3 | Memo stays visible. The side panel shows lineage from claim to source, calculation, and quote check, with the filing excerpt. |
| Sign in and password change | R4, R5 | Split screen: dark statement panel on the left, form on the right. |
| Not found | R6 | Large heading with links to the workspace and the Apple example. |
| Workspace | R7 | Hero with a new-memo card and remaining allowance, summary counts, then research history. |
| Custom research | R8 | Question editor beside a run panel with ticker and filing counts. |
| Running job | R9 | Job heading and progress beside its pipeline steps. |
| Saved memo | R10 | Same structure as R1, under the **Memo** and **Questions** tabs. |
| Mobile | R11, R12 | Single column at 390 px with no horizontal scrolling: compact header, the hero without its chart, key figures two across, tabs, and history as stacked rows. Citation evidence fills the screen. |

The citation board shows a quote-check step that the API does not report yet.
The panel omits it until `investment-agent-21sx` adds the result.
The running-job board shows pipeline steps that the API does not expose yet.
See [Report progress](#report-progress). Until the progress extension
exists, the page lists the pending, running, and completed statuses beside the
job heading and marks the current one.

## Agreed invited access

The operator creates accounts and gives invited users temporary credentials.
Users must change their password on first login before accessing their workspace.
Public registration is disabled at the API boundary; hiding a registration page
alone does not enforce invited access.

The existing [account helper](../src/app/cli/README.md) supports provisioning
temporary credentials and requiring a password change. Disabling public
registration is supporting API work for this design.

Forgotten passwords use an operator-assisted reset in the first version. The
operator issues temporary credentials and requires a password change. Automated
email recovery is deferred; trusted account-reset support is implementation work.

## Agreed browser sessions

The website uses a server-tracked session identified by a protected browser
cookie. The session has a fixed maximum lifetime of 24 hours from login and
can persist between browser visits within that period. Logout and password
resets invalidate the relevant server-side sessions. Session expiry does not
cancel submitted research jobs.

Password resets also invalidate previously issued bearer credentials for the
account. Completing the subsequent password change must not make an older
bearer token valid again.

Session creation, cookie-aware authentication, persistence, expiry, and
invalidation are supporting backend work. Extending the existing bearer JWT
lifetime alone does not implement this design.

## Agreed submission allowance

The backend enforces each invited user's provisioned research allowance when
accepting a new submission. The workspace shows the remaining allowance before
submission. Enforcement must prevent concurrent submissions from exceeding the
allowance and reject exhausted accounts before dispatching research work.

This is a cost-control requirement for the invited demonstration. The
[allowance contract](api.md#allowance-and-response-loss-replay) enforces it when
a submission is accepted.

Each accepted new ResearchJob consumes one allowance, including jobs that later
fail. Rejected submissions consume none. Worker retries and recovery of the
same job consume no additional allowance; a fresh user submission consumes a
new allowance. Reading saved memos consumes none. The operator can manually
restore allowance after an application failure; failures do not trigger an
automatic refund.

Responses for accepted submissions must identify the durable ResearchJob,
including when submission fails after that job has been created. The browser
must distinguish an accepted job that failed from a rejected submission. The
`Idempotency-Key` identifies a replay after a lost HTTP response, recovering the
accepted job without another charge. A deliberate fresh attempt uses a new key
and consumes another allowance.

Trial access must also prevent costly standalone SEC preparation from bypassing
the allowance. A submission allowance limits job count; application-enforced
question and filing-count limits must bound the work allowed within one job.

Custom jobs allow at most 104 research questions, matching the current default
Question Set, and at most three filings of each supported type. Filing counts
default to one per type. Users can remove questions and add replacements within
the question limit. These limits are application-managed, enforced by the
backend, and adjustable by the operator.

## Agreed custom question retrieval

### Distinguish filing selection from query filters

The counts choose the latest available filings of each type for the job's
Pinned Retrieval Scope. Query filters can narrow that scope. Current default
questions filter to annual reports or quarterly reports; none target 8-K filings.
An unfiltered query searches all selected types together.

For example, selecting three of each type lets an annual-report query search
the selected three 10-K documents. An unfiltered query can search all nine
documents. Results are ranked across the eligible documents, so selection does
not guarantee evidence from every document or year. There is no automatic
question-to-year routing. See the [retrieval scope guide](../src/app/services/research_jobs/sec_evidence/README.md#pinned-retrieval-scope).

Counts limit searched evidence after preparation; they do not limit the complete
Selected Filing Set acquired and prepared by the existing pipeline. Smaller
counts therefore do not directly bound all ingestion and preparation costs.

### Use questions directly for semantic search

Use each newly authored research question directly as its semantic search query.
Semantic search retrieves passages by meaning and can accept the full question.
No large language model (LLM) call is needed to generate a query.

Unchanged default questions retain their curated retrieval queries. Editing a
default question must update its associated searches rather than reuse the old
wording. New and edited questions search all selected filing types by default;
clear stale query filters when a question is edited. Automatic question routing
is deferred. Unchanged default questions retain their existing query filters.

### Keep retrieval optimisation application-managed

Users edit research questions and filing counts. Search results per query,
evidence passages per question, keyword search, and other retrieval optimisation
settings use the application's tested configuration.

This decision supersedes the earlier proposal for a user-facing keyword switch
and a separate semantic-only default for custom jobs. The application manages
search queries and any keyword fallback for newly authored or edited questions.

### Preserve submitted settings

Each submitted job retains its exact questions and retrieval configuration.
Changing defaults or editing another submission must not alter existing jobs.
The existing [configuration lifecycle](../src/app/services/research_jobs/sec_evidence/README.md#retrieval-configurations)
stores a permanent copy of each submitted configuration.

## Agreed code structure

Place the frontend in a top-level `frontend/` directory. The existing `src/`
remains the Python import root for the backend.

```text
frontend/
├── src/
│   ├── pages/
│   ├── features/
│   │   ├── auth/
│   │   ├── research-jobs/
│   │   └── memo-viewer/
│   ├── api/
│   └── components/
└── package.json
```

Pages compose screens and navigation. Features own authentication, research
forms, job history, and memo interactions. The API client handles requests,
authentication headers, and response types. Shared components provide reusable
presentation elements as needed.

The backend continues to own research execution, configuration validation,
persistence, and access checks.

## Agreed frontend dependencies

| Purpose | Choice | Reason |
| --- | --- | --- |
| Interface | React and TypeScript | Reusable views and forms with typed API data. |
| Development and build tools | [Vite](https://vite.dev/guide/) | Local development server and a static production build. |
| Navigation | [React Router](https://reactrouter.com/start/declarative/installation) | Landing, login, workspace, and individual memo routes. |
| Styling | Plain CSS with CSS Modules | Shared colours, spacing, and typography with styles scoped to components. |
| Memo rendering | [react-markdown](https://github.com/remarkjs/react-markdown) and [remark-gfm](https://github.com/remarkjs/remark-gfm) | React rendering with Markdown table support and custom citation handling. |
| API requests | Browser `fetch` | Initial requests and job-status polling. |

### Use Node for development and builds

Node executes the JavaScript development tools. npm installs frontend packages,
and Vite transforms TypeScript and React component syntax into JavaScript the
browser can execute. The development server updates the browser as code changes.

Node is also used to build the deployment files. It can run inside a development
or build container, so developers do not need to install it on their host machine.
The production frontend container serves the built files without a Node server.

### Render the saved memo

The backend saves the Research Memo as Markdown. `react-markdown` converts that
text into React elements, allowing control over their appearance and behaviour.
`remark-gfm` adds GitHub-style Markdown features, particularly tables for
financial comparisons.

Add a project-specific rendering extension for `[[passage:<uuid>]]` and
`[[financial:<uuid>]]` markers. It turns markers into citation buttons that
open the corresponding saved SEC or financial evidence. The libraries do not
resolve these markers automatically.

Reading a memo displays the saved content without rewriting it or making a
model call. The rendering extension adds presentation behaviour without changing
the stored Markdown.

## Agreed container deployment

The first release includes a hosted website for invited users. The application
runs on hosted infrastructure independently of the developer's computer. Local
development and validation precede deployment. The hosting provider, domain,
and allocation of services across hosted infrastructure remain undecided.

Use a multi-stage Docker build:

1. A Node build stage installs frontend dependencies and builds the static files.
2. A final [Caddy image](https://github.com/docker-library/docs/blob/master/caddy/README.md),
   using `caddy:2-alpine`, contains Caddy and the built files.

Caddy serves the frontend and forwards API requests to FastAPI under the same
website address. The frontend container runs alongside the API and worker.
Caddy supports this [static frontend and API pattern](https://caddyserver.com/docs/caddyfile/patterns).
It can also [manage HTTPS](https://caddyserver.com/docs/quick-starts/https)
when a public domain and the required network access are configured.

## Agreed form and viewer details

### Custom job form

- Start the custom question editor with default questions and allow adding,
  editing, and removing questions.
- Offer separate counts for annual reports (10-K), quarterly reports (10-Q),
  and current-event filings (8-K), with a reset to application defaults. Current
  defaults request the latest one of each type; fewer may be available.
- Keep question categories, identifiers, search-query construction, and retrieval
  optimisation application-managed.

The [champion configuration](../src/app/services/research_jobs/sec_evidence/configurations/champion-v6.yaml)
defines current application defaults. The frontend should load those defaults
from the application and change only questions and filing counts in response
to user edits.

### Job history and memo viewer

- Show pending, running, completed, or failed status. Users can leave and return
  to an active job, open a completed memo, or submit a fresh job after failure.
- Defer detailed pipeline progress and cancellation beyond the first version.
- Render the memo as Markdown with clickable citations, source evidence,
  assumptions, and the ranked Research Backlog.
- Open citations in a side panel while keeping the memo visible. SEC citations
  open at the exact excerpt within the saved filing text. Financial citations
  show values, periods, units, and calculation basis where available.

### Tabs for completed jobs

Once a ResearchJob completes successfully and its Research Memo is saved, show
the **Memo** and **Questions** tabs on the job detail page. Use the
same view when the user opens a completed job from history. Open **Memo** first. Use the saved ticker and completion date in the cover,
and the company name when the saved title identifies it. For ambiguous titles,
use the ticker and keep the authored heading in the article. Build section navigation
from the memo headings and filing links from its cited evidence.

In **Questions**, number the questions in their saved order. Show
each question with its coverage status, and name its category in the
selected-answer panel and the category navigation. Display the saved
answer summary or evidence gap underneath. Expand a row for the full answer. Link each cited finding or conflict to its
exact excerpt and the original SEC filing. Use the citations from that
question's [saved assessment](../src/app/services/research_jobs/question_assessment/README.md#assessment-statuses),
including passages the memo did not cite. Show material gaps beneath the answer and keep the rationale and limitations under **Assessment details**.

## Existing API support and design constraints

### Submit jobs and load defaults

The API already supports authentication, job submission, owned job listing,
and saved memo reads. The [private configuration endpoint](api.md#upload-a-private-configuration)
accepts a YAML upload containing the complete Question Set and retrieval settings.
The form can prepare that upload, with configuration identities and versions
managed by the application. Loading current defaults needs an API addition.

### Manage question metadata

The [question contract](../src/app/services/research_jobs/sec_evidence/questions.py)
requires categories, stable identifiers, and at least one query per question.
The form should manage these details. The backend must validate submitted
settings and apply appropriate limits.

### Report progress

Existing job status reads expose `pending`, `running`, `completed`, and `failed`
states. Detailed pipeline progress would require an API extension.

### Handle attachments and free-text prompts

Research attachments are stored but are not automatically consumed as memo
evidence. The current memo pipeline also does not consume the submission's
free-text prompt. See the [submission contract](api.md#submit-a-job) before
adding either input to the form.

## Review clarifications

- Server-side enforcement of permitted configuration changes, including direct
  YAML submissions and hidden workload settings, is implemented in ticket 5. See
  [trial workload admission](api.md#trial-workload-admission).
- Owned submission identities distinguish response-loss replay from a deliberate
  fresh attempt. See the [allowance contract](api.md#allowance-and-response-loss-replay).
- Confirm the hosted operator procedure for jobs left running when a worker
  stops before failure cleanup can execute.

## Deferred implementation and deployment choices

- Detailed question-editor interactions and visual styling can be resolved in
  the implementation tickets within the agreed controls and limits.
- Hosting provider, domain, and deployment topology for the agreed hosted website.

Record approved implementation work in Beads. Each ticket must include its
acceptance criteria and sufficient design context to work independently. This
design note is retained in Git alongside the integrated backend changes.
