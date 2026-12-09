import base64
import io
import subprocess
import sys
import zipfile

import pytest

from tracecat.storage.exceptions import (
    FileExtensionError,
    FileMimeTypeError,
    FileNameError,
    FileSizeError,
)
from tracecat.storage.validation import FileSecurityValidator, _get_magic_matcher


@pytest.fixture()
def validator_basic() -> FileSecurityValidator:
    return FileSecurityValidator(
        max_file_size=1024 * 1024,  # 1 MB
        max_filename_length=128,
        allowed_extensions={".pdf", ".zip", ".txt"},  # ty: ignore[invalid-argument-type]
        allowed_mime_types={"application/pdf", "application/zip", "text/plain"},  # ty: ignore[invalid-argument-type]
    )


def pdf_bytes() -> bytes:
    # Minimal PDF header and trailer for magic detection
    return b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n"


def zip_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("a.txt", "hello")
    return buf.getvalue()


@pytest.mark.parametrize(
    "filename",
    [
        "../evil.txt",
        "..\\evil.txt",
        "a/b.txt",
        "a\\b.txt",
        "",
        " ",
        "bad\x00name.txt",
        ".",
        "..",
    ],
)
def test_invalid_raw_filenames_rejected(
    validator_basic: FileSecurityValidator, filename: str
) -> None:
    with pytest.raises(FileNameError):
        validator_basic.validate_file(
            content=pdf_bytes(), filename=filename, declared_mime_type="application/pdf"
        )


def test_empty_content_rejected(validator_basic: FileSecurityValidator) -> None:
    with pytest.raises(FileSizeError):
        validator_basic.validate_file(
            content=b"", filename="file.pdf", declared_mime_type="application/pdf"
        )


def test_extension_not_allowed_raises(validator_basic: FileSecurityValidator) -> None:
    # Only ".txt", ".pdf", ".zip" are allowed; using .exe should fail on extension
    with pytest.raises(FileExtensionError):
        validator_basic.validate_file(
            content=pdf_bytes(),
            filename="sample.exe",
            declared_mime_type="application/pdf",
        )


def test_declared_mime_normalization_allows_params(
    validator_basic: FileSecurityValidator,
) -> None:
    # Declared MIME with parameters should be normalized and accepted
    validation_result = validator_basic.validate_file(
        content=pdf_bytes(),
        filename="doc.pdf",
        declared_mime_type="application/pdf; charset=UTF-8",
    )
    assert validation_result.content_type == "application/pdf"


def test_mime_mismatch_reports_declared_and_detected_types(
    validator_basic: FileSecurityValidator,
) -> None:
    # Content is PDF but declared is text/plain (both allowed in allowlist)
    with pytest.raises(FileMimeTypeError) as exc:
        validator_basic.validate_file(
            content=pdf_bytes(),
            filename="doc.pdf",
            declared_mime_type="text/plain",
        )
    assert str(exc.value) == (
        "File content does not match declared MIME type text/plain "
        "(detected: application/pdf)"
    )
    assert exc.value.mime_type == "text/plain"
    assert exc.value.detected_types == ["application/pdf"]


def test_base64_encoded_zip_reports_detected_type(
    validator_basic: FileSecurityValidator,
) -> None:
    # A zip that was base64-encoded twice decodes to base64 text, not zip bytes
    with pytest.raises(FileMimeTypeError) as exc:
        validator_basic.validate_file(
            content=base64.b64encode(zip_bytes()),
            filename="archive.zip",
            declared_mime_type="application/zip",
        )
    assert str(exc.value) == (
        "File content does not match declared MIME type application/zip "
        "(detected: text/plain)"
    )
    assert exc.value.mime_type == "application/zip"
    assert exc.value.detected_types == ["text/plain"]


def test_zip_upload_passes(validator_basic: FileSecurityValidator) -> None:
    validation_result = validator_basic.validate_file(
        content=zip_bytes(),
        filename="archive.zip",
        declared_mime_type="application/zip",
    )
    assert validation_result.content_type == "application/zip"


@pytest.mark.parametrize(
    "filename",
    [
        "My Report (final) ..v1 .pdf",
        ".hidden.name..pdf",
        "weird_chars_#@!$%^&().pdf",
        " spaced name .pdf ",
    ],
)
def test_sanitized_filenames_validate(
    validator_basic: FileSecurityValidator, filename: str
) -> None:
    validation_result = validator_basic.validate_file(
        content=pdf_bytes(),
        filename=filename,
        declared_mime_type="application/pdf",
    )
    assert validation_result.filename == filename


def office_bytes() -> bytes:
    # Office Open XML formats are ZIP containers; minimal header is fine for extension checks
    return b"PK\x03\x04" + b"0" * 128


@pytest.mark.parametrize(
    "filename,declared",
    [
        (
            "doc.docx",
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ),
        (
            "sheet.xlsx",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ),
        (
            "slides.pptx",
            "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        ),
    ],
)
def test_office_docs_rejected_by_extension(
    validator_basic: FileSecurityValidator, filename: str, declared: str
) -> None:
    # Only .pdf, .zip, .txt are allowed; Office docs should fail on extension.
    with pytest.raises(FileExtensionError):
        validator_basic.validate_file(
            content=office_bytes(), filename=filename, declared_mime_type=declared
        )


@pytest.mark.parametrize(
    "filename,declared",
    [
        (
            "macro.docm",
            "application/vnd.ms-word.document.macroEnabled.12",
        ),
        (
            "macro.xlsm",
            "application/vnd.ms-excel.sheet.macroEnabled.12",
        ),
        (
            "macro.pptm",
            "application/vnd.ms-powerpoint.presentation.macroEnabled.12",
        ),
    ],
)
def test_macro_enabled_office_docs_rejected_by_extension(
    validator_basic: FileSecurityValidator, filename: str, declared: str
) -> None:
    # Macro-enabled Office docs should be rejected by extension under the basic allowlist.
    with pytest.raises(FileExtensionError):
        validator_basic.validate_file(
            content=office_bytes(), filename=filename, declared_mime_type=declared
        )


def test_vbscript_rejected_by_extension(
    validator_basic: FileSecurityValidator,
) -> None:
    # VBScript should be rejected by extension under the basic allowlist.
    with pytest.raises(FileExtensionError):
        validator_basic.validate_file(
            content=b'WScript.Echo "hello"',
            filename="script.vbs",
            declared_mime_type="application/vbscript",
        )


def test_import_validation_defers_polyfile_and_fickling() -> None:
    """Importing validation and rejecting non-magic failures does not load polyfile."""
    script = """
import sys
from tracecat.storage.validation import FileSecurityValidator

assert not any(
    m == "polyfile" or m.startswith("polyfile.") or m == "fickling" or m.startswith("fickling.")
    for m in sys.modules
), "polyfile/fickling loaded at import time"

validator = FileSecurityValidator(
    allowed_extensions=[".pdf"],
    allowed_mime_types=["application/pdf"],
    validate_magic_number=False,
)
res = validator.validate_file(b"%PDF-1.4\\n", "doc.pdf", "application/pdf")
assert res.content_type == "application/pdf"
assert not any(
    m == "polyfile" or m.startswith("polyfile.") or m == "fickling" or m.startswith("fickling.")
    for m in sys.modules
), "polyfile/fickling loaded when validate_magic_number=False"
"""
    subprocess.run([sys.executable, "-c", script], check=True)


def test_magic_matcher_is_cached_singleton() -> None:
    """Repeated lazy lookups reuse the same cached MagicMatcher instance."""
    first = _get_magic_matcher()
    second = _get_magic_matcher()
    assert first is second


def test_magic_matcher_setup_failure_propagates_instead_of_mismatch_error(
    validator_basic: FileSecurityValidator,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Import or setup errors in polyfile must surface as server errors, not FileContentMismatchError."""

    def _broken_matcher() -> object:
        raise ImportError("synthetic polyfile load failure")

    monkeypatch.setattr(
        "tracecat.storage.validation._get_magic_matcher", _broken_matcher
    )

    with pytest.raises(ImportError, match="synthetic polyfile load failure"):
        validator_basic.validate_file(
            content=pdf_bytes(),
            filename="doc.pdf",
            declared_mime_type="application/pdf",
        )
