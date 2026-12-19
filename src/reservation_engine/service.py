"""Core concurrency-safe inventory reservation service."""

from __future__ import annotations

import random
import re
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import timedelta
from typing import Callable, Iterator, Sequence, TypeVar

from .clock import Clock, SystemClock, format_iso_utc
from .config import EngineConfig
from .db import create_connection, initialize_schema
from .exceptions import (
    ConcurrencyConflictError,
    DatabaseError,
    IdempotencyConflictError,
    InsufficientStockError,
    ReservationExpiredError,
    ReservationNotActiveError,
    ReservationNotFoundError,
    SkuAlreadyExistsError,
    SkuNotFoundError,
    ValidationError,
)
from .i18n import Localizer, get_default_localizer
from .models import (
    InventoryEvent,
    InventoryEventType,
    Reservation,
    ReservationItem,
    ReservationItemRequest,
    ReservationStatus,
    SkuStock,
)
from .repository import InventoryRepository

T = TypeVar("T")
_SKU_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def _is_busy_error(exc: sqlite3.OperationalError) -> bool:
    message = str(exc).lower()
    return "locked" in message or "busy" in message


class InventoryReservationService:
    """Thread-safe service managing SKU stock, reservations, confirmations, and expiry."""

    def __init__(
        self,
        config: EngineConfig | None = None,
        *,
        clock: Clock | None = None,
        localizer: Localizer | None = None,
    ) -> None:
        self.config = config or EngineConfig()
        self.clock: Clock = clock or SystemClock()
        self.localizer: Localizer = localizer or get_default_localizer()
        self._repo = InventoryRepository()
        self._is_memory = self.config.db_path == ":memory:"
        self._mem_lock = threading.RLock()
        self._mem_conn: sqlite3.Connection | None = None

        if self._is_memory:
            self._mem_conn = create_connection(self.config)
            from .db import SCHEMA_SQL

            self._mem_conn.executescript(SCHEMA_SQL)
        else:
            initialize_schema(self.config)

    def close(self) -> None:
        """Close the in-memory connection if one is held open."""
        if self._mem_conn is not None:
            with self._mem_lock:
                self._mem_conn.close()
                self._mem_conn = None

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        if self._is_memory:
            with self._mem_lock:
                assert self._mem_conn is not None
                yield self._mem_conn
            return

        conn = create_connection(self.config)
        try:
            yield conn
        finally:
            conn.close()

    def _run_write_tx(
        self,
        operation: Callable[[sqlite3.Connection], T],
        *,
        conflict_sku: str = "*",
    ) -> T:
        """Execute a write transaction with BEGIN IMMEDIATE and retry on transient contention."""
        attempts = max(1, self.config.max_retries)
        for attempt in range(attempts):
            try:
                with self._connection() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    try:
                        result = operation(conn)
                        conn.execute("COMMIT")
                        return result
                    except BaseException:
                        if conn.in_transaction:
                            conn.execute("ROLLBACK")
                        raise
            except (ConcurrencyConflictError, sqlite3.OperationalError) as exc:
                if isinstance(exc, sqlite3.OperationalError) and not _is_busy_error(exc):
                    raise DatabaseError() from exc
                if attempt + 1 >= attempts:
                    if isinstance(exc, ConcurrencyConflictError):
                        raise
                    raise ConcurrencyConflictError(conflict_sku) from exc
                delay = min(
                    self.config.retry_max_delay_seconds,
                    self.config.retry_base_delay_seconds * (2 ** attempt),
                )
                time.sleep(delay + random.uniform(0.0, delay * 0.5))
        raise ConcurrencyConflictError(conflict_sku)

    def _validate_sku_code(self, sku: str) -> str:
        cleaned = sku.strip()
        if not cleaned:
            raise ValidationError("sku", "error.reason.empty")
        if not _SKU_RE.match(cleaned):
            raise ValidationError("sku", "error.reason.invalid_sku_format")
        return cleaned

    def _validate_non_empty(self, value: str, field: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValidationError(field, "error.reason.empty")
        return cleaned

    def _normalize_items(self, items: Sequence[ReservationItemRequest]) -> list[ReservationItem]:
        if not items:
            raise ValidationError("items", "error.reason.empty_items")

        merged: dict[str, int] = {}
        for item in items:
            sku = self._validate_sku_code(item.sku)
            if not isinstance(item.quantity, int) or isinstance(item.quantity, bool) or item.quantity <= 0:
                raise ValidationError("quantity", "error.reason.must_be_positive")
            merged[sku] = merged.get(sku, 0) + item.quantity

        # Canonical lexicographical ordering prevents lock-order deadlocks on multi-item carts.
        return [ReservationItem(sku=sku, quantity=merged[sku]) for sku in sorted(merged.keys())]

    def _resolve_ttl(self, ttl_seconds: int | None) -> int:
        ttl = self.config.default_ttl_seconds if ttl_seconds is None else ttl_seconds
        if not isinstance(ttl, int) or isinstance(ttl, bool) or ttl <= 0:
            raise ValidationError("ttl_seconds", "error.reason.must_be_positive")
        if ttl > self.config.max_ttl_seconds:
            raise ValidationError("ttl_seconds", "error.reason.exceeds_max_ttl")
        return ttl

    def register_sku(
        self,
        *,
        sku: str,
        name_key: str,
        size: str,
        color_key: str,
        initial_qty: int = 0,
        actor: str = "system",
    ) -> SkuStock:
        """Create a new SKU record with non-negative initial stock."""
        clean_sku = self._validate_sku_code(sku)
        clean_name_key = self._validate_non_empty(name_key, "name_key")
        clean_size = self._validate_non_empty(size, "size")
        clean_color_key = self._validate_non_empty(color_key, "color_key")
        if not isinstance(initial_qty, int) or isinstance(initial_qty, bool) or initial_qty < 0:
            raise ValidationError("initial_qty", "error.reason.must_be_non_negative")

        def _tx(conn: sqlite3.Connection) -> SkuStock:
            now_iso = format_iso_utc(self.clock.now())
            try:
                stock = self._repo.insert_sku(
                    conn,
                    sku=clean_sku,
                    name_key=clean_name_key,
                    size=clean_size,
                    color_key=clean_color_key,
                    initial_qty=initial_qty,
                    now_iso=now_iso,
                )
            except sqlite3.IntegrityError as exc:
                raise SkuAlreadyExistsError(clean_sku) from exc

            if initial_qty > 0:
                self._repo.append_event(
                    conn,
                    sku=clean_sku,
                    reservation_id=None,
                    event_type=InventoryEventType.RESTOCK,
                    delta_available=initial_qty,
                    delta_reserved=0,
                    delta_committed=0,
                    version_after=stock.version,
                    actor=actor,
                    now_iso=now_iso,
                )
            return stock

        return self._run_write_tx(_tx, conflict_sku=clean_sku)

    def restock(self, sku: str, quantity: int, *, actor: str = "system") -> SkuStock:
        """Add incoming warehouse stock to an existing SKU using optimistic CAS."""
        clean_sku = self._validate_sku_code(sku)
        if not isinstance(quantity, int) or isinstance(quantity, bool) or quantity <= 0:
            raise ValidationError("quantity", "error.reason.must_be_positive")

        def _tx(conn: sqlite3.Connection) -> SkuStock:
            current = self._repo.get_sku(conn, clean_sku)
            if current is None:
                raise SkuNotFoundError(clean_sku)
            now_iso = format_iso_utc(self.clock.now())
            updated = self._repo.cas_adjust_stock(
                conn,
                sku=clean_sku,
                expected_version=current.version,
                delta_available=quantity,
                delta_reserved=0,
                delta_committed=0,
                now_iso=now_iso,
            )
            if not updated:
                raise ConcurrencyConflictError(clean_sku)
            self._repo.append_event(
                conn,
                sku=clean_sku,
                reservation_id=None,
                event_type=InventoryEventType.RESTOCK,
                delta_available=quantity,
                delta_reserved=0,
                delta_committed=0,
                version_after=current.version + 1,
                actor=actor,
                now_iso=now_iso,
            )
            fresh = self._repo.get_sku(conn, clean_sku)
            assert fresh is not None
            return fresh

        return self._run_write_tx(_tx, conflict_sku=clean_sku)

    def get_stock(self, sku: str) -> SkuStock:
        clean_sku = self._validate_sku_code(sku)
        with self._connection() as conn:
            stock = self._repo.get_sku(conn, clean_sku)
        if stock is None:
            raise SkuNotFoundError(clean_sku)
        return stock

    def list_stock(self) -> list[SkuStock]:
        with self._connection() as conn:
            return self._repo.list_skus(conn)

    def get_reservation(self, reservation_id: str) -> Reservation:
        clean_id = self._validate_non_empty(reservation_id, "reservation_id")
        with self._connection() as conn:
            reservation = self._repo.get_reservation_by_id(conn, clean_id)
        if reservation is None:
            raise ReservationNotFoundError(clean_id)
        return reservation

    def list_events(self, sku: str | None = None) -> list[InventoryEvent]:
        clean_sku = self._validate_sku_code(sku) if sku is not None else None
        with self._connection() as conn:
            return self._repo.list_events(conn, clean_sku)

    def reserve(
        self,
        *,
        order_id: str,
        sku: str,
        quantity: int,
        idempotency_key: str,
        ttl_seconds: int | None = None,
        locale: str | None = None,
        actor: str = "checkout",
    ) -> Reservation:
        """Convenience wrapper for single-item cart reservation."""
        return self.reserve_many(
            order_id=order_id,
            items=[ReservationItemRequest(sku=sku, quantity=quantity)],
            idempotency_key=idempotency_key,
            ttl_seconds=ttl_seconds,
            locale=locale,
            actor=actor,
        )

    def reserve_many(
        self,
        *,
        order_id: str,
        items: Sequence[ReservationItemRequest],
        idempotency_key: str,
        ttl_seconds: int | None = None,
        locale: str | None = None,
        actor: str = "checkout",
    ) -> Reservation:
        """Atomically reserve one or more SKUs against an order with idempotency protection."""
        clean_order_id = self._validate_non_empty(order_id, "order_id")
        clean_idem_key = self._validate_non_empty(idempotency_key, "idempotency_key")
        normalized_items = self._normalize_items(items)
        resolved_ttl = self._resolve_ttl(ttl_seconds)
        resolved_locale = self.localizer.negotiate_locale(locale)
        sku_codes = [item.sku for item in normalized_items]

        def _tx(conn: sqlite3.Connection) -> Reservation:
            existing = self._repo.get_reservation_by_idempotency_key(conn, clean_idem_key)
            if existing is not None:
                existing_pairs = [(i.sku, i.quantity) for i in existing.items]
                requested_pairs = [(i.sku, i.quantity) for i in normalized_items]
                if existing.order_id == clean_order_id and existing_pairs == requested_pairs:
                    return existing
                raise IdempotencyConflictError(clean_idem_key)

            stock_map = self._repo.get_skus_by_ids(conn, sku_codes)
            for req in normalized_items:
                current = stock_map.get(req.sku)
                if current is None:
                    raise SkuNotFoundError(req.sku)
                if current.available_qty < req.quantity:
                    raise InsufficientStockError(
                        sku=req.sku,
                        requested=req.quantity,
                        available=current.available_qty,
                    )

            now = self.clock.now()
            now_iso = format_iso_utc(now)
            expires_at_iso = format_iso_utc(now + timedelta(seconds=resolved_ttl))
            reservation_id = str(uuid.uuid4())

            for req in normalized_items:
                current = stock_map[req.sku]
                ok = self._repo.cas_adjust_stock(
                    conn,
                    sku=req.sku,
                    expected_version=current.version,
                    delta_available=-req.quantity,
                    delta_reserved=req.quantity,
                    delta_committed=0,
                    now_iso=now_iso,
                )
                if not ok:
                    raise ConcurrencyConflictError(req.sku)

            try:
                reservation = self._repo.insert_reservation(
                    conn,
                    reservation_id=reservation_id,
                    order_id=clean_order_id,
                    idempotency_key=clean_idem_key,
                    locale=resolved_locale,
                    expires_at_iso=expires_at_iso,
                    now_iso=now_iso,
                    items=normalized_items,
                )
            except sqlite3.IntegrityError as exc:
                raise ConcurrencyConflictError(sku_codes[0]) from exc

            for req in normalized_items:
                self._repo.append_event(
                    conn,
                    sku=req.sku,
                    reservation_id=reservation_id,
                    event_type=InventoryEventType.RESERVE,
                    delta_available=-req.quantity,
                    delta_reserved=req.quantity,
                    delta_committed=0,
                    version_after=stock_map[req.sku].version + 1,
                    actor=actor,
                    now_iso=now_iso,
                )
            return reservation

        return self._run_write_tx(_tx, conflict_sku=sku_codes[0])

    def confirm_reservation(self, reservation_id: str, *, actor: str = "payment") -> Reservation:
        """Convert an active, unexpired reservation into committed (sold) stock."""
        clean_id = self._validate_non_empty(reservation_id, "reservation_id")

        def _tx(conn: sqlite3.Connection) -> tuple[Reservation | None, str | None]:
            reservation = self._repo.get_reservation_by_id(conn, clean_id)
            if reservation is None:
                raise ReservationNotFoundError(clean_id)
            if reservation.status is ReservationStatus.CONFIRMED:
                return reservation, None
            if reservation.status is not ReservationStatus.ACTIVE:
                raise ReservationNotActiveError(
                    reservation_id=clean_id,
                    current_status=reservation.status.value,
                    target_status=ReservationStatus.CONFIRMED.value,
                )

            now = self.clock.now()
            now_iso = format_iso_utc(now)

            # Lazy expiry guard: reject payment webhooks arriving past deadline even before sweeper runs.
            if now >= reservation.expires_at:
                self._transition_and_restore(
                    conn,
                    reservation=reservation,
                    target_status=ReservationStatus.EXPIRED,
                    event_type=InventoryEventType.EXPIRE,
                    actor="lazy_expiry",
                    now_iso=now_iso,
                )
                return None, format_iso_utc(reservation.expires_at)

            transitioned = self._repo.cas_transition_reservation(
                conn,
                reservation_id=clean_id,
                expected_version=reservation.version,
                target_status=ReservationStatus.CONFIRMED,
                now_iso=now_iso,
            )
            if not transitioned:
                raise ConcurrencyConflictError(reservation.items[0].sku)

            stock_map = self._repo.get_skus_by_ids(conn, [item.sku for item in reservation.items])
            for item in reservation.items:
                current = stock_map[item.sku]
                ok = self._repo.cas_adjust_stock(
                    conn,
                    sku=item.sku,
                    expected_version=current.version,
                    delta_available=0,
                    delta_reserved=-item.quantity,
                    delta_committed=item.quantity,
                    now_iso=now_iso,
                )
                if not ok:
                    raise ConcurrencyConflictError(item.sku)
                self._repo.append_event(
                    conn,
                    sku=item.sku,
                    reservation_id=clean_id,
                    event_type=InventoryEventType.CONFIRM,
                    delta_available=0,
                    delta_reserved=-item.quantity,
                    delta_committed=item.quantity,
                    version_after=current.version + 1,
                    actor=actor,
                    now_iso=now_iso,
                )

            fresh = self._repo.get_reservation_by_id(conn, clean_id)
            assert fresh is not None
            return fresh, None

        confirmed, expired_at_iso = self._run_write_tx(_tx)
        if expired_at_iso is not None:
            # Raised outside the write transaction so lazy expiry commits cleanly.
            raise ReservationExpiredError(clean_id, expired_at_iso)
        assert confirmed is not None
        return confirmed

    def release_reservation(self, reservation_id: str, *, actor: str = "customer") -> Reservation:
        """Manually release an active reservation (e.g., checkout canceled), returning stock."""
        return self._release_or_expire(
            reservation_id=reservation_id,
            target_status=ReservationStatus.RELEASED,
            event_type=InventoryEventType.RELEASE,
            actor=actor,
        )

    def expire_reservation(self, reservation_id: str, *, actor: str = "sweeper") -> bool:
        """Expire a single active reservation if still active and past its deadline.

        Returns True if this call transitioned the reservation to EXPIRED, False if skipped.
        """
        clean_id = self._validate_non_empty(reservation_id, "reservation_id")

        def _tx(conn: sqlite3.Connection) -> bool:
            reservation = self._repo.get_reservation_by_id(conn, clean_id)
            if reservation is None or reservation.status is not ReservationStatus.ACTIVE:
                return False
            now = self.clock.now()
            if now < reservation.expires_at:
                return False
            return self._transition_and_restore(
                conn,
                reservation=reservation,
                target_status=ReservationStatus.EXPIRED,
                event_type=InventoryEventType.EXPIRE,
                actor=actor,
                now_iso=format_iso_utc(now),
            )

        return self._run_write_tx(_tx)

    def list_expired_candidate_ids(self, *, limit: int | None = None) -> list[str]:
        batch = limit if limit is not None else self.config.sweep_batch_size
        now_iso = format_iso_utc(self.clock.now())
        with self._connection() as conn:
            return self._repo.list_expired_reservation_ids(conn, now_iso=now_iso, limit=batch)

    def _release_or_expire(
        self,
        *,
        reservation_id: str,
        target_status: ReservationStatus,
        event_type: InventoryEventType,
        actor: str,
    ) -> Reservation:
        clean_id = self._validate_non_empty(reservation_id, "reservation_id")

        def _tx(conn: sqlite3.Connection) -> Reservation:
            reservation = self._repo.get_reservation_by_id(conn, clean_id)
            if reservation is None:
                raise ReservationNotFoundError(clean_id)
            if reservation.status is target_status:
                return reservation
            if reservation.status is not ReservationStatus.ACTIVE:
                raise ReservationNotActiveError(
                    reservation_id=clean_id,
                    current_status=reservation.status.value,
                    target_status=target_status.value,
                )
            now_iso = format_iso_utc(self.clock.now())
            self._transition_and_restore(
                conn,
                reservation=reservation,
                target_status=target_status,
                event_type=event_type,
                actor=actor,
                now_iso=now_iso,
            )
            fresh = self._repo.get_reservation_by_id(conn, clean_id)
            assert fresh is not None
            return fresh

        return self._run_write_tx(_tx)

    def _transition_and_restore(
        self,
        conn: sqlite3.Connection,
        *,
        reservation: Reservation,
        target_status: ReservationStatus,
        event_type: InventoryEventType,
        actor: str,
        now_iso: str,
    ) -> bool:
        transitioned = self._repo.cas_transition_reservation(
            conn,
            reservation_id=reservation.reservation_id,
            expected_version=reservation.version,
            target_status=target_status,
            now_iso=now_iso,
        )
        if not transitioned:
            raise ConcurrencyConflictError(reservation.items[0].sku)

        stock_map = self._repo.get_skus_by_ids(conn, [item.sku for item in reservation.items])
        for item in reservation.items:
            current = stock_map[item.sku]
            ok = self._repo.cas_adjust_stock(
                conn,
                sku=item.sku,
                expected_version=current.version,
                delta_available=item.quantity,
                delta_reserved=-item.quantity,
                delta_committed=0,
                now_iso=now_iso,
            )
            if not ok:
                raise ConcurrencyConflictError(item.sku)
            self._repo.append_event(
                conn,
                sku=item.sku,
                reservation_id=reservation.reservation_id,
                event_type=event_type,
                delta_available=item.quantity,
                delta_reserved=-item.quantity,
                delta_committed=0,
                version_after=current.version + 1,
                actor=actor,
                now_iso=now_iso,
            )
        return True
