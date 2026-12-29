"""Savings pockets: separate accounts that hold money you've set aside.

Moving money between your main account and a pocket is a normal double-entry posting, so the
ledger always balances and a pocket can never go below zero (the database CHECK covers pockets too).
Moves into your own pockets don't count towards your daily transfer limit, and they're free.
"""
from __future__ import annotations

import sqlite3

from ..db import Database
from ..exceptions import AccountFrozenError, InsufficientFundsError, ValidationError
from ..models import POCKET_ICONS, Money, PocketAccount, Transaction
from ..repositories import AccountRepository, NotificationRepository, TransactionRepository
from ..validators import Validator, amount
from .money import Ledger, guard_spend

MAX_POCKETS = 10


def clean_pocket_name(value) -> str | None:
    v = " ".join(str(value or "").split())
    return v if 2 <= len(v) <= 30 else None


class SavingsService:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.accounts = AccountRepository(conn)
        self.txs = TransactionRepository(conn)
        self.ledger = Ledger(conn)
        self.notes = NotificationRepository(conn)

    def pockets(self, user_id: int) -> list[PocketAccount]:
        return self.accounts.pockets_for_user(user_id)

    def total(self, user_id: int) -> Money:
        return Money(sum(p.balance.kobo for p in self.pockets(user_id)))

    def create(self, user_id: int, form: dict) -> PocketAccount:
        data = (Validator(form)
                .field("name", clean_pocket_name, "Give your pocket a name of 2 to 30 characters.")
                .field("icon", lambda v: v if v in POCKET_ICONS else None, "Pick an icon.")
                .field("goal", amount, "Enter a goal of at least ₦1, or leave it empty.", required=False)
                .done())
        with Database.write_transaction(self.conn):
            if len(self.accounts.pockets_for_user(user_id)) >= MAX_POCKETS:
                raise ValidationError({"name": f"You can have up to {MAX_POCKETS} pockets."})
            goal = data["goal"].kobo if data["goal"] else None
            pocket_id = self.accounts.create_pocket(user_id, data["name"], data["icon"], goal)
        return self.accounts.pocket(user_id, pocket_id)

    def edit(self, user_id: int, pocket_id: int, form: dict) -> None:
        pocket = self.accounts.pocket(user_id, pocket_id)
        data = (Validator(form)
                .field("name", clean_pocket_name, "Give your pocket a name of 2 to 30 characters.")
                .field("icon", lambda v: v if v in POCKET_ICONS else None, "Pick an icon.")
                .field("goal", amount, "Enter a goal of at least ₦1, or leave it empty.", required=False)
                .done())
        self.accounts.update_pocket(pocket.id, data["name"], data["icon"], data["goal"].kobo if data["goal"] else None)

    def move(self, user_id: int, pocket_id: int, value: Money, into_pocket: bool, idempotency_key: str) -> Transaction:
        """Main → pocket (into_pocket=True) or pocket → main. Both sides get a record; one posting moves the money."""
        if value.kobo < 100:
            raise ValidationError({"amount": "Enter at least ₦1."})
        with Database.write_transaction(self.conn):
            main = self.accounts.for_user(user_id)
            pocket = self.accounts.pocket(user_id, pocket_id)
            existing = self.txs.by_idempotency_key(main.id, idempotency_key)
            if existing:
                return Transaction.from_row(existing)
            if not main.is_active:
                raise AccountFrozenError()
            source, target = (main, pocket) if into_pocket else (pocket, main)
            if into_pocket:
                guard_spend(self.txs, main, value, count_towards_limit=False)
            elif not source.can_afford(value):
                raise InsufficientFundsError("There isn’t that much in this pocket.")

            main_dir = "debit" if into_pocket else "credit"
            label = f"{pocket.name} pocket"
            main_tx = self.txs.create(account_id=main.id, type="pocket_transfer", direction=main_dir, amount_kobo=value.kobo,
                                      status="successful", counterparty_name=label, counterparty_bank="Savings",
                                      narration="Moved to savings" if into_pocket else "Moved from savings",
                                      category="Savings", idempotency_key=idempotency_key)
            self.txs.create(account_id=pocket.id, type="pocket_transfer", direction="credit" if into_pocket else "debit",
                            amount_kobo=value.kobo, status="successful", counterparty_name="Main account",
                            counterparty_bank="Corra", narration="Added" if into_pocket else "Moved to Main",
                            category="Savings", related_id=main_tx)
            self.ledger.post(main_tx, [(source.id, -value.kobo), (target.id, value.kobo)])

            if into_pocket and pocket.goal and pocket.balance.kobo < pocket.goal.kobo <= pocket.balance.kobo + value.kobo:
                self.notes.add(user_id, "savings", f"You hit your {pocket.name} goal", f"{pocket.goal} saved. Well done.",
                               f"/savings/{pocket.id}")
        return Transaction.from_row(self.txs.row(main_tx))

    def close(self, user_id: int, pocket_id: int, idempotency_key: str) -> Money:
        """Move everything back to Main, then close the pocket. Returns the amount moved."""
        pocket = self.accounts.pocket(user_id, pocket_id)
        moved = pocket.balance
        if moved:
            self.move(user_id, pocket_id, moved, into_pocket=False, idempotency_key=idempotency_key)
        with Database.write_transaction(self.conn):
            if self.accounts.pocket(user_id, pocket_id).balance:      # money arrived in between: don't close
                raise ValidationError({"amount": "This pocket isn’t empty yet. Try again."})
            self.accounts.set_status(pocket_id, "closed")
        return moved

    def history(self, pocket: PocketAccount, limit: int = 30) -> list[Transaction]:
        return self.txs.for_account(pocket.id, limit)
