"""Trial-user provisioning CLI behaviour."""

import uuid

from click.testing import CliRunner

from app.cli import main as cli_main
from database.accounts.models import UserTable
from database.research_jobs.models import UserRunQuota


class TrialProvisioningSession:
    """Small transactional session fake for the provisioning CLI seam."""

    def __init__(self, *, fail_commit: bool = False) -> None:
        self.users: list[UserTable] = []
        self.quotas: list[UserRunQuota] = []
        self.committed = False
        self.rolled_back = False
        self.fail_commit = fail_commit

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return None

    def add(self, entity) -> None:
        if isinstance(entity, UserTable):
            self.users.append(entity)
        else:
            self.quotas.append(entity)

    async def flush(self) -> None:
        for user in self.users:
            if user.id is None:
                user.id = uuid.uuid4()

    async def commit(self) -> None:
        if self.fail_commit:
            raise RuntimeError("database unavailable")
        self.committed = True

    async def refresh(self, _entity) -> None:
        return None

    async def rollback(self) -> None:
        self.rolled_back = True
        self.users.clear()
        self.quotas.clear()


def test_provision_trial_user_creates_user_and_quota_and_displays_credentials(
    monkeypatch,
):
    session = TrialProvisioningSession()
    monkeypatch.setattr(cli_main, "async_session_factory", lambda: session)

    result = CliRunner().invoke(cli_main.cli, ["provision-trial-user"])

    assert result.exit_code == 0
    assert "Trial user provisioned" in result.output
    assert "Username: trial_" in result.output
    assert "Temporary password:" in result.output

    user = session.users[0]
    quota = session.quotas[0]

    assert session.committed is True
    assert user.must_change_password is True
    assert len(user.username) == 30
    assert user.hashed_password not in result.output
    assert quota.user_id == user.id
    assert quota.run_limit == 2


def test_provision_trial_user_rolls_back_when_persistence_fails(monkeypatch):
    session = TrialProvisioningSession(fail_commit=True)
    monkeypatch.setattr(cli_main, "async_session_factory", lambda: session)

    result = CliRunner().invoke(cli_main.cli, ["provision-trial-user"])

    assert result.exit_code != 0
    assert session.rolled_back is True
    assert session.users == []
    assert session.quotas == []
