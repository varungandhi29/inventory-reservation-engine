"""Configuration settings for the inventory reservation engine."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class EngineConfig:
    """Immutable runtime configuration for reservation, locking, and sweeper behavior."""

    db_path: str = "inventory_reservations.db"
    default_ttl_seconds: int = 900  # 15 minutes checkout hold
    max_ttl_seconds: int = 86_400  # 24 hours ceiling
    max_retries: int = 12
    retry_base_delay_seconds: float = 0.005
    retry_max_delay_seconds: float = 0.15
    sqlite_busy_timeout_ms: int = 10_000
    sweep_interval_seconds: float = 5.0
    sweep_batch_size: int = 100
    default_locale: str = "en"
    supported_locales: tuple[str, ...] = ("en", "hi", "gu")
