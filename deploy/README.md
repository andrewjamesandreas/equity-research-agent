# Container deployment

This directory owns the provider-independent pilot bundle. It builds the
frontend into Caddy static files and runs the API and Taskiq worker separately.
The root [development Compose file](../docker-compose.yml) remains unchanged.
Choosing a hosting provider, buying infrastructure, and publishing the site
remain separate decisions.

## Supply configuration and policies

Use Docker Compose 2.24 or newer. Copy [production.conf.example](production.conf.example)
to a private file, for example `/etc/research-pilot/production.conf`, and restrict
its permissions to the operator. Replace every `replace-` value before hosting.
Use `--env-file` explicitly; the recipes disable implicit environment-file loading.

Set `SITE_ADDRESS` to the website domain and `BROWSER_ORIGIN` to its exact HTTPS
origin. Publish only Caddy's HTTP and HTTPS ports. The domain must resolve to
the server and ports 80 and 443 must be reachable for automatic certificates.
For local verification, `SITE_ADDRESS=https://localhost` uses Caddy's local CA;
trust its exported root certificate in the client. Port overrides also require
the matching port in `BROWSER_ORIGIN`.

Set `POLICY_CATALOG_PATH` to the absolute path of the tracked policy catalog in
the deployment checkout, for example
`/home/deploy/investment-agent/src/app/services/documents/regulatory_filings/chunking_policies.yaml`.
The Docker build context excludes the catalog, so Compose mounts it read-only.
The mount refuses to create a missing host path. The `policies` prerequisite
resolves the champion and validates its historical definitions before
migrations, API, or worker startup. Pulling a new commit updates the catalog
with the code; rebuild and restart to apply both. The
[representation policy guide](../src/app/services/documents/regulatory_filings/README.md)
explains the catalog's versioning rules.

Use service names in container URLs: `db`, `redis`, `storage`, `litellm`, and
`litellm_db`. The application database URL must use the matching `DB_*`
credentials. URL-encode special characters in URL credentials. The supplied
Postgres image includes pgvector. An alternative database must provide that
extension and let the migration role install it.

Database, queue, object-storage, and model-gateway endpoints can point to
operator-managed services instead. They must be reachable from the containers.
The bundled supporting services still start; remove them with a reviewed Compose
override when external services replace them. Keep storage credentials consistent
with the selected endpoint and set `STORAGE_USE_SSL` accordingly. The bucket
initialiser requires permission to create the configured bucket or access one
already owned by that account. Provider-capacity Redis requires AOF persistence,
`appendfsync always`, and `maxmemory-policy noeviction`. Restricted managed Redis
must allow the readiness check's `CONFIG GET`, or needs a reviewed equivalent
readiness configuration proving those guarantees.

All provider credentials remain runtime environment values. Node receives no
application environment file or secret build argument. The Docker context uses
an allowlist. Shared provider scope, policy identity, request/token caps, and
trial limits remain externally configurable. Keep the
[provider admission contract](../docs/runtime-configuration.md#shared-question-assessment-provider-capacity)
when supplying another gateway; [litellm_config.yaml](../litellm_config.yaml)
disables gateway retries and fallbacks. Placeholder provider keys support
startup and smoke checks; actual analyses need valid keys.

## Build and start

Run these commands from the repository root:

```bash
just production-build /etc/research-pilot/production.conf
just production-up /etc/research-pilot/production.conf
just production-check /etc/research-pilot/production.conf
```

The API image uses Python 3.12 and `uv sync --locked --no-dev --extra ci-cpu`;
API and worker share it. The `ci-cpu` extra installs the CPU-only Torch build,
which omits the CUDA libraries a GPU-less host cannot use. Embeddings run on the
CPU either way. The frontend image uses a Node build stage and `caddy:2-alpine`
at runtime. No Node server runs in production.
The shared model-cache volume preserves downloaded embedding assets; downloading
the pinned public model may be needed before a first real analysis.

Compose starts pgvector Postgres, durable Redis, object storage, LiteLLM with
its own database, and Prometheus. Their images default to pinned release tags;
set the matching `*_IMAGE` variable to upgrade deliberately. It validates the catalog, applies Alembic
migrations, and creates or checks the storage bucket before starting the API
and worker. Initialisation fails closed. `production-up` waits for configured
health checks; inspect service logs if a prerequisite fails.

Caddy proxies the complete auth, research, analysis, SEC, and API-documentation
paths without stripping them. Other paths use the static SPA fallback, so
workspace refreshes and deep links work. The original `Origin` and protected
session cookie reach FastAPI under one website origin. Public registration is
forced off in this bundle.
The API has no published host port and trusts forwarded headers on its private
container network, preserving HTTPS in API-generated redirects. Do not expose
the API port directly without restricting trusted proxy addresses.

Provision invited accounts through trusted container access:

```bash
COMPOSE_DISABLE_ENV_FILE=1 docker compose --env-file /etc/research-pilot/production.conf \
  -f compose.production.yml exec -T api python -m app.cli.main provision-trial-user
```

The temporary password is shown once. Use the same command prefix with
`reset-user-password --username NAME` for an operator reset, or see the
[CLI guide](../src/app/cli/README.md) for allowance management. Deliver
credentials securely.

## Check readiness and persistence

The API health check verifies its listener, migrated schema, Redis, admission
persistence settings, and bucket access. The worker's periodic health check
checks dependencies without queuing work, so a long analysis does not make it
unhealthy. `production-check` additionally dispatches a provider-free Taskiq
probe and waits for its result. Its ten-second limit assumes an idle worker;
a busy worker can delay the probe. Probe results are deleted after consumption
and expire after 60 seconds if they finish after the caller times out. Ordinary
analysis-result retention remains unchanged.
Container health alone does not prove upstream provider access or model capacity.

Persistent named volumes hold application Postgres, gateway Postgres, Redis AOF,
objects, model cache, Prometheus data, and Caddy certificates/configuration.
`just production-down CONFIG` retains those volumes. Keep the same Compose
project name and volume identities across restarts. Changing a project name
selects different volumes. Never use `down --volumes` for a live deployment.

Run a disposable local HTTPS smoke with the preserved catalog:

```bash
just production-smoke /absolute/path/to/chunking_policies.yaml
```

This builds the production images, creates fresh isolated volumes and loopback
ports, and uses new synthetic credentials. It checks login, mandatory password
replacement, origin rejection, owned reads, SPA routing, worker execution, and
absence of runtime secrets from static assets. It recreates the containers and
checks saved sessions/history, Redis, and object bytes before logout. It makes
no research submission or paid provider call. It stops its containers and
retains volumes and redacted evidence under `.scratch/container-smoke/`.
That directory's private synthetic configuration can reproduce the stack; pass
its directory name as the Compose `-p` project name to reuse the same volumes.
Synthetic service passwords include reserved URL characters, exercising encoded
database and Redis credentials as part of the migration and readiness checks.

## Update an existing stack

Each release is a version tag, `vMAJOR.MINOR.PATCH`, on `main`. Until scheduled
backups exist, take verified database and object-storage backups first. Then,
on the host:

```bash
cd ~/investment-agent
git fetch --tags
git checkout --detach v1.2.3
deploy/release.sh v1.2.3
```

[`release.sh`](release.sh) refuses a checkout that is not at the named tag or
has local changes. It then:

1. Pauses new research submissions, memo resumes, and SEC filing processing
   jobs, then waits for active ResearchJobs and SEC filing processing jobs to
   finish. If any remain after `RELEASE_DRAIN_TIMEOUT` seconds
   (default 1800), it resumes submissions, restores the checkout to the
   previously recorded tag, and stops before changing the running stack. A
   SEC filing processing job left `running` by an exited worker blocks every
   drain, directly or through its ResearchJob, until you
   [fail it](../src/app/cli/README.md#pause-research-submissions).
2. Runs `production-build` and `production-up`. Compose runs the `policies`,
   `migrate`, and `bucket` prerequisites before it replaces the API and worker,
   so Alembic migrations apply here.
3. Runs `production-check` and fetches `BROWSER_ORIGIN/openapi.json` through
   Caddy.
4. Records the tag in `/etc/research-pilot/released-tag` and resumes submissions.

It takes the same release lock as the SSH entry point, so only one release
runs at a time.

If the build, startup, or checks fail, the script checks out the previously
recorded tag, rebuilds it, and restarts only the API, worker, and web services.
It skips `migrate`, because the older code's Alembic history does not include
the newer revision. When those checks pass, it resumes submissions and exits
non-zero. When the rollback fails too, submissions stay paused and the script
prints the command to resume them once the stack is healthy.

To return to an earlier release deliberately, check out its tag and run
`release.sh` with it. When that tag is older than the recorded release, the
script likewise keeps the schema and restarts only the application services.
The [CLI guide](../src/app/cli/README.md#pause-research-submissions) explains the
pause commands for manual maintenance.

Rolling back code does not downgrade the schema. Keep each release's migrations
compatible with the previous release's code, because a rollback runs that code
against the migrated schema. When a release cannot meet that rule, restore
compatible backups instead of relying on rollback.

The first release that adds the pause commands runs while the older version is
live, so the pause step cannot run. Confirm that no ResearchJob or SEC filing
processing job is active, then run `RELEASE_SKIP_PAUSE=1 deploy/release.sh v1.2.3`.
The first release also has no recorded previous tag, so a failure leaves it in
place for investigation.

Pin supporting image digests in the private configuration before a hosted
release and record them with the backups. The bundle permits image overrides
without selecting a provider. Final hosted verification, backup schedules,
capacity, and the operating runbook remain gated by the remaining pilot tickets
and the human hosting decision.

### Release over SSH

[`release-entrypoint.sh`](release-entrypoint.sh) lets an automated release
start `release.sh` without receiving a shell. It accepts only a tag such as
`v1.2.3`, refuses to start while another release holds its lock, fetches the
tag, checks that `origin/main` contains it, checks it out, and runs that tag's
`release.sh`. It never replaces a local tag that has moved on the remote.

The release runs detached from the SSH session and writes
`~/.local/state/research-pilot/releases/<time>-<tag>.log`, which the entry point
streams back. A disconnected or cancelled client does not stop a release; read
its log on the host.

Install it outside the checkout, so a release never rewrites the running
script. Repeat the install when the entry point changes:

```bash
sudo install -m 755 ~/investment-agent/deploy/release-entrypoint.sh \
  /usr/local/bin/research-pilot-release
```

Create a dedicated key pair on a trusted machine, not on the host. Add its
public key to `~deploy/.ssh/authorized_keys` on one line, restricted to the
entry point:

```text
restrict,command="/usr/local/bin/research-pilot-release" ssh-ed25519 AAAA... research-pilot-release
```

`restrict` disables port, agent, and X11 forwarding and terminal allocation.
SSH passes the client's command to the entry point as `SSH_ORIGINAL_COMMAND`,
so `ssh deploy@<host> v1.2.3` releases `v1.2.3` and any other command is
refused. To rotate the key, add the new line, update the client, then delete
the old line. To revoke release access, delete the line.

### Release from GitHub Actions

The [deploy-production workflow](../.github/workflows/deploy-production.yml)
releases each pushed `vMAJOR.MINOR.PATCH` tag. It runs the full lint-and-test
check on the tagged commit, then connects to the host with the restricted key
from [Release over SSH](#release-over-ssh) and sends the tag. One release runs
at a time; later tags wait rather than cancel it.

To release, merge the change to `main`, then publish a GitHub release whose new
tag, such as `v1.2.3`, targets `main`. A tag created by another workflow's
default `GITHUB_TOKEN` does not start this workflow. To redeploy an earlier
release, run the workflow manually with its tag.

Set up the `production` environment under the repository's **Settings >
Environments** with these secrets:

| Secret | Value |
| --- | --- |
| `DEPLOY_SSH_KEY` | The restricted key pair's private key |
| `DEPLOY_KNOWN_HOSTS` | The host's `known_hosts` line, verified against its host key fingerprint |
| `DEPLOY_HOST` | The host name or address that `DEPLOY_KNOWN_HOSTS` names |

Produce the `known_hosts` line with `ssh-keyscan -t ed25519 <host>`. Compare its
fingerprint, from `ssh-keygen -lf -`, with
`ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` run on the host before you
save it. Add required reviewers to the environment if a person should approve
each release.

The workflow cannot set `RELEASE_SKIP_PAUSE`. Run the first release that adds
the pause commands on the host, as described above.
