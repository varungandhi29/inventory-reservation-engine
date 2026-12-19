"""Domain models and enumerations for inventory and reservations."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum

from .i18n import Localizer, get_default_localizer


class ReservationStatus(str, Enum):
    """Lifecycle states for an inventory reservation."""

    ACTIVE = "ACTIVE"
    CONFIRMED = "CONFIRMED"
    RELEASED = "RELEASED"
    EXPIRED = "EXPIRED"

    @property
    def message_key(self) -> str:
        return f"status.{self.value.lower()}"

    def label(self, locale: str | None = None, localizer: Localizer | None = None) -> str:
        loc = localizer or get_default_localizer()
        return loc.translate(self.message_key, locale=locale)


class InventoryEventType(str, Enum):
    """Immutable audit ledger event kinds."""

    RESTOCK = "RESTOCK"
    RESERVE = "RESERVE"
    CONFIRM = "CONFIRM"
    RELEASE = "RELEASE"
    EXPIRE = "EXPIRE"

    @property
    def message_key(self) -> str:
        return f"event.{self.value.lower()}"

    def label(self, locale: str | None = None, localizer: Localizer | None = None) -> str:
        loc = localizer or get_default_localizer()
        return loc.translate(self.message_key, locale=locale)


@dataclass(frozen=True)
class ReservationItemRequest:
    """Requested line item inside a reservation call."""

    sku: str
    quantity: int


@dataclass(frozen=True)
class ReservationItem:
    """Persisted reservation line item."""

    sku: str
    quantity: int


@dataclass(frozen=True)
class SkuStock:
    """Snapshot of inventory quantities and optimistic version for a single SKU."""

    sku: str
    name_key: str
    size: str
    color_key: str
    available_qty: int
    reserved_qty: int
    committed_qty: int
    version: int
    updated_at: datetime

    @property
    def total_qty(self) -> int:
        return self.available_qty + self.reserved_qty + self.committed_qty

    def to_localized_dict(self, locale: str | None = None, localizer: Localizer | None = None) -> dict[str, object]:
        loc = localizer or get_default_localizer()
        resolved = loc.negotiate_locale(locale)
        return {
            "sku": self.sku,
            "name_key": self.name_key,
            "name": loc.translate(self.name_key, locale=resolved),
            "size": self.size,
            "color_key": self.color_key,
            "color": loc.translate(self.color_key, locale=resolved),
            "available_qty": self.available_qty,
            "reserved_qty": self.reserved_qty,
            "committed_qty": self.committed_qty,
            "total_qty": self.total_qty,
            "version": self.version,
            "updated_at": self.updated_at.isoformat(),
        }


@dataclass(frozen=True)
class Reservation:
    """Persisted reservation header with its normalized line items."""

    reservation_id: str
    order_id: str
    idempotency_key: str
    status: ReservationStatus
    locale: str
    expires_at: datetime
    version: int
    created_at: datetime
    updated_at: datetime
    resolved_at: datetime | None
    items: tuple[ReservationItem, ...]

    def to_localized_dict(self, locale: str | None = None, localizer: Localizer | None = None) -> dict[str, object]:
        loc = localizer or get_default_localizer()
        resolved = loc.negotiate_locale(locale or self.locale)
        return {
            "reservation_id": self.reservation_id,
            "order_id": self.order_id,
            "idempotency_key": self.idempotency_key,
            "status": self.status.value,
            "status_key": self.status.message_key,
            "status_label": self.status.label(resolved, loc),
            "locale": self.locale,
            "expires_at": self.expires_at.isoformat(),
            "version": self.version,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
            "resolved_at": self.resolved_at.isoformat() if self.resolved_at else None,
            "items": [{"sku": item.sku, "quantity": item.quantity} for item in self.items],
        }


@dataclass(frozen=True)
class InventoryEvent:
    """Audit record documenting every inventory state transition."""

    event_id: int
    sku: str
    reservation_id: str | None
    event_type: InventoryEventType
    delta_available: int
    delta_reserved: int
    delta_committed: int
    version_after: int
    actor: str
    created_at: datetime


@dataclass(frozen=True)
class SweepResult:
    """Metrics emitted by a single expiry sweeper pass."""

    scanned: int
    expired: int
    skipped: int
    errors: int
    duration_ms: float
