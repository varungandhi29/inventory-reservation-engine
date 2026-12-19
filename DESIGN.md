# Design Note — Inventory Reservation Engine

**Context:** Stage 1 · Core Engineering for a D2C ethnic-wear brand (e.g. festive drops, flash sales, limited-edition handloom SKUs).  
**Goals:** Reserve stock accurately against orders, guarantee **zero overselling** under concurrent load, automatically release expired holds, and support **English (`en`), Hindi (`hi`), and Gujarati (`gu`)** localization from day one with no hard-coded user-facing strings.

---

## 1. Data Model

All state lives in a relational database (SQLite in WAL mode by default; schema maps directly to PostgreSQL with `BIGSERIAL`/`TIMESTAMPTZ` and `SELECT ... FOR UPDATE`).

### `skus` (Inventory Source of Truth)
| Column | Type | Constraints / Purpose |
| :--- | :--- | :--- |
| `sku` | `TEXT` PK | Canonical variant code, e.g. `SAREE-BANARASI-GOLD-FS` |
| `name_key` | `TEXT` NOT NULL | i18n message key for localized product title (never raw English text) |
| `size` | `TEXT` NOT NULL | Size code (`XS`, `S`, `M`, `L`, `XL`, `FS`) |
| `color_key` | `TEXT` NOT NULL | i18n message key for localized color name |
| `available_qty` | `INTEGER` NOT NULL | Sellable stock right now (`CHECK (available_qty >= 0)`) |
| `reserved_qty` | `INTEGER` NOT NULL | Held by active reservations (`CHECK (reserved_qty >= 0)`) |
| `committed_qty` | `INTEGER` NOT NULL | Confirmed/paid orders (`CHECK (committed_qty >= 0)`) |
| `version` | `INTEGER` NOT NULL | Optimistic concurrency token, incremented on every mutation (`>= 0`) |
| `updated_at` | `TEXT` NOT NULL | ISO-8601 UTC timestamp |

**Global Stock Conservation Invariant (per SKU):**
$$T_{\text{sku}} = \text{available\_qty} + \text{reserved\_qty} + \text{committed\_qty}$$
Only explicit `restock` (or administrative adjustment) changes $T_{\text{sku}}$. Every `reserve`, `confirm`, `release`, and `expire` strictly preserves $T_{\text{sku}}$.

### `reservations` (Order Hold Header)
| Column | Type | Constraints / Purpose |
| :--- | :--- | :--- |
| `reservation_id` | `TEXT` PK | UUID v4 |
| `order_id` | `TEXT` NOT NULL | External order/checkout reference |
| `idempotency_key` | `TEXT` UNIQUE NOT NULL | Deduplicates client retries / double-taps |
| `status` | `TEXT` NOT NULL | `ACTIVE`, `CONFIRMED`, `RELEASED`, `EXPIRED` |
| `locale` | `TEXT` NOT NULL | BCP-47 locale captured at creation (`en`, `hi`, `gu`) |
| `expires_at` | `TEXT` NOT NULL | ISO-8601 UTC deadline (`created_at + ttl_seconds`) |
| `version` | `INTEGER` NOT NULL | Optimistic concurrency token for state transitions |
| `created_at` / `updated_at` | `TEXT` NOT NULL | ISO-8601 UTC timestamps |
| `resolved_at` | `TEXT` NULL | Timestamp when moved to terminal state |

Indexed on `(status, expires_at)` for fast background sweeper scans and `(order_id)` for lookups.

### `reservation_items` (Line Items)
| Column | Type | Constraints / Purpose |
| :--- | :--- | :--- |
| `id` | `INTEGER` PK | Auto-increment row ID |
| `reservation_id` | `TEXT` FK | References `reservations(reservation_id)` (`ON DELETE CASCADE`) |
| `sku` | `TEXT` FK | References `skus(sku)` |
| `quantity` | `INTEGER` NOT NULL | `CHECK (quantity > 0)` |
| `UNIQUE(reservation_id, sku)` | | Duplicate lines are merged before insert |

### `inventory_events` (Immutable Audit Ledger)
Append-only log recording `event_id`, `sku`, `reservation_id`, `event_type` (`RESTOCK`, `RESERVE`, `CONFIRM`, `RELEASE`, `EXPIRE`), `delta_available`, `delta_reserved`, `delta_committed`, `version_after`, `actor`, `created_at`. Enables reconciliation and dispute debugging.

---

## 2. Reservation State Machine

```text
         reserve()
(none) ──────────────► ACTIVE
                         │
        ┌────────────────┼────────────────┐
        │ confirm()      │ release()      │ expire() (sweeper or lazy check)
        ▼                ▼                ▼
    CONFIRMED         RELEASED         EXPIRED
   (terminal)        (terminal)       (terminal)
```

All terminal states are immutable. Re-confirming an already `CONFIRMED` reservation is idempotent (returns current state). Confirming an `EXPIRED` or `RELEASED` reservation fails with a localized conflict error (`error.reservation_not_active`).

---

## 3. Key Algorithms

### A. Concurrency-Safe Reserve (Dual Defense: Serialized Write Transaction + Optimistic Version CAS + DB CHECK)
1. **Normalize & validate**: Merge duplicate SKUs in a multi-item cart, sort line items lexicographically by `sku` (eliminates lock-order deadlocks on multi-item carts), validate `quantity > 0` and `ttl_seconds > 0`.
2. **Idempotency check**: Inside the transaction, check `idempotency_key`. If found and line items match, return the existing reservation (no double deduction). If found with different order/items, raise `IdempotencyConflictError`.
3. **Retry loop** (up to `max_retries` with jittered exponential backoff on `ConflictError` / SQLite `SQLITE_BUSY`):
   - Begin write transaction (`BEGIN IMMEDIATE` serializes writers cleanly in SQLite).
   - Read current `skus` rows for all requested SKUs (including `available_qty`, `version`).
   - Verify every SKU exists and has `available_qty >= qty`. If any fails, abort immediately with zero partial holds.
   - For each SKU in sorted order, execute **Optimistic Compare-And-Swap (CAS)**:
     ```sql
     UPDATE skus
     SET available_qty = available_qty - :qty,
         reserved_qty  = reserved_qty  + :qty,
         version       = version       + 1,
         updated_at    = :now
     WHERE sku = :sku
       AND version = :expected_version
       AND available_qty >= :qty;
     ```
   - Assert `rowcount == 1`. If `0`, roll back and retry.
   - Insert `reservations` row, `reservation_items` rows, and `inventory_events` audit entries.
   - `COMMIT`.
4. **PostgreSQL portability**: Replacing `BEGIN IMMEDIATE` with `SELECT ... FROM skus WHERE sku IN (...) ORDER BY sku FOR UPDATE` gives identical semantics across distributed app servers while retaining the `version` CAS guard and `CHECK` constraints as defense-in-depth.

### B. Atomic Terminal Transitions (`confirm`, `release`, `expire`)
1. Guard the header row with CAS:
   ```sql
   UPDATE reservations
   SET status = :target_status,
       version = version + 1,
       updated_at = :now,
       resolved_at = :now
   WHERE reservation_id = :id
     AND status = 'ACTIVE'
     AND version = :expected_version;
   ```
2. Only if `rowcount == 1` do we move stock across buckets:
   - `confirm`: `reserved_qty -= qty`, `committed_qty += qty` (also re-checks `now < expires_at` so late webhooks cannot resurrect expired holds).
   - `release` / `expire`: `reserved_qty -= qty`, `available_qty += qty`.
3. Because both header transition and stock adjustment share one transaction, a concurrent `confirm()` and sweeper `expire()` race resolves cleanly: **exactly one commits** and the other receives a conflict/no-op.

### C. Background Expiry Sweeper
- Runs on a daemon thread using `threading.Event.wait(interval)` for responsive, leak-free shutdown (`start()` / `stop()`).
- Each cycle calls `sweep_once(batch_size)`:
  - Selects up to `batch_size` `ACTIVE` reservation IDs with `expires_at <= clock.now()`, ordered by `expires_at ASC`.
  - Transitions each ID in its own short transaction via `expire_reservation(id)` so lock hold time stays minimal and a single conflict never aborts the whole batch.
  - Records structured `SweepResult` metrics (`scanned`, `expired`, `skipped`, `errors`, `duration_ms`).
- **Injectable `Clock` protocol** lets tests advance time deterministically without `time.sleep`.

---

## 4. Localization Architecture (`en` / `hi` / `gu`)

- Zero hard-coded user-facing strings anywhere in domain logic, exceptions, API responses, or seed data.
- Every exception carries `(message_key, params, http_status)` — e.g. `InsufficientStockError(sku="...", requested=3, available=1)` maps to `error.insufficient_stock`.
- Message catalogs live in `src/reservation_engine/locales/{en,hi,gu}.json` using structured dot-keys and `{named}` placeholders.
- **BCP-47 negotiation & fallback**: Normalizes `Accept-Language` headers (respecting `q=` weights) and explicit `locale` parameters (e.g. `gu-IN` → `gu` → `en`, `hi-IN` → `hi` → `en`).
- Automated tests enforce **100% key and placeholder parity** across `en`, `hi`, and `gu`, and scan source modules to guard against hard-coded user-facing messages.

---

## 5. Edge Cases Handled

1. **Overselling flash-sale burst**: 50 threads racing for the last 5 pieces → exactly 5 succeed, 45 get localized `error.insufficient_stock`, `available == 0`, `reserved == 5`.
2. **Multi-item partial failure**: Cart asks for 1 available kurta + 10 unavailable dupattas → transaction rolls back; kurta stock is untouched.
3. **Deadlock on opposing cart orders**: Cart A requests `[KURTA, SAREE]` while Cart B requests `[SAREE, KURTA]` → canonical sorted SKU ordering eliminates circular wait.
4. **Duplicate retry / flaky mobile network**: Same `idempotency_key` sent concurrently by 10 threads → only one reservation is created and stock is deducted once. Same key with mismatched payload → `IdempotencyConflictError`.
5. **Confirm vs. Expire race**: Payment webhook confirms right as the sweeper expires the hold → CAS guarantees exactly one wins; stock never double-restores or leaks.
6. **Confirm after deadline before sweeper runs**: `confirm()` checks `expires_at <= now` itself, lazily expiring the hold and rejecting confirmation instead of relying purely on sweeper lag.
7. **Double release / double sweep**: Releasing or expiring a terminal reservation is safely handled without double-crediting `available_qty`.
8. **Invalid inputs**: Zero/negative quantity, negative TTL, empty cart, unknown SKU, blank `order_id` or `idempotency_key` all raise typed, localized `ValidationError` / `SkuNotFoundError`.
9. **Unsupported locale**: Requesting `fr-FR` or `ta-IN` gracefully falls back to the configured default locale (`en`).
10. **Negative stock / corrupted writes**: Enforced at the SQL layer via `CHECK` constraints so even buggy callers cannot persist negative counts.
