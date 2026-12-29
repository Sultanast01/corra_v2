"""Unit tests for the OOP domain model and validation."""
import pytest

from corra.exceptions import ValidationError
from corra.models import Account, CustomerAccount, Money, SystemAccount, transfer_fee
from corra.validators import Validator, amount, clean_phone, password_problem, pin_problem


class TestMoney:
    def test_parses_naira_exactly(self):
        assert Money.from_naira("25,000.50").kobo == 2_500_050
        assert Money.from_naira("₦1,000").kobo == 100_000
        assert Money.from_naira("0.1").kobo == 10

    @pytest.mark.parametrize("bad", ["abc", "-5", "12.345", "", "1e5"])
    def test_rejects_invalid(self, bad):
        assert Money.from_naira(bad) is None

    def test_arithmetic_and_formatting(self):
        assert str(Money(2_500_050)) == "₦25,000.50"
        assert str(Money(100) + Money(250)) == "₦3.50"
        assert str(-Money(2_500)) == "−₦25.00"
        assert Money(5) < Money(6)
        assert Money(150).naira == "1.50"

    def test_refuses_floats(self):
        with pytest.raises(TypeError):
            Money(0.1 + 0.2)


def test_fee_schedule():
    assert transfer_fee(Money(2_500_000), internal=True).kobo == 0
    assert transfer_fee(Money(500_000), internal=False).kobo == 1_000
    assert transfer_fee(Money(500_001), internal=False).kobo == 2_500
    assert transfer_fee(Money(5_000_001), internal=False).kobo == 5_000


def test_inheritance_and_polymorphism():
    customer = Account.from_row({"id": 1, "kind": "customer", "account_number": "8000000001", "account_name": "Ada",
                                 "balance_kobo": 1000, "status": "active", "user_id": 1, "tier": 2, "system_code": None})
    system = Account.from_row({"id": 2, "kind": "system", "account_number": "9000000001", "account_name": "Fees",
                               "balance_kobo": -500, "status": "active", "user_id": None, "tier": 1, "system_code": "FEES"})
    assert isinstance(customer, CustomerAccount) and isinstance(system, SystemAccount)
    assert customer.can_afford(Money(1000)) and not customer.can_afford(Money(1001))
    assert system.can_afford(Money(10**9))          # system books may go negative
    assert customer.daily_limit == Money(20_000_000)


def test_validators():
    assert clean_phone("0803 456 7812") == "08034567812"
    assert clean_phone("+2348034567812") == "08034567812"
    assert clean_phone("12345") is None
    assert password_problem("short") and password_problem("alllowercase1") and not password_problem("Corra2026!")
    assert pin_problem("1234") and pin_problem("12a4") and not pin_problem("4829")
    assert amount("0.50") is None and amount("1") == Money(100)


def test_validator_reports_every_bad_field():
    with pytest.raises(ValidationError) as err:
        Validator({"phone": "1", "amount": "x"}).field("phone", clean_phone, "bad phone").field("amount", amount, "bad amount").done()
    assert set(err.value.fields) == {"phone", "amount"}
