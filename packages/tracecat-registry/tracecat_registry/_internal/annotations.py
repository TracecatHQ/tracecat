"""Lightweight annotation markers for tracecat-registry actions."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class HttpUrlMarker:
    """Marker resolved to pydantic.HttpUrl during registry schema generation."""


HTTP_URL = HttpUrlMarker()
