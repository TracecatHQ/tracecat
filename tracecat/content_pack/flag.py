"""Deployment gate for the built-in content pack."""

from tracecat import config
from tracecat.feature_flags import FeatureFlag, is_feature_enabled


def content_pack_enabled() -> bool:
    """Whether this deployment ships the built-in content pack.

    Single-tenant deployments only, and only with the
    ``builtin-content-pack`` feature flag on. When this is false the pack is
    never applied or installed, connection tests are refused, and the
    ``tc-``/``tc_`` name prefixes are not reserved.
    """
    return not config.TRACECAT__EE_MULTI_TENANT and is_feature_enabled(
        FeatureFlag.BUILTIN_CONTENT_PACK
    )
