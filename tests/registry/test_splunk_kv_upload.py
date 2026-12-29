"""Splunk KV Store CSV upload reads the whole CSV before it contacts Splunk."""

import csv
from typing import Any

import pytest
from tracecat_registry import secrets
from tracecat_registry.integrations import splunk


class _FakeVariables:
    async def get_or_default(
        self, name: str, key: str, default: str | None, *, environment: str
    ) -> str | None:
        return default


class _FakeVariablesClient:
    def __init__(self) -> None:
        self.aio = _FakeVariables()


class _FakeContext:
    def __init__(self) -> None:
        self.environment = "production"
        self.variables = _FakeVariablesClient()


def _oversized_field_csv() -> str:
    # The csv module rejects a field over its size limit part way through.
    big = "x" * (csv.field_size_limit() + 1)
    return f"ip,name\n10.0.0.2,ok\n10.0.0.3,{big}\n"


@pytest.mark.anyio
@pytest.mark.parametrize("mode", ["create", "append", "override"])
@pytest.mark.parametrize(
    ("csv_text", "error"),
    [
        pytest.param("", ValueError, id="empty"),
        pytest.param(_oversized_field_csv(), csv.Error, id="csv-error-mid-file"),
    ],
)
async def test_bad_csv_fails_before_splunk_is_contacted(
    monkeypatch: pytest.MonkeyPatch,
    csv_text: str,
    error: type[Exception],
    mode: Any,
) -> None:
    async def fake_download(url: str, *, headers: Any, verify_ssl: bool) -> str:
        return csv_text

    def no_client(**kwargs: Any) -> None:
        raise AssertionError("Splunk was contacted before the CSV was checked")

    monkeypatch.setattr(splunk, "ctx", _FakeContext())
    monkeypatch.setattr(splunk, "_download_csv", fake_download)
    monkeypatch.setattr(splunk.httpx, "AsyncClient", no_client)

    token = secrets.set_context({"SPLUNK_API_KEY": "key"})
    try:
        with pytest.raises(error):
            await splunk.upload_csv_to_kv_collection(
                csv_url="https://files.example.com/data.csv",
                collection="lookup",
                mode=mode,
                base_url="https://splunk.example.com:8089",
            )
    finally:
        secrets.reset_context(token)


@pytest.mark.parametrize(
    ("csv_text", "expected"),
    [
        pytest.param(
            "\ufeffip,name\r\n10.0.0.9,new\r\n",
            [{"ip": "10.0.0.9", "name": "new"}],
            id="byte-order-mark",
        ),
        pytest.param("ip,name\n", [], id="header-only"),
        pytest.param(
            "ip,name\n1.1.1.1,a\n\n,\n2.2.2.2\n",
            [{"ip": "1.1.1.1", "name": "a"}, {"ip": "2.2.2.2", "name": ""}],
            id="blank-and-short-rows",
        ),
    ],
)
def test_read_csv_rows(csv_text: str, expected: list[dict[str, str]]) -> None:
    assert splunk._read_csv_rows(csv_text) == expected
