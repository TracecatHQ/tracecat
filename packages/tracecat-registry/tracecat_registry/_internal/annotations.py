"""Lightweight annotation markers for tracecat-registry actions."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class HttpUrlMarker:
    """Replaced by ``pydantic.HttpUrl`` during registry discovery."""


HTTP_URL = HttpUrlMarker()
