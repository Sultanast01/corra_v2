"""Shared building blocks for every service that moves money.

``Ledger`` writes double-entry postings and refuses any that don't add up to zero. ``guard_spend`` holds the
rules every outgoing payment must pass (account active, enough money, daily limit). Transfers, bills, card
payments and fees all use these, so a rule fixed once is fixed everywhere.
"""
from __future__ import annotations

import sqlite3

from ..exceptions import AccountFrozenError, DailyLimitError, InsufficientFundsError, LedgerError
from ..models import CustomerAccount, Money
from ..repositories import AccountRepository, TransactionRepository


class Ledger:
    """Writes double-entry postings and refuses any that don't balance to zero."""

    def __init__(self, conn: sqlite3.Connection):
        self.txs = TransactionRepository(conn)
        self.accounts = AccountRepository(conn)

    def post(self, tx_id: int, lines: list[tuple[int, int]]) -> None:
        if sum(amount for _, amount in lines) != 0:
            raise LedgerError()
        for account_id, amount in lines:
            if amount:
                self.txs.post_entry(tx_id, account_id, amount)
        if self.txs.entries_total(tx_id) != 0:   # belt and braces
            raise LedgerError()


def guard_spend(txs: TransactionRepository, source: CustomerAccount, total: Money, count_towards_limit: bool = True) -> None:
    """Rules for any money leaving a customer's main account. Call inside a write transaction."""
    if not source.is_active:
        raise AccountFrozenError()
    if not source.can_afford(total):
        raise InsufficientFundsError()
    if count_towards_limit and txs.spent_today_kobo(source.id) + total.kobo > source.daily_limit.kobo:
        raise DailyLimitError()
