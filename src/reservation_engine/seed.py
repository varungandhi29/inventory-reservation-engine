"""Sample D2C ethnic-wear SKU catalog referencing i18n message keys."""

from __future__ import annotations

from dataclasses import dataclass

from .exceptions import SkuAlreadyExistsError
from .service import InventoryReservationService


@dataclass(frozen=True)
class SeedSkuSpec:
    sku: str
    name_key: str
    size: str
    color_key: str
    initial_qty: int


DEFAULT_ETHNIC_WEAR_CATALOG: tuple[SeedSkuSpec, ...] = (
    SeedSkuSpec(
        sku="KURTA-CHANDERI-RED-M",
        name_key="catalog.kurta_chanderi",
        size="M",
        color_key="color.crimson",
        initial_qty=25,
    ),
    SeedSkuSpec(
        sku="SAREE-BANARASI-GOLD-FS",
        name_key="catalog.saree_banarasi",
        size="FS",
        color_key="color.gold",
        initial_qty=10,
    ),
    SeedSkuSpec(
        sku="LEHENGA-MIRROR-PINK-S",
        name_key="catalog.lehenga_mirror",
        size="S",
        color_key="color.rani_pink",
        initial_qty=5,
    ),
    SeedSkuSpec(
        sku="SHERWANI-SILK-IVORY-L",
        name_key="catalog.sherwani_silk",
        size="L",
        color_key="color.ivory",
        initial_qty=8,
    ),
    SeedSkuSpec(
        sku="DUPATTA-BANDHANI-MUSTARD-FS",
        name_key="catalog.dupatta_bandhani",
        size="FS",
        color_key="color.mustard",
        initial_qty=40,
    ),
)


def seed_sample_catalog(service: InventoryReservationService) -> None:
    """Populate the database with sample ethnic-wear SKUs idempotently."""
    for spec in DEFAULT_ETHNIC_WEAR_CATALOG:
        try:
            service.register_sku(
                sku=spec.sku,
                name_key=spec.name_key,
                size=spec.size,
                color_key=spec.color_key,
                initial_qty=spec.initial_qty,
                actor="seed",
            )
        except SkuAlreadyExistsError:
            continue
