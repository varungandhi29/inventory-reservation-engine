"""Parallel stress tests proving zero overselling, idempotency, and deadlock freedom."""

from __future__ import annotations

import random
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

from reservation_engine import (
    InsufficientStockError,
    InventoryReservationService,
    ReservationItemRequest,
    ReservationStatus,
)


def _sum_active_reserved(db_path: str, sku: str) -> int:
    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            """
            SELECT COALESCE(SUM(ri.quantity), 0)
            FROM reservation_items ri
            JOIN reservations r ON r.reservation_id = ri.reservation_id
            WHERE ri.sku = ? AND r.status = ?
            """,
            (sku, ReservationStatus.ACTIVE.value),
        ).fetchone()
        return int(row[0])
    finally:
        conn.close()


def test_flash_sale_burst_prevents_overselling(service: InventoryReservationService) -> None:
    """50 concurrent shoppers race for the last 5 lehengas -> exactly 5 succeed."""
    sku = "LEHENGA-MIRROR-PINK-S"  # initial_qty = 5
    total_threads = 50
    barrier = threading.Barrier(total_threads)
    successes: list[str] = []
    insufficient_errors: list[InsufficientStockError] = []
    unexpected_errors: list[Exception] = []
    lock = threading.Lock()

    def worker(idx: int) -> None:
        barrier.wait()
        try:
            res = service.reserve(
                order_id=f"FLASH-{idx}",
                sku=sku,
                quantity=1,
                idempotency_key=f"flash-idem-{idx}",
                locale=("en", "hi", "gu")[idx % 3],
            )
            with lock:
                successes.append(res.reservation_id)
        except InsufficientStockError as exc:
            with lock:
                insufficient_errors.append(exc)
        except Exception as exc:  # pragma: no cover - assertion fails if populated
            with lock:
                unexpected_errors.append(exc)

    with ThreadPoolExecutor(max_workers=total_threads) as pool:
        futures = [pool.submit(worker, i) for i in range(total_threads)]
        for f in futures:
            f.result()

    assert not unexpected_errors
    assert len(successes) == 5
    assert len(insufficient_errors) == 45

    stock = service.get_stock(sku)
    assert stock.available_qty == 0
    assert stock.reserved_qty == 5
    assert stock.committed_qty == 0
    assert stock.total_qty == 5
    assert _sum_active_reserved(service.config.db_path, sku) == 5


def test_variable_quantity_parallel_orders_preserve_invariants(
    service: InventoryReservationService,
) -> None:
    """40 concurrent orders request 1-4 units each against 20 units -> zero overselling."""
    sku = "FLASH-VAR-SAREE"
    service.register_sku(
        sku=sku,
        name_key="catalog.saree_banarasi",
        size="FS",
        color_key="color.gold",
        initial_qty=20,
    )
    workers = 40
    barrier = threading.Barrier(workers)
    rng = random.Random(42)
    quantities = [rng.randint(1, 4) for _ in range(workers)]
    reserved_total = 0
    lock = threading.Lock()
    unexpected_errors: list[Exception] = []

    def worker(idx: int) -> None:
        nonlocal reserved_total
        qty = quantities[idx]
        barrier.wait()
        try:
            service.reserve(
                order_id=f"VAR-{idx}",
                sku=sku,
                quantity=qty,
                idempotency_key=f"var-idem-{idx}",
            )
            with lock:
                reserved_total += qty
        except InsufficientStockError:
            pass
        except Exception as exc:  # pragma: no cover
            with lock:
                unexpected_errors.append(exc)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for f in [pool.submit(worker, i) for i in range(workers)]:
            f.result()

    assert not unexpected_errors
    stock = service.get_stock(sku)
    assert 0 <= stock.available_qty <= 20
    assert stock.reserved_qty == reserved_total
    assert stock.reserved_qty <= 20
    assert stock.total_qty == 20
    assert _sum_active_reserved(service.config.db_path, sku) == reserved_total


def test_concurrent_duplicate_idempotency_deducts_once(
    service: InventoryReservationService,
) -> None:
    """12 threads submit the exact same idempotency key simultaneously -> 1 reservation."""
    sku = "SAREE-BANARASI-GOLD-FS"  # stock = 10
    workers = 12
    barrier = threading.Barrier(workers)
    ids: list[str] = []
    lock = threading.Lock()

    def worker(_: int) -> None:
        barrier.wait()
        res = service.reserve(
            order_id="ORD-DOUBLE-TAP",
            sku=sku,
            quantity=3,
            idempotency_key="same-mobile-tap-key",
        )
        with lock:
            ids.append(res.reservation_id)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for f in [pool.submit(worker, i) for i in range(workers)]:
            f.result()

    assert len(set(ids)) == 1
    stock = service.get_stock(sku)
    assert stock.available_qty == 7
    assert stock.reserved_qty == 3
    assert stock.total_qty == 10


def test_opposing_multi_item_carts_never_deadlock(
    service: InventoryReservationService,
) -> None:
    """Alternating [KURTA, SAREE] vs [SAREE, KURTA] carts succeed cleanly via SKU sorting."""
    kurta = "KURTA-CHANDERI-RED-M"  # 25
    saree = "SAREE-BANARASI-GOLD-FS"  # 10
    workers = 20
    barrier = threading.Barrier(workers)
    succeeded = 0
    lock = threading.Lock()

    def worker(idx: int) -> None:
        nonlocal succeeded
        items = (
            [ReservationItemRequest(kurta, 1), ReservationItemRequest(saree, 1)]
            if idx % 2 == 0
            else [ReservationItemRequest(saree, 1), ReservationItemRequest(kurta, 1)]
        )
        barrier.wait()
        try:
            service.reserve_many(
                order_id=f"CART-{idx}",
                items=items,
                idempotency_key=f"cart-idem-{idx}",
            )
            with lock:
                succeeded += 1
        except InsufficientStockError:
            pass

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for f in [pool.submit(worker, i) for i in range(workers)]:
            f.result(timeout=15)

    # Saree is the bottleneck (10 units), so exactly 10 full carts succeed.
    assert succeeded == 10
    assert service.get_stock(saree).available_qty == 0
    assert service.get_stock(saree).reserved_qty == 10
    assert service.get_stock(kurta).available_qty == 15
    assert service.get_stock(kurta).reserved_qty == 10


def test_mixed_reserve_confirm_release_storm_matches_ledger(
    service: InventoryReservationService,
) -> None:
    """Parallel reserve/confirm/release operations conserve total stock and ledger sums."""
    sku = "STORM-DUPATTA"
    service.register_sku(
        sku=sku,
        name_key="catalog.dupatta_bandhani",
        size="FS",
        color_key="color.mustard",
        initial_qty=15,
    )
    workers = 30
    barrier = threading.Barrier(workers)

    def worker(idx: int) -> None:
        barrier.wait()
        try:
            res = service.reserve(
                order_id=f"STORM-{idx}",
                sku=sku,
                quantity=2,
                idempotency_key=f"storm-idem-{idx}",
            )
        except InsufficientStockError:
            return
        if idx % 2 == 0:
            service.confirm_reservation(res.reservation_id)
        else:
            service.release_reservation(res.reservation_id)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for f in [pool.submit(worker, i) for i in range(workers)]:
            f.result()

    stock = service.get_stock(sku)
    assert stock.reserved_qty == 0
    assert stock.available_qty + stock.committed_qty == 15
    assert stock.total_qty == 15

    events = service.list_events(sku)
    assert sum(e.delta_available for e in events) == stock.available_qty
    assert sum(e.delta_reserved for e in events) == stock.reserved_qty
    assert sum(e.delta_committed for e in events) == stock.committed_qty
