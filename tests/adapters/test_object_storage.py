"""Tests for generic object-storage behavior."""

from unittest.mock import AsyncMock, Mock

import pytest
from botocore.exceptions import ClientError
from s3fs.errors import translate_boto_error

from app.external_apis.adapters import object_storage
from app.external_apis.adapters.object_storage import (
    PutIfAbsentResult,
    S3CompatibleObjectStorage,
)


def _storage() -> S3CompatibleObjectStorage:
    storage = object.__new__(S3CompatibleObjectStorage)
    storage.bucket = "investment-agent"
    storage._filesystem = AsyncMock()
    return storage


@pytest.mark.asyncio
async def test_write_if_absent_creates_a_missing_object() -> None:
    storage = _storage()

    result = await storage.write_if_absent("bronze/example.htm", b"raw bytes")

    assert result.uri == "s3://investment-agent/bronze/example.htm"
    assert result.created is True
    storage._filesystem._call_s3.assert_awaited_once_with(
        "put_object",
        Bucket="investment-agent",
        Key="bronze/example.htm",
        Body=b"raw bytes",
        IfNoneMatch="*",
    )


@pytest.mark.asyncio
async def test_write_if_absent_reports_an_existing_object_without_overwriting() -> None:
    storage = _storage()
    storage._filesystem._call_s3.side_effect = ClientError(
        {"Error": {"Code": "PreconditionFailed"}},
        "PutObject",
    )

    result = await storage.write_if_absent("bronze/example.htm", b"raw bytes")

    assert result.uri == "s3://investment-agent/bronze/example.htm"
    assert result.created is False


async def test_existing_s3_object_preserves_uri_after_s3fs_wraps_precondition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A repeated content-addressed write returns the existing private object."""
    error = ClientError(
        {"Error": {"Code": "PreconditionFailed", "Message": "exists"}}, "PutObject"
    )
    filesystem = Mock()
    filesystem._call_s3 = AsyncMock(side_effect=translate_boto_error(error))
    monkeypatch.setattr(
        object_storage.fsspec, "filesystem", Mock(return_value=filesystem)
    )
    adapter = S3CompatibleObjectStorage("private", "http://unused", "", "")

    result = await adapter.write_if_absent("memo/digest", b"same bytes")

    assert result == PutIfAbsentResult("s3://private/memo/digest", False)


@pytest.mark.asyncio
async def test_write_if_absent_retries_a_concurrent_conditional_write_conflict() -> (
    None
):
    storage = _storage()
    storage._filesystem._call_s3.side_effect = [
        ClientError(
            {"Error": {"Code": "ConditionalRequestConflict"}},
            "PutObject",
        ),
        None,
    ]

    result = await storage.write_if_absent("bronze/example.htm", b"raw bytes")

    assert result.created is True
    assert storage._filesystem._call_s3.await_count == 2


@pytest.mark.asyncio
async def test_write_replaces_an_object_and_returns_its_uri() -> None:
    storage = _storage()

    uri = await storage.write("uploads/research.pdf", b"evidence")

    assert uri == "s3://investment-agent/uploads/research.pdf"
    storage._filesystem._pipe_file.assert_awaited_once_with(
        "investment-agent/uploads/research.pdf", b"evidence"
    )


@pytest.mark.asyncio
async def test_read_returns_the_bytes_at_an_object_key() -> None:
    storage = _storage()
    storage._filesystem._cat_file.return_value = b"evidence"

    assert await storage.read("uploads/research.pdf") == b"evidence"
    storage._filesystem._cat_file.assert_awaited_once_with(
        "investment-agent/uploads/research.pdf"
    )
