"""Fetch the pinned Span-12 evaluation inputs from object storage."""

import asyncio
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZipFile

import click
from botocore.exceptions import BotoCoreError, ClientError

from app.external_apis.adapters import object_storage

BUNDLE_KEY = "evals/sec-extraction/span-12/v1/benchmark.zip"
BUNDLE_SHA256 = "b33e683c6bb57c1ab9b93c8d199f830182605c3516a422eb8598c204a8f589e1"
DEFAULT_BUNDLE_DIR = Path(".scratch/eval-bundles/span-12/v1")
BUNDLE_FILES = (
    "fixtures-span-12.yaml",
    "span-12-prepared.json",
    "fixtures-span-12-review.json",
)


async def fetch_benchmark_bundle(
    storage: object_storage.ObjectStorage, destination: Path
) -> None:
    """Verify the pinned archive and install it in an empty cache location."""
    data = await storage.read(BUNDLE_KEY)
    digest = sha256(data).hexdigest()
    if digest != BUNDLE_SHA256:
        raise ValueError(
            f"SHA-256 mismatch for {BUNDLE_KEY}: expected {BUNDLE_SHA256}, got {digest}"
        )

    with ZipFile(BytesIO(data)) as archive:
        if sorted(archive.namelist()) != sorted(BUNDLE_FILES):
            raise ValueError(f"Unexpected files in {BUNDLE_KEY}")
        files = {name: archive.read(name) for name in BUNDLE_FILES}

    if destination.exists():
        if all(
            (destination / name).is_file() and (destination / name).read_bytes() == data
            for name, data in files.items()
        ):
            return
        raise FileExistsError(f"Choose a new directory. {destination} already exists.")

    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as staging:
        staged_bundle = Path(staging) / "bundle"
        staged_bundle.mkdir()
        for name, contents in files.items():
            (staged_bundle / name).write_bytes(contents)
        staged_bundle.rename(destination)


@click.command("fetch-prompt-bundle")
@click.option(
    "--bundle-dir",
    type=click.Path(path_type=Path, file_okay=False),
    default=DEFAULT_BUNDLE_DIR,
    show_default=True,
)
def fetch_prompt_bundle_command(bundle_dir: Path) -> None:
    """Fetch and verify the pinned owner benchmark from object storage."""
    try:
        asyncio.run(
            fetch_benchmark_bundle(
                object_storage.object_storage_from_settings(), bundle_dir
            )
        )
    except (OSError, ValueError, BadZipFile, BotoCoreError, ClientError) as error:
        raise click.ClickException(f"Could not fetch {BUNDLE_KEY}. {error}") from error
    click.echo(f"Bundle verified and available at {bundle_dir}")
