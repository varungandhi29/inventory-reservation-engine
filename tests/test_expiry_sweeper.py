"""Tests for the background ExpirySweeper and confirm-vs-expire race handling."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from reservation_engine import (
    ExpirySweeper,
    InventoryReservationService,
    ManualClock,
    ReservationExpiredError,
    ReservationNotActiveError,
    ReservationStatus,
)


def test_sweeper_releases_only_expired_reservations_and_is_idempotent(
    service: InventoryReservationService,
    manual_clock: ManualClock,
) -> None:
    sku = "SAREE-BANARASI-GOLD-FS"  # stock = 10
    short_hold = service.reserve(
        order_id="ORD-SHORT",
        sku=sku,
        quantity=3,
        idempotency_key="idem-short",
        ttl_seconds=120,
    )
    long_hold = service.reserve(
        order_id="ORD-LONG",
        sku=sku,
        quantity=2,
        idempotency_key="idem-long",
        ttl_seconds=600,
    )
    sweeper = ExpirySweeper(service, batch_size=10)

    # 1 second before short_hold expires -> nothing released.
    manual_clock.advance(seconds=119)
    res_before = sweeper.sweep_once()
    assert res_before.scanned == 0
    assert res_before.expired == 0
    assert service.get_stock(sku).available_qty == 5

    # Exactly at deadline -> short_hold expires, long_hold remains active.
    manual_clock.advance(seconds=1)
    res_at = sweeper.sweep_once()
    assert res_at.scanned == 1
    assert res_at.expired == 1
    assert res_at.errors == 0

    assert service.get_reservation(short_hold.reservation_id).status is ReservationStatus.EXPIRED
    assert service.get_reservation(long_hold.reservation_id).status is ReservationStatus.ACTIVE
    assert service.get_stock(sku).available_qty == 8
    assert service.get_stock(sku).reserved_qty == 2

    # Second sweep pass must be a no-op (no double-restore).
    res_repeat = sweeper.sweep_once()
    assert res_repeat.expired == 0
    assert service.get_stock(sku).available_qty == 8


def test_background_thread_automatically_releases_stale_holds(
    service: InventoryReservationService,
    manual_clock: ManualClock,
) -> None:
    sku = "LEHENGA-MIRROR-PINK-S"  # stock = 5
    stale = service.reserve(
        order_id="ORD-AUTO-EXP",
        sku=sku,
        quantity=5,
        idempotency_key="idem-auto-exp",
        ttl_seconds=60,
    )
    cycle_done = threading.Event()

    def _on_cycle(result) -> None:
        if result.expired >= 1:
            cycle_done.set()

    with ExpirySweeper(service, interval_seconds=0.02, batch_size=10, on_cycle=_on_cycle) as sweeper:
        assert sweeper.is_running
        manual_clock.advance(seconds=61)
        assert cycle_done.wait(timeout=3.0), "Background sweeper did not release stale reservation in time"
        assert sweeper.total_expired == 1

    assert not sweeper.is_running
    assert service.get_reservation(stale.reservation_id).status is ReservationStatus.EXPIRED
    assert service.get_stock(sku).available_qty == 5
    assert service.get_stock(sku).reserved_qty == 0


def test_lazy_expiry_blocks_confirm_before_sweeper_runs(
    service: InventoryReservationService,
    manual_clock: ManualClock,
) -> None:
    sku = "SHERWANI-SILK-IVORY-L"  # stock = 8
    hold = service.reserve(
        order_id="ORD-LATE-PAY",
        sku=sku,
        quantity=4,
        idempotency_key="idem-late-pay",
        ttl_seconds=60,
    )
    manual_clock.advance(seconds=120)

    # Sweeper has NOT run yet; confirm must still reject and release stock immediately.
    with pytest.raises(ReservationExpiredError):
        service.confirm_reservation(hold.reservation_id)

    assert service.get_reservation(hold.reservation_id).status is ReservationStatus.EXPIRED
    stock = service.get_stock(sku)
    assert stock.available_qty == 8
    assert stock.reserved_qty == 0
    assert stock.committed_qty == 0


def test_confirm_vs_expire_race_has_single_winner(
    service: InventoryReservationService,
    manual_clock: ManualClock,
) -> None:
    """For 20 reservations, confirm() and expire_reservation() race simultaneously."""
    sku = "RACE-KURTA"
    service.register_sku(
        sku=sku,
        name_key="catalog.kurta_chanderi",
        size="M",
        color_key="color.crimson",
        initial_qty=20,
    )
    holds = [
        service.reserve(
            order_id=f"RACE-{i}",
            sku=sku,
            quantity=1,
            idempotency_key=f"race-idem-{i}",
            ttl_seconds=60,
        )
        for i in range(20)
    ]
    manual_clock.advance(seconds=60)

    confirmed_count = 0
    sweeper_expired_count = 0
    lazy_expired_count = 0
    lock = threading.Lock()

    def race_one(reservation_id: str) -> None:
        nonlocal confirmed_count, sweeper_expired_count, lazy_expired_count
        barrier = threading.Barrier(2)
        outcome = {"confirmed": False, "sweeper_expired": False, "lazy_expired": False}

        def do_confirm() -> None:
            barrier.wait()
            try:
                service.confirm_reservation(reservation_id)
                outcome["confirmed"] = True
            except ReservationExpiredError:
                outcome["lazy_expired"] = True
            except ReservationNotActiveError:
                pass

        def do_expire() -> None:
            barrier.wait()
            if service.expire_reservation(reservation_id):
                outcome["sweeper_expired"] = True

        t1 = threading.Thread(target=do_confirm)
        t2 = threading.Thread(target=do_expire)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        # Exactly one path may perform the terminal transition.
        assert sum(outcome.values()) == 1
        with lock:
            if outcome["confirmed"]:
                confirmed_count += 1
            elif outcome["sweeper_expired"]:
                sweeper_expired_count += 1
            elif outcome["lazy_expired"]:
                lazy_expired_count += 1

    with ThreadPoolExecutor(max_workers=10) as pool:
        for f in [pool.submit(race_one, h.reservation_id) for h in holds]:
            f.result()

    # Every reservation resolved cleanly to a terminal state with zero leaked stock.
    total_expired = sweeper_expired_count + lazy_expired_count
    assert confirmed_count + total_expired == 20
    for h in holds:
        assert service.get_reservation(h.reservation_id).status in (
            ReservationStatus.CONFIRMED,
            ReservationStatus.EXPIRED,
        )
    stock = service.get_stock(sku)
    assert stock.reserved_qty == 0
    assert stock.available_qty == total_expired
    assert stock.committed_qty == confirmed_count
    assert stock.total_qty == 20


def test_sweeper_respects_batch_size_cap(
    service: InventoryReservationService,
    manual_clock: ManualClock,
) -> None:
    sku = "DUPATTA-BANDHANI-MUSTARD-FS"  # stock = 40
    for i in range(5):
        service.reserve(
            order_id=f"BATCH-{i}",
            sku=sku,
            quantity=1,
            idempotency_key=f"batch-idem-{i}",
            ttl_seconds=30,
        )
    manual_clock.advance(seconds=31)
    sweeper = ExpirySweeper(service, batch_size=2)

    p1 = sweeper.sweep_once()
    p2 = sweeper.sweep_once()
    p3 = sweeper.sweep_once()
    assert (p1.expired, p2.expired, p3.expired) == (2, 2, 1)
    assert service.get_stock(sku).available_qty == 40
    time.sleep(0.01)
