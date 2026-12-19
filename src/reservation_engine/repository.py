"""SQLite repository helpers with optimistic CAS updates and row mapping."""

from __future__ import annotations

import sqlite3
from typing import Iterable, Sequence

from .clock import format_iso_utc, parse_iso_utc
from .models import (
    InventoryEvent,
    InventoryEventType,
    Reservation,
    ReservationItem,
    ReservationStatus,
    SkuStock,
)


def _row_to_sku(row: sqlite3.Row) -> SkuStock:
    return SkuStock(
        sku=row["sku"],
        name_key=row["name_key"],
        size=row["size"],
        color_key=row["color_key"],
        available_qty=int(row["available_qty"]),
        reserved_qty=int(row["reserved_qty"]),
        committed_qty=int(row["committed_qty"]),
        version=int(row["version"]),
        updated_at=parse_iso_utc(row["updated_at"]),
    )


def _row_to_reservation(row: sqlite3.Row, items: Sequence[ReservationItem]) -> Reservation:
    resolved_raw = row["resolved_at"]
    return Reservation(
        reservation_id=row["reservation_id"],
        order_id=row["order_id"],
        idempotency_key=row["idempotency_key"],
        status=ReservationStatus(row["status"]),
        locale=row["locale"],
        expires_at=parse_iso_utc(row["expires_at"]),
        version=int(row["version"]),
        created_at=parse_iso_utc(row["created_at"]),
        updated_at=parse_iso_utc(row["updated_at"]),
        resolved_at=parse_iso_utc(resolved_raw) if resolved_raw else None,
        items=tuple(items),
    )


def _row_to_event(row: sqlite3.Row) -> InventoryEvent:
    return InventoryEvent(
        event_id=int(row["event_id"]),
        sku=row["sku"],
        reservation_id=row["reservation_id"],
        event_type=InventoryEventType(row["event_type"]),
        delta_available=int(row["delta_available"]),
        delta_reserved=int(row["delta_reserved"]),
        delta_committed=int(row["delta_committed"]),
        version_after=int(row["version_after"]),
        actor=row["actor"],
        created_at=parse_iso_utc(row["created_at"]),
    )


class InventoryRepository:
    """Thin data-access layer executing parameterized SQL inside caller-managed transactions."""

    def insert_sku(
        self,
        conn: sqlite3.Connection,
        *,
        sku: str,
        name_key: str,
        size: str,
        color_key: str,
        initial_qty: int,
        now_iso: str,
    ) -> SkuStock:
        conn.execute(
            """
            INSERT INTO skus (
                sku, name_key, size, color_key,
                available_qty, reserved_qty, committed_qty,
                version, updated_at
            ) VALUES (?, ?, ?, ?, ?, 0, 0, 0, ?)
            """,
            (sku, name_key, size, color_key, initial_qty, now_iso),
        )
        stock = self.get_sku(conn, sku)
        assert stock is not None
        return stock

    def get_sku(self, conn: sqlite3.Connection, sku: str) -> SkuStock | None:
        row = conn.execute("SELECT * FROM skus WHERE sku = ?", (sku,)).fetchone()
        return _row_to_sku(row) if row is not None else None

    def get_skus_by_ids(self, conn: sqlite3.Connection, skus: Sequence[str]) -> dict[str, SkuStock]:
        if not skus:
            return {}
        placeholders = ",".join("?" for _ in skus)
        rows = conn.execute(
            f"SELECT * FROM skus WHERE sku IN ({placeholders}) ORDER BY sku ASC",
            tuple(skus),
        ).fetchall()
        return {row["sku"]: _row_to_sku(row) for row in rows}

    def list_skus(self, conn: sqlite3.Connection) -> list[SkuStock]:
        rows = conn.execute("SELECT * FROM skus ORDER BY sku ASC").fetchall()
        return [_row_to_sku(row) for row in rows]

    def cas_adjust_stock(
        self,
        conn: sqlite3.Connection,
        *,
        sku: str,
        expected_version: int,
        delta_available: int,
        delta_reserved: int,
        delta_committed: int,
        now_iso: str,
    ) -> bool:
        """Atomically update SKU buckets if the optimistic version and non-negativity hold."""
        cursor = conn.execute(
            """
            UPDATE skus
            SET available_qty = available_qty + ?,
                reserved_qty  = reserved_qty  + ?,
                committed_qty = committed_qty + ?,
                version       = version       + 1,
                updated_at    = ?
            WHERE sku = ?
              AND version = ?
              AND (available_qty + ?) >= 0
              AND (reserved_qty  + ?) >= 0
              AND (committed_qty + ?) >= 0
            """,
            (
                delta_available,
                delta_reserved,
                delta_committed,
                now_iso,
                sku,
                expected_version,
                delta_available,
                delta_reserved,
                delta_committed,
            ),
        )
        return cursor.rowcount == 1

    def get_reservation_by_id(self, conn: sqlite3.Connection, reservation_id: str) -> Reservation | None:
        row = conn.execute(
            "SELECT * FROM reservations WHERE reservation_id = ?",
            (reservation_id,),
        ).fetchone()
        if row is None:
            return None
        items = self.get_reservation_items(conn, reservation_id)
        return _row_to_reservation(row, items)

    def get_reservation_by_idempotency_key(
        self, conn: sqlite3.Connection, idempotency_key: str
    ) -> Reservation | None:
        row = conn.execute(
            "SELECT * FROM reservations WHERE idempotency_key = ?",
            (idempotency_key,),
        ).fetchone()
        if row is None:
            return None
        items = self.get_reservation_items(conn, row["reservation_id"])
        return _row_to_reservation(row, items)

    def get_reservation_items(self, conn: sqlite3.Connection, reservation_id: str) -> list[ReservationItem]:
        rows = conn.execute(
            """
            SELECT sku, quantity
            FROM reservation_items
            WHERE reservation_id = ?
            ORDER BY sku ASC
            """,
            (reservation_id,),
        ).fetchall()
        return [ReservationItem(sku=row["sku"], quantity=int(row["quantity"])) for row in rows]

    def insert_reservation(
        self,
        conn: sqlite3.Connection,
        *,
        reservation_id: str,
        order_id: str,
        idempotency_key: str,
        locale: str,
        expires_at_iso: str,
        now_iso: str,
        items: Iterable[ReservationItem],
    ) -> Reservation:
        conn.execute(
            """
            INSERT INTO reservations (
                reservation_id, order_id, idempotency_key,
                status, locale, expires_at, version,
                created_at, updated_at, resolved_at
            ) VALUES (?, ?, ?, ?, ?, ?, 0, ?, ?, NULL)
            """,
            (
                reservation_id,
                order_id,
                idempotency_key,
                ReservationStatus.ACTIVE.value,
                locale,
                expires_at_iso,
                now_iso,
                now_iso,
            ),
        )
        conn.executemany(
            """
            INSERT INTO reservation_items (reservation_id, sku, quantity)
            VALUES (?, ?, ?)
            """,
            [(reservation_id, item.sku, item.quantity) for item in items],
        )
        created = self.get_reservation_by_id(conn, reservation_id)
        assert created is not None
        return created

    def cas_transition_reservation(
        self,
        conn: sqlite3.Connection,
        *,
        reservation_id: str,
        expected_version: int,
        target_status: ReservationStatus,
        now_iso: str,
    ) -> bool:
        """Transition an ACTIVE reservation to a terminal status atomically."""
        cursor = conn.execute(
            """
            UPDATE reservations
            SET status      = ?,
                version     = version + 1,
                updated_at  = ?,
                resolved_at = ?
            WHERE reservation_id = ?
              AND status = ?
              AND version = ?
            """,
            (
                target_status.value,
                now_iso,
                now_iso,
                reservation_id,
                ReservationStatus.ACTIVE.value,
                expected_version,
            ),
        )
        return cursor.rowcount == 1

    def list_expired_reservation_ids(
        self, conn: sqlite3.Connection, *, now_iso: str, limit: int
    ) -> list[str]:
        rows = conn.execute(
            """
            SELECT reservation_id
            FROM reservations
            WHERE status = ? AND expires_at <= ?
            ORDER BY expires_at ASC
            LIMIT ?
            """,
            (ReservationStatus.ACTIVE.value, now_iso, limit),
        ).fetchall()
        return [row["reservation_id"] for row in rows]

    def append_event(
        self,
        conn: sqlite3.Connection,
        *,
        sku: str,
        reservation_id: str | None,
        event_type: InventoryEventType,
        delta_available: int,
        delta_reserved: int,
        delta_committed: int,
        version_after: int,
        actor: str,
        now_iso: str,
    ) -> None:
        conn.execute(
            """
            INSERT INTO inventory_events (
                sku, reservation_id, event_type,
                delta_available, delta_reserved, delta_committed,
                version_after, actor, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                sku,
                reservation_id,
                event_type.value,
                delta_available,
                delta_reserved,
                delta_committed,
                version_after,
                actor,
                now_iso,
            ),
        )

    def list_events(self, conn: sqlite3.Connection, sku: str | None = None) -> list[InventoryEvent]:
        if sku is not None:
            rows = conn.execute(
                "SELECT * FROM inventory_events WHERE sku = ? ORDER BY event_id ASC",
                (sku,),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM inventory_events ORDER BY event_id ASC").fetchall()
        return [_row_to_event(row) for row in rows]


__all__ = ["InventoryRepository", "format_iso_utc"]
