# Inventory Reservation Engine — D2C Ethnic-Wear E-Commerce

Concurrency-safe inventory reservation module built for a D2C ethnic-wear storefront (**VastraKala**). Prevents overselling during festive flash sales, automatically releases expired checkout holds via a background sweeper, preserves full stock-conservation invariants with an audit ledger, and supports **English (`en`), Hindi (`hi`), and Gujarati (`gu`)** localization from day one with zero hard-coded user-facing strings.

> See [DESIGN.md](DESIGN.md) for the data model, state machine, concurrency algorithms, localization architecture, and edge-case analysis.

---

## Key Features

- **Zero Overselling Under Contention:** Combines SQLite WAL mode + `BEGIN IMMEDIATE` write serialization, optimistic **Compare-And-Swap (`version`)** updates, and SQL `CHECK (qty >= 0)` invariants.
- **Deadlock-Free Multi-Item Carts:** Normalizes duplicate SKUs, sorts line items lexicographically by SKU before locking/updating, and commits all-or-nothing.
- **Idempotent Checkout Calls:** Unique `idempotency_key` deduplicates concurrent retries (returns the original reservation) and rejects payload mismatches with a localized `409` error.
- **Automatic Expiry Sweeper:** Daemon thread (`ExpirySweeper`) periodically expires stale `ACTIVE` reservations in bounded, short transactions with clean `start()` / `stop()` lifecycle and metrics.
- **Lazy Expiry Protection:** `confirm_reservation()` checks `expires_at` directly inside the transaction so late payment webhooks cannot resurrect expired holds even before the next sweep cycle.
- **Built-in Audit Ledger:** Append-only `inventory_events` table logs every `RESTOCK`, `RESERVE`, `CONFIRM`, `RELEASE`, and `EXPIRE` delta.
- **Day-One Localization (`en` / `hi` / `gu`):** All user-facing messages, statuses, event labels, errors, and catalog display names resolve from JSON message catalogs with BCP-47 `Accept-Language` negotiation (`gu-IN` → `gu` → `en`).

---

## Project Structure

```text
.
├── DESIGN.md                         # Architecture & design note
├── pyproject.toml                    # Package metadata & pytest config
├── docs/
│   └── test-report.png               # Screenshot of passing pytest report
├── src/reservation_engine/
│   ├── config.py                     # EngineConfig (TTL, retries, sweep interval, locale)
│   ├── clock.py                      # SystemClock & deterministic ManualClock
│   ├── i18n.py                       # Localizer (BCP-47 negotiation, fallback, interpolation)
│   ├── exceptions.py                 # Typed errors carrying i18n message keys
│   ├── models.py                     # SkuStock, Reservation, SweepResult, enums
│   ├── db.py                         # SQLite WAL setup, schema & CHECK constraints
│   ├── repository.py                 # Parameterized SQL & optimistic CAS helpers
│   ├── service.py                    # Core InventoryReservationService
│   ├── sweeper.py                    # Background ExpirySweeper daemon
│   ├── seed.py                       # Sample ethnic-wear SKU catalog (i18n keys)
│   ├── api.py                        # Optional FastAPI REST layer
│   └── locales/
│       ├── en.json                   # English catalog
│       ├── hi.json                   # Hindi catalog (हिन्दी)
│       └── gu.json                   # Gujarati catalog (ગુજરાતી)
└── tests/
    ├── conftest.py
    ├── test_reservations.py          # Lifecycle, atomicity, ledger & SQL CHECK tests
    ├── test_concurrency.py           # Parallel barrier stress tests proving no overselling
    ├── test_expiry_sweeper.py        # Sweeper, lazy expiry & confirm-vs-expire race tests
    ├── test_i18n.py                  # Parity, script, negotiation & payload tests
    └── test_api.py                   # FastAPI endpoint & concurrent HTTP checkout tests
```

---

## Setup & Installation

**Requirements:** Python **3.11+**. The core engine uses **only the Python standard library** (`sqlite3`, `threading`, `json`, `uuid`, `datetime`).

```bash
# 1. Clone the repository
git clone https://github.com/varungandhi29/inventory-reservation-engine.git
cd inventory-reservation-engine

# 2. (Recommended) Create and activate a virtual environment
python -m venv .venv
# Windows (PowerShell):
.venv\Scripts\Activate.ps1
# macOS / Linux:
# source .venv/bin/activate

# 3. Install package with optional API and test dependencies
pip install -e ".[api,dev]"
```

---

## Quick Usage (Python Module)

```python
from reservation_engine import (
    EngineConfig,
    ExpirySweeper,
    InventoryReservationService,
    seed_sample_catalog,
)

config = EngineConfig(db_path="store.db", default_ttl_seconds=900, sweep_interval_seconds=5.0)
service = InventoryReservationService(config=config)
seed_sample_catalog(service)

with ExpirySweeper(service) as sweeper:
    reservation = service.reserve(
        order_id="ORD-2026-001",
        sku="SAREE-BANARASI-GOLD-FS",
        quantity=2,
        idempotency_key="checkout-uuid-123",
        locale="gu-IN",
    )
    print(reservation.to_localized_dict("gu"))

    confirmed = service.confirm_reservation(reservation.reservation_id)
    print(confirmed.status.label("hi"))  # पुष्ट
```

---

## Running the REST API (Optional)

```bash
uvicorn reservation_engine.api:create_app --factory --reload --port 8000
```

Interactive OpenAPI docs are available at `http://127.0.0.1:8000/docs`.

| Method | Endpoint | Description |
| :--- | :--- | :--- |
| `GET` | `/health` | Service status and supported locales |
| `GET` | `/skus` | List all SKUs with localized name/color labels |
| `POST` | `/skus` | Register a new SKU |
| `GET` | `/skus/{sku}` | Fetch current stock snapshot |
| `POST` | `/skus/{sku}/restock` | Add warehouse stock |
| `POST` | `/reservations` | Atomically reserve one or more SKUs |
| `GET` | `/reservations/{id}` | Fetch reservation details |
| `POST` | `/reservations/{id}/confirm` | Confirm active hold into committed stock |
| `POST` | `/reservations/{id}/release` | Release active hold back to available stock |
| `POST` | `/sweeper/run` | Trigger an immediate expiry sweep pass |

Pass `?lang=en|hi|gu` or the `Accept-Language: hi-IN` / `gu-IN` header on any request.

Example localized error (`Accept-Language: gu-IN` when stock is insufficient):

```json
{
  "error": {
    "code": "INSUFFICIENT_STOCK",
    "message_key": "error.insufficient_stock",
    "message": "'LEHENGA-MIRROR-PINK-S' માટે પૂરતો સ્ટોક નથી. માંગ 3, ઉપલબ્ધ 1.",
    "locale": "gu",
    "params": {
      "sku": "LEHENGA-MIRROR-PINK-S",
      "requested": 3,
      "available": 1
    }
  }
}
```

---

## Running Automated Tests

```bash
python -m pytest -v --tb=short
```

The suite covers:
- **Flash-sale concurrency:** 50 parallel threads behind a `threading.Barrier` racing for 5 units → exactly 5 succeed, 45 receive `InsufficientStockError`.
- **Variable-quantity & mixed storms:** 40 concurrent variable-qty orders and 30 concurrent reserve/confirm/release threads verifying `total == available + reserved + committed` and exact ledger reconciliation.
- **Idempotency races:** 12 simultaneous requests sharing the same `idempotency_key` produce 1 reservation and 1 deduction.
- **Deadlock freedom:** Opposing `[KURTA, SAREE]` vs `[SAREE, KURTA]` carts run concurrently without deadlocks.
- **Auto-expiry & races:** Deterministic `ManualClock` tests, background `ExpirySweeper` thread auto-release, lazy expiry in `confirm_reservation()`, and 20 parallel confirm-vs-expire races.
- **Localization parity:** 100% key and `{placeholder}` parity across `en`, `hi`, and `gu`, native Devanagari/Gujarati script verification, and `Accept-Language` negotiation.
- **REST API integration:** Full lifecycle and concurrent HTTP checkout requests.

### Passing Test Report

![Passing pytest report](docs/test-report.png)

---

## Localization Guide

To add or update copy:
1. Add the message key to `src/reservation_engine/locales/en.json`, `hi.json`, and `gu.json`.
2. Keep identical `{placeholder}` names across all three catalogs.
3. Run `pytest tests/test_i18n.py` — parity and placeholder mismatches fail fast in CI.
4. For production PostgreSQL deployment, replace SQLite's `BEGIN IMMEDIATE` with `SELECT ... FROM skus WHERE sku IN (...) ORDER BY sku FOR UPDATE` while keeping the `version` CAS guard and `CHECK` constraints intact.
