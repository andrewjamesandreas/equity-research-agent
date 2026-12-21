"""Exercise the archive fetch command with synthetic data."""

from hashlib import sha256
from io import BytesIO
from unittest.mock import Mock
from zipfile import ZipFile

from click.testing import CliRunner

from evaluation.sec_extraction import benchmark_bundle, cli
from app.external_apis.adapters import object_storage


def test_fetch_prompt_bundle_verifies_the_object_before_installing_it(
    monkeypatch, tmp_path
):
    contents = {name: name.encode() for name in benchmark_bundle.BUNDLE_FILES}
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        for name, data in contents.items():
            archive.writestr(name, data)
    payload = buffer.getvalue()
    monkeypatch.setattr(benchmark_bundle, "BUNDLE_SHA256", sha256(payload).hexdigest())
    storage = Mock(spec=object_storage.ObjectStorage)
    storage.read.side_effect = [b"corrupted", payload]
    monkeypatch.setattr(object_storage, "object_storage_from_settings", lambda: storage)
    destination = tmp_path / "cache"
    args = ["fetch-prompt-bundle", "--bundle-dir", str(destination)]
    runner = CliRunner()

    failed = runner.invoke(cli.main, args)

    assert failed.exit_code == 1
    assert "SHA-256 mismatch" in failed.output
    assert not destination.exists()

    fetched = runner.invoke(cli.main, args)

    assert fetched.exit_code == 0, fetched.output
    assert {path.name: path.read_bytes() for path in destination.iterdir()} == contents
    storage.read.assert_awaited_with(benchmark_bundle.BUNDLE_KEY)


def test_prompt_preflight_tells_contributors_how_to_fetch_missing_inputs(tmp_path):
    result = CliRunner().invoke(
        cli.main, ["prompt-preflight", "--bundle-dir", str(tmp_path)]
    )

    assert result.exit_code == 1
    assert "Missing benchmark files" in result.output
    assert "just sec-extraction-saved fetch-prompt-bundle" in result.output
