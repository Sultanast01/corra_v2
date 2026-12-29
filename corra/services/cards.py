"""Debit cards: a free virtual card for everyone, and an optional physical card.

Security choices:
* The full card number and CVV are never stored. They're derived on demand from a server secret with
  HMAC, so a leaked database contains only the last 4 digits. Showing them needs the transaction PIN.
* Freeze is instant and checked on every card payment. So are the "online" and "abroad" switches.
* Card payments go through the same ledger and limits as transfers.
"""
from __future__ import annotations

import hashlib
import hmac
import sqlite3
from datetime import datetime, timezone

from ..db import Database
from ..exceptions import AlreadyExistsError, CardDeclinedError, NotFoundError, ValidationError
from ..models import Card, Money, Transaction
from ..repositories import AccountRepository, CardRepository, NotificationRepository, TransactionRepository
from .auth import AuthService
from .money import Ledger, guard_spend

PHYSICAL_CARD_FEE = Money(150_000)        # ₦1,500
BIN = "539923"                            # made-up issuer prefix for the prototype

MERCHANTS = {   # sample merchants for "Simulate a card payment" (prototype only)
    "netflix": ("Netflix", "Entertainment", True), "bolt": ("Bolt", "Transport", True),
    "shoprite": ("Shoprite Lekki", "Food", False), "jumia": ("Jumia", "Shopping", True),
}


def luhn_digit(partial: str) -> str:
    total = 0
    for i, ch in enumerate(reversed(partial)):
        d = int(ch)
        if i % 2 == 0:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return str((10 - total % 10) % 10)


class CardService:
    def __init__(self, conn: sqlite3.Connection, secret: str):
        self.conn = conn
        self.secret = secret.encode()
        self.cards = CardRepository(conn)
        self.accounts = AccountRepository(conn)
        self.txs = TransactionRepository(conn)
        self.ledger = Ledger(conn)
        self.auth = AuthService(conn)
        self.notes = NotificationRepository(conn)

    # ------------------------------------------------------------------ card numbers
    def _pan(self, user_id: int, kind: str) -> str:
        digest = hmac.new(self.secret, f"pan:{user_id}:{kind}".encode(), hashlib.sha256).hexdigest()
        body = BIN + str(int(digest, 16))[:9]
        return body + luhn_digit(body)

    def _cvv(self, user_id: int, kind: str) -> str:
        digest = hmac.new(self.secret, f"cvv:{user_id}:{kind}".encode(), hashlib.sha256).hexdigest()
        return f"{int(digest, 16) % 1000:03d}"

    @staticmethod
    def _expiry() -> str:
        now = datetime.now(timezone.utc)
        return f"{now.month:02d}/{(now.year + 3) % 100:02d}"

    # ------------------------------------------------------------------------ cards
    def virtual(self, user_id: int) -> Card:
        """Everyone gets a virtual card, created the first time they open Cards."""
        card = self.cards.get(user_id, "virtual")
        if card:
            return card
        with Database.write_transaction(self.conn):
            if not self.cards.get(user_id, "virtual"):
                self.cards.create(user_id, "virtual", self._pan(user_id, "virtual")[-4:], self._expiry())
        return self.cards.get(user_id, "virtual")

    def all(self, user_id: int) -> list[Card]:
        self.virtual(user_id)
        return self.cards.for_user(user_id)

    def _card(self, user_id: int, kind: str) -> Card:
        card = self.cards.get(user_id, kind)
        if not card:
            raise NotFoundError("Card not found.")
        return card

    def details(self, user_id: int, kind: str, pin: str) -> dict:
        """Full number, expiry and CVV, only after the PIN is checked."""
        self.auth.verify_pin(user_id, pin)
        card = self._card(user_id, kind)
        pan = self._pan(user_id, kind)
        return {"number": " ".join(pan[i:i + 4] for i in range(0, 16, 4)), "expiry": card.expiry, "cvv": self._cvv(user_id, kind)}

    def set_frozen(self, user_id: int, kind: str, frozen: bool) -> Card:
        card = self._card(user_id, kind)
        self.cards.set_flag(card.id, "frozen", frozen)
        self.notes.add(user_id, "card", f"{kind.title()} card {'frozen' if frozen else 'unfrozen'}",
                       "Payments will be declined until you unfreeze it." if frozen else "Your card works again.", "/cards")
        return self._card(user_id, kind)

    def set_switch(self, user_id: int, kind: str, switch: str, on: bool) -> Card:
        if switch not in ("online_enabled", "abroad_enabled"):
            raise ValidationError({"switch": "Unknown setting."})
        card = self._card(user_id, kind)
        self.cards.set_flag(card.id, switch, on)
        return self._card(user_id, kind)

    def order_physical(self, user_id: int, pin: str, address: str, idempotency_key: str) -> Card:
        address = " ".join(str(address or "").split())
        if not 10 <= len(address) <= 160:
            raise ValidationError({"address": "Enter your full delivery address."})
        self.auth.verify_pin(user_id, pin)
        with Database.write_transaction(self.conn):
            main = self.accounts.for_user(user_id)
            if self.txs.by_idempotency_key(main.id, idempotency_key) or self.cards.get(user_id, "physical"):
                raise AlreadyExistsError("You’ve already ordered a physical card.")
            guard_spend(self.txs, main, PHYSICAL_CARD_FEE, count_towards_limit=False)
            tx_id = self.txs.create(account_id=main.id, type="fee", direction="debit", amount_kobo=PHYSICAL_CARD_FEE.kobo,
                                    status="successful", counterparty_name="Physical card fee", counterparty_bank="Corra",
                                    narration=f"Delivery to {address}"[:100], category="Bills", idempotency_key=idempotency_key)
            self.ledger.post(tx_id, [(main.id, -PHYSICAL_CARD_FEE.kobo), (self.accounts.system_id("FEES"), PHYSICAL_CARD_FEE.kobo)])
            self.cards.create(user_id, "physical", self._pan(user_id, "physical")[-4:], self._expiry(), "ordered", address)
            self.notes.add(user_id, "card", "Your physical card is on its way", f"Arriving in 3–5 working days at {address}.", "/cards")
        return self._card(user_id, "physical")

    def pay(self, user_id: int, merchant_key: str, value: Money, idempotency_key: str) -> Transaction:
        """A card payment at a merchant (simulated). Honours freeze and the online switch."""
        if merchant_key not in MERCHANTS:
            raise ValidationError({"merchant": "Choose a merchant."})
        name, category, online = MERCHANTS[merchant_key]
        card = self.virtual(user_id)
        reason = None
        if card.frozen:
            reason = "card is frozen"
        elif online and not card.online_enabled:
            reason = "online payments are turned off"
        if reason:
            self.notes.add(user_id, "card", f"{name} payment declined", f"{value} was declined because your {reason}.", "/cards")
            raise CardDeclinedError(f"Declined: your {reason}.")
        with Database.write_transaction(self.conn):
            main = self.accounts.for_user(user_id)
            existing = self.txs.by_idempotency_key(main.id, idempotency_key)
            if existing:
                return Transaction.from_row(existing)
            guard_spend(self.txs, main, value)
            tx_id = self.txs.create(account_id=main.id, type="card_payment", direction="debit", amount_kobo=value.kobo,
                                    status="successful", counterparty_name=name, counterparty_bank=f"Card •• {card.last4}",
                                    narration="Card payment", category=category, idempotency_key=idempotency_key)
            self.ledger.post(tx_id, [(main.id, -value.kobo), (self.accounts.system_id("CARDS"), value.kobo)])
        return Transaction.from_row(self.txs.row(tx_id))

    def payments(self, user_id: int, limit: int = 10) -> list[Transaction]:
        main = self.accounts.for_user(user_id)
        rows = self.conn.execute("SELECT * FROM transactions WHERE account_id = ? AND type = 'card_payment' ORDER BY created_at DESC LIMIT ?",
                                 (main.id, limit))
        return [Transaction.from_row(r) for r in rows]
