"""Superuser-only platform build details."""

from fastapi import APIRouter

from tracecat.admin.build_info.schemas import BuildEdition, PlatformBuildInfo
from tracecat.auth.credentials import SuperuserRole
from tracecat.build_info import get_app_version_info
from tracecat.tiers.defaults import has_installed_agent_backend

router = APIRouter(prefix="/build-info", tags=["admin:build"])


@router.get("", response_model=PlatformBuildInfo)
async def get_build_info(role: SuperuserRole) -> PlatformBuildInfo:
    """Return the version and build details of the running deployment."""
    del role
    edition = BuildEdition.EE if has_installed_agent_backend() else BuildEdition.OSS
    build = get_app_version_info()
    return PlatformBuildInfo(
        version=build.version,
        edition=edition,
        commit=build.commit,
        built_at=build.built_at,
    )
