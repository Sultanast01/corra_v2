"""Repositories: the only place that writes SQL. Each class handles one table (Create, Read, Update, Delete).

Keeping SQL here means services stay readable, and every query uses parameters (?) so SQL
injection is impossible.
"""
from __future__ import annotations

import secrets
import sqlite3
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from .exceptions import AlreadyExistsError, NotFoundError
from .models import Account, Beneficiary, Card, CustomerAccount, Device, Notification, PocketAccount, Transaction, User


LAGOS = ZoneInfo("Africa/Lagos")


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def new_reference(prefix: str = "CRA") -> str:
    return f"{prefix}{datetime.now(timezone.utc):%y%m%d%H%M%S}{secrets.token_hex(3).upper()}"


class BaseRepository:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn


class UserRepository(BaseRepository):
    def create(self, full_name: str, phone: str, email: str | None, password_hash: str) -> int:
        try:
            cur = self.conn.execute(
                "INSERT INTO users(full_name, phone, email, password_hash) VALUES (?, ?, ?, ?)",
                (full_name, phone, email, password_hash))
        except sqlite3.IntegrityError as exc:
            raise AlreadyExistsError("An account with this phone number or email already exists.") from exc
        return cur.lastrowid

    def get(self, user_id: int) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()

    def get_by_phone(self, phone: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM users WHERE phone = ?", (phone,)).fetchone()

    def get_user(self, user_id: int) -> User:
        row = self.get(user_id)
        if not row:
            raise NotFoundError("User not found.")
        return User.from_row(row)

    def update_profile(self, user_id: int, full_name: str, email: str | None) -> None:
        try:
            self.conn.execute("UPDATE users SET full_name = ?, email = ? WHERE id = ?", (full_name, email, user_id))
            self.conn.execute("UPDATE accounts SET account_name = ? WHERE user_id = ?", (full_name, user_id))
        except sqlite3.IntegrityError as exc:
            raise AlreadyExistsError("That email is already used by another account.") from exc

    def by_referral_code(self, code: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM users WHERE referral_code = ?", (code,)).fetchone()

    def ensure_referral_code(self, user_id: int) -> str:
        """Every user gets a short code to share. Letters and digits that can't be misread (no 0/O, 1/I)."""
        row = self.conn.execute("SELECT referral_code FROM users WHERE id = ?", (user_id,)).fetchone()
        if row["referral_code"]:
            return row["referral_code"]
        alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
        for _ in range(20):
            code = "CR" + "".join(secrets.choice(alphabet) for _ in range(6))
            try:
                self.conn.execute("UPDATE users SET referral_code = ? WHERE id = ? AND referral_code IS NULL", (code, user_id))
                return self.conn.execute("SELECT referral_code FROM users WHERE id = ?", (user_id,)).fetchone()[0]
            except sqlite3.IntegrityError:
                continue
        raise RuntimeError("Could not allocate a referral code")

    def set_referred_by(self, user_id: int, referrer_id: int) -> None:
        self.conn.execute("UPDATE users SET referred_by = ? WHERE id = ? AND referred_by IS NULL", (referrer_id, user_id))

    def referrals(self, user_id: int) -> list[sqlite3.Row]:
        return self.conn.execute("SELECT id, full_name, created_at FROM users WHERE referred_by = ? ORDER BY id DESC", (user_id,)).fetchall()

    def set_password(self, user_id: int, password_hash: str) -> None:
        self.conn.execute("UPDATE users SET password_hash = ? WHERE id = ?", (password_hash, user_id))

    def set_pin(self, user_id: int, pin_hash: str) -> None:
        self.conn.execute("UPDATE users SET pin_hash = ?, pin_failed_count = 0, pin_locked_until = NULL WHERE id = ?",
                          (pin_hash, user_id))

    def record_pin_failure(self, user_id: int, count: int, locked_until: str | None) -> None:
        self.conn.execute("UPDATE users SET pin_failed_count = ?, pin_locked_until = ? WHERE id = ?",
                          (count, locked_until, user_id))


class AccountRepository(BaseRepository):
    def create_for_user(self, user_id: int, name: str) -> str:
        for _ in range(10):   # prototype account numbers: 80xxxxxxxx
            number = "80" + "".join(secrets.choice("0123456789") for _ in range(8))
            try:
                self.conn.execute("INSERT INTO accounts(user_id, account_number, account_name) VALUES (?, ?, ?)",
                                  (user_id, number, name))
                return number
            except sqlite3.IntegrityError:
                continue
        raise RuntimeError("Could not allocate an account number")

    def create_pocket(self, user_id: int, name: str, icon: str, goal_kobo: int | None) -> int:
        for _ in range(10):   # pockets get their own internal number: 81xxxxxxxx
            number = "81" + "".join(secrets.choice("0123456789") for _ in range(8))
            try:
                return self.conn.execute(
                    "INSERT INTO accounts(user_id, kind, account_number, account_name, icon, goal_kobo) VALUES (?, 'pocket', ?, ?, ?, ?)",
                    (user_id, number, name, icon, goal_kobo)).lastrowid
            except sqlite3.IntegrityError:
                continue
        raise RuntimeError("Could not allocate a pocket number")

    def rewards_for_user(self, user_id: int) -> Account:
        """The user's rewards wallet (cashback and referral bonuses), created the first time it's needed."""
        row = self.conn.execute("SELECT * FROM accounts WHERE user_id = ? AND kind = 'rewards'", (user_id,)).fetchone()
        if row:
            return Account.from_row(row)
        for _ in range(10):   # rewards wallets get an internal number: 82xxxxxxxx
            number = "82" + "".join(secrets.choice("0123456789") for _ in range(8))
            try:
                acc_id = self.conn.execute("INSERT INTO accounts(user_id, kind, account_number, account_name) VALUES (?, 'rewards', ?, 'Rewards')",
                                           (user_id, number)).lastrowid
                return Account.from_row(self.conn.execute("SELECT * FROM accounts WHERE id = ?", (acc_id,)).fetchone())
            except sqlite3.IntegrityError:
                continue
        raise RuntimeError("Could not allocate a rewards number")

    def pockets_for_user(self, user_id: int) -> list[PocketAccount]:
        rows = self.conn.execute("SELECT * FROM accounts WHERE user_id = ? AND kind = 'pocket' AND status != 'closed' ORDER BY id",
                                 (user_id,))
        return [Account.from_row(r) for r in rows]

    def pocket(self, user_id: int, pocket_id: int) -> PocketAccount:
        row = self.conn.execute("SELECT * FROM accounts WHERE id = ? AND user_id = ? AND kind = 'pocket' AND status != 'closed'",
                                (pocket_id, user_id)).fetchone()
        if not row:
            raise NotFoundError("Pocket not found.")      # also hides other people's pockets
        return Account.from_row(row)

    def update_pocket(self, pocket_id: int, name: str, icon: str, goal_kobo: int | None) -> None:
        self.conn.execute("UPDATE accounts SET account_name = ?, icon = ?, goal_kobo = ? WHERE id = ? AND kind = 'pocket'",
                          (name, icon, goal_kobo, pocket_id))

    def for_user(self, user_id: int) -> CustomerAccount:
        row = self.conn.execute("SELECT * FROM accounts WHERE user_id = ? AND kind = 'customer'", (user_id,)).fetchone()
        if not row:
            raise NotFoundError("Account not found.")
        return Account.from_row(row)

    def by_number(self, number: str) -> Account | None:
        row = self.conn.execute("SELECT * FROM accounts WHERE account_number = ?", (number,)).fetchone()
        return Account.from_row(row) if row else None

    def system_id(self, code: str) -> int:
        return self.conn.execute("SELECT id FROM accounts WHERE system_code = ?", (code,)).fetchone()["id"]

    def adjust_balance(self, account_id: int, delta_kobo: int) -> None:
        self.conn.execute("UPDATE accounts SET balance_kobo = balance_kobo + ? WHERE id = ?", (delta_kobo, account_id))

    def set_status(self, account_id: int, status: str) -> None:
        self.conn.execute("UPDATE accounts SET status = ? WHERE id = ?", (status, account_id))


class TransactionRepository(BaseRepository):
    def create(self, **fields) -> int:
        fields.setdefault("reference", new_reference())
        cols = ", ".join(fields)
        marks = ", ".join("?" for _ in fields)
        return self.conn.execute(f"INSERT INTO transactions({cols}) VALUES ({marks})", tuple(fields.values())).lastrowid

    def post_entry(self, tx_id: int, account_id: int, amount_kobo: int) -> None:
        """One ledger line, plus the matching balance change."""
        self.conn.execute("INSERT INTO ledger_entries(transaction_id, account_id, amount_kobo) VALUES (?, ?, ?)",
                          (tx_id, account_id, amount_kobo))
        AccountRepository(self.conn).adjust_balance(account_id, amount_kobo)

    def entries_total(self, tx_id: int) -> int:
        return self.conn.execute("SELECT COALESCE(SUM(amount_kobo), 0) AS t FROM ledger_entries WHERE transaction_id = ?",
                                 (tx_id,)).fetchone()["t"]

    def row(self, tx_id: int) -> sqlite3.Row:
        return self.conn.execute("SELECT * FROM transactions WHERE id = ?", (tx_id,)).fetchone()

    def by_idempotency_key(self, account_id: int, key: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM transactions WHERE account_id = ? AND idempotency_key = ?",
                                 (account_id, key)).fetchone()

    def get_for_user(self, tx_id: int, user_id: int) -> Transaction:
        row = self.conn.execute(
            """SELECT t.* FROM transactions t JOIN accounts a ON a.id = t.account_id
                WHERE t.id = ? AND a.user_id = ?""", (tx_id, user_id)).fetchone()
        if not row:
            raise NotFoundError("Transaction not found.")   # also hides other people's transactions
        return Transaction.from_row(row)

    def list_for_user(self, user_id: int, direction: str | None = None, status: str | None = None,
                      search: str | None = None, limit: int = 50, offset: int = 0, kind: str | None = None,
                      since: str | None = None) -> list[Transaction]:
        sql = ["SELECT t.* FROM transactions t JOIN accounts a ON a.id = t.account_id WHERE a.user_id = ? AND a.kind = 'customer'"]
        params: list = [user_id]
        if direction in ("debit", "credit"):
            sql.append("AND t.direction = ?"); params.append(direction)
        if kind == "bills":
            sql.append("AND t.type = 'bill'")
        if status in ("pending", "successful", "failed", "reversed"):
            sql.append("AND t.status = ?"); params.append(status)
        if search:
            like = f"%{search.strip()[:50]}%"
            sql.append("AND (t.counterparty_name LIKE ? OR t.narration LIKE ? OR t.reference LIKE ?)"); params += [like, like, like]
        if since:
            sql.append("AND t.created_at >= ?"); params.append(since)
        sql.append("ORDER BY t.created_at DESC, t.id DESC LIMIT ? OFFSET ?"); params += [limit, offset]
        return [Transaction.from_row(r) for r in self.conn.execute(" ".join(sql), params)]

    def spent_today_kobo(self, account_id: int) -> int:
        # "Today" means today in Lagos, converted to UTC for comparison with stored timestamps.
        lagos_midnight = datetime.now(LAGOS).replace(hour=0, minute=0, second=0, microsecond=0)
        start = lagos_midnight.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        return self.conn.execute(
            """SELECT COALESCE(SUM(amount_kobo + fee_kobo), 0) AS s FROM transactions
                WHERE account_id = ? AND direction = 'debit' AND status IN ('pending', 'successful') AND created_at >= ?
                  AND type != 'pocket_transfer'""",
            (account_id, start)).fetchone()["s"]

    def month_totals_kobo(self, account_id: int) -> tuple[int, int]:
        """(money in, money out incl. fees) since the 1st of this month in Lagos. Refunds and failed transfers don't count."""
        first = datetime.now(LAGOS).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        start = first.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        row = self.conn.execute(
            """SELECT COALESCE(SUM(CASE WHEN direction = 'credit' AND type NOT IN ('reversal', 'pocket_transfer') THEN amount_kobo END), 0) AS money_in,
                      COALESCE(SUM(CASE WHEN direction = 'debit' AND type != 'pocket_transfer' THEN amount_kobo + fee_kobo END), 0) AS money_out
                 FROM transactions WHERE account_id = ? AND status != 'failed' AND created_at >= ?""",
            (account_id, start)).fetchone()
        return row["money_in"], row["money_out"]

    def for_account(self, account_id: int, limit: int = 30) -> list[Transaction]:
        rows = self.conn.execute("SELECT * FROM transactions WHERE account_id = ? ORDER BY created_at DESC, id DESC LIMIT ?",
                                 (account_id, limit))
        return [Transaction.from_row(r) for r in rows]

    def recent_people(self, account_id: int, limit: int = 6) -> list[sqlite3.Row]:
        """People you've sent money to recently, newest first, one row each."""
        return self.conn.execute(
            """SELECT counterparty_name AS name, counterparty_bank AS bank, counterparty_account AS account, MAX(created_at) AS last
                 FROM transactions WHERE account_id = ? AND type = 'transfer_out' AND counterparty_account IS NOT NULL
                GROUP BY counterparty_account, counterparty_bank ORDER BY last DESC LIMIT ?""", (account_id, limit)).fetchall()

    def set_status(self, tx_id: int, status: str, reason: str | None = None) -> None:
        self.conn.execute("UPDATE transactions SET status = ?, failure_reason = COALESCE(?, failure_reason), updated_at = ? WHERE id = ?",
                          (status, reason, utc_now(), tx_id))

    def pending_external(self, older_than_iso: str, limit: int = 50) -> list[sqlite3.Row]:
        return self.conn.execute(
            """SELECT * FROM transactions WHERE status = 'pending' AND type = 'transfer_out' AND created_at < ?
                ORDER BY created_at LIMIT ?""", (older_than_iso, limit)).fetchall()


class BeneficiaryRepository(BaseRepository):
    """Full CRUD for saved recipients."""

    def create(self, user_id: int, name: str, bank_code: str, bank_name: str, account_number: str, nickname: str | None = None) -> int:
        try:
            return self.conn.execute(
                """INSERT INTO beneficiaries(user_id, name, nickname, bank_code, bank_name, account_number)
                   VALUES (?, ?, ?, ?, ?, ?)""", (user_id, name, nickname, bank_code, bank_name, account_number)).lastrowid
        except sqlite3.IntegrityError as exc:
            raise AlreadyExistsError("You’ve already saved this recipient.") from exc

    def list(self, user_id: int) -> list[Beneficiary]:
        rows = self.conn.execute("SELECT * FROM beneficiaries WHERE user_id = ? ORDER BY COALESCE(nickname, name)", (user_id,))
        return [Beneficiary.from_row(r) for r in rows]

    def get(self, user_id: int, ben_id: int) -> Beneficiary:
        row = self.conn.execute("SELECT * FROM beneficiaries WHERE id = ? AND user_id = ?", (ben_id, user_id)).fetchone()
        if not row:
            raise NotFoundError("Recipient not found.")
        return Beneficiary.from_row(row)

    def update_nickname(self, user_id: int, ben_id: int, nickname: str | None) -> None:
        cur = self.conn.execute("UPDATE beneficiaries SET nickname = ? WHERE id = ? AND user_id = ?", (nickname, ben_id, user_id))
        if cur.rowcount == 0:
            raise NotFoundError("Recipient not found.")

    def delete(self, user_id: int, ben_id: int) -> None:
        cur = self.conn.execute("DELETE FROM beneficiaries WHERE id = ? AND user_id = ?", (ben_id, user_id))
        if cur.rowcount == 0:
            raise NotFoundError("Recipient not found.")


class CardRepository(BaseRepository):
    def create(self, user_id: int, kind: str, last4: str, expiry: str, status: str = "active", address: str | None = None) -> int:
        try:
            return self.conn.execute(
                "INSERT INTO cards(user_id, kind, last4, expiry, status, delivery_address) VALUES (?, ?, ?, ?, ?, ?)",
                (user_id, kind, last4, expiry, status, address)).lastrowid
        except sqlite3.IntegrityError as exc:
            raise AlreadyExistsError("You already have this card.") from exc

    def for_user(self, user_id: int) -> list[Card]:
        rows = self.conn.execute("SELECT * FROM cards WHERE user_id = ? AND status != 'cancelled' ORDER BY kind DESC", (user_id,))
        return [Card.from_row(r) for r in rows]

    def get(self, user_id: int, kind: str) -> Card | None:
        row = self.conn.execute("SELECT * FROM cards WHERE user_id = ? AND kind = ? AND status != 'cancelled'", (user_id, kind)).fetchone()
        return Card.from_row(row) if row else None

    def set_flag(self, card_id: int, flag: str, value: bool) -> None:
        if flag not in ("frozen", "online_enabled", "abroad_enabled"):   # never build SQL from user input
            raise ValueError(flag)
        self.conn.execute(f"UPDATE cards SET {flag} = ? WHERE id = ?", (int(value), card_id))


class NotificationRepository(BaseRepository):
    def add(self, user_id: int, kind: str, title: str, body: str = "", link: str | None = None) -> int:
        return self.conn.execute("INSERT INTO notifications(user_id, kind, title, body, link) VALUES (?, ?, ?, ?, ?)",
                                 (user_id, kind, title, body, link)).lastrowid

    def list(self, user_id: int, kind: str | None = None, limit: int = 50) -> list[Notification]:
        sql, params = "SELECT * FROM notifications WHERE user_id = ?", [user_id]
        if kind:
            sql += " AND kind = ?"; params.append(kind)
        sql += " ORDER BY created_at DESC, id DESC LIMIT ?"; params.append(limit)
        return [Notification.from_row(r) for r in self.conn.execute(sql, params)]

    def unread_count(self, user_id: int) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM notifications WHERE user_id = ? AND read_at IS NULL", (user_id,)).fetchone()[0]

    def mark_all_read(self, user_id: int) -> None:
        self.conn.execute("UPDATE notifications SET read_at = ? WHERE user_id = ? AND read_at IS NULL", (utc_now(), user_id))


class SessionRepository(BaseRepository):
    def create(self, user_id: int, token_hash: str, device: str, ip: str | None) -> int:
        return self.conn.execute("INSERT INTO sessions(user_id, token_hash, device, ip) VALUES (?, ?, ?, ?)",
                                 (user_id, token_hash, device, ip)).lastrowid

    def active(self, token_hash: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM sessions WHERE token_hash = ? AND revoked_at IS NULL", (token_hash,)).fetchone()

    def touch(self, session_id: int) -> None:
        self.conn.execute("UPDATE sessions SET last_seen = ? WHERE id = ?", (utc_now(), session_id))

    def list_active(self, user_id: int, current_id: int | None = None) -> list[Device]:
        rows = self.conn.execute("SELECT * FROM sessions WHERE user_id = ? AND revoked_at IS NULL ORDER BY last_seen DESC", (user_id,))
        return [Device.from_row(r, current_id) for r in rows]

    def revoke(self, user_id: int, session_id: int) -> None:
        self.conn.execute("UPDATE sessions SET revoked_at = ? WHERE id = ? AND user_id = ? AND revoked_at IS NULL",
                          (utc_now(), session_id, user_id))

    def revoke_others(self, user_id: int, keep_id: int) -> int:
        return self.conn.execute("UPDATE sessions SET revoked_at = ? WHERE user_id = ? AND id != ? AND revoked_at IS NULL",
                                 (utc_now(), user_id, keep_id)).rowcount
