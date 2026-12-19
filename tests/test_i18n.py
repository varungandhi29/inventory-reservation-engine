"""Localization tests enforcing full en/hi/gu parity and zero hard-coded user strings."""

from __future__ import annotations

import re

from reservation_engine import (
    DEFAULT_ETHNIC_WEAR_CATALOG,
    InsufficientStockError,
    InventoryEventType,
    InventoryReservationService,
    Localizer,
    ReservationExpiredError,
    ReservationNotActiveError,
    ReservationStatus,
    SkuNotFoundError,
    ValidationError,
)
from reservation_engine.exceptions import (
    ConcurrencyConflictError,
    DatabaseError,
    IdempotencyConflictError,
    ReservationEngineError,
    ReservationNotFoundError,
    SkuAlreadyExistsError,
)
from reservation_engine.i18n import extract_placeholders

_DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")
_GUJARATI_RE = re.compile(r"[\u0A80-\u0AFF]")


def test_locale_catalogs_have_exact_key_and_placeholder_parity() -> None:
    loc = Localizer()
    en_keys = loc.list_keys("en")
    hi_keys = loc.list_keys("hi")
    gu_keys = loc.list_keys("gu")

    assert en_keys == hi_keys == gu_keys
    assert len(en_keys) >= 40

    en_cat = loc.catalog("en")
    hi_cat = loc.catalog("hi")
    gu_cat = loc.catalog("gu")

    for key in en_keys:
        assert en_cat[key].strip(), f"Empty en translation for {key}"
        assert hi_cat[key].strip(), f"Empty hi translation for {key}"
        assert gu_cat[key].strip(), f"Empty gu translation for {key}"
        assert extract_placeholders(en_cat[key]) == extract_placeholders(hi_cat[key]), key
        assert extract_placeholders(en_cat[key]) == extract_placeholders(gu_cat[key]), key


def test_hindi_and_gujarati_catalogs_use_native_scripts() -> None:
    loc = Localizer()
    hi_msg = loc.translate("error.insufficient_stock", "hi", {"sku": "SAREE-1", "requested": 4, "available": 1})
    gu_msg = loc.translate("error.insufficient_stock", "gu", {"sku": "SAREE-1", "requested": 4, "available": 1})
    assert _DEVANAGARI_RE.search(hi_msg)
    assert _GUJARATI_RE.search(gu_msg)
    assert "SAREE-1" in hi_msg and "4" in hi_msg and "1" in hi_msg
    assert "SAREE-1" in gu_msg and "4" in gu_msg and "1" in gu_msg


def test_bcp47_and_accept_language_negotiation() -> None:
    loc = Localizer()
    assert loc.negotiate_locale("gu-IN") == "gu"
    assert loc.negotiate_locale("hi_IN") == "hi"
    assert loc.negotiate_locale("fr-FR, hi-IN;q=0.8, en-US;q=0.6") == "hi"
    assert loc.negotiate_locale("ta-IN;q=0.9, gu;q=0.7") == "gu"
    assert loc.negotiate_locale("fr-FR") == "en"
    assert loc.negotiate_locale(None) == "en"


def test_all_domain_exceptions_and_enums_map_to_catalog_keys() -> None:
    loc = Localizer()
    all_keys = loc.list_keys("en")
    error_classes: tuple[type[ReservationEngineError], ...] = (
        ReservationEngineError,
        ValidationError,
        SkuNotFoundError,
        SkuAlreadyExistsError,
        ReservationNotFoundError,
        InsufficientStockError,
        ReservationNotActiveError,
        ReservationExpiredError,
        IdempotencyConflictError,
        ConcurrencyConflictError,
        DatabaseError,
    )
    for cls in error_classes:
        assert cls.message_key in all_keys, f"Missing key for {cls.__name__}: {cls.message_key}"

    for status in ReservationStatus:
        assert status.message_key in all_keys
        for lang in ("en", "hi", "gu"):
            assert status.label(lang, loc)

    for event_type in InventoryEventType:
        assert event_type.message_key in all_keys
        for lang in ("en", "hi", "gu"):
            assert event_type.label(lang, loc)

    for spec in DEFAULT_ETHNIC_WEAR_CATALOG:
        assert spec.name_key in all_keys
        assert spec.color_key in all_keys


def test_localized_error_payload_and_catalog_labels(
    service: InventoryReservationService,
) -> None:
    err = InsufficientStockError("LEHENGA-MIRROR-PINK-S", requested=3, available=1)
    gu_payload = err.to_payload("gu-IN")
    assert gu_payload["error"]["locale"] == "gu"
    assert gu_payload["error"]["message_key"] == "error.insufficient_stock"
    assert _GUJARATI_RE.search(gu_payload["error"]["message"])

    val_err = ValidationError("quantity", "error.reason.must_be_positive")
    hi_text = val_err.localize("hi")
    assert _DEVANAGARI_RE.search(hi_text)
    assert "quantity" in hi_text

    stock = service.get_stock("SAREE-BANARASI-GOLD-FS")
    hi_view = stock.to_localized_dict("hi")
    gu_view = stock.to_localized_dict("gu")
    en_view = stock.to_localized_dict("en")
    assert "Banarasi" in str(en_view["name"])
    assert _DEVANAGARI_RE.search(str(hi_view["name"]))
    assert _GUJARATI_RE.search(str(gu_view["name"]))
