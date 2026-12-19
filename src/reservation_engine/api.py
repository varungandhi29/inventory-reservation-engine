"""Optional FastAPI REST interface exposing localized reservation endpoints."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI, Header, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .config import EngineConfig
from .exceptions import ReservationEngineError
from .models import ReservationItemRequest
from .seed import seed_sample_catalog
from .service import InventoryReservationService
from .sweeper import ExpirySweeper


class CreateSkuPayload(BaseModel):
    sku: str
    name_key: str
    size: str
    color_key: str
    initial_qty: int = Field(default=0, ge=0)


class RestockPayload(BaseModel):
    quantity: int = Field(gt=0)


class ReservationItemPayload(BaseModel):
    sku: str
    quantity: int = Field(gt=0)


class CreateReservationPayload(BaseModel):
    order_id: str
    idempotency_key: str
    items: list[ReservationItemPayload]
    ttl_seconds: int | None = None


def _pick_locale(
    service: InventoryReservationService,
    lang: str | None,
    accept_language: str | None,
) -> str:
    if lang and lang.strip():
        return service.localizer.negotiate_locale(lang)
    return service.localizer.negotiate_locale(accept_language)


def create_app(
    service: InventoryReservationService | None = None,
    *,
    start_sweeper: bool = False,
    seed_data: bool = False,
) -> FastAPI:
    """Create a FastAPI app wired to an InventoryReservationService."""
    engine = service or InventoryReservationService(EngineConfig())
    if seed_data:
        seed_sample_catalog(engine)
    sweeper = ExpirySweeper(engine)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if start_sweeper:
            sweeper.start()
        try:
            yield
        finally:
            if start_sweeper:
                sweeper.stop()

    app = FastAPI(
        title="VastraKala Inventory Reservation Engine",
        version="1.0.0",
        lifespan=lifespan,
    )
    app.state.service = engine
    app.state.sweeper = sweeper

    @app.exception_handler(ReservationEngineError)
    async def handle_domain_error(request: Request, exc: ReservationEngineError) -> JSONResponse:
        locale = _pick_locale(
            engine,
            request.query_params.get("lang"),
            request.headers.get("accept-language"),
        )
        return JSONResponse(
            status_code=exc.http_status,
            content=exc.to_payload(locale=locale, localizer=engine.localizer),
        )

    @app.get("/health")
    def health(
        lang: str | None = Query(default=None),
        accept_language: str | None = Header(default=None),
    ) -> dict[str, object]:
        locale = _pick_locale(engine, lang, accept_language)
        return {
            "status": "ok",
            "locale": locale,
            "locale_label": engine.localizer.translate("api.locale_label", locale=locale),
            "message": engine.localizer.translate("api.health_ok", locale=locale),
            "supported_locales": list(engine.localizer.supported_locales),
        }

    @app.get("/skus")
    def list_skus(
        lang: str | None = Query(default=None),
        accept_language: str | None = Header(default=None),
    ) -> dict[str, object]:
        locale = _pick_locale(engine, lang, accept_language)
        stocks = engine.list_stock()
        return {
            "locale": locale,
            "message": engine.localizer.translate(
                "inventory.list_fetched", locale=locale, params={"count": len(stocks)}
            ),
            "items": [s.to_localized_dict(locale, engine.localizer) for s in stocks],
        }

    @app.post("/skus", status_code=201)
    def create_sku(
        payload: CreateSkuPayload,
        lang: str | None = Query(default=None),
        accept_language: str | None = Header(default=None),
    ) -> dict[str, object]:
        locale = _pick_locale(engine, lang, accept_language)
        stock = engine.register_sku(
            sku=payload.sku,
            name_key=payload.name_key,
            size=payload.size,
            color_key=payload.color_key,
            initial_qty=payload.initial_qty,
            actor="api",
        )
        return {
            "locale": locale,
            "message": engine.localizer.translate(
                "inventory.created",
                locale=locale,
                params={"sku": stock.sku, "quantity": payload.initial_qty},
            ),
            "item": stock.to_localized_dict(locale, engine.localizer),
        }

    @app.get("/skus/{sku}")
    def get_sku(
        sku: str,
        lang: str | None = Query(default=None),
        accept_language: str | None = Header(default=None),
    ) -> dict[str, object]:
        locale = _pick_locale(engine, lang, accept_language)
        stock = engine.get_stock(sku)
        return {
            "locale": locale,
            "message": engine.localizer.translate(
                "inventory.fetched", locale=locale, params={"sku": stock.sku}
            ),
            "item": stock.to_localized_dict(locale, engine.localizer),
        }

    @app.post("/skus/{sku}/restock")
    def restock_sku(
        sku: str,
        payload: RestockPayload,
        lang: str | None = Query(default=None),
        accept_language: str | None = Header(default=None),
    ) -> dict[str, object]:
        locale = _pick_locale(engine, lang, accept_language)
        stock = engine.restock(sku, payload.quantity, actor="api")
        return {
            "locale": locale,
            "message": engine.localizer.translate(
                "inventory.restocked",
                locale=locale,
                params={
                    "sku": stock.sku,
                    "quantity": payload.quantity,
                    "available": stock.available_qty,
                },
            ),
            "item": stock.to_localized_dict(locale, engine.localizer),
        }

    @app.post("/reservations", status_code=201)
    def create_reservation(
        payload: CreateReservationPayload,
        lang: str | None = Query(default=None),
        accept_language: str | None = Header(default=None),
    ) -> dict[str, object]:
        locale = _pick_locale(engine, lang, accept_language)
        reservation = engine.reserve_many(
            order_id=payload.order_id,
            idempotency_key=payload.idempotency_key,
            items=[
                ReservationItemRequest(sku=item.sku, quantity=item.quantity)
                for item in payload.items
            ],
            ttl_seconds=payload.ttl_seconds,
            locale=locale,
            actor="api",
        )
        return {
            "locale": locale,
            "message": engine.localizer.translate(
                "reservation.created",
                locale=locale,
                params={
                    "item_count": len(reservation.items),
                    "order_id": reservation.order_id,
                    "expires_at": reservation.expires_at.isoformat(),
                },
            ),
            "reservation": reservation.to_localized_dict(locale, engine.localizer),
        }

    @app.get("/reservations/{reservation_id}")
    def get_reservation(
        reservation_id: str,
        lang: str | None = Query(default=None),
        accept_language: str | None = Header(default=None),
    ) -> dict[str, object]:
        locale = _pick_locale(engine, lang, accept_language)
        reservation = engine.get_reservation(reservation_id)
        return {
            "locale": locale,
            "message": engine.localizer.translate(
                "reservation.fetched",
                locale=locale,
                params={"reservation_id": reservation.reservation_id},
            ),
            "reservation": reservation.to_localized_dict(locale, engine.localizer),
        }

    @app.post("/reservations/{reservation_id}/confirm")
    def confirm_reservation(
        reservation_id: str,
        lang: str | None = Query(default=None),
        accept_language: str | None = Header(default=None),
    ) -> dict[str, object]:
        locale = _pick_locale(engine, lang, accept_language)
        reservation = engine.confirm_reservation(reservation_id, actor="api")
        return {
            "locale": locale,
            "message": engine.localizer.translate(
                "reservation.confirmed",
                locale=locale,
                params={
                    "reservation_id": reservation.reservation_id,
                    "order_id": reservation.order_id,
                },
            ),
            "reservation": reservation.to_localized_dict(locale, engine.localizer),
        }

    @app.post("/reservations/{reservation_id}/release")
    def release_reservation(
        reservation_id: str,
        lang: str | None = Query(default=None),
        accept_language: str | None = Header(default=None),
    ) -> dict[str, object]:
        locale = _pick_locale(engine, lang, accept_language)
        reservation = engine.release_reservation(reservation_id, actor="api")
        return {
            "locale": locale,
            "message": engine.localizer.translate(
                "reservation.released",
                locale=locale,
                params={
                    "reservation_id": reservation.reservation_id,
                    "order_id": reservation.order_id,
                },
            ),
            "reservation": reservation.to_localized_dict(locale, engine.localizer),
        }

    @app.post("/sweeper/run")
    def run_sweeper_once(
        lang: str | None = Query(default=None),
        accept_language: str | None = Header(default=None),
    ) -> dict[str, object]:
        locale = _pick_locale(engine, lang, accept_language)
        result = sweeper.sweep_once()
        return {
            "locale": locale,
            "message": engine.localizer.translate(
                "sweeper.cycle_completed",
                locale=locale,
                params={
                    "scanned": result.scanned,
                    "expired": result.expired,
                    "skipped": result.skipped,
                    "errors": result.errors,
                    "duration_ms": result.duration_ms,
                },
            ),
            "result": {
                "scanned": result.scanned,
                "expired": result.expired,
                "skipped": result.skipped,
                "errors": result.errors,
                "duration_ms": result.duration_ms,
            },
        }

    return app
