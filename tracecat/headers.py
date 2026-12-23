"""Shared write-only HTTP header patch model and merge helpers."""

from __future__ import annotations

from typing import Self

from pydantic import BaseModel, Field, SecretStr, model_validator


class HeaderPatch(BaseModel):
    """Per-header changes merged into stored HTTP headers server-side.

    Stored header values are write-only, so an editor cannot round-trip them.
    Headers omitted from the patch keep their stored values. Header names match
    case-insensitively.
    """

    model_config = {"extra": "forbid"}

    set: dict[str, SecretStr] = Field(
        default_factory=dict,
        description="Headers to add or replace, as header name to new value",
    )
    remove: list[str] = Field(
        default_factory=list,
        description="Names of stored headers to delete",
    )

    @model_validator(mode="after")
    def _validate_patch(self) -> Self:
        set_names: set[str] = set()
        for name, value in self.set.items():
            if not name.strip():
                raise ValueError("Header names must not be empty")
            if not value.get_secret_value().strip():
                raise ValueError("Header values must not be empty")
            folded = name.strip().casefold()
            if folded in set_names:
                raise ValueError("Header names must be unique")
            set_names.add(folded)
        if set_names & {name.strip().casefold() for name in self.remove}:
            raise ValueError("A header cannot be both set and removed")
        return self


def merge_header_patch(
    stored: dict[str, str], *, set_headers: dict[str, str], remove: list[str]
) -> dict[str, str]:
    """Apply per-header changes to stored headers, matching names case-insensitively.

    Replaced headers keep their position and take the newly supplied name;
    new headers are appended.
    """
    replacements = {name.strip().casefold(): name.strip() for name in set_headers}
    values = {name.strip().casefold(): value for name, value in set_headers.items()}
    removed = {name.strip().casefold() for name in remove}
    replaced: set[str] = set()
    merged: dict[str, str] = {}
    for name, value in stored.items():
        folded = name.casefold()
        if folded in removed or folded in replaced:
            continue
        if folded in replacements:
            merged[replacements.pop(folded)] = values[folded]
            replaced.add(folded)
        else:
            merged[name] = value
    for folded, name in replacements.items():
        merged[name] = values[folded]
    return merged


def header_names_from_mapping(headers: object) -> list[str]:
    """Return header names from a stored mapping, never their values.

    Ignores the legacy placeholder ``{"hello": "world"}`` entry when it is the
    sole header.
    """
    if not isinstance(headers, dict):
        return []
    entries = [
        (name, value)
        for name, value in headers.items()
        if isinstance(name, str) and isinstance(value, str)
    ]
    if (
        len(entries) == 1
        and entries[0][0].strip().casefold() == "hello"
        and entries[0][1].strip().casefold() == "world"
    ):
        return []
    return [name for name, _ in entries]
