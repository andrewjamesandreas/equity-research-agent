"""Shared object-storage contract and its S3-compatible adapter."""

from abc import ABC, abstractmethod
from dataclasses import dataclass

from botocore.exceptions import ClientError
import fsspec

from app.config.settings import settings


@dataclass(frozen=True)
class PutIfAbsentResult:
    """Outcome of a write-once object-storage request."""

    uri: str
    created: bool


class ObjectStorage(ABC):
    """Store and retrieve opaque objects by key."""

    @abstractmethod
    async def write(self, key: str, content: bytes) -> str:
        """Unconditionally write bytes and return the object's URI."""

    @abstractmethod
    async def write_if_absent(
        self,
        key: str,
        content: bytes,
    ) -> PutIfAbsentResult:
        """Write bytes only if no object already owns the key."""

    @abstractmethod
    async def read(self, key: str) -> bytes:
        """Read the bytes stored at a key."""


class S3CompatibleObjectStorage(ObjectStorage):
    """
    S3 Compatible implementation (RustFS, AWS S3, GCS, R2).
    fsspec is an implementation detail of this adapter.
    """

    def __init__(
        self,
        bucket_name: str,
        endpoint_url: str,
        key: str,
        secret: str,
        use_ssl: bool = False,
    ):
        self.bucket = bucket_name
        self._filesystem = fsspec.filesystem(
            "s3",
            key=key,
            secret=secret,
            endpoint_url=endpoint_url,
            use_ssl=use_ssl,
            asynchronous=True,
        )

    def _full_key(self, key: str) -> str:
        return f"{self.bucket}/{key.lstrip('/')}"

    async def write(self, key: str, content: bytes) -> str:
        """Write an object, replacing any existing value for its key."""

        full_key = self._full_key(key)
        await self._filesystem._pipe_file(full_key, content)
        return f"s3://{full_key}"

    async def write_if_absent(
        self,
        key: str,
        content: bytes,
    ) -> PutIfAbsentResult:
        """Create an S3 object only if no object already owns this key."""

        key = key.lstrip("/")
        uri = f"s3://{self.bucket}/{key}"
        for attempt in range(3):
            try:
                await self._filesystem._call_s3(
                    "put_object",
                    Bucket=self.bucket,
                    Key=key,
                    Body=content,
                    IfNoneMatch="*",
                )
            except (ClientError, OSError) as error:
                # s3fs translates a service precondition failure into an OS error.
                cause = error if isinstance(error, ClientError) else error.__cause__
                if not isinstance(cause, ClientError):
                    raise
                error_code = cause.response["Error"].get("Code")
                if error_code in {"412", "PreconditionFailed"}:
                    return PutIfAbsentResult(uri=uri, created=False)
                if error_code == "ConditionalRequestConflict" and attempt < 2:
                    continue
                raise
            else:
                return PutIfAbsentResult(uri=uri, created=True)

        raise AssertionError("unreachable")

    async def read(self, key: str) -> bytes:
        """Read an object by key."""

        return await self._filesystem._cat_file(self._full_key(key))


def object_storage_from_settings() -> ObjectStorage:
    """Build the S3-compatible object storage configured for this deployment."""
    return S3CompatibleObjectStorage(
        bucket_name=settings.storage_bucket,
        endpoint_url=settings.storage_endpoint,
        key=settings.storage_key,
        secret=settings.storage_secret.get_secret_value(),
        use_ssl=settings.storage_use_ssl,
    )
