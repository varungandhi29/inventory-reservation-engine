"""Domain exceptions carrying i18n message keys rather than hard-coded prose."""

from __future__ import annotations

from typing import Any, Mapping

from .i18n import Localizer, get_default_localizer


class ReservationEngineError(Exception):
    """Base error whose user-facing message is always resolved via the i18n catalog."""

    message_key: str = "error.internal_error"
    http_status: int = 500
    error_code: str = "INTERNAL_ERROR"

    def __init__(self, params: Mapping[str, Any] | None = None) -> None:
        self.params: dict[str, Any] = dict(params or {})
        super().__init__(self.message_key)

    def localize(self, locale: str | None = None, localizer: Localizer | None = None) -> str:
        loc = localizer or get_default_localizer()
        return loc.translate(self.message_key, locale=locale, params=self.params)

    def to_payload(self, locale: str | None = None, localizer: Localizer | None = None) -> dict[str, Any]:
        loc = localizer or get_default_localizer()
        resolved_locale = loc.negotiate_locale(locale)
        return {
            "error": {
                "code": self.error_code,
                "message_key": self.message_key,
                "message": self.localize(resolved_locale, loc),
                "locale": resolved_locale,
                "params": self.params,
            }
        }


class ValidationError(ReservationEngineError):
    message_key = "error.validation_failed"
    http_status = 422
    error_code = "VALIDATION_FAILED"

    def __init__(self, field: str, reason_key: str, **extra: Any) -> None:
        super().__init__({"field": field, "reason_key": reason_key, **extra})


class SkuNotFoundError(ReservationEngineError):
    message_key = "error.sku_not_found"
    http_status = 404
    error_code = "SKU_NOT_FOUND"

    def __init__(self, sku: str) -> None:
        super().__init__({"sku": sku})


class SkuAlreadyExistsError(ReservationEngineError):
    message_key = "error.sku_already_exists"
    http_status = 409
    error_code = "SKU_ALREADY_EXISTS"

    def __init__(self, sku: str) -> None:
        super().__init__({"sku": sku})


class ReservationNotFoundError(ReservationEngineError):
    message_key = "error.reservation_not_found"
    http_status = 404
    error_code = "RESERVATION_NOT_FOUND"

    def __init__(self, reservation_id: str) -> None:
        super().__init__({"reservation_id": reservation_id})


class InsufficientStockError(ReservationEngineError):
    message_key = "error.insufficient_stock"
    http_status = 409
    error_code = "INSUFFICIENT_STOCK"

    def __init__(self, sku: str, requested: int, available: int) -> None:
        super().__init__({"sku": sku, "requested": requested, "available": available})


class ReservationNotActiveError(ReservationEngineError):
    message_key = "error.reservation_not_active"
    http_status = 409
    error_code = "RESERVATION_NOT_ACTIVE"

    def __init__(self, reservation_id: str, current_status: str, target_status: str) -> None:
        super().__init__(
            {
                "reservation_id": reservation_id,
                "current_status": current_status,
                "target_status": target_status,
            }
        )


class ReservationExpiredError(ReservationEngineError):
    message_key = "error.reservation_expired"
    http_status = 409
    error_code = "RESERVATION_EXPIRED"

    def __init__(self, reservation_id: str, expires_at: str) -> None:
        super().__init__({"reservation_id": reservation_id, "expires_at": expires_at})


class IdempotencyConflictError(ReservationEngineError):
    message_key = "error.idempotency_conflict"
    http_status = 409
    error_code = "IDEMPOTENCY_CONFLICT"

    def __init__(self, idempotency_key: str) -> None:
        super().__init__({"idempotency_key": idempotency_key})


class ConcurrencyConflictError(ReservationEngineError):
    message_key = "error.concurrency_conflict"
    http_status = 409
    error_code = "CONCURRENCY_CONFLICT"

    def __init__(self, sku: str) -> None:
        super().__init__({"sku": sku})


class DatabaseError(ReservationEngineError):
    message_key = "error.database_error"
    http_status = 500
    error_code = "DATABASE_ERROR"

    def __init__(self) -> None:
        super().__init__({})
