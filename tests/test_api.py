"""End-to-end FastAPI integration tests including localized responses and concurrency."""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor

from fastapi.testclient import TestClient

from reservation_engine import InventoryReservationService, ManualClock
from reservation_engine.api import create_app

_DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")
_GUJARATI_RE = re.compile(r"[\u0A80-\u0AFF]")


def test_api_health_and_localized_catalog(service: InventoryReservationService) -> None:
    client = TestClient(create_app(service))

    resp_en = client.get("/health")
    assert resp_en.status_code == 200
    assert resp_en.json()["locale"] == "en"

    resp_hi = client.get("/skus", headers={"Accept-Language": "hi-IN,en;q=0.5"})
    assert resp_hi.status_code == 200
    body_hi = resp_hi.json()
    assert body_hi["locale"] == "hi"
    assert _DEVANAGARI_RE.search(body_hi["message"])
    assert _DEVANAGARI_RE.search(body_hi["items"][0]["name"])

    resp_gu = client.get("/skus/SAREE-BANARASI-GOLD-FS?lang=gu")
    assert resp_gu.status_code == 200
    body_gu = resp_gu.json()
    assert body_gu["locale"] == "gu"
    assert _GUJARATI_RE.search(body_gu["item"]["name"])


def test_api_full_reservation_lifecycle_and_localized_errors(
    service: InventoryReservationService,
    manual_clock: ManualClock,
) -> None:
    client = TestClient(create_app(service))

    create_resp = client.post(
        "/reservations?lang=gu",
        json={
            "order_id": "API-ORD-1",
            "idempotency_key": "api-idem-1",
            "items": [{"sku": "SAREE-BANARASI-GOLD-FS", "quantity": 4}],
            "ttl_seconds": 300,
        },
    )
    assert create_resp.status_code == 201
    created = create_resp.json()
    assert created["locale"] == "gu"
    assert _GUJARATI_RE.search(created["message"])
    res_id = created["reservation"]["reservation_id"]
    assert created["reservation"]["status"] == "ACTIVE"
    assert _GUJARATI_RE.search(created["reservation"]["status_label"])

    confirm_resp = client.post(
        f"/reservations/{res_id}/confirm",
        headers={"Accept-Language": "hi"},
    )
    assert confirm_resp.status_code == 200
    assert confirm_resp.json()["reservation"]["status"] == "CONFIRMED"
    assert _DEVANAGARI_RE.search(confirm_resp.json()["message"])

    # Insufficient stock error returns localized 409 payload.
    short_resp = client.post(
        "/reservations",
        headers={"Accept-Language": "hi-IN"},
        json={
            "order_id": "API-ORD-2",
            "idempotency_key": "api-idem-2",
            "items": [{"sku": "SAREE-BANARASI-GOLD-FS", "quantity": 99}],
        },
    )
    assert short_resp.status_code == 409
    err = short_resp.json()["error"]
    assert err["code"] == "INSUFFICIENT_STOCK"
    assert err["locale"] == "hi"
    assert _DEVANAGARI_RE.search(err["message"])

    # Expire via manual sweep endpoint.
    hold_resp = client.post(
        "/reservations",
        json={
            "order_id": "API-ORD-EXP",
            "idempotency_key": "api-idem-exp",
            "items": [{"sku": "KURTA-CHANDERI-RED-M", "quantity": 2}],
            "ttl_seconds": 60,
        },
    )
    assert hold_resp.status_code == 201
    manual_clock.advance(seconds=61)
    sweep_resp = client.post("/sweeper/run")
    assert sweep_resp.status_code == 200
    assert sweep_resp.json()["result"]["expired"] == 1


def test_api_concurrent_http_reservations_no_overselling(
    service: InventoryReservationService,
) -> None:
    client = TestClient(create_app(service))
    sku = "LEHENGA-MIRROR-PINK-S"  # stock = 5

    def place_order(idx: int) -> int:
        resp = client.post(
            "/reservations",
            json={
                "order_id": f"HTTP-{idx}",
                "idempotency_key": f"http-idem-{idx}",
                "items": [{"sku": sku, "quantity": 1}],
            },
        )
        return resp.status_code

    with ThreadPoolExecutor(max_workers=20) as pool:
        statuses = list(pool.map(place_order, range(20)))

    assert statuses.count(201) == 5
    assert statuses.count(409) == 15
    stock_resp = client.get(f"/skus/{sku}")
    assert stock_resp.json()["item"]["available_qty"] == 0
    assert stock_resp.json()["item"]["reserved_qty"] == 5
