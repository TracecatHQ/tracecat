"""Tests for platform OIDC client configuration."""

import base64
import importlib
import logging
from unittest.mock import MagicMock, patch

import pytest

from tracecat import config
from tracecat.auth import oidc
from tracecat.auth.enums import AuthType
from tracecat.auth.oidc import create_platform_oauth_client, oidc_auth_type_enabled


def test_oidc_auth_type_enabled(monkeypatch) -> None:
    monkeypatch.setattr(config, "TRACECAT__AUTH_TYPES", {AuthType.BASIC})
    assert oidc_auth_type_enabled() is False

    monkeypatch.setattr(config, "TRACECAT__AUTH_TYPES", {AuthType.OIDC})
    assert oidc_auth_type_enabled() is True


def test_create_platform_oauth_client_uses_openid_when_issuer_set(
    monkeypatch,
) -> None:
    monkeypatch.setattr(config, "OIDC_ISSUER", "https://auth.example.com")
    monkeypatch.setattr(config, "OIDC_CLIENT_ID", "oidc-client-id")
    monkeypatch.setattr(config, "OIDC_CLIENT_SECRET", "oidc-client-secret")
    monkeypatch.setattr(config, "OIDC_SCOPES", ("openid", "email", "profile"))

    with patch("tracecat.auth.oidc.OpenID", autospec=True) as mock_openid:
        mock_client = object()
        mock_openid.return_value = mock_client

        client = create_platform_oauth_client()

    assert client is mock_client
    mock_openid.assert_called_once_with(
        client_id="oidc-client-id",
        client_secret="oidc-client-secret",
        openid_configuration_endpoint=(
            "https://auth.example.com/.well-known/openid-configuration"
        ),
        name="oidc",
        base_scopes=["openid", "email", "profile"],
    )


def test_create_platform_oauth_client_requires_issuer(
    monkeypatch,
) -> None:
    monkeypatch.setattr(config, "OIDC_ISSUER", "")
    monkeypatch.setattr(config, "OIDC_CLIENT_ID", "legacy-client-id")
    monkeypatch.setattr(config, "OIDC_CLIENT_SECRET", "legacy-client-secret")
    monkeypatch.setattr(config, "OIDC_SCOPES", ("openid", "email"))

    with patch("tracecat.auth.oidc.OpenID", autospec=True) as mock_openid:
        with pytest.raises(ValueError, match="OIDC_ISSUER must be configured"):
            create_platform_oauth_client()

    mock_openid.assert_not_called()


def test_config_defaults_to_basic_when_auth_types_unset(monkeypatch) -> None:
    with monkeypatch.context() as env:
        env.delenv("TRACECAT__AUTH_TYPES", raising=False)
        env.delenv("OIDC_ISSUER", raising=False)
        importlib.reload(config)

        assert config.TRACECAT__AUTH_TYPES == {AuthType.BASIC}

    importlib.reload(config)


def test_config_ignores_removed_google_oauth_auth_type(
    monkeypatch, caplog: pytest.LogCaptureFixture
) -> None:
    with monkeypatch.context() as env:
        env.setenv("TRACECAT__AUTH_TYPES", "basic,google_oauth")
        env.delenv("OIDC_ISSUER", raising=False)
        # Capture on the config logger itself, so an earlier test that raised a
        # parent logger's level or stopped propagation can't hide the warning.
        config_logger = logging.getLogger(config.__name__)
        env.setattr(config_logger, "disabled", False)
        config_logger.addHandler(caplog.handler)
        try:
            with caplog.at_level(logging.WARNING, logger=config.__name__):
                importlib.reload(config)
        finally:
            config_logger.removeHandler(caplog.handler)

        assert config.TRACECAT__AUTH_TYPES == {AuthType.BASIC}
        assert "Ignoring removed auth type 'google_oauth'" in caplog.text

    importlib.reload(config)


def test_config_rejects_removed_google_oauth_only_auth_type(monkeypatch) -> None:
    with monkeypatch.context() as env:
        env.setenv("TRACECAT__AUTH_TYPES", "google_oauth")
        env.delenv("OIDC_ISSUER", raising=False)
        with pytest.raises(
            ValueError,
            match="TRACECAT__AUTH_TYPES must include at least one supported auth type",
        ):
            importlib.reload(config)

    importlib.reload(config)


def test_config_rejects_empty_auth_types(monkeypatch) -> None:
    with monkeypatch.context() as env:
        env.setenv("TRACECAT__AUTH_TYPES", "")
        env.delenv("OIDC_ISSUER", raising=False)
        importlib.reload(config)

        assert config.TRACECAT__AUTH_TYPES == {AuthType.BASIC}

    importlib.reload(config)


def test_config_keeps_oauth_aliases_for_oidc_credentials(monkeypatch) -> None:
    with monkeypatch.context() as env:
        env.setenv("TRACECAT__AUTH_TYPES", "basic")
        env.delenv("OIDC_CLIENT_ID", raising=False)
        env.delenv("OIDC_CLIENT_SECRET", raising=False)
        env.setenv("OAUTH_CLIENT_ID", "legacy-client-id")
        env.setenv("OAUTH_CLIENT_SECRET", "legacy-client-secret")
        env.delenv("GOOGLE_OAUTH_CLIENT_ID", raising=False)
        env.delenv("GOOGLE_OAUTH_CLIENT_SECRET", raising=False)
        importlib.reload(config)

        assert config.OIDC_CLIENT_ID == "legacy-client-id"
        assert config.OIDC_CLIENT_SECRET == "legacy-client-secret"

    importlib.reload(config)


def test_config_ignores_google_oauth_env_aliases(monkeypatch) -> None:
    with monkeypatch.context() as env:
        env.setenv("TRACECAT__AUTH_TYPES", "basic")
        env.delenv("OIDC_CLIENT_ID", raising=False)
        env.delenv("OIDC_CLIENT_SECRET", raising=False)
        env.delenv("OAUTH_CLIENT_ID", raising=False)
        env.delenv("OAUTH_CLIENT_SECRET", raising=False)
        env.setenv("GOOGLE_OAUTH_CLIENT_ID", "google-client-id")
        env.setenv("GOOGLE_OAUTH_CLIENT_SECRET", "google-client-secret")
        importlib.reload(config)

        assert config.OIDC_CLIENT_ID == ""
        assert config.OIDC_CLIENT_SECRET == ""

    importlib.reload(config)


@pytest.fixture
def clear_oidc_credentials_cache():
    oidc._retrieve_client_credentials.cache_clear()
    yield
    oidc._retrieve_client_credentials.cache_clear()


def _mock_secretsmanager(response: dict[str, str]) -> MagicMock:
    client = MagicMock()
    client.get_secret_value.return_value = response
    return client


def _get_credentials_from(
    monkeypatch: pytest.MonkeyPatch, response: dict[str, str]
) -> oidc.OIDCClientCredentials:
    monkeypatch.setattr(config, "OIDC_CREDENTIALS__ARN", "arn:test")
    client = _mock_secretsmanager(response)
    with patch("tracecat.auth.oidc.boto3.session.Session") as mock_session:
        mock_session.return_value.client.return_value = client
        return oidc.get_platform_oidc_client_credentials()


@pytest.mark.usefixtures("clear_oidc_credentials_cache")
def test_oidc_credentials_arn_is_read_once_and_wins(monkeypatch) -> None:
    monkeypatch.setattr(config, "OIDC_CLIENT_ID", "env-id")
    monkeypatch.setattr(config, "OIDC_CLIENT_SECRET", "env-secret")
    monkeypatch.setattr(config, "OIDC_CREDENTIALS__ARN", "arn:test")
    client = _mock_secretsmanager(
        {"SecretString": '{"clientId": "arn-id", "clientSecret": "arn-secret\\n"}'}
    )

    with patch("tracecat.auth.oidc.boto3.session.Session") as mock_session:
        mock_session.return_value.client.return_value = client
        first = oidc.get_platform_oidc_client_credentials()
        second = oidc.get_platform_oidc_client_credentials()

    expected = oidc.OIDCClientCredentials(
        client_id="arn-id", client_secret="arn-secret"
    )
    assert first == expected
    assert second == expected
    client.get_secret_value.assert_called_once_with(SecretId="arn:test")


@pytest.mark.usefixtures("clear_oidc_credentials_cache")
def test_oidc_credentials_arn_feeds_oauth_client(monkeypatch) -> None:
    monkeypatch.setattr(config, "OIDC_ISSUER", "https://auth.example.com")
    monkeypatch.setattr(config, "OIDC_SCOPES", ("openid",))
    monkeypatch.setattr(config, "OIDC_CREDENTIALS__ARN", "arn:test")
    client = _mock_secretsmanager(
        {"SecretString": '{"clientId": "arn-id", "clientSecret": "arn-secret"}'}
    )

    with (
        patch("tracecat.auth.oidc.boto3.session.Session") as mock_session,
        patch("tracecat.auth.oidc.OpenID", autospec=True) as mock_openid,
    ):
        mock_session.return_value.client.return_value = client
        create_platform_oauth_client()

    assert mock_openid.call_args.kwargs["client_id"] == "arn-id"
    assert mock_openid.call_args.kwargs["client_secret"] == "arn-secret"


@pytest.mark.usefixtures("clear_oidc_credentials_cache")
def test_oidc_credentials_without_arn_use_env(monkeypatch) -> None:
    monkeypatch.setattr(config, "OIDC_CLIENT_ID", "env-id")
    monkeypatch.setattr(config, "OIDC_CLIENT_SECRET", "env-secret")
    monkeypatch.setattr(config, "OIDC_CREDENTIALS__ARN", None)

    with patch("tracecat.auth.oidc.boto3.session.Session") as mock_session:
        credentials = oidc.get_platform_oidc_client_credentials()

    assert credentials == oidc.OIDCClientCredentials(
        client_id="env-id", client_secret="env-secret"
    )
    mock_session.assert_not_called()


@pytest.mark.usefixtures("clear_oidc_credentials_cache")
@pytest.mark.parametrize(
    "secret_string",
    [
        "plain-secret",
        "[]",
        '{"clientId": "arn-id"}',
        '{"clientSecret": "arn-secret"}',
        '{"clientId": "arn-id", "clientSecret": "  "}',
        '{"clientId": 1, "clientSecret": "arn-secret"}',
        "",
    ],
)
def test_oidc_credentials_arn_rejects_invalid_secret(
    monkeypatch, secret_string: str
) -> None:
    with pytest.raises(ValueError, match="OIDC credentials"):
        _get_credentials_from(monkeypatch, {"SecretString": secret_string})


@pytest.mark.usefixtures("clear_oidc_credentials_cache")
def test_oidc_credentials_arn_reads_secret_binary(monkeypatch) -> None:
    payload = base64.b64encode(
        b'{"clientId": "binary-id", "clientSecret": "binary-secret"}'
    ).decode()

    credentials = _get_credentials_from(monkeypatch, {"SecretBinary": payload})

    assert credentials == oidc.OIDCClientCredentials(
        client_id="binary-id", client_secret="binary-secret"
    )
