"""Rewards: cashback, referrals, weekly goals and cash-out. Every reward must balance the books and pay once."""
from datetime import datetime

import pytest

from corra.exceptions import ValidationError
from corra.models import Money
from corra.services.auth import AuthService
from corra.services.bills import BillService, SimulatedBiller
from corra.services.rewards import LAGOS, RewardsService
from corra.services.savings import SavingsService

from .conftest import balance, books_balanced, make_user

TUESDAY = lambda: datetime(2026, 12, 15, 12, 0, tzinfo=LAGOS)
WEDNESDAY = lambda: datetime(2026, 12, 16, 12, 0, tzinfo=LAGOS)


def buy_airtime(conn, user_id, naira, key):
    return BillService(conn, SimulatedBiller("test")).pay(user_id=user_id, pin="4829", kind="airtime", idempotency_key=key,
                                                         form={"network": "MTN", "phone": "08030000001", "amount": str(naira)})


def wallet(conn, user_id):
    return RewardsService(conn).summary(user_id).balance.kobo


def test_cashback_is_one_percent_capped_at_twenty_naira(conn):
    user, _ = make_user(conn, fund_naira=100_000)
    buy_airtime(conn, user.id, 1000, "cb-test-1")        # 1% of ₦1,000 = ₦10 (on any day but Wednesday)
    rate = RewardsService(conn).cashback_rate()
    assert wallet(conn, user.id) == min(2_000, int(100_000 * rate))
    buy_airtime(conn, user.id, 10_000, "cb-test-2")      # 1% would be ₦100, capped at ₦20
    assert wallet(conn, user.id) == min(2_000, int(100_000 * rate)) + 2_000
    assert books_balanced(conn)


def test_wednesday_rate_and_paying_once(conn):
    svc = RewardsService(conn, clock=WEDNESDAY)
    assert svc.cashback_rate() == 0.05 and RewardsService(conn, clock=TUESDAY).cashback_rate() == 0.01
    user, _ = make_user(conn, fund_naira=10_000)
    tx = buy_airtime(conn, user.id, 200, "cb-test-3")
    from corra.db import Database
    with Database.write_transaction(conn):            # replaying the same bill doesn't pay twice
        assert svc.on_bill(user.id, tx.id, Money(20_000)).kobo == 0
    assert books_balanced(conn)


def test_referral_pays_both_once_then_small_bonuses(conn):
    ada, _ = make_user(conn, fund_naira=10_000)
    code = RewardsService(conn).code(ada.id)
    assert code.startswith("CR") and len(code) == 8
    bola = AuthService(conn).register({"full_name": "Bola Ade", "phone": "08030000002", "password": "Password1",
                                       "confirm_password": "Password1", "referral_code": code.lower()})
    AuthService(conn).set_pin(bola.id, "4829", "4829")
    from corra.services.transfers import TransferService
    from corra.services.bank_client import SimulatedBankClient
    from corra.services.resilience import CircuitBreaker
    number = conn.execute("SELECT account_number FROM accounts WHERE user_id = ? AND kind = 'customer'", (bola.id,)).fetchone()[0]
    TransferService(conn, SimulatedBankClient(latency=(0, 0)), CircuitBreaker()).fund(number, Money(5_000_000), "seed-bola")

    buy_airtime(conn, bola.id, 100, "ref-small")              # under ₦300: no referral bonus
    assert RewardsService(conn).summary(ada.id).referral_total.kobo == 0
    buy_airtime(conn, bola.id, 500, "ref-first")              # first qualifying bill: ₦500 each
    assert RewardsService(conn).summary(ada.id).referral_total.kobo == 50_000
    assert RewardsService(conn).summary(bola.id).referral_total.kobo == 50_000
    for i in range(7):                                         # then ₦100 each, five times at most
        buy_airtime(conn, bola.id, 300, f"ref-more-{i}")
    assert RewardsService(conn).summary(ada.id).referral_total.kobo == 50_000 + 5 * 10_000
    assert RewardsService(conn).summary(ada.id).friends == 1
    assert books_balanced(conn)


def test_unknown_referral_code_is_a_field_error(conn):
    with pytest.raises(ValidationError) as e:
        AuthService(conn).register({"full_name": "Bola Ade", "phone": "08030000002", "password": "Password1",
                                    "confirm_password": "Password1", "referral_code": "CRNOPE00"})
    assert "referral_code" in e.value.fields


def test_weekly_goal_pays_fifty_naira_once(conn):
    user, number = make_user(conn, fund_naira=50_000)
    savings = SavingsService(conn)
    pocket = savings.create(user.id, {"name": "Rent", "icon": "house", "goal": ""})
    savings.move(user.id, pocket.id, Money(600_000), True, "goal-save-1")
    svc = RewardsService(conn)
    goals = {g.key: g for g in svc.goals(user.id)}
    assert goals["save"].done and goals["save"].progress == 5_000 and not goals["send"].done
    svc.goals(user.id)                                         # visiting again doesn't pay again
    assert wallet(conn, user.id) == 5_000 and books_balanced(conn)


def test_cash_out_moves_wallet_to_main_and_empties_it(conn):
    user, number = make_user(conn, fund_naira=10_000)
    buy_airtime(conn, user.id, 1000, "co-test-1")
    before, earned = balance(conn, number), wallet(conn, user.id)
    svc = RewardsService(conn)
    assert svc.cash_out(user.id, "cashout-key-1").kobo == earned
    assert svc.cash_out(user.id, "cashout-key-1").kobo == earned    # same request twice: paid once
    assert balance(conn, number) == before + earned and wallet(conn, user.id) == 0
    with pytest.raises(ValidationError):
        svc.cash_out(user.id, "cashout-key-2")
    assert books_balanced(conn)
