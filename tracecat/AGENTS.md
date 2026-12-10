# Backend agent notes

Use these rules for work in `tracecat/` and as the default backend convention
set for related Python packages in this repo.

## Python standards

- Target Python 3.12+ and use builtin generics such as `list[str]`.
- Follow Google-style docstrings for public functions, methods, and classes.
- Keep imports at module scope. Do not move imports into function bodies.
  Exception: a heavy optional SDK that only some pods use (cloud SDKs,
  `saml2`, `paramiko`, `fido2`, `polyfile`, `PyGithub` and similar) may be
  imported at its call site when import-RSS measurements show the saving.
  Put a one-line comment on the import saying why, and keep type-only uses
  under `if TYPE_CHECKING:`.
- Use `uv run` for Python commands and tests.
- Use `uv pip install` for package installation.
- Avoid `type: ignore`. If imports are cyclical, prefer `if TYPE_CHECKING:`.
  *(lint: Ruff `PGH003` blocks bare `# type: ignore`; `scripts/check_typing_hygiene.py`
  requires an inline `# reason:` or `-- ...` on all `# type: ignore` / `# ty: ignore` /
  `# pyright: ignore`; `ty` flags unused ignores and redundant `cast()`.)*
- Prefer `@dataclass(frozen=True, slots=True)` for immutable value objects,
  and over `NamedTuple`. It is smaller and blocks positional/iteration access,
  so fields stay named. Measured on this repo's CPython 3.12.8 (shallow
  instance size): `NamedTuple` 56 bytes, `@dataclass(frozen=True, slots=True)`
  48 bytes, plain dataclass 344 bytes including `__dict__`. Use `NamedTuple`
  only when tuple unpacking or tuple compatibility is actually required.
- Avoid `getattr()`; use direct attribute access so the type checker can verify
  the attribute. If `getattr()` or `typing.cast()` is unavoidable, add a nearby
  comment clearly explaining why it is needed. *(lint: enforced in non-test code
  by `scripts/check_typing_hygiene.py`.)*
- Never use untyped dictionaries unless there is a compelling reason. Model
  structured data with a dataclass or Pydantic model; if dictionary semantics
  are required, use `TypedDict`. Any unavoidable untyped-dictionary exception
  must include a clear nearby explanation of why the typed alternatives are
  unsuitable. Use `Protocol` for structural typing.
- Use `TypedDict` with `NotRequired` for optional configuration keys.
- Use `@runtime_checkable` on protocols that need runtime structural checks.
- Use PEP 695 generics for new generic definitions.
- Prefer `StrEnum` or `Literal` over plain `str` for finite value sets.
- Use `Field(default=...)` instead of positional defaults in Pydantic fields.
  *(lint: enforced on new/edited Pydantic model fields by
  `scripts/check_typing_hygiene.py`.)*
- New non-test Python files must satisfy Ruff `ANN001`, `ANN201`, `ANN202`,
  `ANN401`, `PGH003`, and `S101` (pre-existing files are tracked via
  `# typing-baseline` in `pyproject.toml`; remove a file's baseline entry once
  its violations are cleaned up).

## Type placement

Keep type layers separate to avoid circular imports and make reviews easier.

- `tracecat/db/models.py`: SQLAlchemy tables only. Never add methods here.
- `schemas.py`: API request and response models.
- `types.py`: Domain dataclasses, protocols, aliases, and internal helper
  types.
- Prefer direct imports from submodules instead of re-exporting from
  `__init__.py`.
- Keep import direction shallow where possible:
  `models` -> `types` -> `schemas` -> `service` -> `router`.

## Services and context

- Services should inherit from `BaseService` when they need the standard logger,
  role fallback, and `with_session()` lifecycle handling.
- Request-scoped state lives in `tracecat/contexts.py`; use existing context
  variables instead of threading ad hoc state through unrelated layers.
- Never inspect exception or error-message strings to decide API behavior,
  status codes, retries, or control flow. Use explicit exception types,
  `StrEnum`/`Literal` error codes in exception details, or typed structured
  errors instead. *(lint: enforced on new/edited conditionals in non-test code by
  `scripts/check_typing_hygiene.py`.)*
- Keep router, service, schema, and type responsibilities separate:
  router for transport, service for business logic, schema for API contracts,
  and `types.py` for domain typing.
- Use predefined auth dependency types from `tracecat/auth/dependencies.py`
  instead of hand-rolling access checks in routes.

Route auth pattern:

```python
from tracecat.auth.dependencies import OrgAdminUser, WorkspaceUserRole

@router.get("/endpoint")
async def handler(role: WorkspaceUserRole) -> ResponseSchema:
    ...

@router.get("/admin")
async def admin_handler(role: OrgAdminUser) -> ResponseSchema:
    ...
```

Common role types:

- `WorkspaceUserRole`: user with workspace access.
- `ExecutorWorkspaceRole`: executor service with workspace access.
- `ServiceRole`: internal service role.
- `OrgAdminUser`: organization admin user.

## Database and SQLAlchemy

- Push filtering, aggregation, existence checks, sorting, and JSONB operations
  into SQLAlchemy/PostgreSQL instead of post-processing rows in Python.
- Prefer `select()` projections when only a few columns are needed.
- Use `RETURNING` when inserts, updates, or deletes need the resulting row.
- Use PostgreSQL upserts via `sqlalchemy.dialects.postgresql.insert`.
- Avoid N+1 query patterns; batch related reads with joins, `IN`, eager
  loading, or subqueries when that keeps the code clear.
- Use `.tuples().all()` when iterating over multi-column result sets.
  *(lint: `.mappings()` is blocked in non-test code by
  `scripts/check_typing_hygiene.py`.)*
- Do not assume PostgreSQL superuser access in migrations, queries, or scripts.

## Pagination and API shape

- New list and search endpoints must use cursor-based pagination.
- Use `CursorPaginationParams` or the module-specific equivalent schema as the
  request contract.
- Keep collection routes on the canonical resource path instead of adding
  `/paginated` variants.
- Use one canonical paginated service method per resource rather than separate
  duplicated list and search implementations.
- Enforce pagination limits consistently in both request validation and route
  declarations.
- Cursor ordering must be deterministic and stable across pages.
- Model new endpoints as RESTful noun resources rather than RPC-style verbs.
  For asynchronous or background operations, expose the job itself as a noun
  resource (Stripe style): `POST /<resource>/<noun>-jobs` returning
  `202 Accepted` with the job `id` and `Location` header (reusing an active
  run idempotently when appropriate), `GET /<resource>/<noun>-jobs/{job_id}`
  to poll a specific run (returning `404` when not found), and
  `GET /<resource>/<noun>-jobs/current` when the UI needs reload-safe
  reattachment to a singleton workspace job.

## Testing

- `tests/unit/` should stay fast and isolated; mocks are acceptable there.
- `tests/integration/` should use live services and avoid mocks.
- `tests/backends/` is available for backend-specific test coverage.
- Prefer `@pytest.mark.anyio` for async tests.
- When tests need live third-party secrets, mark them with
  `@pytest.mark.live_secret` and keep them out of default CI runs.
- Bring up the cluster when work depends on PostgreSQL, Temporal, or other live
  services.

## Secrets and config

- Required secret accessors live in `tracecat/auth/secrets.py`. Call the helper
  at the point of use instead of reading raw config values directly.
- Do not default secrets to empty strings.
- Treat blank environment values as unset when a default exists; use the shared
  helpers in `tracecat/config.py` so defaults stay defined in code.
- Keep security-sensitive defaults in config code instead of relying on Compose,
  `.env.example`, or deployment templates to provide them.
- In `tracecat/config.py`, prefer `int(os.environ.get("VAR") or default)` for
  numeric config so empty environment variables do not break parsing.
- Boolean environment variables in `tracecat/config.py` must use
  `env_bool(...)`. Do not add inline `.lower() == "true"`,
  `.lower() in (...)`, or `bool(os.environ.get(...))` parsing.
- Prefer `orjson` over stdlib `json` when the dependency is available.
- Expression errors can carry secret plaintext: failing operations echo their
  operand, and `repr()` escaping means exact-string masking will not match it.
  `Expression.result()` uses input provenance and observed AST intermediate
  values to mask diagnostics. The executor shares an invocation-scoped mask
  collector across template steps and sanitizes errors before transport.
  Results from opaque code receiving secret arguments or environment values
  are registered before later template steps consume them. Transformations
  inside code that fails before returning are not tracked; do not claim
  complete redaction of unobserved values.
- A sanitized replacement exception must be raised only after the handler has
  exited: `raise ... from None` clears `__cause__` but not `__context__`, so
  raising in place leaves the plaintext original attached. Use
  `call_with_masked_errors()` / `await_with_masked_errors()`, which own that
  capture-then-raise dance, instead of hand-rolling it.

## Readability rules

- Optimize for the reviewer: focused diffs, explicit control flow, clear naming,
  and short single-purpose functions.
- Prefer guard clauses over deep nesting.
- Break dense expressions into named intermediate variables when that improves
  scanability.
- Use the walrus operator when it avoids redundant repeated calls in a
  conditional.
- Prefer `match`/`case` mapping patterns over long chains of `.get()` plus
  `isinstance` checks when extracting nested dictionary data.

## Registry and templates

- Templates live under
  `packages/tracecat-registry/tracecat_registry/templates/`.
- Keep template namespaces under `tools.`.
- Use `${{ }}` expressions with Tracecat operators such as `||` and `&&`, not
  Python boolean syntax.
- Use `core.http_request` with `payload` for JSON request bodies.
- Check `tracecat/expressions/functions.py` before using an `FN.` helper in a
  template. The helper must exist in `_FUNCTION_MAPPING`.
- Prefer `core.script.run_python` for complex template logic and optional
  parameter assembly.
- Registry SDK subclients already inherit a `/internal` prefix from
  `packages/tracecat-registry/tracecat_registry/sdk/client.py`; pass relative
  internal paths and add exact-path regression tests when you add new helpers.

Template rules and examples:

- Use `str | None` instead of `str | null` for optional types.
- Do not add `Content-Type` on GET requests.
- Use `${{ FN.url_encode(inputs.param) }}` when interpolating user input into
  URL paths.
- Return `${{ steps.step_name.result.data }}` directly unless a custom response
  shape is necessary.
- Let the platform handle standard HTTP errors unless a template needs
  additional edge-case handling.

```yaml
- ref: call_api
  action: core.http_request
  args:
    url: https://api.example.com/endpoint
    method: POST
    headers:
      Authorization: Bearer ${{ SECRETS.api.TOKEN }}
    payload:
      key: value
```

```yaml
value: ${{ inputs.login || inputs.email }}
```

```yaml
- ref: complex_logic
  action: core.script.run_python
  args:
    inputs:
      data: ${{ inputs.data }}
    script: |
      def main(data):
          return data
```

Common patterns:

```yaml
Authorization: Basic ${{ FN.to_base64(SECRETS.creds.USERNAME + ":" + SECRETS.creds.PASSWORD) }}
Authorization: Bearer ${{ SECRETS.api.TOKEN }}
value: ${{ inputs.override || defaults.standard_value }}
```
