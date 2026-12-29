"""Savings pockets, bills, cards and security: every feature that moves money must keep the books balanced."""
import sqlite3

import pytest

from corra.exceptions import (AccountFrozenError, AlreadyExistsError, CardDeclinedError, DailyLimitError,
                              InsufficientFundsError, PinError, ValidationError)
from corra.models import Money, PocketAccount
from corra.repositories import NotificationRepository, TransactionRepository
from corra.services.bills import BillService, SimulatedBiller
from corra.services.cards import PHYSICAL_CARD_FEE, CardService, luhn_digit
from corra.services.savings import SavingsService
from corra.services.security import SecurityService, describe_device

from .conftest import balance, books_balanced, make_user



# ------------------------------------------------------------------------------ savings
def test_pocket_moves_keep_books_balanced(conn):
    user, number = make_user(conn, fund_naira=100000)
    svc = SavingsService(conn)
    pocket = svc.create(user.id, {"name": "Rent", "icon": "house", "goal": "450000"})
    assert isinstance(pocket, PocketAccount) and pocket.goal == Money(45_000_000)

    svc.move(user.id, pocket.id, Money(3_000_000), True, "save-0001")
    svc.move(user.id, pocket.id, Money(3_000_000), True, "save-0001")           # retry: no double move
    assert balance(conn, number) == 7_000_000
    assert svc.total(user.id) == Money(3_000_000)

    svc.move(user.id, pocket.id, Money(1_000_000), False, "save-0002")
    assert balance(conn, number) == 8_000_000
    with pytest.raises(InsufficientFundsError):
        svc.move(user.id, pocket.id, Money(5_000_000), False, "save-0003")
    with pytest.raises(InsufficientFundsError):
        svc.move(user.id, pocket.id, Money(50_000_000), True, "save-0004")
    assert books_balanced(conn)


def test_saving_is_not_spending(conn):
    """Moving money into your own pocket doesn't use up the daily limit or count as money out."""
    user, number = make_user(conn, fund_naira=200000, tier=1)               # Tier 1: ₦50,000 a day
    svc = SavingsService(conn)
    pocket = svc.create(user.id, {"name": "Emergency", "icon": "shieldcheck"})
    svc.move(user.id, pocket.id, Money(15_000_000), True, "save-big")        # ₦150,000, above the daily limit
    txs = TransactionRepository(conn)
    main_id = conn.execute("SELECT id FROM accounts WHERE account_number = ?", (number,)).fetchone()[0]
    assert txs.spent_today_kobo(main_id) == 0
    assert txs.month_totals_kobo(main_id)[1] == 0
    assert all(t.type != "pocket_transfer" or t.counterparty_name == "Emergency pocket" for t in txs.list_for_user(user.id))


def test_goal_notification_and_close(conn):
    user, number = make_user(conn, fund_naira=100000)
    svc = SavingsService(conn)
    pocket = svc.create(user.id, {"name": "Laptop", "icon": "laptop", "goal": "20000"})
    svc.move(user.id, pocket.id, Money(2_000_000), True, "save-goal")
    assert any("goal" in n.title for n in NotificationRepository(conn).list(user.id))
    moved = svc.close(user.id, pocket.id, "close-1")
    assert moved == Money(2_000_000) and balance(conn, number) == 10_000_000
    assert svc.pockets(user.id) == []
    assert books_balanced(conn)


def test_pocket_validation_and_privacy(conn):
    alice, _ = make_user(conn, fund_naira=1000)
    bob, _ = make_user(conn, phone="08030000002", name="Bob Test")
    svc = SavingsService(conn)
    with pytest.raises(ValidationError):
        svc.create(alice.id, {"name": "x", "icon": "rocket"})
    pocket = svc.create(alice.id, {"name": "Rent", "icon": "house"})
    with pytest.raises(Exception):                                          # Bob can't touch Alice's pocket
        svc.move(bob.id, pocket.id, Money(100), True, "steal-0001")


def test_pocket_cannot_go_negative_even_by_sql(conn):
    user, _ = make_user(conn)
    pocket = SavingsService(conn).create(user.id, {"name": "Rent", "icon": "house"})
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE accounts SET balance_kobo = -1 WHERE id = ?", (pocket.id,))


# -------------------------------------------------------------------------------- bills
def make_bills(conn):
    return BillService(conn, SimulatedBiller("test-secret"))


def test_airtime_data_and_electricity(conn):
    user, number = make_user(conn, fund_naira=100000, tier=2)
    bills = make_bills(conn)
    a = bills.pay(user_id=user.id, pin="4829", kind="airtime", idempotency_key="bill-0001",
                  form={"network": "MTN", "phone": "0803 456 7812", "amount": "1000"})
    assert a.counterparty_name == "MTN airtime" and a.amount == Money(100_000)
    d = bills.pay(user_id=user.id, pin="4829", kind="data", idempotency_key="bill-0002",
                  form={"phone": "08034567812", "plan": "MTN-m3"})
    assert d.amount == Money(450_000) and "10 GB" in d.narration
    e = bills.pay(user_id=user.id, pin="4829", kind="electricity", idempotency_key="bill-0003",
                  form={"disco": "IBEDC", "meter_type": "prepaid", "meter": "45021187339", "amount": "15000"})
    assert e.narration.startswith("Token ") and "kWh" in e.narration and len(e.narration.split()[1]) == 24
    again = bills.pay(user_id=user.id, pin="4829", kind="electricity", idempotency_key="bill-0003",
                      form={"disco": "IBEDC", "meter_type": "prepaid", "meter": "45021187339", "amount": "15000"})
    assert again.id == e.id                                                   # a retry is never charged twice
    assert balance(conn, number) == 10_000_000 - 100_000 - 450_000 - 1_500_000
    assert books_balanced(conn)


def test_bill_rules(conn):
    user, number = make_user(conn, fund_naira=100000, tier=1)
    bills = make_bills(conn)
    with pytest.raises(ValidationError) as err:
        bills.pay(user_id=user.id, pin="4829", kind="electricity", idempotency_key="b-1",
                  form={"disco": "IKEDC", "meter_type": "prepaid", "meter": "00000000000", "amount": "5000"})
    assert "meter" in err.value.fields
    with pytest.raises(ValidationError):
        bills.pay(user_id=user.id, pin="4829", kind="airtime", idempotency_key="b-2",
                  form={"network": "MTN", "phone": "08034567812", "amount": "10"})
    with pytest.raises(PinError):                                             # validation passed, PIN wrong
        bills.pay(user_id=user.id, pin="0000", kind="airtime", idempotency_key="b-3",
                  form={"network": "MTN", "phone": "08034567812", "amount": "100"})
    with pytest.raises(DailyLimitError):                                     # Tier 1 limit applies to bills
        bills.pay(user_id=user.id, pin="4829", kind="electricity", idempotency_key="b-4",
                  form={"disco": "IKEDC", "meter_type": "prepaid", "meter": "45021187339", "amount": "60000"})
    assert balance(conn, number) == 10_000_000


# -------------------------------------------------------------------------------- cards
def test_card_numbers_are_valid_and_never_stored(conn):
    user, _ = make_user(conn, fund_naira=1000)
    cards = CardService(conn, "test-secret")
    card = cards.virtual(user.id)
    details = cards.details(user.id, "virtual", "4829")
    pan = details["number"].replace(" ", "")
    assert len(pan) == 16 and pan.endswith(card.last4) and luhn_digit(pan[:-1]) == pan[-1]
    stored = " ".join(str(v) for v in conn.execute("SELECT * FROM cards").fetchone())
    assert pan not in stored and details["cvv"] not in stored.split()
    with pytest.raises(PinError):
        cards.details(user.id, "virtual", "1111")


def test_freeze_and_online_switch_block_payments(conn):
    user, number = make_user(conn, fund_naira=50000)
    cards = CardService(conn, "test-secret")
    tx = cards.pay(user.id, "netflix", Money(440_000), "card-0001")
    assert tx.type == "card_payment" and balance(conn, number) == 5_000_000 - 440_000
    cards.set_frozen(user.id, "virtual", True)
    with pytest.raises(CardDeclinedError, match="frozen"):
        cards.pay(user.id, "bolt", Money(100_000), "card-0002")
    cards.set_frozen(user.id, "virtual", False)
    cards.set_switch(user.id, "virtual", "online_enabled", False)
    with pytest.raises(CardDeclinedError, match="online"):
        cards.pay(user.id, "jumia", Money(100_000), "card-0003")
    cards.pay(user.id, "shoprite", Money(100_000), "card-0004")               # in-store still works
    assert balance(conn, number) == 5_000_000 - 540_000
    assert books_balanced(conn)


def test_order_physical_card_once(conn):
    user, number = make_user(conn, fund_naira=5000)
    cards = CardService(conn, "test-secret")
    card = cards.order_physical(user.id, "4829", "14 Admiralty Way, Lekki, Lagos", "order-0001")
    assert card.status == "ordered" and balance(conn, number) == 500_000 - PHYSICAL_CARD_FEE.kobo
    with pytest.raises(AlreadyExistsError):
        cards.order_physical(user.id, "4829", "14 Admiralty Way, Lekki, Lagos", "order-0002")
    assert books_balanced(conn)


# ------------------------------------------------------------------------------ security
def test_devices_logout_and_freeze(conn):
    user, number = make_user(conn, fund_naira=10000)
    sec = SecurityService(conn)
    tok1, sid1 = sec.start(user.id, "Mozilla/5.0 (Linux; Android 13) Chrome/120 Mobile", "1.2.3.4")
    tok2, sid2 = sec.start(user.id, "Mozilla/5.0 (Windows NT 10.0; Win64) Chrome/120", "5.6.7.8")
    assert {d.device for d in sec.devices(user.id, sid1)} == {"Chrome on Android", "Chrome on Windows"}
    assert any("New sign-in" in n.title for n in NotificationRepository(conn).list(user.id))
    assert sec.log_out_others(user.id, sid1) == 1
    assert sec.check(tok2) is None and sec.check(tok1)["id"] == sid1

    sec.freeze(user.id, "4829")
    with pytest.raises(AccountFrozenError):
        CardService(conn, "s").pay(user.id, "shoprite", Money(100), "frozen-pay")
    with pytest.raises(ValidationError):
        sec.unfreeze(user.id, "wrong-password")
    sec.unfreeze(user.id, "Password1")
    assert conn.execute("SELECT status FROM accounts WHERE account_number = ?", (number,)).fetchone()[0] == "active"


def test_change_pin(conn):
    user, _ = make_user(conn)
    sec = SecurityService(conn)
    with pytest.raises(ValidationError):
        sec.change_pin(user.id, "4829", "1234", "1234")                       # too easy
    sec.change_pin(user.id, "4829", "7351", "7351")
    with pytest.raises(PinError):
        sec.auth.verify_pin(user.id, "4829")
    sec.auth.verify_pin(user.id, "7351")


def test_describe_device():
    assert describe_device("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0) AppleWebKit Safari/604.1") == "Safari on iPhone"
    assert describe_device("Mozilla/5.0 (X11; Linux x86_64; rv:120.0) Gecko Firefox/120.0") == "Firefox on Linux"
    assert describe_device("") == "Browser on unknown device"
