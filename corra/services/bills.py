"""Airtime, data and electricity, paid from the main account through a simulated biller.

Each payment is one posting: the customer's account goes down, Corra's BILLS settlement account goes up
(that's what Corra owes the biller). Bills count towards the daily limit like any other payment.
Prices and plans here are sample data for the prototype; a real app loads them from the biller's API.
"""
from __future__ import annotations

import hashlib
import hmac
import re
import sqlite3
from dataclasses import dataclass

from ..db import Database
from ..exceptions import BillerError, ValidationError
from ..models import Money, Transaction
from ..repositories import AccountRepository, NotificationRepository, TransactionRepository
from ..validators import Validator, amount, clean_phone
from .auth import AuthService
from .money import Ledger, guard_spend
from .rewards import RewardsService

NETWORKS = {"MTN": "MTN", "AIRTEL": "Airtel", "GLO": "Glo", "9MOBILE": "9mobile"}


@dataclass(frozen=True)
class DataPlan:
    id: str
    network: str
    size: str
    days: int
    price: Money
    period: str            # daily · weekly · monthly
    tag: str = ""


def _plans() -> list[DataPlan]:
    base = [("d1", "200 MB", 1, 10_000, "daily"), ("d2", "1 GB", 1, 35_000, "daily"),
            ("w1", "1.5 GB", 7, 50_000, "weekly"), ("w2", "6 GB", 7, 250_000, "weekly"),
            ("m1", "1.5 GB", 30, 100_000, "monthly"), ("m2", "3 GB", 30, 160_000, "monthly"),
            ("m3", "10 GB", 30, 450_000, "monthly"), ("m4", "20 GB", 30, 750_000, "monthly"), ("m5", "40 GB", 30, 1_100_000, "monthly")]
    out = []
    for net in NETWORKS:
        for pid, size, days, kobo, period in base:
            out.append(DataPlan(f"{net}-{pid}", net, size, days, Money(kobo), period, "Popular" if pid == "m2" else ""))
    return out


DATA_PLANS = {p.id: p for p in _plans()}

DISCOS = {"IKEDC": "Ikeja Electric", "EKEDC": "Eko Electric", "IBEDC": "Ibadan Electric", "AEDC": "Abuja Electric"}
TARIFF_KOBO_PER_KWH = 20_950          # sample Band A tariff, ₦209.50 per kWh


def plans_for(network: str, period: str) -> list[DataPlan]:
    return [p for p in DATA_PLANS.values() if p.network == network and p.period == period]


def clean_meter(value) -> str | None:
    v = re.sub(r"\D", "", str(value or ""))
    return v if 11 <= len(v) <= 13 else None


class SimulatedBiller:
    """Stands in for a bill-payment API (like VTpass or Interswitch). Deterministic so tests are stable."""

    def __init__(self, secret: str):
        self.secret = secret.encode()

    def verify_meter(self, disco: str, meter: str) -> dict:
        if set(meter) == {"0"}:
            raise BillerError("We couldn’t find that meter number. Check it on your meter or last receipt.")
        names = ["ADAEZE NWOSU", "OLUWASEUN ADEBAYO", "IBRAHIM MUSA", "CHIOMA EZE"]
        streets = ["14 Admiralty Way, Lekki", "7 Ring Road, Ibadan", "22 Allen Avenue, Ikeja", "5 Gimbiya Street, Garki"]
        i = int(meter[-1]) % 4
        return {"name": names[i], "address": streets[i]}

    def electricity_token(self, reference: str) -> str:
        digest = hmac.new(self.secret, reference.encode(), hashlib.sha256).hexdigest()
        digits = str(int(digest, 16))[:20]
        return "-".join(digits[i:i + 4] for i in range(0, 20, 4))


class BillService:
    MIN_AIRTIME, MAX_AIRTIME = Money(5_000), Money(5_000_000)          # ₦50 – ₦50,000
    MIN_POWER, MAX_POWER = Money(100_000), Money(50_000_000)           # ₦1,000 – ₦500,000

    def __init__(self, conn: sqlite3.Connection, biller: SimulatedBiller):
        self.conn = conn
        self.biller = biller
        self.accounts = AccountRepository(conn)
        self.txs = TransactionRepository(conn)
        self.ledger = Ledger(conn)
        self.auth = AuthService(conn)
        self.notes = NotificationRepository(conn)

    # ------------------------------------------------------------------ validation (no money moves)
    def check_airtime(self, form: dict) -> dict:
        data = (Validator(form)
                .field("network", lambda v: v if v in NETWORKS else None, "Choose a network.")
                .field("phone", clean_phone, "Enter an 11-digit phone number.")
                .field("amount", amount, "Enter an amount, e.g. 1000.").done())
        if not (self.MIN_AIRTIME <= data["amount"] <= self.MAX_AIRTIME):
            raise ValidationError({"amount": f"Airtime must be between {self.MIN_AIRTIME} and {self.MAX_AIRTIME}."})
        return data

    def check_data(self, form: dict) -> dict:
        data = (Validator(form)
                .field("phone", clean_phone, "Enter an 11-digit phone number.")
                .field("plan", lambda v: DATA_PLANS.get(v), "Choose a data plan.").done())
        return data

    def check_power(self, form: dict) -> dict:
        data = (Validator(form)
                .field("disco", lambda v: v if v in DISCOS else None, "Choose your electricity company.")
                .field("meter_type", lambda v: v if v in ("prepaid", "postpaid") else None, "Choose prepaid or postpaid.")
                .field("meter", clean_meter, "Enter your 11 to 13-digit meter number.")
                .field("amount", amount, "Enter an amount, e.g. 5000.").done())
        if not (self.MIN_POWER <= data["amount"] <= self.MAX_POWER):
            raise ValidationError({"amount": f"Electricity must be between {self.MIN_POWER} and {self.MAX_POWER}."})
        try:
            data["customer"] = self.biller.verify_meter(data["disco"], data["meter"])
        except BillerError as exc:
            raise ValidationError({"meter": exc.user_message}) from exc
        return data

    # ------------------------------------------------------------------------------ paying
    def pay(self, *, user_id: int, pin: str, kind: str, form: dict, idempotency_key: str) -> Transaction:
        checks = {"airtime": self.check_airtime, "data": self.check_data, "electricity": self.check_power}
        data = checks[kind](form)                       # validate before the PIN so typos don't burn PIN attempts
        self.auth.verify_pin(user_id, pin)

        if kind == "airtime":
            value, name, target = data["amount"], f"{NETWORKS[data['network']]} airtime", data["phone"]
            note, icon_cat = f"Airtime for {data['phone']}", "airtime"
        elif kind == "data":
            plan = data["plan"]
            value, name, target = plan.price, f"{NETWORKS[plan.network]} data", data["phone"]
            note, icon_cat = f"{plan.size} · {plan.days} day{'s' if plan.days > 1 else ''}", "data"
        else:
            value, name, target = data["amount"], DISCOS[data["disco"]], data["meter"]
            note, icon_cat = data["meter_type"].title(), "electricity"

        with Database.write_transaction(self.conn):
            main = self.accounts.for_user(user_id)
            existing = self.txs.by_idempotency_key(main.id, idempotency_key)
            if existing:
                return Transaction.from_row(existing)
            guard_spend(self.txs, main, value)
            tx_id = self.txs.create(account_id=main.id, type="bill", direction="debit", amount_kobo=value.kobo,
                                    status="successful", counterparty_name=name, counterparty_bank=icon_cat,
                                    counterparty_account=target, narration=note, category="Bills",
                                    idempotency_key=idempotency_key)
            if kind == "electricity":
                row = self.txs.row(tx_id)
                kwh = value.kobo / TARIFF_KOBO_PER_KWH
                token = self.biller.electricity_token(row["reference"])
                note = f"Token {token} · {kwh:.1f} kWh" if data["meter_type"] == "prepaid" else "Postpaid bill paid"
                self.conn.execute("UPDATE transactions SET narration = ? WHERE id = ?", (note, tx_id))
            self.ledger.post(tx_id, [(main.id, -value.kobo), (self.accounts.system_id("BILLS"), value.kobo)])
            back = RewardsService(self.conn).on_bill(user_id, tx_id, value)      # cashback and referral bonuses
            if back:
                note = f"{note} · {back} cashback"[:100] if kind != "electricity" else note
            self.notes.add(user_id, "bill", f"{name}: {value}", note + (f" · {back} cashback" if back and kind == "electricity" else ""),
                           f"/transactions/{tx_id}")
        return Transaction.from_row(self.txs.row(tx_id))
