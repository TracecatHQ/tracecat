import pytest

from tracecat import config
from tracecat.cases.durations import legacy_sync_keys


class _FakeRedis:
    def __init__(self) -> None:
        self.unlinked: list[str] = []

    async def unlink(self, key: str) -> int:
        self.unlinked.append(key)
        return 1


@pytest.fixture
def fake_redis(monkeypatch: pytest.MonkeyPatch) -> _FakeRedis:
    fake = _FakeRedis()

    async def get_fake() -> _FakeRedis:
        return fake

    monkeypatch.setattr(legacy_sync_keys, "get_redis_client", get_fake)
    return fake


@pytest.mark.anyio
async def test_unlinks_the_stream_and_the_rollout_marker(
    fake_redis: _FakeRedis,
) -> None:
    await legacy_sync_keys.delete_legacy_sync_keys()

    assert fake_redis.unlinked == [
        "case-duration-sync",
        "case-duration-sync:rollout-backfill:v1",
    ]


@pytest.mark.anyio
async def test_unlinks_a_configured_stream_key(
    fake_redis: _FakeRedis, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        config, "TRACECAT__CASE_DURATION_SYNC_STREAM_KEY", "custom-duration-sync"
    )

    await legacy_sync_keys.delete_legacy_sync_keys()

    assert fake_redis.unlinked == [
        "custom-duration-sync",
        "case-duration-sync:rollout-backfill:v1",
    ]
