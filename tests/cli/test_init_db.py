"""Local database initialisation CLI behaviour."""

from types import SimpleNamespace

from click.testing import CliRunner

from app.cli import main as cli_main
from database.accounts.models import UserTable


class DefaultUserSession:
    """Session fake that finds no default user and records the created one."""

    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.added: list[UserTable] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return None

    async def execute(self, _statement):
        self.events.append("find default user")
        return SimpleNamespace(scalars=lambda: SimpleNamespace(first=lambda: None))

    def add(self, user: UserTable) -> None:
        self.added.append(user)

    async def commit(self) -> None:
        self.events.append("commit default user")


def test_init_db_migrates_to_head_before_creating_the_default_user(
    monkeypatch, tmp_path
):
    events: list[str] = []
    session = DefaultUserSession(events)

    def upgrade(config, revision: str) -> None:
        events.append(f"upgrade {config.config_file_name} to {revision}")

    monkeypatch.setattr(cli_main.command, "upgrade", upgrade)
    monkeypatch.setattr(cli_main, "async_session_factory", lambda: session)
    monkeypatch.setattr(cli_main, "USER_ID_FILE", tmp_path / ".test_user_id")

    result = CliRunner().invoke(cli_main.cli, ["init-db"])

    assert result.exit_code == 0, result.output
    assert events == [
        "upgrade alembic.ini to head",
        "find default user",
        "commit default user",
    ]
    (user,) = session.added
    assert (tmp_path / ".test_user_id").read_text() == str(user.id)
