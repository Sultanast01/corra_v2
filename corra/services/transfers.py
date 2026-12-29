"""Moving money. The ORDER of steps is what keeps customers safe:

1. check the PIN
2. inside ONE database transaction holding the write lock: check the rules, debit the account,
   and write balanced ledger entries. A retry with the same idempotency key returns the first result.
3. only THEN ask the other bank, with a timeout and a circuit breaker
4. record the bank's definite answer; with no clear answer, leave it 'pending' and let the
   reconciler settle it later. Never guess.
"""
from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timedelta, timezone

from ..db import Database
from ..exceptions import (AccountFrozenError, BankUnavailableError, DailyLimitError, InsufficientFundsError,
                          LedgerError, NotFoundError, SameAccountError, ValidationError)
from ..models import CustomerAccount, Money, Transaction, transfer_fee
from ..repositories import AccountRepository, NotificationRepository, TransactionRepository, new_reference
from .auth import AuthService
from .bank_client import BANK_NAMES, BankClient
from .money import Ledger, guard_spend
from .resilience import CallTimeoutError, CircuitBreaker, CircuitOpenError, call_with_timeout

log = logging.getLogger("corra.transfers")


class TransferService:
    def __init__(self, conn: sqlite3.Connection, bank: BankClient, breaker: CircuitBreaker, bank_timeout: float = 8.0):
        self.conn = conn
        self.bank = bank
        self.breaker = breaker
        self.bank_timeout = bank_timeout
        self.accounts = AccountRepository(conn)
        self.txs = TransactionRepository(conn)
        self.ledger = Ledger(conn)
        self.auth = AuthService(conn)

    # --------------------------------------------------------------------- lookup
    def name_enquiry(self, bank_code: str, account_number: str, own_number: str | None = None) -> dict:
        if bank_code not in BANK_NAMES:
            raise ValidationError({"bank_code": "Choose a bank."})
        if bank_code == "CORRA":
            acc = self.accounts.by_number(account_number)
            if not isinstance(acc, CustomerAccount) or not acc.is_active:
                raise NotFoundError("We couldn’t find this Corra account.")
            if account_number == own_number:
                raise SameAccountError()
            return {"account_name": acc.account_name.upper(), "bank_name": "Corra"}
        try:
            name = self.breaker.call(lambda: call_with_timeout(
                lambda: self.bank.name_enquiry(bank_code, account_number), self.bank_timeout))
        except (CallTimeoutError, CircuitOpenError, OSError) as exc:
            log.warning("name enquiry unavailable: %s", exc)
            raise BankUnavailableError() from exc
        if not name:
            raise NotFoundError("We couldn’t find this account. Check the number and bank.")
        return {"account_name": name, "bank_name": BANK_NAMES[bank_code]}

    # ----------------------------------------------------------------------- send
    def send(self, *, user_id: int, pin: str, bank_code: str, account_number: str, account_name: str,
             amount: Money, narration: str | None, category: str, idempotency_key: str) -> Transaction:
        self.auth.verify_pin(user_id, pin)
        internal = bank_code == "CORRA"
        fee = transfer_fee(amount, internal)

        with Database.write_transaction(self.conn):
            source = self.accounts.for_user(user_id)

            # Replay of a request we already handled → return the original, change nothing.
            existing = self.txs.by_idempotency_key(source.id, idempotency_key)
            if existing:
                return Transaction.from_row(existing)

            if not source.is_active:
                raise AccountFrozenError()
            target = self.accounts.by_number(account_number) if internal else None
            if internal and (not isinstance(target, CustomerAccount) or not target.is_active):
                raise NotFoundError("We couldn’t find this Corra account.")
            if internal and target.id == source.id:
                raise SameAccountError()
            total = amount + fee
            guard_spend(self.txs, source, total)

            tx_id = self.txs.create(
                account_id=source.id, type="transfer_out", direction="debit", amount_kobo=amount.kobo, fee_kobo=fee.kobo,
                status="successful" if internal else "pending", counterparty_name=account_name,
                counterparty_bank=BANK_NAMES[bank_code], counterparty_account=account_number,
                narration=narration, category=category, idempotency_key=idempotency_key)

            lines = [(source.id, -total.kobo)]
            if fee:
                lines.append((self.accounts.system_id("FEES"), fee.kobo))
            if internal:
                lines.append((target.id, amount.kobo))
                # The recipient gets their own "money in" record linked to this one.
                in_id = self.txs.create(account_id=target.id, type="transfer_in", direction="credit", amount_kobo=amount.kobo,
                                        status="successful", counterparty_name=source.account_name, counterparty_bank="Corra",
                                        counterparty_account=source.account_number, narration=narration, category=category,
                                        related_id=tx_id)
                NotificationRepository(self.conn).add(target.user_id, "money", f"{amount} from {source.account_name}",
                                                      narration or "Sent to your Corra account.", f"/transactions/{in_id}")
            else:
                lines.append((self.accounts.system_id("NIP_SETTLEMENT"), amount.kobo))
            self.ledger.post(tx_id, lines)

        tx = Transaction.from_row(self.txs.row(tx_id))
        if internal:
            return tx

        # Money is safely set aside. Now — and only now — talk to the other bank.
        try:
            answer = self.breaker.call(lambda: call_with_timeout(
                lambda: self.bank.send_transfer(tx.reference, bank_code, account_number, amount.kobo), self.bank_timeout))
        except (CallTimeoutError, CircuitOpenError, OSError) as exc:
            log.warning("bank gave no answer for %s; left pending for the reconciler: %s", tx.reference, exc)
            return tx
        if answer.status in ("successful", "failed"):
            return self.finalize(tx_id, answer.status, answer.reason)
        return tx

    # ------------------------------------------------------------------ settle
    def finalize(self, tx_id: int, outcome: str, reason: str | None = None) -> Transaction:
        """Record the bank's answer. 'failed' refunds the customer in full, fee included.
        Calling it again after the first answer changes nothing."""
        with Database.write_transaction(self.conn):
            row = self.txs.row(tx_id)
            if row["status"] != "pending":
                return Transaction.from_row(row)
            if outcome == "successful":
                self.txs.set_status(tx_id, "successful")
            else:
                total = row["amount_kobo"] + row["fee_kobo"]
                rev_id = self.txs.create(
                    reference=new_reference("REV"), account_id=row["account_id"], type="reversal", direction="credit",
                    amount_kobo=total, status="successful", counterparty_name=row["counterparty_name"],
                    counterparty_bank=row["counterparty_bank"], counterparty_account=row["counterparty_account"],
                    narration=f"Refund: {row['reference']}", category=row["category"], related_id=tx_id)
                lines = [(self.accounts.system_id("NIP_SETTLEMENT"), -row["amount_kobo"]), (row["account_id"], total)]
                if row["fee_kobo"]:
                    lines.append((self.accounts.system_id("FEES"), -row["fee_kobo"]))
                self.ledger.post(rev_id, lines)
                self.txs.set_status(tx_id, "failed", reason or "Declined by the beneficiary bank")
                owner = self.conn.execute("SELECT user_id FROM accounts WHERE id = ?", (row["account_id"],)).fetchone()["user_id"]
                NotificationRepository(self.conn).add(
                    owner, "money", f"Transfer to {row['counterparty_name']} failed",
                    f"We’ve refunded {Money(total)} to your balance. {reason or ''}".strip(), f"/transactions/{tx_id}")
        return Transaction.from_row(self.txs.row(tx_id))

    def reconcile(self, older_than_seconds: int = 60, give_up_after: timedelta = timedelta(hours=24)) -> int:
        """Settle transfers left pending (bank timed out, server restarted…). Returns how many were settled."""
        cutoff = (datetime.now(timezone.utc) - timedelta(seconds=older_than_seconds)).strftime("%Y-%m-%dT%H:%M:%S")
        settled = 0
        for row in self.txs.pending_external(cutoff):
            try:
                answer = self.breaker.call(lambda r=row: call_with_timeout(lambda: self.bank.transfer_status(r["reference"]), self.bank_timeout))
            except CircuitOpenError:
                break                         # bank is down; try the rest next round
            except (CallTimeoutError, OSError):
                continue
            age = datetime.now(timezone.utc) - datetime.fromisoformat(row["created_at"].replace("Z", "+00:00"))
            if answer.status in ("successful", "failed"):
                self.finalize(row["id"], answer.status, answer.reason)
                settled += 1
            elif answer.status == "not_found" and age > give_up_after:
                self.finalize(row["id"], "failed", "Not delivered within 24 hours")
                settled += 1
        return settled

    # ---------------------------------------------------------------- funding
    def fund(self, account_number: str, amount: Money, provider_ref: str, sender: str = "Bank transfer") -> Transaction:
        """Money arriving from another bank (webhook). Idempotent on the provider's reference."""
        with Database.write_transaction(self.conn):
            acc = self.accounts.by_number(account_number)
            if not isinstance(acc, CustomerAccount):
                raise NotFoundError("Account not found.")
            key = f"fund-{provider_ref}"
            existing = self.txs.by_idempotency_key(acc.id, key)
            if existing:
                return Transaction.from_row(existing)
            tx_id = self.txs.create(account_id=acc.id, type="funding", direction="credit", amount_kobo=amount.kobo,
                                    status="successful", counterparty_name=sender, counterparty_bank="Bank transfer",
                                    narration="Account funding", category="Other", idempotency_key=key)
            self.ledger.post(tx_id, [(self.accounts.system_id("FUNDING"), -amount.kobo), (acc.id, amount.kobo)])
            NotificationRepository(self.conn).add(acc.user_id, "money", f"{amount} from {sender}",
                                                  "Landed in your Main account.", f"/transactions/{tx_id}")
        return Transaction.from_row(self.txs.row(tx_id))
