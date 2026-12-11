"""Map saved view errors to HTTP responses."""

from fastapi import HTTPException, status

from tracecat.exceptions import TracecatNotFoundError, TracecatValidationError

VIEW_REQUEST_ERRORS = (TracecatValidationError, TracecatNotFoundError)
"""Errors a view route turns into a 4xx response.

Authorization errors are left to the app's handler, which returns a fixed 403.
"""


def view_http_error(exc: Exception) -> HTTPException:
    """Return a 404 for a missing or hidden view, and a 400 otherwise."""
    if isinstance(exc, TracecatNotFoundError):
        return HTTPException(status.HTTP_404_NOT_FOUND, detail=str(exc))
    return HTTPException(status.HTTP_400_BAD_REQUEST, detail=str(exc))
