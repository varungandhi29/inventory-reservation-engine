"""Background daemon job that automatically releases expired reservations."""

from __future__ import annotations

import logging
import threading
import time
from typing import Callable

from .models import SweepResult
from .service import InventoryReservationService

logger = logging.getLogger(__name__)


class ExpirySweeper:
    """Periodically scans and expires stale ACTIVE reservations in small transactions."""

    def __init__(
        self,
        service: InventoryReservationService,
        *,
        interval_seconds: float | None = None,
        batch_size: int | None = None,
        on_cycle: Callable[[SweepResult], None] | None = None,
        locale: str | None = None,
    ) -> None:
        self._service = service
        self._interval = (
            service.config.sweep_interval_seconds if interval_seconds is None else interval_seconds
        )
        self._batch_size = service.config.sweep_batch_size if batch_size is None else batch_size
        self._on_cycle = on_cycle
        self._locale = locale
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._total_expired = 0
        self._total_cycles = 0

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    @property
    def total_expired(self) -> int:
        with self._lock:
            return self._total_expired

    @property
    def total_cycles(self) -> int:
        with self._lock:
            return self._total_cycles

    def sweep_once(self) -> SweepResult:
        """Execute one bounded expiry sweep cycle and return structured metrics."""
        start = time.perf_counter()
        expired = 0
        skipped = 0
        errors = 0
        candidates = self._service.list_expired_candidate_ids(limit=self._batch_size)

        for reservation_id in candidates:
            try:
                if self._service.expire_reservation(reservation_id, actor="sweeper"):
                    expired += 1
                else:
                    skipped += 1
            except Exception:
                errors += 1
                logger.exception(
                    self._service.localizer.translate("error.internal_error", locale=self._locale)
                )

        duration_ms = round((time.perf_counter() - start) * 1000.0, 3)
        result = SweepResult(
            scanned=len(candidates),
            expired=expired,
            skipped=skipped,
            errors=errors,
            duration_ms=duration_ms,
        )
        with self._lock:
            self._total_expired += expired
            self._total_cycles += 1

        if self._on_cycle is not None:
            self._on_cycle(result)

        if result.scanned > 0 or result.errors > 0:
            logger.info(
                self._service.localizer.translate(
                    "sweeper.cycle_completed",
                    locale=self._locale,
                    params={
                        "scanned": result.scanned,
                        "expired": result.expired,
                        "skipped": result.skipped,
                        "errors": result.errors,
                        "duration_ms": result.duration_ms,
                    },
                )
            )
        return result

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            self.sweep_once()
            self._stop_event.wait(self._interval)

    def start(self) -> None:
        """Start the background sweeper thread (idempotent)."""
        with self._lock:
            if self.is_running:
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._run_loop,
                name="inventory-expiry-sweeper",
                daemon=True,
            )
            self._thread.start()
        logger.info(
            self._service.localizer.translate(
                "sweeper.started",
                locale=self._locale,
                params={"interval_seconds": self._interval, "batch_size": self._batch_size},
            )
        )

    def stop(self, timeout: float = 5.0) -> None:
        """Signal the sweeper thread to stop and wait for clean shutdown."""
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        self._thread = None
        logger.info(
            self._service.localizer.translate("sweeper.stopped", locale=self._locale)
        )

    def __enter__(self) -> "ExpirySweeper":
        self.start()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.stop()
