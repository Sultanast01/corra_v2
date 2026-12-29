"""Tests for supporting services: resilience tools, files, insights."""
import time

import pytest

from corra.models import Money
from corra.services.files import parse_beneficiaries_csv, statement_csv
from corra.services.insights import InsightsService
from corra.services.resilience import CallTimeoutError, CircuitBreaker, CircuitOpenError, RateLimiter, call_with_timeout

from .conftest import make_user


def test_circuit_breaker_cycle():
    t = [0.0]
    b = CircuitBreaker(failures=2, cooldown=10, clock=lambda: t[0])

    def boom():
        raise OSError("down")

    for _ in range(2):
        with pytest.raises(OSError):
            b.call(boom)
    assert b.state == "open"
    with pytest.raises(CircuitOpenError):
        b.call(lambda: "never called")
    t[0] = 10
    assert b.state == "half-open"
    assert b.call(lambda: "ok") == "ok" and b.state == "closed"


def test_timeout():
    with pytest.raises(CallTimeoutError):
        call_with_timeout(lambda: time.sleep(1), 0.1)
    assert call_with_timeout(lambda: 42, 1) == 42


def test_rate_limiter():
    t = [0.0]
    r = RateLimiter(limit=2, window=60, clock=lambda: t[0])
    assert r.hit("a") and r.hit("a") and not r.hit("a")
    assert r.hit("b")
    t[0] = 60
    assert r.hit("a")


def test_csv_import_validates_each_line():
    raw = "name,bank_code,account_number\nChidinma Okafor,058,0123456789\n,058,0123456789\nTunde,XYZ,1\n".encode()
    rows, problems = parse_beneficiaries_csv(raw)
    assert len(rows) == 1 and rows[0]["bank_name"] == "GTBank"
    assert len(problems) == 2 and "Line 3" in problems[0]
    assert parse_beneficiaries_csv(b"wrong,headers\n1,2")[1]


def test_csv_export_columns(conn, service, tmp_path):
    user, _ = make_user(conn, fund_naira=1000)
    from corra.repositories import TransactionRepository
    name, text = statement_csv(TransactionRepository(conn).list_for_user(user.id), tmp_path)
    assert name.endswith(".csv") and (tmp_path / name).exists()
    assert text.splitlines()[0].startswith("Date,Reference,Description")


def test_insights_summary(conn, service):
    user, _ = make_user(conn, fund_naira=100000)
    service.send(user_id=user.id, pin="4829", bank_code="058", account_number="0123456789", account_name="X",
                 amount=Money(1_000_000), narration=None, category="Rent", idempotency_key="insight-0001")
    s = InsightsService(conn).summary(user.id)
    assert s.money_in == Money(10_000_000)
    assert s.money_out == Money(1_002_500)
    assert s.by_category[0][0] == "Rent" and s.by_category[0][2] == 100.0
    assert InsightsService(conn).chart_png(user.id)[:4] == b"\x89PNG"
