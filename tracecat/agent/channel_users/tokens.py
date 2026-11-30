"""Signed, short-lived link tokens and the provider sign-in state bound to them."""

from __future__ import annotations

import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
from jwt import PyJWTError
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from tracecat.agent.channel_users.enums import ChannelLinkError
from tracecat.agent.channel_users.types import ChannelIdentity
from tracecat.auth.secrets import get_service_key
from tracecat.exceptions import TracecatValidationError

LINK_TOKEN_TTL = timedelta(minutes=10)
_ISSUER = "tracecat-api"
_LINK_TOKEN_AUDIENCE = "tracecat-channel-link"
_SIGN_IN_STATE_AUDIENCE = "tracecat-channel-link-sign-in"
_REQUIRED_CLAIMS = ["iss", "aud", "iat", "exp", "jti"]


class ChannelLinkInvalid(TracecatValidationError):
    """The link token or sign-in state is malformed, expired, used, or mismatched."""

    def __init__(
        self, message: str, *, error: ChannelLinkError = ChannelLinkError.INVALID
    ) -> None:
        super().__init__(message)
        self.error = error


class ChannelLinkClaims(BaseModel):
    """What a link token asserts: one provider user, offered to one organization."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    jti: str
    exp: int
    organization_id: uuid.UUID
    workspace_id: uuid.UUID
    bot_id: uuid.UUID
    identity: ChannelIdentity
    interaction_id: str


class ChannelLinkChallenge(BaseModel):
    """A verified link token, naming the provider user who must sign in."""

    model_config = ConfigDict(frozen=True)

    token: str
    claims: ChannelLinkClaims


def _expires_after_link_ttl() -> int:
    return int((datetime.now(UTC) + LINK_TOKEN_TTL).timestamp())


class ChannelLinkSignIn(BaseModel):
    """A provider sign-in: the Tracecat user who started it and the bot whose app
    signs in. `link` is set when it confirms a link token, None from Settings."""

    model_config = ConfigDict(frozen=True)

    jti: str = Field(default_factory=lambda: secrets.token_urlsafe(16))
    exp: int = Field(default_factory=_expires_after_link_ttl)
    organization_id: uuid.UUID
    workspace_id: uuid.UUID
    bot_id: uuid.UUID
    user_id: uuid.UUID
    link: ChannelLinkChallenge | None = None


class _SignInState(BaseModel):
    """A sign-in state's wire shape; `link_token` is set when it confirms one."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    jti: str
    exp: int
    organization_id: uuid.UUID
    workspace_id: uuid.UUID
    bot_id: uuid.UUID
    user_id: uuid.UUID
    link_token: str | None = None


def _encode(*, audience: str, iat: datetime, claims: dict[str, Any]) -> str:
    payload = {
        "iss": _ISSUER,
        "aud": audience,
        "iat": int(iat.timestamp()),
        **claims,
    }
    return jwt.encode(payload, get_service_key(), algorithm="HS256")


def _decode[ClaimsT: BaseModel](
    token: str,
    audience: str,
    claims_type: type[ClaimsT],
    *,
    verify_exp: bool = True,
) -> ClaimsT:
    try:
        payload = jwt.decode(
            token,
            get_service_key(),
            algorithms=["HS256"],
            audience=audience,
            issuer=_ISSUER,
            options={"require": _REQUIRED_CLAIMS, "verify_exp": verify_exp},
        )
        return claims_type.model_validate(payload)
    except (PyJWTError, ValidationError) as exc:
        raise ChannelLinkInvalid("This link is invalid or has expired") from exc


def mint_link_token(
    *,
    organization_id: uuid.UUID,
    workspace_id: uuid.UUID,
    bot_id: uuid.UUID,
    identity: ChannelIdentity,
    interaction_id: str,
) -> str:
    """Sign a link token that expires after `LINK_TOKEN_TTL`."""
    now = datetime.now(UTC)
    claims = ChannelLinkClaims(
        jti=secrets.token_urlsafe(16),
        exp=int((now + LINK_TOKEN_TTL).timestamp()),
        organization_id=organization_id,
        workspace_id=workspace_id,
        bot_id=bot_id,
        identity=identity,
        interaction_id=interaction_id,
    )
    return _encode(
        audience=_LINK_TOKEN_AUDIENCE, iat=now, claims=claims.model_dump(mode="json")
    )


def read_link_token(token: str) -> ChannelLinkClaims:
    """Verify a link token's signature and expiry.

    Raises:
        ChannelLinkInvalid: If the token is malformed or expired.
    """
    return _decode(token, _LINK_TOKEN_AUDIENCE, ChannelLinkClaims)


def link_token_sign_in(link_token: str, user_id: uuid.UUID) -> ChannelLinkSignIn:
    """The sign-in confirming `link_token`; it expires and is used with the token.

    Raises:
        ChannelLinkInvalid: If the token is malformed or expired.
    """
    claims = read_link_token(link_token)
    return ChannelLinkSignIn(
        jti=claims.jti,
        exp=claims.exp,
        organization_id=claims.organization_id,
        workspace_id=claims.workspace_id,
        bot_id=claims.bot_id,
        user_id=user_id,
        link=ChannelLinkChallenge(token=link_token, claims=claims),
    )


def mint_sign_in_state(sign_in: ChannelLinkSignIn) -> str:
    """Sign a sign-in state for the provider to hand back to the callback."""
    claims = sign_in.model_dump(mode="json", exclude={"link"})
    if sign_in.link is not None:
        claims["link_token"] = sign_in.link.token
    return _encode(
        audience=_SIGN_IN_STATE_AUDIENCE, iat=datetime.now(UTC), claims=claims
    )


def started_from_settings(state: str) -> bool:
    """Whether a correctly signed sign-in state, even an expired one, came from Settings."""
    try:
        signed = _decode(state, _SIGN_IN_STATE_AUDIENCE, _SignInState, verify_exp=False)
    except ChannelLinkInvalid:
        return False
    return signed.link_token is None


def read_sign_in_state(state: str) -> ChannelLinkSignIn:
    """Verify a sign-in state and any link token inside it.

    Raises:
        ChannelLinkInvalid: If either is malformed or expired.
    """
    signed = _decode(state, _SIGN_IN_STATE_AUDIENCE, _SignInState)
    if signed.link_token is not None:
        return link_token_sign_in(signed.link_token, signed.user_id)
    return ChannelLinkSignIn(**signed.model_dump(exclude={"link_token"}))
