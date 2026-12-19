"""Functional lifecycle, atomicity, invariant, and validation tests."""

from __future__ import annotations

import sqlite3

import pytest

from reservation_engine import (
    IdempotencyConflictError,
    InsufficientStockError,
    InventoryEventType,
    InventoryReservationService,
    ReservationItemRequest,
    ReservationNotActiveError,
    ReservationNotFoundError,
    ReservationStatus,
    SkuAlreadyExistsError,
    SkuNotFoundError,
    ValidationError,
)


def test_single_item_reserve_and_confirm_preserves_total(
    service: InventoryReservationService,
) -> None:
    sku = "SAREE-BANARASI-GOLD-FS"
    initial = service.get_stock(sku)
    assert initial.available_qty == 10
    assert initial.total_qty == 10

    reservation = service.reserve(
        order_id="ORD-1001",
        sku=sku,
        quantity=3,
        idempotency_key="idem-1001",
        locale="en",
    )
    assert reservation.status is ReservationStatus.ACTIVE
    assert reservation.items[0].quantity == 3

    after_reserve = service.get_stock(sku)
    assert (after_reserve.available_qty, after_reserve.reserved_qty, after_reserve.committed_qty) == (7, 3, 0)
    assert after_reserve.total_qty == initial.total_qty

    confirmed = service.confirm_reservation(reservation.reservation_id)
    assert confirmed.status is ReservationStatus.CONFIRMED

    # Confirming an already confirmed reservation is idempotent.
    confirmed_again = service.confirm_reservation(reservation.reservation_id)
    assert confirmed_again.status is ReservationStatus.CONFIRMED
    assert confirmed_again.version == confirmed.version

    after_confirm = service.get_stock(sku)
    assert (after_confirm.available_qty, after_confirm.reserved_qty, after_confirm.committed_qty) == (7, 0, 3)
    assert after_confirm.total_qty == initial.total_qty


def test_multi_item_reservation_merges_duplicates_and_rolls_back_atomically(
    service: InventoryReservationService,
) -> None:
    kurta = "KURTA-CHANDERI-RED-M"
    lehenga = "LEHENGA-MIRROR-PINK-S"  # initial stock = 5
    kurta_before = service.get_stock(kurta)
    lehenga_before = service.get_stock(lehenga)

    # Request 2 kurtas (available) + 2 + 4 = 6 lehengas (exceeds 5) -> full rollback.
    with pytest.raises(InsufficientStockError) as exc_info:
        service.reserve_many(
            order_id="ORD-ATOMIC-FAIL",
            idempotency_key="idem-atomic-fail",
            items=[
                ReservationItemRequest(sku=kurta, quantity=2),
                ReservationItemRequest(sku=lehenga, quantity=2),
                ReservationItemRequest(sku=lehenga, quantity=4),
            ],
        )
    assert exc_info.value.params["sku"] == lehenga
    assert exc_info.value.params["requested"] == 6
    assert exc_info.value.params["available"] == 5

    # Kurta stock must be completely untouched.
    assert service.get_stock(kurta).available_qty == kurta_before.available_qty
    assert service.get_stock(kurta).reserved_qty == 0
    assert service.get_stock(lehenga).available_qty == lehenga_before.available_qty


def test_release_reservation_restores_stock_and_blocks_confirm(
    service: InventoryReservationService,
) -> None:
    sku = "SHERWANI-SILK-IVORY-L"
    reservation = service.reserve(
        order_id="ORD-REL-1",
        sku=sku,
        quantity=4,
        idempotency_key="idem-rel-1",
    )
    released = service.release_reservation(reservation.reservation_id)
    assert released.status is ReservationStatus.RELEASED

    # Double release is idempotent and does not double-credit stock.
    released_again = service.release_reservation(reservation.reservation_id)
    assert released_again.status is ReservationStatus.RELEASED

    stock = service.get_stock(sku)
    assert stock.available_qty == 8
    assert stock.reserved_qty == 0
    assert stock.committed_qty == 0

    with pytest.raises(ReservationNotActiveError):
        service.confirm_reservation(reservation.reservation_id)


def test_idempotency_returns_existing_and_rejects_mismatched_payload(
    service: InventoryReservationService,
) -> None:
    sku = "DUPATTA-BANDHANI-MUSTARD-FS"
    first = service.reserve(
        order_id="ORD-IDEM",
        sku=sku,
        quantity=2,
        idempotency_key="idem-shared-key",
    )
    retry = service.reserve(
        order_id="ORD-IDEM",
        sku=sku,
        quantity=2,
        idempotency_key="idem-shared-key",
    )
    assert retry.reservation_id == first.reservation_id
    assert service.get_stock(sku).available_qty == 38

    with pytest.raises(IdempotencyConflictError):
        service.reserve(
            order_id="ORD-IDEM",
            sku=sku,
            quantity=5,
            idempotency_key="idem-shared-key",
        )


def test_restock_and_audit_ledger_match_stock_snapshot(
    service: InventoryReservationService,
) -> None:
    sku = "LEHENGA-MIRROR-PINK-S"
    service.restock(sku, 5, actor="warehouse")
    res = service.reserve(order_id="ORD-LEDGER", sku=sku, quantity=3, idempotency_key="idem-ledger")
    service.confirm_reservation(res.reservation_id)
    res2 = service.reserve(order_id="ORD-LEDGER-2", sku=sku, quantity=2, idempotency_key="idem-ledger-2")
    service.release_reservation(res2.reservation_id)

    stock = service.get_stock(sku)
    events = service.list_events(sku)
    assert sum(e.delta_available for e in events) == stock.available_qty
    assert sum(e.delta_reserved for e in events) == stock.reserved_qty
    assert sum(e.delta_committed for e in events) == stock.committed_qty
    assert events[-1].event_type is InventoryEventType.RELEASE


def test_validation_and_not_found_errors(service: InventoryReservationService) -> None:
    with pytest.raises(SkuAlreadyExistsError):
        service.register_sku(
            sku="LEHENGA-MIRROR-PINK-S",
            name_key="catalog.lehenga_mirror",
            size="S",
            color_key="color.rani_pink",
            initial_qty=1,
        )
    with pytest.raises(SkuNotFoundError):
        service.get_stock("DOES-NOT-EXIST-XL")
    with pytest.raises(ReservationNotFoundError):
        service.get_reservation("missing-id")
    with pytest.raises(ValidationError):
        service.reserve(order_id="ORD-BAD", sku="KURTA-CHANDERI-RED-M", quantity=0, idempotency_key="k1")
    with pytest.raises(ValidationError):
        service.reserve(order_id="ORD-BAD", sku="KURTA-CHANDERI-RED-M", quantity=1, idempotency_key="k2", ttl_seconds=-10)
    with pytest.raises(ValidationError):
        service.reserve_many(order_id="ORD-BAD", items=[], idempotency_key="k3")


def test_sqlite_check_constraint_blocks_negative_stock(service: InventoryReservationService) -> None:
    conn = sqlite3.connect(service.config.db_path)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE skus SET available_qty = -1 WHERE sku = ?", ("LEHENGA-MIRROR-PINK-S",))
    finally:
        conn.close()
