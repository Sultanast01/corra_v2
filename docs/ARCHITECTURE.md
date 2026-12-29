# Corra: architecture and design

## 1. Overview

```
 Browser (server-rendered pages + a little JS)
        │  HTTPS, session cookie, CSRF token
        ▼
 Flask routes (corra/routes.py)
   • checks login, CSRF and rate limits
   • validates input (validators.py)
        │
        ▼
 Services (business rules)            ┌──────────────────────────────┐
   AuthService      TransferService ──┼─► BankClient (simulated NIP)  │
   InsightsService  files             │   with timeout + circuit     │
        │                             │   breaker (resilience.py)    │
        ▼                             └──────────────────────────────┘
 Repositories (CRUD, SQL lives here)
        │
        ▼
 SQLite database (schema.sql): constraints + append-only ledger
```

Each layer only talks to the one below it. Pages never write SQL, and SQL never decides business rules. That makes each part easy to test on its own.

## 2. How the brief's requirements are met

| Requirement | Where |
|---|---|
| **OOP** | `models.py`: `Money` value object; `Account` base class with `CustomerAccount` / `SystemAccount` subclasses (inheritance + polymorphic `can_afford`); `BankClient` abstract base class with `SimulatedBankClient`; service and repository classes |
| **Database** | SQLite with foreign keys, CHECK constraints and triggers (`schema.sql`) |
| **CRUD** | Beneficiaries: create, list, edit nickname, delete. Users: create and update profile. Transactions: create and read (never edited, like a real bank) |
| **Validation** | `validators.py`: phone, names, email, password strength, PIN (rejects 1234-style PINs), amounts, account numbers. Errors are shown next to each field |
| **Exception handling** | `exceptions.py`: a `CorraError` hierarchy (e.g. `InsufficientFundsError`, `PinLockedError`). One error handler turns them into friendly pages or JSON. Unexpected errors are logged, never shown raw |
| **Functions** | Pure helpers such as `transfer_fee`, `clean_phone`, `call_with_timeout` |
| **File handling** | CSV statement export (also saved to `instance/exports`), CSV recipient import with per-line error reports, rotating log file |
| **GUI / web interface** | Flask + Jinja + hand-written CSS design system (no framework), mobile-first, with Corra branding |
| **Testing** | 42 pytest tests (`tests/`) |
| **Documentation** | README, this file, DEPLOYMENT.md, docstrings |
| **Pandas/NumPy, Matplotlib** | `services/insights.py` |

## 3. How money is kept safe

**Whole kobo, never floats.** ₦25,000.50 is stored as `2500050`. `Money` refuses floats, so `0.1 + 0.2` rounding errors can't happen.

**Double-entry ledger.** Every movement writes ledger lines that add up to zero. For example, sending ₦5,000 to GTBank with a ₦10 fee writes:

| Account | Amount |
|---|---|
| Customer | −₦5,010 |
| NIP settlement | +₦5,000 |
| Fees | +₦10 |

`Ledger.post` refuses unbalanced lines. The `ledger_health` view and `/api/health` prove that every balance equals the sum of its ledger lines.

**The database protects itself.** Even buggy code can't break these rules:
- Triggers block any UPDATE or DELETE on `ledger_entries` (append-only).
- A CHECK constraint stops customer balances going below zero.

**One writer at a time.** Money movements run inside `BEGIN IMMEDIATE`, which takes SQLite's write lock before reading the balance. Two transfers can't both see the same ₦10,000. Tested with 30 threads: exactly 20 transfers of ₦500 succeed from ₦10,000.

**No double charges.** Each review screen gets a fresh idempotency key. If the form is submitted twice (double tap, refresh, retry), the second request returns the first transaction. The database enforces this with `UNIQUE(account_id, idempotency_key)`.

**Failures are refunded exactly once.** A failed transfer posts a reversal of amount + fee. A repeat "failed" message changes nothing because the status is checked first.

## 4. How Corra avoids crashing

| Problem | Protection |
|---|---|
| Other bank is slow | `call_with_timeout`: after 8 s the transfer is marked *pending*, never guessed |
| Other bank is down | `CircuitBreaker`: after 5 failures, stop calling for 30 s and keep transfers pending |
| Pending transfers | Reconciler thread (every 30 s) and `flask --app corra reconcile` settle or refund them |
| Database busy | WAL mode + 15 s busy timeout |
| Brute force | Login rate limit (5 per 15 min); PIN locks for 30 min after 3 wrong tries |
| Spam transfers | 10 per minute per user |
| Forged forms (CSRF) | Every POST needs the session's CSRF token |
| Huge uploads | 256 KB request limit |
| Unexpected error | Logged to `instance/logs/corra.log`; the user sees a calm error page |
| Security headers | Content-Security-Policy (no inline scripts), X-Frame-Options DENY, nosniff, same-origin referrer, no-store caching, HttpOnly + SameSite cookies |

## 5. Data model

- **users**: id, full_name, phone (unique), email, password_hash (scrypt), pin_hash, pin_attempts, pin_locked_until
- **accounts**: id, kind (customer/system/pocket/rewards), icon and goal_kobo for pockets, account_number (unique), account_name, user_id, tier, balance_kobo (CHECK ≥ 0 for customers), status
- **transactions**: reference, account_id, type, direction, amount_kobo, fee_kobo, status (pending/successful/failed), counterparty, narration, category, idempotency_key, related_id, timestamps
- **ledger_entries**: transaction_id, account_id, amount_kobo (append-only)
- **beneficiaries**: user_id, name, bank_code, bank_name, account_number, nickname (unique per user + bank + number)
- **cards**: user_id, kind (virtual/physical, one each), last4, expiry, status, frozen, online_enabled, abroad_enabled, delivery_address. The full card number and CVV are **never stored**: they are worked out on demand from the server's secret key (HMAC), are Luhn-valid, and are shown only after the PIN.
- **notifications**: user_id, kind (money/security/savings/bill/card), title, body, link, read_at
- **sessions**: user_id, token_hash (the browser holds the token, the database only its SHA-256), device, ip, last_seen, revoked_at. Every page checks the row is still live, which is what makes "log out other devices" and logout real.

- **users** also hold **referral_code** (unique, e.g. CRK7Q2MD, no look-alike characters) and **referred_by**.

**Rewards** live in a separate rewards wallet per user (an account of kind `rewards`), paid from Corra's REWARDS system book. Each reward's idempotency key names what earned it (`cashback-<bill id>`, `referral-join-<friend id>`, `goal-save-2027-W02`), so the database itself refuses to pay the same reward twice. Cashback is worked out inside the bill's own write transaction, so a bill and its cashback succeed or fail together.

Savings pockets, bills and card payments all go through the same double-entry ledger (`services/money.py`). Moves between Main and a pocket are free, don't count as spending and don't use up the daily limit; bills and card payments do. Bills settle to a BILLS system account and card fees to FEES, so the books always add up to zero.

## 6. Fees and limits

| | |
|---|---|
| Corra → Corra | Free |
| Other banks, up to ₦5,000 | ₦10 |
| Up to ₦50,000 | ₦25 |
| Above ₦50,000 | ₦50 |
| Physical card | ₦1,500 one-off |
| Bills, pockets | Free |
| Cashback | 1% (5% on Wednesdays), max ₦20 per bill |
| Referral | ₦500 each on the friend's first bill of ₦300+, then ₦100 each for up to 5 more |
| Weekly goals | ₦50 each, once a week |
| Daily limit | Tier 1 ₦50,000 · Tier 2 ₦200,000 · Tier 3 ₦5,000,000 (counted from Lagos midnight) |

## 7. Moving to a real bank partner

Swap `SimulatedBankClient` for a class that calls a provider such as Monnify, Nomba or Anchor. It must implement the same `BankClient` methods (`name_enquiry`, `send_transfer`, `query_status`). Nothing else changes. For many users, move from SQLite to PostgreSQL: the repositories are the only place with SQL.
