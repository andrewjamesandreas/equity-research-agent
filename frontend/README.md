# Research Desk frontend

The landing page opens a [public Apple memo](src/pages/apple/README.md) with saved assessments and filing evidence. Research Desk provides invited users with sign-in, required password replacement,
default and custom memo generation, and their owned ResearchJob history and saved memos.
React composes the screens, React Router
protects navigation, and the API remains responsible for authentication and ownership.

## Run locally

Use Node 22.12 or newer and the backend prerequisites in the root
[README](../README.md#how-to-run). Install the locked dependencies:

```bash
just frontend-install
```

Start the API with the exact frontend origin configured, then start Vite in a
second terminal:

```bash
BROWSER_ORIGIN=https://127.0.0.1:5173 just api-local
just frontend-dev
```

Open `https://127.0.0.1:5173` and accept the local development certificate.
Vite forwards API paths to `http://127.0.0.1:8000`. Set `RESEARCH_API_TARGET`
when the API uses another address. Keep `BROWSER_ORIGIN` aligned with the
address in the browser, including the port. Vite refuses an occupied port.

The development certificate is generated locally by Vite's basic SSL plugin.
Browser cookies require HTTPS even during local development. The frontend
sends same-origin requests and stores no credentials in JavaScript storage.

## Validate changes

```bash
just frontend-typecheck
just frontend-build
just frontend-browser-install
just frontend-test
```

The production build is written to `frontend/dist`. The browser checks also
need `uv sync --locked --all-groups` and the ignored policy catalog described
in the root setup guide, plus Docker. They start their own API and HTTPS Vite
processes, use a disposable PostgreSQL container, and make no model or provider requests.
See [browser tests](tests/README.md) for isolation and port settings.

Open citation controls in a saved memo to inspect SEC excerpts and context or
financial observations and calculation inputs. For a chart, open **Values and sources**
and select a plotted value to inspect its source. The evidence panel uses the saved
response and consumes no research allowance. Close it or press Escape to return
to the citation. See the [memo reader](src/features/memo-viewer/README.md) for
keyboard behaviour and evidence boundaries.

## Select the change point

| Change                                                | Owner                                                               |
| ----------------------------------------------------- | ------------------------------------------------------------------- |
| Request encoding, response validation, and API errors | [API client](src/api/README.md)                                     |
| Session restoration, revocation, and identity changes | [Authentication](src/features/auth/README.md)                       |
| Owned history loading and presentation                | [Research jobs](src/features/research-jobs/README.md)               |
| Saved Markdown, assumptions, backlog, and citation evidence | [Memo reader](src/features/memo-viewer/README.md)                |
| Route protection and screen composition               | [Application and pages](src/README.md)                              |
| Shared layout, typography, and feedback               | [Components](src/components/README.md) and [styles](src/styles.css) |

The [agreed frontend design](../docs/frontend-design.md) owns product decisions.
The workspace generates default memos or custom research with editable questions
and filing counts over trusted application settings. Saved memos include SEC and
financial citation evidence.
The [container bundle](../deploy/README.md) builds this frontend and serves its
static output through Caddy alongside the API and worker.
