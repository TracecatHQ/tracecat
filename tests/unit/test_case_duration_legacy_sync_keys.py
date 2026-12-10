import pytest

from tracecat.cases.durations import legacy_sync_keys


class _FakeRedis:
    def __init__(self) -> None:
        self.deleted: list[str] = []

    async def delete(self, key: str) -> int:
        self.deleted.append(key)
        return 1


@pytest.mark.anyio
async def test_deletes_the_stream_and_the_rollout_marker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _FakeRedis()

    async def get_fake() -> _FakeRedis:
        return fake

    monkeypatch.setattr(legacy_sync_keys, "get_redis_client", get_fake)

    await legacy_sync_keys.delete_legacy_sync_keys()

    assert fake.deleted == [
        "case-duration-sync",
        "case-duration-sync:rollout-backfill:v1",
    ]
