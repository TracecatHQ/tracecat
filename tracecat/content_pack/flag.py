"""Availability check for the built-in content pack."""

import functools

from tracecat.content_pack.manifest import manifest_path


@functools.cache
def content_pack_enabled() -> bool:
    """Whether this deployment includes a built-in content pack manifest.

    Pip installs do not ship the pack. Checking the manifest lets those
    deployments keep content-pack functionality unavailable without raising
    during agent skill resolution.
    """
    return manifest_path().is_file()
