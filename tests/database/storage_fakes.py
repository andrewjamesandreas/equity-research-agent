"""In-memory object storage for database tests that read or write artifacts."""

from app.external_apis.adapters.object_storage import ObjectStorage, PutIfAbsentResult


class InMemoryObjectStorage(ObjectStorage):
    """Object storage held in a dict keyed by object key."""

    def __init__(self, objects: dict[str, bytes]) -> None:
        self.objects = objects

    async def write(self, key: str, content: bytes) -> str:
        self.objects[key] = content
        return f"memory://{key}"

    async def write_if_absent(self, key: str, content: bytes) -> PutIfAbsentResult:
        created = key not in self.objects
        self.objects.setdefault(key, content)
        return PutIfAbsentResult(uri=f"memory://{key}", created=created)

    async def read(self, key: str) -> bytes:
        return self.objects[key]
