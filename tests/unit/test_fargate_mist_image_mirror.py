import importlib.util
import json
import traceback
from pathlib import Path
from types import ModuleType

import pytest

HANDLER_PATH = (
    Path(__file__).resolve().parents[2]
    / "deployments/fargate/modules/ecs/mist_image_mirror/handler.py"
)
SECRET_ARN = "arn:aws:secretsmanager:us-east-1:123456789012:secret:mist-AbCdEf"
SECRET_VALUE = "SECRET-VALUE-MUST-NOT-LEAK"


@pytest.fixture(scope="module")
def handler() -> ModuleType:
    spec = importlib.util.spec_from_file_location("mist_image_mirror", HANDLER_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_returns_the_key_pair(handler: ModuleType) -> None:
    secret = json.dumps(
        {
            "aws_access_key_id": "AKIAEXAMPLE",
            "aws_secret_access_key": SECRET_VALUE,
            "note": "ignored",
        }
    )
    assert handler.parse_source_credentials(secret, SECRET_ARN) == {
        "aws_access_key_id": "AKIAEXAMPLE",
        "aws_secret_access_key": SECRET_VALUE,
    }


@pytest.mark.parametrize(
    ("secret", "reason"),
    [
        (None, "no SecretString"),
        (f"not json {SECRET_VALUE}", "not JSON"),
        (json.dumps([SECRET_VALUE]), "not a JSON object"),
        (
            json.dumps({"username": "AKIAEXAMPLE", "credential": SECRET_VALUE}),
            "missing or empty keys: aws_access_key_id, aws_secret_access_key",
        ),
        (
            json.dumps(
                {"aws_access_key_id": "", "aws_secret_access_key": SECRET_VALUE}
            ),
            "missing or empty keys: aws_access_key_id",
        ),
    ],
)
def test_rejects_a_misshaped_secret_without_leaking_it(
    handler: ModuleType, secret: str | None, reason: str
) -> None:
    with pytest.raises(ValueError) as error:
        handler.parse_source_credentials(secret, SECRET_ARN)
    message = str(error.value)
    assert SECRET_ARN in message
    assert '"aws_access_key_id": "..."' in message
    assert reason in message
    assert error.value.__cause__ is None
    assert SECRET_VALUE not in "".join(traceback.format_exception(error.value))
