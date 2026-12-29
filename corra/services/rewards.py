"""Rewards: cashback on bills, referral bonuses and weekly goals, paid into a separate rewards wallet.

Every reward is a real double-entry posting from Corra's REWARDS book (a marketing cost, so it may go negative)
into the user's rewards wallet. Each reward carries an idempotency key that names what earned it
("cashback-<bill id>", "referral-join-<friend id>", "goal-save-2027-W02"…), and the database refuses a second
transaction with the same key, so no reward can ever be paid twice, even if two requests race.
Cashing out moves the wallet's balance into the main account the same way.
"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable
from zoneinfo import ZoneInfo

from ..db import Database
from ..exceptions import ValidationError
from ..models import Money, Transaction
from ..repositories import AccountRepository, NotificationRepository, TransactionRepository, UserRepository
from .money import Ledger

LAGOS = ZoneInfo("Africa/Lagos")

CASHBACK_RATE = 0.01            # 1% back on airtime, data and electricity…
WEDNESDAY_RATE = 0.05           # …5% on Wednesdays
CASHBACK_CAP = Money(2_000)     # never more than ₦20 per payment
REFERRAL_MIN_BILL = Money(30_000)          # a friend's bill must be ₦300 or more to count
REFERRAL_JOIN_BONUS = Money(50_000)        # ₦500 each, on the friend's first qualifying bill
REFERRAL_REPEAT_BONUS = Money(10_000)      # then ₦100 each, for up to 5 more bills
REFERRAL_REPEAT_LIMIT = 5
GOAL_BONUS = Money(5_000)                  # ₦50 for completing a weekly goal


@dataclass(frozen=True)
class Goal:
    key: str
    title: str
    detail: str
    icon: str
    progress: int
    target: int
    bonus: Money | None
    done: bool
    link: str


@dataclass(frozen=True)
class RewardsSummary:
    balance: Money
    cashback_total: Money
    referral_total: Money
    goals_total: Money
    all_time: Money
    today_cashback: Money
    code: str
    friends: int


class RewardsService:
    def __init__(self, conn: sqlite3.Connection, clock: Callable[[], datetime] | None = None):
        self.conn = conn
        self.clock = clock or (lambda: datetime.now(LAGOS))
        self.accounts = AccountRepository(conn)
        self.txs = TransactionRepository(conn)
        self.users = UserRepository(conn)
        self.notes = NotificationRepository(conn)
        self.ledger = Ledger(conn)

    # ---------------------------------------------------------------------- paying a reward
    def _credit(self, user_id: int, value: Money, key: str, label: str, category: str, note: str) -> bool:
        """Pay a reward into the user's wallet. Must run inside a write transaction. False if already paid."""
        if value.kobo <= 0:
            return False
        wallet = self.accounts.rewards_for_user(user_id)
        if self.txs.by_idempotency_key(wallet.id, key):
            return False
        tx_id = self.txs.create(account_id=wallet.id, type="reward", direction="credit", amount_kobo=value.kobo,
                                status="successful", counterparty_name=label, counterparty_bank="Corra Rewards",
                                narration=note[:100], category=category, idempotency_key=key)
        self.ledger.post(tx_id, [(self.accounts.system_id("REWARDS"), -value.kobo), (wallet.id, value.kobo)])
        return True

    # ------------------------------------------------------------------------------ cashback
    def cashback_rate(self, when: datetime | None = None) -> float:
        when = (when or self.clock()).astimezone(LAGOS)
        return WEDNESDAY_RATE if when.weekday() == 2 else CASHBACK_RATE

    def on_bill(self, user_id: int, bill_tx_id: int, value: Money) -> Money:
        """Called by BillService inside its write transaction, right after a bill is paid."""
        rate = self.cashback_rate()
        back = Money(min(CASHBACK_CAP.kobo, int(value.kobo * rate)))
        paid = self._credit(user_id, back, f"cashback-{bill_tx_id}", "Cashback", "Cashback",
                            f"{int(rate * 100)}% back on a bill payment")
        self._referral_bonus(user_id, value)
        return back if paid else Money(0)

    # ----------------------------------------------------------------------------- referrals
    def code(self, user_id: int) -> str:
        return self.users.ensure_referral_code(user_id)

    def find_referrer(self, code: str | None) -> int | None:
        """Look up a referral code typed at sign-up. None if empty; ValidationError if it doesn't exist."""
        code = (code or "").strip().upper().replace(" ", "")
        if not code:
            return None
        row = self.users.by_referral_code(code)
        if not row:
            raise ValidationError({"referral_code": "We don’t recognise that referral code. Check it, or leave it empty."})
        return row["id"]

    def _referral_bonus(self, user_id: int, value: Money) -> None:
        row = self.users.get(user_id)
        referrer = row["referred_by"] if row else None
        if not referrer or value.kobo < REFERRAL_MIN_BILL.kobo:
            return
        me, friend = row["full_name"].split()[0], self.users.get(referrer)["full_name"].split()[0]
        if self._credit(user_id, REFERRAL_JOIN_BONUS, f"referral-join-{user_id}", "Referral bonus", "Referral",
                        f"Welcome bonus for joining with {friend}’s code"):
            self._credit(referrer, REFERRAL_JOIN_BONUS, f"referral-join-{user_id}", "Referral bonus", "Referral",
                         f"{me} joined with your code and paid a bill")
            self.notes.add(referrer, "reward", f"You earned {REFERRAL_JOIN_BONUS}", f"{me} joined Corra with your code.", "/rewards")
            self.notes.add(user_id, "reward", f"You earned {REFERRAL_JOIN_BONUS}", f"Welcome bonus from {friend}’s invite.", "/rewards")
            return
        for n in range(1, REFERRAL_REPEAT_LIMIT + 1):          # the next free slot, if any
            key = f"referral-bill-{user_id}-{n}"
            if self._credit(user_id, REFERRAL_REPEAT_BONUS, key, "Referral bonus", "Referral", f"Bill bonus {n} of {REFERRAL_REPEAT_LIMIT}"):
                self._credit(referrer, REFERRAL_REPEAT_BONUS, key, "Referral bonus", "Referral",
                             f"{me} paid a bill ({n} of {REFERRAL_REPEAT_LIMIT})")
                return

    # --------------------------------------------------------------------------------- goals
    def _week(self) -> tuple[str, str, str]:
        """ISO week label and its Monday–Sunday range in UTC, so queries match stored timestamps."""
        now = self.clock().astimezone(LAGOS)
        monday = (now - timedelta(days=now.weekday())).replace(hour=0, minute=0, second=0, microsecond=0)
        to_utc = lambda d: d.astimezone(ZoneInfo("UTC")).strftime("%Y-%m-%dT%H:%M:%S")
        year, week, _ = now.isocalendar()
        return f"{year}-W{week:02d}", to_utc(monday), to_utc(monday + timedelta(days=7))

    def goals(self, user_id: int) -> list[Goal]:
        """This week's goals, with progress. Completed goals pay their bonus once (safe to call on every visit)."""
        label, start, end = self._week()
        main = self.accounts.for_user(user_id)
        count = lambda sql, *args: self.conn.execute(sql, (main.id, start, end, *args)).fetchone()[0]
        corra_sends = count("""SELECT COUNT(*) FROM transactions WHERE account_id = ? AND created_at >= ? AND created_at < ?
                               AND type = 'transfer_out' AND counterparty_bank = 'Corra' AND status = 'successful'""")
        saved = count("""SELECT COALESCE(SUM(amount_kobo), 0) FROM transactions WHERE account_id = ? AND created_at >= ? AND created_at < ?
                         AND type = 'pocket_transfer' AND direction = 'debit'""")
        wed_bills = count("""SELECT COUNT(*) FROM transactions WHERE account_id = ? AND created_at >= ? AND created_at < ?
                             AND type = 'bill' AND strftime('%w', created_at, '+1 hour') = '3'""")
        today = self.clock().astimezone(LAGOS)
        days_left = 6 - today.weekday()
        expires = "Ends today" if days_left == 0 else f"Ends in {days_left} day{'s' if days_left > 1 else ''}"
        goals = [
            Goal("wednesday", "5% cashback on bills every Wednesday", f"Up to ₦20 back per payment · {expires}", "lightning",
                 min(wed_bills, 1), 1, None, wed_bills >= 1, "/bills"),
            Goal("send", "Send money to Corra friends 3 times", f"Free, instant transfers · earn ₦50 · {expires}", "paperplanetilt",
                 min(corra_sends, 3), 3, GOAL_BONUS, corra_sends >= 3, "/transfer?bank=CORRA"),
            Goal("save", "Save ₦5,000 into a pocket", f"Any pocket counts · earn ₦50 · {expires}", "piggybank",
                 min(saved, 500_000) // 100, 5_000, GOAL_BONUS, saved >= 500_000, "/savings"),
        ]
        finished = [g for g in goals if g.done and g.bonus]
        if finished:
            with Database.write_transaction(self.conn):
                for g in finished:
                    if self._credit(user_id, g.bonus, f"goal-{g.key}-{label}", "Goal reward", "Goals", g.title):
                        self.notes.add(user_id, "reward", f"Goal complete: {g.bonus}", g.title, "/rewards")
        return goals

    # --------------------------------------------------------------------- balance and cash-out
    def summary(self, user_id: int) -> RewardsSummary:
        with Database.write_transaction(self.conn):
            wallet = self.accounts.rewards_for_user(user_id)
            code = self.code(user_id)
        totals = dict(self.conn.execute("""SELECT category, SUM(amount_kobo) FROM transactions
                                           WHERE account_id = ? AND type = 'reward' AND direction = 'credit' GROUP BY category""",
                                        (wallet.id,)).fetchall())
        today = self.conn.execute("""SELECT COALESCE(SUM(amount_kobo), 0) FROM transactions WHERE account_id = ? AND category = 'Cashback'
                                     AND direction = 'credit' AND date(created_at, '+1 hour') = date('now', '+1 hour')""",
                                  (wallet.id,)).fetchone()[0]
        get = lambda k: Money(totals.get(k) or 0)
        return RewardsSummary(balance=wallet.balance, cashback_total=get("Cashback"), referral_total=get("Referral"),
                              goals_total=get("Goals"), all_time=Money(sum(v or 0 for v in totals.values())),
                              today_cashback=Money(today), code=code, friends=len(self.users.referrals(user_id)))

    def history(self, user_id: int, limit: int = 30) -> list[Transaction]:
        wallet = self.accounts.rewards_for_user(user_id)
        return self.txs.for_account(wallet.id, limit)

    def cash_out(self, user_id: int, idempotency_key: str) -> Money:
        """Move the whole rewards balance into the main account. Returns the amount moved."""
        with Database.write_transaction(self.conn):
            wallet = self.accounts.rewards_for_user(user_id)
            main = self.accounts.for_user(user_id)
            existing = self.txs.by_idempotency_key(main.id, idempotency_key)
            if existing:
                return Money(existing["amount_kobo"])
            value = wallet.balance
            if value.kobo <= 0:
                raise ValidationError({"amount": "There’s nothing to cash out yet. Pay a bill to earn cashback."})
            tx = self.txs.create(account_id=main.id, type="reward", direction="credit", amount_kobo=value.kobo, status="successful",
                                 counterparty_name="Corra Rewards", counterparty_bank="Corra", narration="Rewards cash-out",
                                 category="Rewards", idempotency_key=idempotency_key)
            self.txs.create(account_id=wallet.id, type="reward", direction="debit", amount_kobo=value.kobo, status="successful",
                            counterparty_name="Main account", counterparty_bank="Corra", narration="Cashed out to Main",
                            category="Rewards", related_id=tx)
            self.ledger.post(tx, [(wallet.id, -value.kobo), (main.id, value.kobo)])
        return value
