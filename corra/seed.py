"""Demo data so the app looks alive on first run. Never use on a real deployment."""
from __future__ import annotations

import sqlite3

from werkzeug.security import generate_password_hash

from .models import Money
from .repositories import AccountRepository, BeneficiaryRepository, UserRepository
from .services.bank_client import SimulatedBankClient
from .services.resilience import CircuitBreaker
from .services.transfers import TransferService

DEMO_PASSWORD = "Corra2026!"
DEMO_PIN = "4829"


def seed_demo(conn: sqlite3.Connection, secret: str = "dev-secret") -> list[str]:
    users, accounts = UserRepository(conn), AccountRepository(conn)
    if users.get_by_phone("08034567812"):
        return ["Demo data already present."]
    people = [("Adaeze Nwosu", "08034567812", "adaeze@example.com"), ("Chidinma Okafor", "08031234567", "chidinma@example.com")]
    numbers = []
    for name, phone, email in people:
        uid = users.create(name, phone, email, generate_password_hash(DEMO_PASSWORD))
        users.set_pin(uid, generate_password_hash(DEMO_PIN))
        number = accounts.create_for_user(uid, name)
        conn.execute("UPDATE accounts SET tier = 2 WHERE user_id = ?", (uid,))
        numbers.append((uid, number))

    svc = TransferService(conn, SimulatedBankClient(latency=(0, 0)), CircuitBreaker())
    (ada, ada_no), (chi, chi_no) = numbers
    svc.fund(ada_no, Money(31_000_000), "seed-ada-1", "Salary · Paystack Ltd")
    svc.fund(chi_no, Money(5_000_000), "seed-chi-1", "Opening balance")
    examples = [("CORRA", chi_no, "CHIDINMA OKAFOR", 2_500_000, "Rent contribution", "Rent"),
                ("058", "0123456789", "NGOZI ADEYEMI", 1_250_000, "Groceries", "Food"),
                ("999992", "8031234567", "TUNDE BAKARE", 450_000, "Uber rides", "Transport"),
                ("044", "0692345118", "FATIMA BELLO", 1_800_000, "Mum's upkeep", "Family")]
    for i, (code, number, name, kobo, note, cat) in enumerate(examples):
        svc.send(user_id=ada, pin=DEMO_PIN, bank_code=code, account_number=number, account_name=name,
                 amount=Money(kobo), narration=note, category=cat, idempotency_key=f"seed-transfer-{i:04d}")
    # Savings pockets, a few bills and card payments, so every tab has something in it.
    from .services.bills import BillService, SimulatedBiller
    from .services.cards import CardService
    from .services.savings import SavingsService
    savings = SavingsService(conn)
    for i, (name, icon, goal, kobo) in enumerate([("Rent", "house", "650000", 21_000_000), ("Detty December", "confetti", "200000", 8_500_000),
                                                  ("New laptop", "laptop", "", 3_000_000)]):
        pocket = savings.create(ada, {"name": name, "icon": icon, "goal": goal})
        svc.fund(ada_no, Money(kobo), f"seed-top-{i}", "Transfer from GTBank")
        savings.move(ada, pocket.id, Money(kobo), True, f"seed-pocket-{i}")
    bills = BillService(conn, SimulatedBiller(secret))
    bills.pay(user_id=ada, pin=DEMO_PIN, kind="airtime", form={"network": "MTN", "phone": "08034567812", "amount": "1000"}, idempotency_key="seed-bill-1")
    bills.pay(user_id=ada, pin=DEMO_PIN, kind="data", form={"phone": "08034567812", "plan": "MTN-m3"}, idempotency_key="seed-bill-2")
    bills.pay(user_id=ada, pin=DEMO_PIN, kind="electricity", idempotency_key="seed-bill-3",
              form={"disco": "IKEDC", "meter_type": "prepaid", "meter": "45067812340", "amount": "10000"})
    # Chidinma joined with Adaeze's referral code and paid a bill, so both have a referral bonus to show.
    from .services.rewards import RewardsService
    users.set_referred_by(chi, ada)
    users.ensure_referral_code(ada); users.ensure_referral_code(chi)
    bills.pay(user_id=chi, pin=DEMO_PIN, kind="airtime", form={"network": "GLO", "phone": "08031234567", "amount": "500"}, idempotency_key="seed-bill-chi")
    RewardsService(conn).goals(ada)
    cards = CardService(conn, secret)
    cards.pay(ada, "netflix", Money(440_000), "seed-card-1")
    cards.pay(ada, "bolt", Money(320_000), "seed-card-2")
    bens = BeneficiaryRepository(conn)
    bens.create(ada, "CHIDINMA OKAFOR", "CORRA", "Corra", chi_no, "Chidinma")
    bens.create(ada, "NGOZI ADEYEMI", "058", "GTBank", "0123456789", "Ngozi (GTB)")
    return [f"Created Adaeze Nwosu (08034567812) account {ada_no}",
            f"Created Chidinma Okafor (08031234567) account {chi_no}",
            f"Password for both: {DEMO_PASSWORD} · PIN: {DEMO_PIN}"]
