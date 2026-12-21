"""Exercise a fresh local HTTPS container stack without paid provider calls."""

import argparse
import json
import os
from pathlib import Path
import re
import secrets
import socket
import ssl
import subprocess
from urllib.parse import quote

import httpx

ROOT = Path(__file__).resolve().parents[1]


def docker_client_environment() -> dict[str, str]:
    """Keep Docker connectivity while excluding ambient Compose/application settings."""
    client_keys = {
        "PATH",
        "HOME",
        "TMPDIR",
        "XDG_RUNTIME_DIR",
        "SSH_AUTH_SOCK",
        "DOCKER_HOST",
        "DOCKER_CONTEXT",
        "DOCKER_CONFIG",
        "DOCKER_TLS_VERIFY",
        "DOCKER_CERT_PATH",
    }
    return {
        **{key: value for key, value in os.environ.items() if key in client_keys},
        "COMPOSE_DISABLE_ENV_FILE": "1",
    }


def run_smoke(catalog: Path, *, build: bool) -> Path:
    """Create isolated Compose volumes and verify auth, ownership, queue and persistence."""
    catalog = catalog.resolve(strict=True)
    identifier = f"research-smoke-{secrets.token_hex(4)}"
    artifacts = ROOT / ".scratch" / "container-smoke" / identifier
    artifacts.mkdir(parents=True)
    configuration = artifacts / "synthetic.conf"
    # Distinct loopback ports avoid host infrastructure and other worktree checks.
    sockets = [socket.socket(), socket.socket()]
    try:
        for listener in sockets:
            listener.bind(("127.0.0.1", 0))
        http_port, https_port = (listener.getsockname()[1] for listener in sockets)
    finally:
        for listener in sockets:
            listener.close()
    password = f"{secrets.token_hex(24)}:@/+%"
    encoded_password = quote(password, safe="")
    origin = f"https://localhost:{https_port}"
    values = {
        "SITE_ADDRESS": "https://localhost",
        "BROWSER_ORIGIN": origin,
        "HTTP_PORT": str(http_port),
        "HTTPS_PORT": str(https_port),
        "HTTP_BIND": "127.0.0.1",
        "HTTPS_BIND": "127.0.0.1",
        "POLICY_CATALOG_PATH": str(catalog),
        "DB_USER": "research",
        "DB_PASSWORD": password,
        "DB_NAME": "research",
        "DATABASE_URL": f"postgresql+psycopg://research:{encoded_password}@db:5432/research",
        "REDIS_PASSWORD": password,
        "BROKER_URL": f"redis://:{encoded_password}@redis:6379/0",
        "STORAGE_BUCKET": "research-smoke",
        "STORAGE_KEY": "synthetic-smoke-access",
        "STORAGE_SECRET": password,
        "SECRET_KEY": secrets.token_hex(32),
        "LITELLM_MASTER_KEY": f"sk-{secrets.token_hex(24)}",
        "GATEWAY_DB_USER": "litellm",
        "GATEWAY_DB_PASSWORD": password,
        "GATEWAY_DB_NAME": "litellm",
        "LITELLM_DATABASE_URL": f"postgresql://litellm:{encoded_password}@litellm_db:5432/litellm",
        "GATEWAY_UI_USERNAME": "synthetic-operator",
        "GATEWAY_UI_PASSWORD": password,
        "OPENAI_API_KEY": "TEST",
        "GEMINI_API_KEY": "TEST",
        "FMP_API_KEY": "TEST",
        "APPLICATION_IMAGE": "research-pilot-app:smoke",
        "FRONTEND_IMAGE": "research-pilot-web:smoke",
    }
    configuration.write_text(
        "".join(f"{key}={value}\n" for key, value in values.items())
    )
    configuration.chmod(0o600)
    command = [
        "docker",
        "compose",
        "--env-file",
        str(configuration),
        "-p",
        identifier,
        "-f",
        str(ROOT / "compose.production.yml"),
    ]
    environment = docker_client_environment()

    def compose(*arguments: str, input_text: str | None = None) -> str:
        completed = subprocess.run(
            [*command, *arguments],
            cwd=ROOT,
            env=environment,
            input=input_text,
            capture_output=True,
            text=True,
            check=False,
        )
        # Provisioning JSON is returned only to this process, never saved in logs.
        if input_text is None:
            with (artifacts / "compose.log").open("a") as output:
                log = completed.stdout + completed.stderr
                for secret in (
                    password,
                    encoded_password,
                    values["SECRET_KEY"],
                    values["LITELLM_MASTER_KEY"],
                ):
                    log = log.replace(secret, "[redacted]")
                output.write(log)
        if completed.returncode:
            raise RuntimeError(f"Compose {arguments[0]} failed; inspect {artifacts}")
        return completed.stdout

    try:
        compose("config", "--quiet")
        if build:
            print(f"Building production images; logs: {artifacts}", flush=True)
            compose("build")
        print(f"Starting fresh stack at {origin}", flush=True)
        compose("up", "-d", "--wait", "--wait-timeout", "360")
        compose("exec", "-T", "api", "python", "-m", "deploy.runtime", "worker")
        compose(
            "cp",
            "web:/data/caddy/pki/authorities/local/root.crt",
            str(artifacts / "root.crt"),
        )
        context = ssl.create_default_context(cafile=str(artifacts / "root.crt"))
        fixture = (ROOT / "deploy" / "smoke_fixture.py").read_text()
        accounts = json.loads(
            compose("exec", "-T", "api", "python", "-", "--seed", input_text=fixture)
        )
        first, second = accounts
        with httpx.Client(
            base_url=origin, verify=context, timeout=30, trust_env=False
        ) as client:
            paths = client.get("/openapi.json").json()["paths"]
            for path in paths:
                safe_path = re.sub(
                    r"\{[^}]+\}", "00000000-0000-0000-0000-000000000000", path
                )
                response = client.get(safe_path)
                assert response.headers["content-type"].startswith(
                    "application/json"
                ), path
            assert client.get("/workspace").status_code == 200
            redirect = client.get("/research-jobs/")
            assert redirect.status_code == 307
            assert redirect.headers["location"] == f"{origin}/research-jobs"
            assert (
                "text/html"
                in client.get("/workspace/deep-link").headers["content-type"]
            )
            assert client.get("/auth/session").status_code == 401
            assert client.get("/sec-filings/no-such-route").status_code == 404
            assert (
                client.get("/sec-filings/no-such-route")
                .headers["content-type"]
                .startswith("application/json")
            )
            assert (
                client.post(
                    "/auth/register",
                    json={
                        "username": "blocked",
                        "email": "blocked@example.com",
                        "password": "synthetic-password",
                    },
                ).status_code
                == 403
            )
            response = client.post(
                "/auth/session",
                headers={"Origin": origin},
                data={"username": first["username"], "password": first["password"]},
            )
            assert response.status_code == 200
            assert response.json()["must_change_password"] is True
            cookie = response.headers["set-cookie"].lower()
            assert "__host-research_session=" in cookie
            assert all(
                flag in cookie
                for flag in ("secure", "httponly", "samesite=strict", "path=/")
            )
            assert client.get("/research-jobs").status_code == 403
            assert (
                client.post(
                    "/trial/change_password",
                    headers={"Origin": "https://untrusted.invalid"},
                    json={},
                ).status_code
                == 403
            )
            new_password = secrets.token_hex(24)
            assert (
                client.post(
                    "/trial/change_password",
                    headers={"Origin": origin},
                    json={
                        "old_password": first["password"],
                        "new_password": new_password,
                        "retyped_new_password": new_password,
                    },
                ).status_code
                == 204
            )
            jobs = client.get("/research-jobs").json()
            assert [job["research_job_id"] for job in jobs] == [first["job_id"]]
            assert (
                client.get(f"/research-jobs/{second['job_id']}/memo").status_code == 404
            )
            assert client.get("/research-allowance").status_code == 200
            print(
                "HTTPS login, forced replacement, origin checks and owned reads passed",
                flush=True,
            )
            compose("cp", "web:/srv", str(artifacts / "frontend"))
            for asset in (artifacts / "frontend").rglob("*"):
                if asset.is_file():
                    contents = asset.read_bytes()
                    assert not any(
                        value.encode() in contents
                        for value in (
                            password,
                            encoded_password,
                            values["SECRET_KEY"],
                            values["LITELLM_MASTER_KEY"],
                        )
                    )
            print("Recreating containers while retaining volumes", flush=True)
            compose("down", "--timeout", "30")
            compose("up", "-d", "--wait", "--wait-timeout", "360")
            compose("exec", "-T", "api", "python", "-m", "deploy.runtime", "worker")
            assert client.get("/auth/session").status_code == 200
            assert client.get("/research-jobs").json() == jobs
            compose("exec", "-T", "api", "python", "-", input_text=fixture)
            assert (
                client.delete("/auth/session", headers={"Origin": origin}).status_code
                == 204
            )
            assert client.get("/auth/session").status_code == 401
        compose("ps", "--all", "--format", "json")
        (artifacts / "result.json").write_text(
            json.dumps(
                {
                    "passed": True,
                    "checks": [
                        "build",
                        "startup",
                        "HTTPS",
                        "SPA",
                        "origin",
                        "login",
                        "forced-password-change",
                        "owned-read",
                        "worker-roundtrip",
                        "frontend-secrets",
                        "container-recreation",
                        "database-session-history",
                        "redis",
                        "object-storage",
                        "logout",
                    ],
                },
                indent=2,
            )
            + "\n"
        )
        print(f"Container smoke passed; evidence: {artifacts}", flush=True)
    finally:
        compose("logs", "--no-color", "--tail", "200")
        compose("down", "--timeout", "30")
    return artifacts


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "catalog", type=Path, help="Preserved historical chunking policy catalog"
    )
    parser.add_argument(
        "--no-build", action="store_true", help="Use previously built smoke images"
    )
    arguments = parser.parse_args()
    run_smoke(arguments.catalog, build=not arguments.no_build)
