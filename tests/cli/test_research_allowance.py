"""CLI submission identity and trusted allowance adjustment entry points."""

import json
from uuid import UUID, uuid4

import httpx
from click.testing import CliRunner

from app.cli import main as cli_main


def test_cli_prints_identity_before_request_and_reuses_explicit_identity(
    monkeypatch, tmp_path
):
    identity = uuid4()
    requests = []
    client_type = httpx.Client

    def respond(request):
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "research_job_id": str(uuid4()),
                "submission_id": str(identity),
                "status": "failed",
                "accepted": True,
            },
        )

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        cli_main.httpx,
        "Client",
        lambda **kwargs: client_type(transport=httpx.MockTransport(respond), **kwargs),
    )
    result = CliRunner().invoke(
        cli_main.cli,
        [
            "analyze",
            "--ticker",
            "AAPL",
            "--access-token",
            "secret",
            "--submission-id",
            str(identity),
        ],
    )
    assert result.exit_code == 0
    assert f"Submission ID: {identity}" in result.output
    assert requests[0].headers["Idempotency-Key"] == str(identity)
    assert "secret" not in result.output
    report = next((tmp_path / "reports").glob("*.json"))
    assert json.loads(report.read_text())["submission_id"] == str(identity)


def test_cli_new_attempts_generate_different_submission_identities(
    monkeypatch, tmp_path
):
    identities = []
    client_type = httpx.Client

    def respond(request):
        identities.append(UUID(request.headers["Idempotency-Key"]))
        return httpx.Response(503, json={"detail": "Not accepted"})

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        cli_main.httpx,
        "Client",
        lambda **kwargs: client_type(transport=httpx.MockTransport(respond), **kwargs),
    )
    runner = CliRunner()
    for _ in range(2):
        result = runner.invoke(
            cli_main.cli, ["analyze", "--ticker", "AAPL", "--access-token", "secret"]
        )
        assert result.exit_code == 0
    assert len(set(identities)) == 2
