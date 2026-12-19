"""Shared pytest fixtures for the Inventory Reservation Engine test suite."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from reservation_engine import (
    EngineConfig,
    InventoryReservationService,
    ManualClock,
    seed_sample_catalog,
)


@pytest.fixture
def manual_clock() -> ManualClock:
    return ManualClock(datetime(2026, 11, 1, 10, 0, 0, tzinfo=timezone.utc))


@pytest.fixture
def db_path(tmp_path: Path) -> str:
    return str(tmp_path / "test_inventory.db")


@pytest.fixture
def config(db_path: str) -> EngineConfig:
    return EngineConfig(
        db_path=db_path,
        default_ttl_seconds=600,
        max_ttl_seconds=3600,
        max_retries=16,
        retry_base_delay_seconds=0.002,
        retry_max_delay_seconds=0.05,
        sweep_interval_seconds=0.05,
        sweep_batch_size=50,
    )


@pytest.fixture
def service(config: EngineConfig, manual_clock: ManualClock) -> InventoryReservationService:
    svc = InventoryReservationService(config=config, clock=manual_clock)
    seed_sample_catalog(svc)
    yield svc
    svc.close()
