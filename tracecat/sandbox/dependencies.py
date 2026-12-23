"""Validation and requirements.txt generation for sandbox Python dependencies.

Supports PEP 508 requirement specifiers (including direct URLs with `#sha256=`)
and pip's `requirements.txt` per-requirement `--hash=<algo>:<digest>` syntax.
Rejects requirements-file directives, CLI flags, comments, and control characters
so user-supplied dependency lists can be installed safely via `uv pip install -r`.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from urllib.parse import urlsplit

from packaging.requirements import InvalidRequirement, Requirement

from tracecat.sandbox.exceptions import SandboxValidationError

# Hash algorithms recommended by pip's secure-installs spec (weak hashes such
# as md5/sha1 are intentionally disallowed). Maps algorithm name -> hex length.
_ALLOWED_HASH_HEX_LENGTHS: dict[str, int] = {
    "sha256": 64,
    "sha384": 96,
    "sha512": 128,
}

_HASH_OPTION_SPLIT_RE = re.compile(r"\s+--hash(?:=|\s)")
_COMMENT_RE = re.compile(r"(?:^|\s)#")
_HEX_RE = re.compile(r"^[0-9a-f]+$")


@dataclass(frozen=True, slots=True)
class ParsedDependency:
    """One validated dependency entry ready for requirements.txt rendering."""

    requirement: str
    hashes: tuple[str, ...] = ()

    def render_line(self) -> str:
        """Render as a single normalized requirements.txt line."""
        if not self.hashes:
            return self.requirement
        hash_flags = " ".join(f"--hash={digest}" for digest in self.hashes)
        return f"{self.requirement} {hash_flags}"


@dataclass(frozen=True, slots=True)
class CompiledDependencies:
    """Validated dependency set for sandbox package installation."""

    entries: tuple[ParsedDependency, ...]
    require_hashes: bool

    def render_requirements_txt(self) -> str:
        """Render a `requirements.txt` file containing only validated entries."""
        if not self.entries:
            return ""
        return "\n".join(entry.render_line() for entry in self.entries) + "\n"


def _parse_hash_digest(raw_value: str) -> str:
    """Validate and normalize a single `<algo>:<hex>` hash value."""
    algo, sep, digest = raw_value.partition(":")
    if not sep:
        raise SandboxValidationError(
            f"Invalid --hash value {raw_value!r}: expected '<algorithm>:<hex>'."
        )
    algo_norm = algo.lower()
    expected_len = _ALLOWED_HASH_HEX_LENGTHS.get(algo_norm)
    if expected_len is None:
        supported = ", ".join(sorted(_ALLOWED_HASH_HEX_LENGTHS))
        raise SandboxValidationError(
            f"Unsupported hash algorithm {algo!r}; supported algorithms: {supported}."
        )
    digest_norm = digest.lower()
    if len(digest_norm) != expected_len or not _HEX_RE.fullmatch(digest_norm):
        raise SandboxValidationError(
            f"Invalid {algo_norm} hash digest {digest!r}: "
            f"expected {expected_len} hexadecimal characters."
        )
    return f"{algo_norm}:{digest_norm}"


def _parse_hash_options(options_text: str) -> tuple[str, ...]:
    """Parse trailing `--hash=<algo>:<hex>` / `--hash <algo>:<hex>` tokens."""
    tokens = options_text.split()
    if not tokens:
        raise SandboxValidationError("Empty --hash option in dependency specification.")

    hashes: list[str] = []
    idx = 0
    while idx < len(tokens):
        token = tokens[idx]
        if token.startswith("--hash="):
            raw_value = token.removeprefix("--hash=")
            idx += 1
        elif token == "--hash":
            if idx + 1 >= len(tokens):
                raise SandboxValidationError(
                    "Missing '<algorithm>:<hex>' value after '--hash'."
                )
            raw_value = tokens[idx + 1]
            idx += 2
        else:
            raise SandboxValidationError(
                f"Unsupported option {token!r} in dependency specification; "
                "only '--hash=<algorithm>:<hex>' is allowed."
            )
        hashes.append(_parse_hash_digest(raw_value))

    # Deduplicate and sort so equivalent hash lists produce stable cache keys.
    return tuple(sorted(set(hashes)))


def parse_dependency(raw: object) -> ParsedDependency:
    """Validate a single dependency entry against PEP 508 + `--hash` rules.

    Raises:
        SandboxValidationError: If the entry is malformed, uses disallowed
            options/directives, or fails PEP 508 parsing.
    """
    if not isinstance(raw, str):
        raise SandboxValidationError(
            f"Each dependency must be a string, got {type(raw).__name__}."
        )

    if any(ch in raw for ch in ("\n", "\r", "\x00")):
        raise SandboxValidationError(
            "Dependency specification must be a single line without control characters."
        )

    entry = raw.strip(" \t")
    if not entry:
        raise SandboxValidationError("Dependency specification cannot be empty.")

    if "\\" in entry:
        raise SandboxValidationError(
            "Line continuations and backslashes are not allowed in dependencies."
        )

    if entry.startswith("-"):
        raise SandboxValidationError(
            f"CLI flags and requirements-file directives are not allowed: {entry!r}."
        )

    if _COMMENT_RE.search(entry):
        raise SandboxValidationError(
            f"Comments are not allowed in dependency specifications: {entry!r}."
        )

    hashes: tuple[str, ...] = ()
    if match := _HASH_OPTION_SPLIT_RE.search(entry):
        req_part = entry[: match.start()].strip(" \t")
        options_part = entry[match.start() :].strip(" \t")
        hashes = _parse_hash_options(options_part)
    else:
        req_part = entry

    try:
        parsed_req = Requirement(req_part)
    except InvalidRequirement as exc:
        raise SandboxValidationError(
            f"Invalid Python dependency specification {req_part!r}: {exc}"
        ) from exc

    if parsed_req.url:
        scheme = urlsplit(parsed_req.url).scheme.lower()
        if scheme == "file" or scheme.endswith("+file"):
            raise SandboxValidationError(
                f"Local file URLs are not allowed in dependencies: {req_part!r}."
            )

    return ParsedDependency(requirement=req_part, hashes=hashes)


def compile_dependencies(dependencies: Sequence[object]) -> CompiledDependencies:
    """Validate all dependencies and determine whether `--require-hashes` applies.

    Matches pip's `requirements.txt` hash-checking semantics: if any dependency
    declares `--hash=...`, every dependency must declare `--hash=...` and
    `require_hashes` is enabled so `uv pip install --require-hashes` verifies
    all direct and transitive packages.
    """
    entries = tuple(parse_dependency(dep) for dep in dependencies)
    has_any_hash = any(entry.hashes for entry in entries)

    if has_any_hash:
        missing = [entry.requirement for entry in entries if not entry.hashes]
        if missing:
            raise SandboxValidationError(
                "When any dependency specifies --hash, every dependency must "
                f"specify --hash; missing hashes for: {', '.join(missing)}."
            )

    return CompiledDependencies(entries=entries, require_hashes=has_any_hash)
