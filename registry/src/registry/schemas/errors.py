"""
Common error response schemas for API endpoints.

This module provides standardized error response models that can be reused
across all API endpoints to ensure consistent error handling.
"""

from typing import Any

from fastapi import HTTPException
from fastapi import status as http_status
from pydantic import BaseModel, Field
from pymongo.errors import PyMongoError

from registry_pkgs.core.exceptions import (
    ConcurrentModificationException,
    CredentialReentryRequiredException,
    EndpointChangeForbiddenException,
    FederatedResourceReadOnlyException,
)

from ..utils.schema_converter import to_camel_case

TRANSIENT_TRANSACTION_ERROR_LABEL = "TransientTransactionError"
CONCURRENT_MODIFICATION_MESSAGE = "The resource was modified concurrently; reload and retry"

# Conservative client backoff for the embedding-reindex maintenance gate. The
# server-side poll interval is 1s, but clients should not hammer the endpoint.
REINDEX_RETRY_AFTER_SECONDS = "30"


class APIErrorDetail(BaseModel):
    """
    Structured error detail with error code and message.

    Example:
        {
            "error": "authentication_required",
            "message": "Not authenticated"
        }
    """

    error: str = Field(
        ...,
        description="Machine-readable error code",
        examples=["authentication_required", "invalid_request", "service_unavailable"],
    )
    message: str = Field(
        ...,
        description="Human-readable error message with all details",
        examples=[
            "Not authenticated",
            "Invalid request: query parameter must be between 1 and 512 characters",
            "Service unavailable: FAISS search engine is temporarily offline",
        ],
    )


class APIErrorResponse(BaseModel):
    """
    Standard error response wrapper.

    This model wraps the APIErrorDetail to match FastAPI's HTTPException format.

    Example:
        {
            "detail": {
                "error": "authentication_required",
                "message": "Not authenticated"
            }
        }
    """

    detail: APIErrorDetail = Field(..., description="Error details including error code and message")


# Common error codes constants for consistency
class ErrorCode:
    """Common error codes used across the application."""

    # Authentication & Authorization (4xx)
    AUTHENTICATION_REQUIRED = "authentication_required"
    INVALID_CREDENTIALS = "invalid_credentials"
    INSUFFICIENT_PERMISSIONS = "insufficient_permissions"
    TOKEN_EXPIRED = "token_expired"
    TOKEN_INVALID = "token_invalid"

    # Request Validation (4xx)
    INVALID_REQUEST = "invalid_request"
    INVALID_PARAMETER = "invalid_parameter"
    MISSING_PARAMETER = "missing_parameter"
    DUPLICATE_ENTRY = "duplicate_entry"
    RESOURCE_NOT_FOUND = "resource_not_found"

    # Server Errors (5xx)
    SERVICE_UNAVAILABLE = "service_unavailable"
    INTERNAL_ERROR = "internal_error"
    DATABASE_ERROR = "database_error"
    EXTERNAL_SERVICE_ERROR = "external_service_error"
    NOT_IMPLEMENTED = "not_implemented"

    # MCP Specific
    HEALTH_CHECK_FAILED = "health_check_failed"
    TOOL_RETRIEVAL_FAILED = "tool_retrieval_failed"
    SERVER_CONNECTION_FAILED = "server_connection_failed"
    OAUTH_ERROR = "oauth_error"
    OAUTH_REQUIRED = "oauth_required"
    CREDENTIAL_REENTRY_REQUIRED = "credential_reentry_required"

    FEDERATED_RESOURCE_READ_ONLY = "federated_resource_read_only"
    CONCURRENT_MODIFICATION = "concurrent_modification"
    CONFLICT = "conflict"
    NOT_FOUND = "not_found"
    RATE_LIMITED = "rate_limited"


def create_error_detail(error_code: str, message: str) -> dict[str, Any]:
    """
    Helper function to create a structured error detail dictionary.

    This is useful when raising HTTPException with structured error details.

    Args:
        error_code: Machine-readable error code
        message: Human-readable error message (include all details here)

    Returns:
        Dictionary containing error and message

    Example:
        raise HTTPException(
            status_code=401,
            detail=create_error_detail(
                ErrorCode.AUTHENTICATION_REQUIRED,
                "Not authenticated"
            )
        )

        raise HTTPException(
            status_code=400,
            detail=create_error_detail(
                ErrorCode.INVALID_PARAMETER,
                "Invalid URL format: URL must start with http:// or https://, got 'ftp://example.com'"
            )
        )
    """
    return {"error": error_code, "message": message}


def federated_resource_read_only_error(exc: FederatedResourceReadOnlyException) -> HTTPException:
    return HTTPException(
        status_code=http_status.HTTP_409_CONFLICT,
        detail=create_error_detail(ErrorCode.FEDERATED_RESOURCE_READ_ONLY, str(exc)),
    )


def concurrent_modification_error(exc: ConcurrentModificationException) -> HTTPException:
    """Build the 409 returned when a guarded write lost a race (the resource changed or was deleted)."""
    return HTTPException(
        status_code=http_status.HTTP_409_CONFLICT,
        detail=create_error_detail(ErrorCode.CONCURRENT_MODIFICATION, str(exc)),
    )


def endpoint_change_forbidden_error(exc: EndpointChangeForbiddenException) -> HTTPException:
    """Build the 403 returned when a non-owner tries to change a server's URL or OAuth endpoints."""
    detail = create_error_detail(ErrorCode.INSUFFICIENT_PERMISSIONS, str(exc))
    # exc.fields holds stored snake_case paths; report them by their camelCase API names.
    detail["fields"] = [".".join(to_camel_case(part) for part in path.split(".")) for path in exc.fields]
    return HTTPException(status_code=http_status.HTTP_403_FORBIDDEN, detail=detail)


def credential_reentry_required_error(exc: CredentialReentryRequiredException) -> HTTPException:
    """Build the 400 returned when an endpoint change would carry a stored secret over."""
    detail = create_error_detail(ErrorCode.CREDENTIAL_REENTRY_REQUIRED, str(exc))
    detail["fields"] = exc.fields
    return HTTPException(status_code=http_status.HTTP_400_BAD_REQUEST, detail=detail)


def is_transient_transaction_error(exc: BaseException) -> bool:
    """Whether ``exc`` is a pymongo error labelled ``TransientTransactionError`` (e.g. a write conflict).

    pymongo has no exception class for it; it is an error label. Routes that open a transaction with
    ``start_transaction()`` map it to ``concurrent_modification_error(ConcurrentModificationException(
    CONCURRENT_MODIFICATION_MESSAGE))``. ``with_transaction()`` already retries these errors itself.
    """
    return isinstance(exc, PyMongoError) and exc.has_error_label(TRANSIENT_TRANSACTION_ERROR_LABEL)


def reindex_in_progress_error() -> HTTPException:
    """Build the standard 503 raised while an embedding-model reindex is in progress."""
    return HTTPException(
        status_code=http_status.HTTP_503_SERVICE_UNAVAILABLE,
        detail={
            "error": "reindex_in_progress",
            "message": "Registry is updating its embedding model. Please try again shortly.",
        },
        headers={"Retry-After": REINDEX_RETRY_AFTER_SECONDS},
    )
