-- Corra database schema (SQLite).
-- The database itself enforces the money rules, so they hold even if the Python code has a bug:
--   * amounts are whole kobo (INTEGER), never floats
--   * a customer balance can never go below zero (CHECK)
--   * one request = one transaction (UNIQUE idempotency key per account)
--   * the ledger can't be edited or deleted (triggers)

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS users (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    full_name         TEXT    NOT NULL CHECK (length(full_name) BETWEEN 2 AND 120),
    phone             TEXT    NOT NULL UNIQUE CHECK (length(phone) = 11),
    email             TEXT    UNIQUE,
    password_hash     TEXT    NOT NULL,
    pin_hash          TEXT,
    pin_failed_count  INTEGER NOT NULL DEFAULT 0 CHECK (pin_failed_count >= 0),
    pin_locked_until  TEXT,
    referral_code     TEXT    UNIQUE,                        -- e.g. CRK7Q2MD, shared to invite friends
    referred_by       INTEGER REFERENCES users(id),           -- who invited this user (if anyone)
    created_at        TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE IF NOT EXISTS accounts (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         INTEGER REFERENCES users(id) ON DELETE RESTRICT,
    kind            TEXT    NOT NULL DEFAULT 'customer' CHECK (kind IN ('customer', 'system', 'pocket', 'rewards')),
    system_code     TEXT    UNIQUE,
    account_number  TEXT    NOT NULL UNIQUE CHECK (length(account_number) = 10),
    account_name    TEXT    NOT NULL,
    balance_kobo    INTEGER NOT NULL DEFAULT 0,
    status          TEXT    NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'frozen', 'closed')),
    tier            INTEGER NOT NULL DEFAULT 1 CHECK (tier BETWEEN 1 AND 3),
    icon            TEXT,                                   -- savings pockets only
    goal_kobo       INTEGER CHECK (goal_kobo IS NULL OR goal_kobo > 0),
    created_at      TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    CHECK (kind = 'system' OR balance_kobo >= 0),
    CHECK (kind = 'system' OR user_id IS NOT NULL)
);

CREATE TABLE IF NOT EXISTS transactions (
    id                    INTEGER PRIMARY KEY AUTOINCREMENT,
    reference             TEXT    NOT NULL UNIQUE,
    account_id            INTEGER NOT NULL REFERENCES accounts(id),
    type                  TEXT    NOT NULL CHECK (type IN ('transfer_out', 'transfer_in', 'funding', 'reversal',
                                                       'pocket_transfer', 'bill', 'card_payment', 'fee', 'reward')),
    direction             TEXT    NOT NULL CHECK (direction IN ('debit', 'credit')),
    amount_kobo           INTEGER NOT NULL CHECK (amount_kobo > 0),
    fee_kobo              INTEGER NOT NULL DEFAULT 0 CHECK (fee_kobo >= 0),
    status                TEXT    NOT NULL CHECK (status IN ('pending', 'successful', 'failed', 'reversed')),
    counterparty_name     TEXT,
    counterparty_bank     TEXT,
    counterparty_account  TEXT,
    narration             TEXT    CHECK (narration IS NULL OR length(narration) <= 100),
    category              TEXT    NOT NULL DEFAULT 'Other',
    idempotency_key       TEXT,
    failure_reason        TEXT,
    related_id            INTEGER REFERENCES transactions(id),
    created_at            TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at            TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE (account_id, idempotency_key)
);
CREATE INDEX IF NOT EXISTS idx_tx_account_time ON transactions(account_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_tx_pending ON transactions(status, created_at) WHERE status = 'pending';

CREATE TABLE IF NOT EXISTS ledger_entries (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    transaction_id  INTEGER NOT NULL REFERENCES transactions(id),
    account_id      INTEGER NOT NULL REFERENCES accounts(id),
    amount_kobo     INTEGER NOT NULL CHECK (amount_kobo <> 0),
    created_at      TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
CREATE INDEX IF NOT EXISTS idx_ledger_account ON ledger_entries(account_id);
CREATE INDEX IF NOT EXISTS idx_ledger_tx ON ledger_entries(transaction_id);

CREATE TRIGGER IF NOT EXISTS ledger_no_update BEFORE UPDATE ON ledger_entries
BEGIN SELECT RAISE(ABORT, 'LEDGER_IS_APPEND_ONLY'); END;
CREATE TRIGGER IF NOT EXISTS ledger_no_delete BEFORE DELETE ON ledger_entries
BEGIN SELECT RAISE(ABORT, 'LEDGER_IS_APPEND_ONLY'); END;

-- Saved recipients (full CRUD in the app)
CREATE TABLE IF NOT EXISTS beneficiaries (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name            TEXT    NOT NULL,
    nickname        TEXT,
    bank_code       TEXT    NOT NULL,
    bank_name       TEXT    NOT NULL,
    account_number  TEXT    NOT NULL CHECK (length(account_number) = 10),
    created_at      TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE (user_id, bank_code, account_number)
);

-- Debit cards. The full card number and CVV are never stored: they're derived on demand from a
-- server secret (see services/cards.py), so a database leak exposes no usable card details.
CREATE TABLE IF NOT EXISTS cards (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id         INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind            TEXT    NOT NULL CHECK (kind IN ('virtual', 'physical')),
    last4           TEXT    NOT NULL CHECK (length(last4) = 4),
    expiry          TEXT    NOT NULL,                        -- MM/YY
    status          TEXT    NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'ordered', 'cancelled')),
    frozen          INTEGER NOT NULL DEFAULT 0 CHECK (frozen IN (0, 1)),
    online_enabled  INTEGER NOT NULL DEFAULT 1 CHECK (online_enabled IN (0, 1)),
    abroad_enabled  INTEGER NOT NULL DEFAULT 0 CHECK (abroad_enabled IN (0, 1)),
    delivery_address TEXT,
    created_at      TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE (user_id, kind)
);

-- In-app notifications (money in, failed transfers, bill tokens, new sign-ins…)
CREATE TABLE IF NOT EXISTS notifications (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    kind        TEXT    NOT NULL CHECK (kind IN ('money', 'security', 'savings', 'bill', 'card', 'reward')),
    title       TEXT    NOT NULL,
    body        TEXT    NOT NULL DEFAULT '',
    link        TEXT,
    read_at     TEXT,
    created_at  TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
CREATE INDEX IF NOT EXISTS idx_notifications_user ON notifications(user_id, created_at DESC);

-- Signed-in devices. Each login gets a row; the session cookie only works while its row isn't revoked,
-- so "Log out other devices" really does end them.
CREATE TABLE IF NOT EXISTS sessions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    token_hash  TEXT    NOT NULL UNIQUE,
    device      TEXT    NOT NULL,
    ip          TEXT,
    created_at  TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    last_seen   TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    revoked_at  TEXT
);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id, revoked_at);

-- Corra's own books: fee income, money in transit to other banks, money arriving from them
INSERT OR IGNORE INTO accounts (kind, system_code, account_number, account_name) VALUES
    ('system', 'FEES',           '9000000001', 'Corra fee income'),
    ('system', 'NIP_SETTLEMENT', '9000000002', 'Outgoing transfers in transit'),
    ('system', 'FUNDING',        '9000000003', 'Incoming funding from other banks'),
    ('system', 'BILLS',          '9000000004', 'Bill payments owed to billers'),
    ('system', 'CARDS',          '9000000005', 'Card payments owed to the card network'),
    ('system', 'REWARDS',        '9000000006', 'Cashback and referral rewards paid by Corra');

-- Any row here means a balance disagrees with its ledger (used by the health check and tests)
CREATE VIEW IF NOT EXISTS ledger_health AS
    SELECT a.id, a.account_number, a.balance_kobo, COALESCE(SUM(l.amount_kobo), 0) AS ledger_total
      FROM accounts a LEFT JOIN ledger_entries l ON l.account_id = a.id
     GROUP BY a.id
    HAVING a.balance_kobo <> COALESCE(SUM(l.amount_kobo), 0);

-- Schema version 3 (v2: pockets, bills, cards, notifications, sessions; v3: rewards and referrals).
PRAGMA user_version = 3;
