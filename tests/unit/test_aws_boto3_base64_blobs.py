import base64
from typing import Any

import botocore.session
import pytest
import tracecat_registry.integrations.aws_boto3 as aws_boto3
from botocore.serialize import create_serializer

SEARCH_BYTES = b"\xff\xfeadmin\x00"
SEARCH_B64 = base64.b64encode(SEARCH_BYTES).decode("ascii")


def _wafv2_client() -> Any:
    return botocore.session.get_session().create_client(
        "wafv2",
        region_name="us-east-1",
        aws_access_key_id="test",
        aws_secret_access_key="test",
    )


def _rule(search_string: Any) -> dict[str, Any]:
    byte_match = {
        "SearchString": search_string,
        "FieldToMatch": {"UriPath": {}},
        "TextTransformations": [{"Priority": 0, "Type": "NONE"}],
        "PositionalConstraint": "CONTAINS",
    }
    return {
        "Name": "block-admin",
        "Priority": 0,
        "Statement": {
            "AndStatement": {
                "Statements": [
                    {"ByteMatchStatement": byte_match},
                    {"NotStatement": {"Statement": {"ByteMatchStatement": byte_match}}},
                ]
            }
        },
        "Action": {"Block": {}},
        "VisibilityConfig": {
            "SampledRequestsEnabled": True,
            "CloudWatchMetricsEnabled": True,
            "MetricName": "block-admin",
        },
    }


def _search_strings(rule: dict[str, Any]) -> list[Any]:
    statements = rule["Statement"]["AndStatement"]["Statements"]
    return [
        statements[0]["ByteMatchStatement"]["SearchString"],
        statements[1]["NotStatement"]["Statement"]["ByteMatchStatement"][
            "SearchString"
        ],
    ]


@pytest.mark.anyio
async def test_base64_blobs_round_trip_waf_search_string() -> None:
    client = _wafv2_client()
    response = await aws_boto3._read_streaming_values(
        {"WebACL": {"Rules": [_rule(SEARCH_BYTES)]}, "LockToken": "token"},
        base64_bytes=True,
    )
    rules = response["WebACL"]["Rules"]
    assert _search_strings(rules[0]) == [SEARCH_B64, SEARCH_B64]

    params = aws_boto3.decode_base64_blob_params(
        client,
        "update_web_acl",
        {"Name": "acl", "Rules": rules, "LockToken": response["LockToken"]},
    )

    assert _search_strings(params["Rules"][0]) == [SEARCH_BYTES, SEARCH_BYTES]
    assert params["Name"] == "acl"
    operation_model = client.meta.service_model.operation_model("UpdateWebACL")
    request = create_serializer("json").serialize_to_request(
        {
            **params,
            "Scope": "REGIONAL",
            "Id": "id",
            "DefaultAction": {"Allow": {}},
            "VisibilityConfig": rules[0]["VisibilityConfig"],
        },
        operation_model,
    )
    assert SEARCH_B64.encode() in request["body"]


@pytest.mark.anyio
async def test_base64_blobs_encodes_utf8_bytes() -> None:
    result = await aws_boto3._read_streaming_values(
        {"SearchString": b"admin"}, base64_bytes=True
    )

    assert result == {"SearchString": base64.b64encode(b"admin").decode("ascii")}


@pytest.mark.anyio
async def test_default_response_decodes_utf8_bytes() -> None:
    result = await aws_boto3._read_streaming_values({"SearchString": b"admin"})

    assert result == {"SearchString": "admin"}


def test_decode_base64_blob_params_rejects_non_base64_blob() -> None:
    with pytest.raises(ValueError):
        aws_boto3.decode_base64_blob_params(
            _wafv2_client(), "update_rule_group", {"Rules": [_rule("not base64!")]}
        )


def test_decode_base64_blob_params_leaves_non_blob_strings() -> None:
    params = {"Name": "ip-set", "Addresses": ["192.0.2.0/24"], "LockToken": "abc"}

    assert (
        aws_boto3.decode_base64_blob_params(_wafv2_client(), "update_ip_set", params)
        == params
    )
