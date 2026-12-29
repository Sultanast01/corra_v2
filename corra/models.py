"""Domain models (object-oriented core of Corra).

* ``Money``: a value object. Encapsulates kobo arithmetic so floats can never sneak in.
* ``Account``: base class. ``CustomerAccount`` and ``SystemAccount`` inherit from it and
  override ``can_go_negative`` (polymorphism).
  ``PocketAccount`` (a savings pocket) is a third subclass with a name, icon and optional goal.
* ``User``, ``Transaction``, ``Beneficiary``, ``Card``, ``Notification``, ``Device``: data classes built from rows.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from functools import total_ordering
from typing import Any, Mapping

_NAIRA = re.compile(r"^(\d{1,12})(?:\.(\d{1,2}))?$")

DAILY_LIMITS_KOBO = {1: 5_000_000, 2: 20_000_000, 3: 500_000_000}   # ₦50k · ₦200k · ₦5m
CATEGORIES = ("Family", "Rent", "Food", "Transport", "Shopping", "Bills", "Business", "Savings", "Other")
POCKET_ICONS = ("house", "piggybank", "airplanetilt", "graduationcap", "laptop", "car", "gift", "heart", "baby",
                "suitcase", "confetti", "storefront", "barbell", "shieldcheck")


@total_ordering
@dataclass(frozen=True)
class Money:
    """An amount of Naira stored as whole kobo (₦1 = 100 kobo)."""

    kobo: int

    def __post_init__(self):
        if not isinstance(self.kobo, int) or isinstance(self.kobo, bool):
            raise TypeError("Money must be created from an integer number of kobo")

    @classmethod
    def from_naira(cls, text: str | int) -> "Money | None":
        """'25,000.50' → Money(2500050). Returns None if the text isn't a valid amount."""
        cleaned = str(text).replace(",", "").replace("₦", "").strip()
        match = _NAIRA.match(cleaned)
        if not match:
            return None
        whole, frac = match.group(1), (match.group(2) or "").ljust(2, "0")
        return cls(int(whole) * 100 + int(frac))

    def __add__(self, other: "Money") -> "Money":
        return Money(self.kobo + other.kobo)

    def __sub__(self, other: "Money") -> "Money":
        return Money(self.kobo - other.kobo)

    def __neg__(self) -> "Money":
        return Money(-self.kobo)

    def __lt__(self, other: "Money") -> bool:
        return self.kobo < other.kobo

    def __bool__(self) -> bool:
        return self.kobo != 0

    @property
    def naira(self) -> str:
        """Plain amount for forms, e.g. '25000.50'."""
        return f"{self.kobo // 100}.{self.kobo % 100:02d}"

    def __str__(self) -> str:
        sign = "−" if self.kobo < 0 else ""
        k = abs(self.kobo)
        return f"{sign}₦{k // 100:,}.{k % 100:02d}"


ZERO = Money(0)


def transfer_fee(amount: Money, internal: bool) -> Money:
    """Corra → Corra is free. Other banks: ₦10 up to ₦5,000 · ₦25 up to ₦50,000 · ₦50 above (placeholder fees)."""
    if internal:
        return ZERO
    if amount.kobo <= 500_000:
        return Money(1_000)
    if amount.kobo <= 5_000_000:
        return Money(2_500)
    return Money(5_000)


@dataclass
class Account:
    """Base class for anything that holds money."""

    id: int
    account_number: str
    account_name: str
    balance: Money
    status: str = "active"

    can_go_negative = False   # overridden by subclasses

    @property
    def is_active(self) -> bool:
        return self.status == "active"

    def can_afford(self, amount: Money) -> bool:
        return self.can_go_negative or self.balance.kobo >= amount.kobo

    @staticmethod
    def from_row(row: Mapping[str, Any]) -> "Account":
        cls = {"system": SystemAccount, "pocket": PocketAccount}.get(row["kind"], CustomerAccount)
        return cls._build(row)


@dataclass
class CustomerAccount(Account):
    """A person's account. Can never go below zero, and has a daily limit set by its tier."""

    user_id: int = 0
    tier: int = 1

    @property
    def daily_limit(self) -> Money:
        return Money(DAILY_LIMITS_KOBO[self.tier])

    @classmethod
    def _build(cls, row):
        return cls(id=row["id"], account_number=row["account_number"], account_name=row["account_name"],
                   balance=Money(row["balance_kobo"]), status=row["status"], user_id=row["user_id"], tier=row["tier"])


@dataclass
class SystemAccount(Account):
    """Corra's internal books (fees, money in transit). May go negative by design."""

    system_code: str = ""
    can_go_negative = True

    @classmethod
    def _build(cls, row):
        return cls(id=row["id"], account_number=row["account_number"], account_name=row["account_name"],
                   balance=Money(row["balance_kobo"]), status=row["status"], system_code=row["system_code"] or "")


@dataclass
class PocketAccount(Account):
    """A savings pocket. Like a customer account it can't go below zero, but it has a goal and an icon,
    and money only moves between it and its owner's main account (no daily limit, no fees)."""

    user_id: int = 0
    icon: str = "piggybank"
    goal: Money | None = None

    @property
    def name(self) -> str:
        return self.account_name

    @property
    def progress(self) -> int:
        """Percent of the goal reached, 0–100 (0 when there is no goal)."""
        if not self.goal:
            return 0
        return min(100, self.balance.kobo * 100 // self.goal.kobo)

    @classmethod
    def _build(cls, row):
        goal = row["goal_kobo"]
        return cls(id=row["id"], account_number=row["account_number"], account_name=row["account_name"],
                   balance=Money(row["balance_kobo"]), status=row["status"], user_id=row["user_id"],
                   icon=row["icon"] or "piggybank", goal=Money(goal) if goal else None)


@dataclass
class User:
    id: int
    full_name: str
    phone: str
    email: str | None
    has_pin: bool
    created_at: datetime | None = None

    @property
    def first_name(self) -> str:
        return self.full_name.split()[0]

    @property
    def initials(self) -> str:
        return "".join(p[0] for p in self.full_name.split()[:2]).upper()

    @classmethod
    def from_row(cls, row) -> "User":
        return cls(id=row["id"], full_name=row["full_name"], phone=row["phone"], email=row["email"], has_pin=row["pin_hash"] is not None,
                   created_at=datetime.fromisoformat(row["created_at"].replace("Z", "+00:00")) if "created_at" in row.keys() else None)


@dataclass
class Transaction:
    id: int
    reference: str
    type: str
    direction: str
    amount: Money
    fee: Money
    status: str
    counterparty_name: str | None
    counterparty_bank: str | None
    counterparty_account: str | None
    narration: str | None
    category: str
    failure_reason: str | None
    created_at: datetime
    extra: dict = field(default_factory=dict)

    @property
    def is_credit(self) -> bool:
        return self.direction == "credit"

    @property
    def signed_amount(self) -> str:
        return f"{'+' if self.is_credit else '−'}{self.amount}"

    @property
    def total(self) -> Money:
        return self.amount + self.fee

    @classmethod
    def from_row(cls, row) -> "Transaction":
        return cls(
            id=row["id"], reference=row["reference"], type=row["type"], direction=row["direction"],
            amount=Money(row["amount_kobo"]), fee=Money(row["fee_kobo"]), status=row["status"],
            counterparty_name=row["counterparty_name"], counterparty_bank=row["counterparty_bank"],
            counterparty_account=row["counterparty_account"], narration=row["narration"], category=row["category"],
            failure_reason=row["failure_reason"],
            created_at=datetime.fromisoformat(row["created_at"].replace("Z", "+00:00")),
        )


@dataclass
class Beneficiary:
    id: int
    name: str
    nickname: str | None
    bank_code: str
    bank_name: str
    account_number: str

    @property
    def label(self) -> str:
        return self.nickname or self.name

    @classmethod
    def from_row(cls, row) -> "Beneficiary":
        return cls(id=row["id"], name=row["name"], nickname=row["nickname"], bank_code=row["bank_code"],
                   bank_name=row["bank_name"], account_number=row["account_number"])


@dataclass
class Card:
    id: int
    kind: str
    last4: str
    expiry: str
    status: str
    frozen: bool
    online_enabled: bool
    abroad_enabled: bool
    delivery_address: str | None

    @property
    def masked(self) -> str:
        return f"•••• •••• •••• {self.last4}"

    @property
    def usable(self) -> bool:
        return self.status == "active" and not self.frozen

    @classmethod
    def from_row(cls, row) -> "Card":
        return cls(id=row["id"], kind=row["kind"], last4=row["last4"], expiry=row["expiry"], status=row["status"],
                   frozen=bool(row["frozen"]), online_enabled=bool(row["online_enabled"]),
                   abroad_enabled=bool(row["abroad_enabled"]), delivery_address=row["delivery_address"])


@dataclass
class Notification:
    id: int
    kind: str
    title: str
    body: str
    link: str | None
    unread: bool
    created_at: datetime

    @classmethod
    def from_row(cls, row) -> "Notification":
        return cls(id=row["id"], kind=row["kind"], title=row["title"], body=row["body"], link=row["link"],
                   unread=row["read_at"] is None, created_at=datetime.fromisoformat(row["created_at"].replace("Z", "+00:00")))


@dataclass
class Device:
    id: int
    device: str
    ip: str | None
    created_at: datetime
    last_seen: datetime
    current: bool = False

    @classmethod
    def from_row(cls, row, current_id: int | None = None) -> "Device":
        parse = lambda v: datetime.fromisoformat(v.replace("Z", "+00:00"))
        return cls(id=row["id"], device=row["device"], ip=row["ip"], created_at=parse(row["created_at"]),
                   last_seen=parse(row["last_seen"]), current=row["id"] == current_id)
