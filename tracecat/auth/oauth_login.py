"""Platform OAuth/OIDC login routes.

``/authorize`` comes from ``fastapi-users``. ``/callback`` is ours: it checks
the state and its cookie before it calls the provider, and maps provider
failures to generic 400 and 502 responses. The cause goes to the logs only.
"""

import secrets
import uuid
from dataclasses import dataclass
from typing import Any, NoReturn

import httpx
import jwt
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.routing import APIRoute
from fastapi_users.authentication import Strategy
from fastapi_users.exceptions import UserAlreadyExists, UserNotExists
from fastapi_users.jwt import decode_jwt
from fastapi_users.router.common import ErrorCode, ErrorModel
from fastapi_users.router.oauth import (
    CSRF_TOKEN_COOKIE_NAME,
    CSRF_TOKEN_KEY,
    STATE_TOKEN_AUDIENCE,
)
from httpx_oauth.clients.openid import OpenID
from httpx_oauth.exceptions import GetProfileError
from httpx_oauth.oauth2 import GetAccessTokenError

from tracecat import config
from tracecat.auth.enums import OAuthLoginErrorCode
from tracecat.auth.users import (
    UserManager,
    auth_backend,
    fastapi_users,
    get_user_manager,
)
from tracecat.db.models import User
from tracecat.logger import logger

# OAuth error codes from RFC 6749 that are safe to log as is. Anything else a
# provider or a callback URL sends is logged as "other".
_KNOWN_OAUTH_ERRORS = frozenset(
    {
        "access_denied",
        "invalid_client",
        "invalid_grant",
        "invalid_request",
        "invalid_scope",
        "server_error",
        "temporarily_unavailable",
        "unauthorized_client",
        "unsupported_grant_type",
        "unsupported_response_type",
    }
)


@dataclass(frozen=True, slots=True)
class OAuthIdentity:
    """Tokens and account details the provider returned for a sign-in."""

    access_token: str
    expires_at: int | None
    refresh_token: str | None
    account_id: str
    account_email: str | None
    email_verified: bool | None


def get_oauth_login_router(
    oauth_client: OpenID,
    *,
    state_secret: str,
    redirect_url: str,
) -> APIRouter:
    """Build the OAuth login router.

    Args:
        oauth_client: Client for the identity provider.
        state_secret: Secret that signs the state token.
        redirect_url: Frontend URL the provider sends the user back to.

    Returns:
        A router with the ``/authorize`` and ``/callback`` routes.
    """
    library_router = fastapi_users.get_oauth_router(
        oauth_client, auth_backend, state_secret, redirect_url=redirect_url
    )
    router = APIRouter()
    router.routes.extend(
        route
        for route in library_router.routes
        if isinstance(route, APIRoute) and route.path == "/authorize"
    )

    async def get_identity(
        request: Request,
        code: str | None = None,
        code_verifier: str | None = None,
        state: str | None = None,
        error: str | None = None,
    ) -> OAuthIdentity:
        if not _is_valid_state(request, state, state_secret):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=ErrorCode.OAUTH_INVALID_STATE,
            )
        if error is not None or not code:
            logger.warning(
                "OAuth provider returned no authorization code",
                oauth_error=_loggable_oauth_error(error),
            )
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=OAuthLoginErrorCode.SIGN_IN_FAILED,
            )
        return await _get_identity_or_raise(
            oauth_client, code, redirect_url, code_verifier
        )

    @router.get(
        "/callback",
        name=f"oauth:{oauth_client.name}.{auth_backend.name}.callback",
        description="The response varies based on the authentication backend used.",
        responses={
            status.HTTP_400_BAD_REQUEST: {"model": ErrorModel},
            status.HTTP_502_BAD_GATEWAY: {"model": ErrorModel},
        },
    )
    async def callback(
        request: Request,
        identity: OAuthIdentity = Depends(get_identity),
        user_manager: UserManager = Depends(get_user_manager),
        strategy: Strategy[User, uuid.UUID] = Depends(auth_backend.get_strategy),
    ) -> Response:
        if identity.account_email is None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=ErrorCode.OAUTH_NOT_AVAILABLE_EMAIL,
            )
        if identity.email_verified is None:
            logger.info(
                "OAuth provider sent no usable email_verified claim",
                oauth_name=oauth_client.name,
            )
        # An unverified email must not claim an existing account or superadmin.
        # A linked identity signs in before either flag below is read.
        email_is_trusted = identity.email_verified is not False
        if (
            not email_is_trusted
            and _is_superadmin_email(identity.account_email)
            and not await _is_linked_identity(
                user_manager, oauth_client.name, identity.account_id
            )
        ):
            _refuse_unverified_email(oauth_client.name)

        try:
            user = await user_manager.oauth_callback(
                oauth_client.name,
                identity.access_token,
                identity.account_id,
                identity.account_email,
                identity.expires_at,
                identity.refresh_token,
                request,
                # XXX(security): See https://fastapi-users.github.io/fastapi-users/13.0/configuration/oauth/#existing-account-association
                associate_by_email=email_is_trusted,
                is_verified_by_default=email_is_trusted,
            )
        except UserAlreadyExists:
            if not email_is_trusted:
                _refuse_unverified_email(oauth_client.name)
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=ErrorCode.OAUTH_USER_ALREADY_EXISTS,
            ) from None

        if not user.is_active:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=ErrorCode.LOGIN_BAD_CREDENTIALS,
            )

        response = await auth_backend.login(strategy, user)
        await user_manager.on_after_login(user, request, response)
        return response

    return router


async def _is_linked_identity(
    user_manager: UserManager, oauth_name: str, account_id: str
) -> bool:
    try:
        await user_manager.get_by_oauth_account(oauth_name, account_id)
    except UserNotExists:
        return False
    return True


def _is_superadmin_email(email: str) -> bool:
    # Ignores case, like the account lookup by email.
    superadmin_email = config.TRACECAT__AUTH_SUPERADMIN_EMAIL
    return bool(superadmin_email) and email.lower() == superadmin_email.lower()


def _refuse_unverified_email(oauth_name: str) -> NoReturn:
    logger.info("Refused OAuth sign-in with an unverified email", oauth_name=oauth_name)
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail=OAuthLoginErrorCode.EMAIL_NOT_VERIFIED,
    ) from None


def _is_valid_state(request: Request, state: str | None, state_secret: str) -> bool:
    """Whether the state is one we signed for the browser making the request."""
    cookie_token = request.cookies.get(CSRF_TOKEN_COOKIE_NAME)
    if not state or not cookie_token:
        return False
    try:
        state_data = decode_jwt(state, state_secret, [STATE_TOKEN_AUDIENCE])
    except jwt.InvalidTokenError:
        return False
    state_token = state_data.get(CSRF_TOKEN_KEY)
    if not isinstance(state_token, str):
        return False
    # compare_digest rejects non-ASCII strings, so compare bytes.
    return secrets.compare_digest(cookie_token.encode(), state_token.encode())


async def _get_identity_or_raise(
    oauth_client: OpenID,
    code: str,
    redirect_url: str,
    code_verifier: str | None,
) -> OAuthIdentity:
    """Exchange the code, mapping provider failures to generic HTTP errors."""
    try:
        return await _fetch_identity(oauth_client, code, redirect_url, code_verifier)
    except (GetAccessTokenError, GetProfileError) as e:
        rejected = e.response is not None and _is_rejection(e.response)
        _log_provider_failure(e, e.response)
    except (httpx.HTTPError, KeyError, TypeError, ValueError) as e:
        # The profile request does not wrap transport errors, and a malformed
        # token or profile body fails while it is being read.
        rejected = False
        _log_provider_failure(e, None)

    # Raised outside the handlers so the provider's error is not attached.
    if rejected:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=OAuthLoginErrorCode.SIGN_IN_FAILED,
        )
    raise HTTPException(
        status_code=status.HTTP_502_BAD_GATEWAY,
        detail=OAuthLoginErrorCode.PROVIDER_UNAVAILABLE,
    )


async def _fetch_identity(
    oauth_client: OpenID,
    code: str,
    redirect_url: str,
    code_verifier: str | None,
) -> OAuthIdentity:
    token = await oauth_client.get_access_token(code, redirect_url, code_verifier)
    access_token = token["access_token"]
    profile = await oauth_client.get_profile(access_token)
    return OAuthIdentity(
        access_token=access_token,
        expires_at=token.get("expires_at"),
        refresh_token=token.get("refresh_token"),
        account_id=str(profile["sub"]),
        account_email=profile.get("email"),
        email_verified=_email_verified_claim(profile),
    )


def _email_verified_claim(profile: dict[str, Any]) -> bool | None:
    """Read ``email_verified``, which some providers send as a string."""
    match profile.get("email_verified"):
        case bool(verified):
            return verified
        case str(value) if value.lower() in ("true", "false"):
            return value.lower() == "true"
        case _:
            return None


def _is_rejection(response: httpx.Response) -> bool:
    """Whether the provider refused the sign-in, as opposed to being unavailable."""
    return response.is_client_error and response.status_code not in (
        status.HTTP_408_REQUEST_TIMEOUT,
        status.HTTP_429_TOO_MANY_REQUESTS,
    )


def _log_provider_failure(exc: Exception, response: httpx.Response | None) -> None:
    """Log why the provider call failed, without its URL, body or message."""
    logger.warning(
        "OAuth provider request failed",
        error_type=type(exc).__name__,
        cause_type=type(exc.__cause__).__name__ if exc.__cause__ else None,
        provider_status=response.status_code if response is not None else None,
        oauth_error=_response_oauth_error(response),
    )


def _response_oauth_error(response: httpx.Response | None) -> str | None:
    if response is None:
        return None
    try:
        body = response.json()
    except ValueError:
        return None
    match body:
        case {"error": str(code)}:
            return _loggable_oauth_error(code)
        case _:
            return None


def _loggable_oauth_error(code: str | None) -> str | None:
    if code is None or code in _KNOWN_OAUTH_ERRORS:
        return code
    return "other"
