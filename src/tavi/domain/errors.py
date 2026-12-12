from __future__ import annotations

from typing import Any


class TaviError(Exception):
    """Base domain error with stable machine-readable error code and HTTP status."""

    status_code: int = 400
    error_code: str = "tavi_error"

    def __init__(
        self,
        message: str,
        *,
        error_code: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        if error_code is not None:
            self.error_code = error_code
        self.details: dict[str, Any] = details or {}


class ValidationError(TaviError):
    status_code = 422
    error_code = "validation_error"


class UnauthorizedError(TaviError):
    status_code = 401
    error_code = "unauthorized"


class ForbiddenError(TaviError):
    status_code = 403
    error_code = "forbidden"


class NotFoundError(TaviError):
    status_code = 404
    error_code = "not_found"


class IdempotencyConflictError(TaviError):
    status_code = 409
    error_code = "idempotency_conflict"


class ConflictError(TaviError):
    status_code = 409
    error_code = "conflict"


class VersionConflictError(TaviError):
    status_code = 412
    error_code = "version_conflict"

    def __init__(
        self,
        message: str,
        *,
        current_revision: int,
        current_state: dict[str, Any],
        preserved_proposal: dict[str, Any],
    ) -> None:
        super().__init__(
            message,
            details={
                "current_revision": current_revision,
                "current_state": current_state,
                "preserved_proposal": preserved_proposal,
            },
        )
        self.current_revision = current_revision
        self.current_state = current_state
        self.preserved_proposal = preserved_proposal


class AccountInactiveError(TaviError):
    status_code = 409
    error_code = "bank_account_inactive"


class UncertainIssuanceError(TaviError):
    status_code = 409
    error_code = "uncertain_issuance_pending"


class TransientProviderError(TaviError):
    status_code = 503
    error_code = "transient_provider_error"
