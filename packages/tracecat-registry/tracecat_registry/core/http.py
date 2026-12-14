"""Core HTTP actions."""
# WARNING: Do not import __future__ annotations from typing
# Causes class types to resolve as strings, breaking TypedDict runtime behavior

import base64
import binascii
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from json import JSONDecodeError
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Annotated,
    Any,
    Literal,
    NotRequired,
    Required,
    TypedDict,
)

import httpx
from typing_extensions import Doc

from tracecat_registry import registry, secrets
from tracecat_registry._internal.exceptions import TracecatException
from tracecat_registry._internal.registry import _register_udf

if TYPE_CHECKING:
    from tracecat_registry import RegistrySecret
    from tracecat_registry.config import (
        TRACECAT__MAX_AGGREGATE_UPLOAD_SIZE_BYTES as TRACECAT__MAX_AGGREGATE_UPLOAD_SIZE_BYTES,
        TRACECAT__MAX_FILE_SIZE_BYTES as TRACECAT__MAX_FILE_SIZE_BYTES,
        TRACECAT__MAX_UPLOAD_FILES_COUNT as TRACECAT__MAX_UPLOAD_FILES_COUNT,
    )

    mtls_secret: RegistrySecret
    ca_cert_secret: RegistrySecret

RequestMethods = Literal["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"]
JSONObjectOrArray = dict[str, Any] | list[Any]


@dataclass(frozen=True, slots=True)
class _HttpUrlMarker:
    """Private sentinel resolved to pydantic.HttpUrl during registry discovery."""


_HTTP_URL = _HttpUrlMarker()


class FileUploadData(TypedDict):
    """Detailed file upload data structure."""

    filename: NotRequired[str]  # Filename sent in Content-Disposition header
    content_base64: Required[str]  # Base64 encoded file content
    content_type: NotRequired[str | None]  # Optional MIME type (e.g., "image/png")


@dataclass(slots=True)
class ParsedFileInput:
    """Parsed file input with extracted components."""

    filename: str
    content_base64: str
    content_type: str | None = None


@dataclass(slots=True)
class ValidatedFile:
    """Validated and processed file ready for upload."""

    sanitized_filename: str
    decoded_content: bytes


Files = Annotated[
    dict[str, str | FileUploadData] | None,  # Form field name -> file data
    Doc(
        "Files to upload using multipart/form-data. "
        "The dictionary key is the form field name. "
        "The value can be a simple base64 encoded string (filename defaults to form field name), "
        "or a dictionary with 'filename', 'content_base64', and optional 'content_type'."
    ),
]

_LAZY_SECRET_NAMES = frozenset({"mtls_secret", "ca_cert_secret"})

_LAZY_CONFIG_NAMES = frozenset(
    {
        "TRACECAT__MAX_AGGREGATE_UPLOAD_SIZE_BYTES",
        "TRACECAT__MAX_FILE_SIZE_BYTES",
        "TRACECAT__MAX_UPLOAD_FILES_COUNT",
    }
)

# Clear cached lazy exports on importlib.reload so stale objects are not reused.
for _lazy_name in _LAZY_SECRET_NAMES | _LAZY_CONFIG_NAMES:
    globals().pop(_lazy_name, None)


def _http_tls_secret_records() -> list[dict[str, Any]]:
    """Return fresh serialized secret records for HTTP mTLS and custom CA secrets.

    HTTP mTLS certificate secret.

    By default, the HTTP action uses the CA bundle from Certifi.
    This optional secret allows you to specify a client certificate and key for mTLS.

    - name: `mtls`
    - keys:
        - `TLS_CERTIFICATE`
        - `TLS_PRIVATE_KEY`

    Note: `TLS_CERTIFICATE` and `TLS_PRIVATE_KEY` are PEM text values.

    HTTP CA certificate secret.

    This optional secret allows you to specify a custom CA bundle for server verification.

    - name: `ca_cert`
    - keys:
        - `CA_CERTIFICATE`

    Note: `CA_CERTIFICATE` is a PEM text value.
    """
    return [
        {
            "type": "custom",
            "name": "mtls",
            "keys": ["TLS_CERTIFICATE", "TLS_PRIVATE_KEY"],
            "optional_keys": None,
            "optional": True,
            "secret_type": "mtls",
        },
        {
            "type": "custom",
            "name": "ca_cert",
            "keys": ["CA_CERTIFICATE"],
            "optional_keys": None,
            "optional": True,
            "secret_type": "ca_cert",
        },
    ]


def __getattr__(name: str) -> object:
    if name in _LAZY_CONFIG_NAMES:
        from tracecat_registry import (
            config as _config,
        )  # Lazy import: only load upload limit config on access

        # getattr: the name is only known at runtime (PEP 562 lazy export).
        value = getattr(_config, name)
        globals()[name] = value
        return value
    if name == "mtls_secret":
        from tracecat_registry import (
            RegistrySecret,
        )  # Lazy import: avoid pydantic startup cost for HTTP actions

        secret = RegistrySecret(
            name="mtls",
            keys=["TLS_CERTIFICATE", "TLS_PRIVATE_KEY"],
            optional=True,
            secret_type="mtls",
        )
        globals()["mtls_secret"] = secret
        return secret
    if name == "ca_cert_secret":
        from tracecat_registry import (
            RegistrySecret,
        )  # Lazy import: avoid pydantic startup cost for HTTP actions

        secret = RegistrySecret(
            name="ca_cert",
            keys=["CA_CERTIFICATE"],
            optional=True,
            secret_type="ca_cert",
        )
        globals()["ca_cert_secret"] = secret
        return secret
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | _LAZY_SECRET_NAMES | _LAZY_CONFIG_NAMES)


Url = Annotated[
    str,
    Doc("The destination of the HTTP request"),
    _HTTP_URL,
]
Method = Annotated[
    RequestMethods,
    Doc("HTTP request method"),
]
Headers = Annotated[
    dict[str, str | None] | None,
    Doc("HTTP request headers"),
]
Params = Annotated[
    dict[str, Any] | None,
    Doc("URL query parameters"),
]
Payload = Annotated[
    JSONObjectOrArray | None,
    Doc("JSON serializable data in request body (POST, PUT, and PATCH)"),
]
Content = Annotated[
    str | None,
    Doc(
        "Raw string content to send as the request body (POST, PUT, and PATCH). "
        "Cannot be combined with payload, form_data, or files."
    ),
]
FormData = Annotated[
    dict[str, Any] | None,
    Doc("Form encoded data in request body (POST, PUT, and PATCH)"),
]
Auth = Annotated[
    dict[str, str] | None,
    Doc("Basic auth credentials with `username` and `password` keys"),
]
Timeout = Annotated[
    float,
    Doc("Timeout in seconds"),
]
FollowRedirects = Annotated[
    bool,
    Doc("Follow HTTP redirects"),
]
MaxRedirects = Annotated[
    int,
    Doc("Maximum number of redirects"),
]
VerifySSL = Annotated[
    bool,
    Doc("Verify SSL certificates. Defaults to True, disable at own risk."),
]


class HTTPResponse(TypedDict):
    status_code: int
    headers: dict[str, str]
    data: str | dict[str, Any] | list[Any] | None


def _write_temp_pem_file(
    pem_value: str, temp_files: list[tempfile._TemporaryFileWrapper]
) -> str:
    temp_file = tempfile.NamedTemporaryFile(mode="w", delete=True, encoding="utf-8")
    temp_files.append(temp_file)
    temp_file.write(pem_value)
    temp_file.flush()
    return temp_file.name


class TemporaryClientCertificate:
    """
    Manages temporary files for TLS client certificate and key.
    Ensures files are deleted upon exiting the context.
    """

    def __init__(
        self,
        client_cert_str: str | None = None,
        client_key_str: str | None = None,
        client_key_password: str | None = None,
    ):
        self.client_cert_str = client_cert_str
        self.client_key_str = client_key_str
        self.client_key_password = client_key_password
        self._temp_files: list[tempfile._TemporaryFileWrapper] = []

    def __enter__(self) -> str | tuple[str, str] | tuple[str, str, str] | None:
        cert_path: str | None = None
        key_path: str | None = None

        if self.client_cert_str:
            cert_path = _write_temp_pem_file(self.client_cert_str, self._temp_files)

        if self.client_key_str:
            key_path = _write_temp_pem_file(self.client_key_str, self._temp_files)

        if cert_path and key_path:
            if self.client_key_password:
                return (cert_path, key_path, self.client_key_password)
            return (cert_path, key_path)
        elif cert_path:
            # Single file containing both cert and key (e.g., PEM format)
            return cert_path

        # No valid certificate configuration provided
        return None

    def __exit__(self, exc_type, exc_val, traceback):
        for temp_file in self._temp_files:
            try:
                temp_file.close()  # Triggers file deletion due to delete=True
            except Exception:
                # Log errors but continue cleanup for remaining files
                from tracecat_registry._internal.logger import (
                    logger,
                )  # Lazy import: avoid logging overhead on success path

                logger.error(
                    f"Error closing temporary certificate file {temp_file.name}",
                    exc_info=True,
                )


class TemporaryCACertificate:
    """Manages a temporary file for a CA bundle."""

    def __init__(self, ca_cert_str: str | None = None):
        self.ca_cert_str = ca_cert_str
        self._temp_files: list[tempfile._TemporaryFileWrapper] = []

    def __enter__(self) -> str | None:
        if not self.ca_cert_str:
            return None
        return _write_temp_pem_file(self.ca_cert_str, self._temp_files)

    def __exit__(self, exc_type, exc_val, traceback):
        for temp_file in self._temp_files:
            try:
                temp_file.close()
            except Exception:
                from tracecat_registry._internal.logger import (
                    logger,
                )  # Lazy import: avoid logging overhead on success path

                logger.error(
                    f"Error closing temporary CA certificate file {temp_file.name}",
                    exc_info=True,
                )


def _is_json_content_type(content_type: str | None) -> bool:
    """Whether a Content-Type is JSON: application/json or a +json suffix (RFC 6839)."""
    if not content_type:
        return False
    media_type = content_type.split(";", 1)[0].strip().lower()
    main_type, _, subtype = media_type.partition("/")
    return main_type == "application" and (
        subtype == "json" or subtype.endswith("+json")
    )


def httpx_to_response(
    response: httpx.Response, *, base64_encode_data: bool = False
) -> HTTPResponse:
    # Handle 204 No Content responses
    if response.status_code == 204:
        return HTTPResponse(
            status_code=response.status_code,
            headers=dict(response.headers.items()),
            data=None,  # RFC 7231: 204 responses MUST NOT contain a body
        )

    if base64_encode_data:
        return HTTPResponse(
            status_code=response.status_code,
            headers=dict(response.headers.items()),
            data=base64.b64encode(response.content).decode(),
        )

    # Parse response based on content type. HEAD and 304 responses carry
    # representation headers without a body, so skip JSON parsing when empty.
    content_type = response.headers.get("Content-Type")
    if response.content and _is_json_content_type(content_type):
        return HTTPResponse(
            status_code=response.status_code,
            headers=dict(response.headers.items()),
            data=response.json(),
        )
    else:
        return HTTPResponse(
            status_code=response.status_code,
            headers=dict(response.headers.items()),
            data=response.text,
        )


def _try_parse_response_data(response: httpx.Response) -> str | dict[str, Any]:
    try:
        return response.json()
    except JSONDecodeError:
        return response.text


def _format_response_data(response: httpx.Response) -> str:
    data = _try_parse_response_data(response)
    if isinstance(data, dict):
        import yaml  # Lazy import: avoid PyYAML startup cost unless formatting an HTTP error

        return yaml.dump(data)
    return str(data)


STATUS_HANDLERS: dict[int, Callable[[httpx.HTTPStatusError], str]] = {
    400: lambda e: (
        f"400 Bad request for '{e.response.url}'."
        f"\n\n{_format_response_data(e.response)}"
        "\n\nThis error occurs when the server cannot understand the request.\nPlease check that:"
        "\n- The request URL is properly formatted"
        "\n- Query parameters are valid"
        "\n- Headers are correctly specified"
        "\n- Request body matches the API requirements"
    ),
    404: lambda e: (
        f"404 Not found for '{e.response.url}'."
        f"\n\nPlease check that the URL is correct and the resource exists:\n"
        f"\nHost: {e.response.url.host}"
        f"\nPort: {e.response.url.port or '-'}"
        f"\nPath: {e.response.url.path}"
    ),
    422: lambda e: (
        f"422 Unprocessable entity for '{e.response.url}'."
        f"\n\n{_format_response_data(e.response)}"
        "\n\nThis error occurs when the server cannot process the request payload.\nPlease check that:"
        "\n- The request body matches the expected format (e.g. valid JSON)"
        "\n- All required fields are included"
        "\n- Field values match the expected types and constraints"
    ),
    500: lambda e: (
        f"500 Internal server error for '{e.response.url}'."
        f"\n\n{_format_response_data(e.response)}"
        "\n\nThis error occurs when the server encounters an unexpected error while processing the request.\nPlease check that:"
        "\n- Check if the server is running and accessible"
        "\n- Review server logs for error details"
        "\n- Contact the server administrator if the issue persists"
        "\n- Try the request again after a few minutes"
    ),
    # Add more status codes as needed...
}


def _http_status_error_to_message(e: httpx.HTTPStatusError) -> str:
    if handler := STATUS_HANDLERS.get(e.response.status_code):
        return handler(e)
    else:
        details = _format_response_data(e.response)
        return f"HTTP request failed with status {e.response.status_code}. Details:\n\n```\n{details}\n```"


def _sanitize_filename(filename: str, max_length: int = 255) -> str:
    """Sanitize a filename to prevent security issues.

    Based on OWASP recommendations for secure file upload handling.

    Args:
        filename: The filename to sanitize
        max_length: Maximum allowed length (default 255 for most filesystems)

    Returns:
        Sanitized filename

    Raises:
        ValueError: If filename cannot be made safe
    """
    # Strip directory components to prevent path traversal
    filename = Path(filename).name

    # Remove encoded directory separators
    filename = filename.replace("/", "").replace("\\", "")

    # Split and preserve file extension
    name_parts = filename.rsplit(".", 1)
    if len(name_parts) == 2:
        name, ext = name_parts
        # Only alphanumeric chars in extension, max 10 chars
        ext = "".join(c for c in ext if c.isalnum())[:10]
    else:
        name = filename
        ext = None

    # Remove dangerous characters per OWASP recommendations
    dangerous_chars = "<>:\"|?*;%$'`"
    sanitized_name = "".join(
        c for c in name if c not in dangerous_chars and ord(c) < 127
    )

    # Prevent path traversal via multiple dots
    while ".." in sanitized_name:
        sanitized_name = sanitized_name.replace("..", ".")

    # Fallback for empty names after sanitization
    if not sanitized_name or sanitized_name.strip() in (".", ""):
        sanitized_name = "unnamed"

    # Reconstruct filename
    if ext:
        final_filename = f"{sanitized_name}.{ext}"
    else:
        final_filename = sanitized_name

    # Truncate to filesystem limits while preserving extension
    if len(final_filename) > max_length:
        if ext:
            name_limit = max_length - len(ext) - 1
            final_filename = f"{sanitized_name[:name_limit]}.{ext}"
        else:
            final_filename = final_filename[:max_length]

    return final_filename


def _parse_file_input(
    form_field_name: str,
    file_input: str | FileUploadData,
) -> ParsedFileInput:
    """Parse file input to extract filename, content, and content type.

    Args:
        form_field_name: The form field name
        file_input: Either a base64 string or FileUploadData dict

    Returns:
        ParsedFileInput with filename, content_base64, and optional content_type

    Raises:
        TypeError: If file_input is not a valid type
        ValueError: If required fields are missing
    """
    if isinstance(file_input, str):
        # Simple upload: use form field as filename
        return ParsedFileInput(
            filename=form_field_name, content_base64=file_input, content_type=None
        )

    if isinstance(file_input, dict):
        if "content_base64" not in file_input:
            raise ValueError(
                f"Missing 'content_base64' for form field '{form_field_name}'"
            )

        content_base64 = file_input["content_base64"]
        # Use explicit filename or default to form field name
        filename = file_input.get("filename") or form_field_name
        content_type = file_input.get("content_type")

        return ParsedFileInput(
            filename=filename, content_base64=content_base64, content_type=content_type
        )

    raise TypeError(
        f"Invalid file input type for form field '{form_field_name}'. "
        f"Expected base64 string or dictionary, got {type(file_input).__name__}"
    )


def _validate_and_decode_file(
    filename: str,
    content_base64: str,
    form_field_name: str,
    action_name: str,
) -> ValidatedFile:
    """Validate filename and decode base64 content.

    Args:
        filename: The filename to validate and sanitize
        content_base64: Base64 encoded content
        form_field_name: Form field name for error context
        action_name: Action name for error context

    Returns:
        ValidatedFile with sanitized_filename and decoded_content

    Raises:
        ValueError: If validation fails
    """
    # Null byte security check (used in path injection attacks)
    if not filename or "\x00" in filename:
        raise ValueError(
            f"Invalid filename for form field '{form_field_name}' in {action_name}: "
            f"cannot be empty or contain null bytes."
        )

    # Apply OWASP security sanitization
    try:
        sanitized_filename = _sanitize_filename(filename)
    except Exception as e:
        raise ValueError(
            f"Unable to sanitize filename for form field '{form_field_name}' in {action_name}: {str(e)}"
        ) from e

    # Decode and validate base64 content
    from tracecat_registry.config import (  # Lazy import: only needed for multipart file uploads
        TRACECAT__MAX_FILE_SIZE_BYTES,
    )

    try:
        decoded_content = base64.b64decode(content_base64, validate=True)
    except binascii.Error as e:
        raise ValueError(
            f"Invalid base64 data for form field '{form_field_name}' in {action_name}: {str(e)}"
        ) from e

    # Enforce global file size limits
    if len(decoded_content) > TRACECAT__MAX_FILE_SIZE_BYTES:
        raise ValueError(
            f"File for form field '{form_field_name}' in {action_name} exceeds maximum size limit of "
            f"{TRACECAT__MAX_FILE_SIZE_BYTES // 1024 // 1024}MB."
        )

    return ValidatedFile(
        sanitized_filename=sanitized_filename, decoded_content=decoded_content
    )


def _process_file_uploads(
    files: Files, action_name: str = "http_action"
) -> dict[str, tuple[str, bytes] | tuple[str, bytes, str]] | None:
    """Processes a dictionary of files for multipart/form-data upload.

    Args:
        files: Dictionary where key is form_field_name and value is either
               a base64 string or a FileUploadData dictionary.
        action_name: Name of the calling action for error messages.

    Returns:
        A dictionary formatted for httpx's files parameter, or None if no files.
    Raises:
        ValueError: For invalid inputs, encoding errors, or size violations.
    """
    if not files:
        return None

    from tracecat_registry.config import (  # Lazy import: only needed for multipart file uploads
        TRACECAT__MAX_AGGREGATE_UPLOAD_SIZE_BYTES,
        TRACECAT__MAX_UPLOAD_FILES_COUNT,
    )

    if len(files) > TRACECAT__MAX_UPLOAD_FILES_COUNT:
        raise ValueError(
            f"Number of files ({len(files)}) exceeds the maximum allowed limit "
            f"of {TRACECAT__MAX_UPLOAD_FILES_COUNT} in {action_name}."
        )

    processed_httpx_files = {}
    current_aggregate_size = 0

    for form_field_name, file_input in files.items():
        # Validate form field name (used in HTTP headers)
        if not form_field_name or "\x00" in form_field_name:
            raise ValueError(
                f"Invalid form_field_name '{form_field_name}' in {action_name}: "
                f"cannot be empty or contain null bytes."
            )

        # Extract file components using Pydantic model
        parsed_file = _parse_file_input(form_field_name, file_input)

        # Security validation and processing using Pydantic model
        validated_file = _validate_and_decode_file(
            parsed_file.filename,
            parsed_file.content_base64,
            form_field_name,
            action_name,
        )

        current_aggregate_size += len(validated_file.decoded_content)
        if current_aggregate_size > TRACECAT__MAX_AGGREGATE_UPLOAD_SIZE_BYTES:
            raise ValueError(
                f"Total size of files ({current_aggregate_size / 1024 / 1024:.2f}MB) "
                f"exceeds the aggregate limit of "
                f"{TRACECAT__MAX_AGGREGATE_UPLOAD_SIZE_BYTES / 1024 / 1024:.2f}MB "
                f"in {action_name}."
            )

        # Format for httpx multipart upload
        if parsed_file.content_type:
            processed_httpx_files[form_field_name] = (
                validated_file.sanitized_filename,
                validated_file.decoded_content,
                parsed_file.content_type,
            )
        else:
            processed_httpx_files[form_field_name] = (
                validated_file.sanitized_filename,
                validated_file.decoded_content,
            )

    return processed_httpx_files


@_register_udf(
    namespace="core",
    description="Perform a HTTP request to a given URL.",
    default_title="HTTP request",
    secrets_factory=_http_tls_secret_records,
)
async def http_request(
    url: Url,
    method: Method,
    headers: Headers = None,
    params: Params = None,
    payload: Payload = None,
    content: Content = None,
    form_data: FormData = None,
    files: Files = None,
    auth: Auth = None,
    timeout: Timeout = 10.0,
    follow_redirects: FollowRedirects = False,
    max_redirects: MaxRedirects = 20,
    ignore_status_codes: Annotated[
        list[int] | None,
        Doc(
            "If specified, these status codes will not be treated as errors. Defaults to None."
        ),
    ] = None,
    base64_encode_data: Annotated[
        bool,
        Doc(
            "Base64 encode the raw response body before returning. Use this for binary downloads to prevent corruption from text decoding."
        ),
    ] = False,
    verify_ssl: VerifySSL = True,
) -> HTTPResponse:
    """Perform a HTTP request to a given URL."""

    if content is not None and any(
        body is not None for body in (payload, form_data, files)
    ):
        raise ValueError(
            "Raw content cannot be combined with payload, form_data, or files."
        )

    # Unset optional params and headers must be omitted, not sent as empty values.
    # Bound to new names so the pruned header type narrows to dict[str, str].
    request_params = (
        {k: v for k, v in params.items() if v is not None} if params else None
    )
    request_headers = (
        {k: v for k, v in headers.items() if v is not None} if headers else None
    )

    ignore_status_codes = ignore_status_codes or []
    basic_auth = httpx.BasicAuth(**auth) if auth else None

    try:
        # Process and validate file uploads
        httpx_files_param = _process_file_uploads(files, action_name="http_request")
    except (ValueError, TypeError) as e:
        from tracecat_registry._internal.logger import (
            logger,
        )  # Lazy import: avoid logging overhead on success path

        logger.error(f"File processing error in http_request: {str(e)}")
        raise TracecatException(str(e)) from e

    client_cert_str = secrets.get_or_default("TLS_CERTIFICATE")
    client_key_str = secrets.get_or_default("TLS_PRIVATE_KEY")
    ca_cert_str = secrets.get_or_default("CA_CERTIFICATE")

    # Manage TLS certificates with proper cleanup
    with (
        TemporaryClientCertificate(
            client_cert_str=client_cert_str,
            client_key_str=client_key_str,
        ) as cert_for_httpx,
        TemporaryCACertificate(ca_cert_str) as ca_cert_path,
    ):
        verify = False if not verify_ssl else (ca_cert_path or True)
        try:
            async with httpx.AsyncClient(
                cert=cert_for_httpx,  # TLS cert configuration from context manager
                auth=basic_auth,
                timeout=httpx.Timeout(timeout),
                follow_redirects=follow_redirects,
                max_redirects=max_redirects,
                verify=verify,
            ) as client:
                response = await client.request(
                    method=method,
                    url=url,
                    headers=request_headers,
                    params=request_params,
                    content=content,
                    json=payload,
                    data=form_data,
                    files=httpx_files_param,
                )
            if (
                response.status_code >= 400
                and response.status_code not in ignore_status_codes
            ):
                response.raise_for_status()
        except httpx.HTTPStatusError as e:
            from tracecat_registry._internal.logger import (
                logger,
            )  # Lazy import: avoid logging overhead on success path

            error_message = _http_status_error_to_message(e)
            logger.error(
                f"HTTP request failed with status {e.response.status_code}: {error_message}"
            )
            raise TracecatException(error_message) from e
        except httpx.ReadTimeout as e:
            from tracecat_registry._internal.logger import (
                logger,
            )  # Lazy import: avoid logging overhead on success path

            logger.error(f"HTTP request timed out after {timeout} seconds.")
            raise e
        return httpx_to_response(
            response,
            base64_encode_data=base64_encode_data,
        )


class PredicateArgs(TypedDict):
    headers: dict[str, Any]
    data: Any
    status_code: int


@_register_udf(
    namespace="core",
    description="Perform a HTTP request to a given URL with polling.",
    default_title="HTTP poll",
    secrets_factory=_http_tls_secret_records,
)
async def http_poll(
    *,
    # Common
    url: Url,
    method: Method,
    headers: Headers = None,
    params: Params = None,
    payload: Payload = None,
    form_data: FormData = None,
    auth: Auth = None,
    timeout: Timeout = 10.0,
    follow_redirects: FollowRedirects = False,
    max_redirects: MaxRedirects = 20,
    verify_ssl: VerifySSL = True,
    # Polling
    poll_retry_codes: Annotated[
        int | list[int] | None,
        Doc(
            "Status codes on which the action will retry. Ignored if `poll_condition` is provided. If neither are specified, an error will be raised."
        ),
    ] = None,
    poll_interval: Annotated[
        float | None,
        Doc(
            "Interval in seconds between polling attempts. If not specified, defaults to polling with exponential wait."
        ),
    ] = None,
    poll_max_attempts: Annotated[
        int,
        Doc(
            "Maximum number of polling attempts. If set to 0, the action will poll indefinitely (until timeout)."
        ),
    ] = 10,
    poll_condition: Annotated[
        str | None,
        Doc(
            "Python lambda function when evaluated to True, stops polling. The function receives a dict with `headers`, `data`, and `status_code` fields."
        ),
    ] = None,
) -> HTTPResponse:
    """Perform a HTTP request to a given URL with optional polling."""

    # Unset optional params and headers must be omitted, not sent as empty values.
    # Bound to new names so the pruned header type narrows to dict[str, str].
    request_params = (
        {k: v for k, v in params.items() if v is not None} if params else None
    )
    request_headers = (
        {k: v for k, v in headers.items() if v is not None} if headers else None
    )

    basic_auth = httpx.BasicAuth(**auth) if auth else None

    retry_codes = poll_retry_codes
    if isinstance(retry_codes, int):
        retry_codes = [retry_codes]

    from tenacity import (  # Lazy import: only needed by http_poll, not http_request
        retry,
        retry_if_result,
        stop_after_attempt,
        stop_never,
        wait_exponential,
        wait_fixed,
    )

    if poll_condition:
        from tracecat_registry._internal.safe_lambda import (  # Lazy import: only needed when poll_condition is set
            build_safe_lambda,
        )

        predicate = build_safe_lambda(poll_condition)
    else:
        predicate = None

    if not poll_condition and not retry_codes:
        raise ValueError(
            "At least one of poll_condition or poll_retry_codes must be specified"
        )

    # Retry based on HTTP status codes
    def retry_status_code(response: httpx.Response) -> bool:
        if not retry_codes:
            return False
        return response.status_code in retry_codes

    # Retry based on custom lambda condition
    def user_defined_predicate(response: httpx.Response) -> bool:
        if not predicate:
            return False
        data = _try_parse_response_data(response)
        args = PredicateArgs(
            headers=dict(response.headers.items()),
            data=data,
            status_code=response.status_code,
        )
        # Invert the result: retry when condition is NOT met (poll until condition is true)
        return not predicate(args)

    # Use poll_condition if defined, otherwise use retry_codes
    if poll_condition:
        retry_condition = retry_if_result(user_defined_predicate)
    else:
        retry_condition = retry_if_result(retry_status_code)

    @retry(
        stop=stop_after_attempt(poll_max_attempts)
        if poll_max_attempts > 0
        else stop_never,
        wait=wait_fixed(poll_interval)
        if poll_interval is not None
        else wait_exponential(
            multiplier=2,
            min=1,
            max=60,
        ),
        retry=retry_condition,
        reraise=True,
    )
    async def call() -> httpx.Response:
        client_cert_str = secrets.get_or_default("TLS_CERTIFICATE")
        client_key_str = secrets.get_or_default("TLS_PRIVATE_KEY")
        ca_cert_str = secrets.get_or_default("CA_CERTIFICATE")

        # TLS certificate management for each polling attempt
        with (
            TemporaryClientCertificate(
                client_cert_str=client_cert_str,
                client_key_str=client_key_str,
            ) as cert_for_httpx,
            TemporaryCACertificate(ca_cert_str) as ca_cert_path,
        ):
            verify = False if not verify_ssl else (ca_cert_path or True)
            try:
                async with httpx.AsyncClient(
                    cert=cert_for_httpx,  # TLS cert configuration from context manager
                    auth=basic_auth,
                    timeout=httpx.Timeout(timeout),
                    follow_redirects=follow_redirects,
                    max_redirects=max_redirects,
                    verify=verify,
                ) as client:
                    response = await client.request(
                        method=method,
                        url=url,
                        headers=request_headers,
                        params=request_params,
                        json=payload,
                        data=form_data,
                    )
                return response
            except httpx.ReadTimeout as e:
                from tracecat_registry._internal.logger import (
                    logger,
                )  # Lazy import: avoid logging overhead on success path

                logger.error(f"HTTP request timed out after {timeout} seconds.")
                raise e

    result = await call()
    return httpx_to_response(result)


@registry.register(
    namespace="core",
    description="Paginate through a HTTP response",
    default_title="HTTP paginate",
)
async def http_paginate(
    *,
    # Common
    url: Url,
    method: Method,
    headers: Headers = None,
    params: Params = None,
    payload: Payload = None,
    form_data: FormData = None,
    auth: Auth = None,
    timeout: Timeout = 10.0,
    follow_redirects: FollowRedirects = False,
    max_redirects: MaxRedirects = 20,
    verify_ssl: VerifySSL = True,
    # Pagination
    stop_condition: Annotated[
        str,
        Doc(
            "Python lambda function that determines when pagination should STOP. The function receives a dict with `headers`, `data`, and `status_code` fields."
        ),
    ],
    next_request: Annotated[
        str,
        Doc(
            "Python lambda function that returns the next request as a JSON of `url`, `method`, `headers`, `params`, `payload`, `form_data` to paginate to. The function receives a dict with `headers`, `data`, and `status_code` fields."
        ),
    ],
    items_jsonpath: Annotated[
        str | None,
        Doc("JSONPath expression that evaluates to the items to paginate through."),
    ] = None,
    limit: Annotated[
        int,
        Doc("Maximum number of items to paginate through. Defaults to 1000."),
    ] = 1000,
) -> list[Any]:
    """Paginate through a HTTP response.

    Returns a list of items when `items_jsonpath` is provided (flattened across pages),
    respecting the `limit` as item-level count. When `items_jsonpath` is None,
    returns a list of `HTTPResponse` objects (one per page), and `limit` applies per-page.
    """

    from tracecat_registry._internal.safe_lambda import (  # Lazy import: only needed by http_paginate
        build_safe_lambda,
    )

    stop_condition_fn = build_safe_lambda(stop_condition)
    next_request_fn = build_safe_lambda(next_request)
    results: list[Any] = []
    # Short-circuit when no items are requested
    if limit == 0:
        return results
    while len(results) < limit:
        response = await http_request(
            url=url,
            method=method,
            headers=headers,
            params=params,
            payload=payload,
            form_data=form_data,
            files=None,
            auth=auth,
            timeout=timeout,
            follow_redirects=follow_redirects,
            max_redirects=max_redirects,
            verify_ssl=verify_ssl,
        )
        if items_jsonpath is not None:
            data = response["data"]
            # Apply jsonpath to either dict or list root. If not a dict/list, this will raise
            # a TracecatExpressionError, surfacing misuse clearly to users.
            if isinstance(data, dict):
                from tracecat_registry._internal.jsonpath import (  # Lazy import: only needed by http_paginate
                    eval_jsonpath,
                )

                items_value = eval_jsonpath(items_jsonpath, data)
            else:
                items_value = data

            # Normalize the jsonpath result to a list of items
            if items_value is None:
                page_items: list[Any] = []
            elif isinstance(items_value, list):
                page_items = items_value
            else:
                page_items = [items_value]

            # Enforce item-level limit by extending up to remaining slots
            remaining = max(0, limit - len(results))
            if remaining > 0:
                results.extend(page_items[:remaining])
        else:
            # When no items_jsonpath is provided, append the full page response
            results.append(response)

        # Stop if reached limit or stop condition met
        if len(results) >= limit or stop_condition_fn(response):
            break
        request = next_request_fn(response)
        url = request.get("url", url)
        method = request.get("method", method)
        headers = request.get("headers", headers)
        params = request.get("params", params)
        payload = request.get("payload", payload)
        form_data = request.get("form_data", form_data)

    return results
