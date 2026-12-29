"""Shared test fixtures: a fresh app and database for every test, and a fast fake bank."""
from __future__ import annotations

import re

import pytest

from corra import create_app
from corra.db import Database
from corra.models import Money
from corra.services.bank_client import SimulatedBankClient
from corra.services.resilience import CircuitBreaker
from corra.services.transfers import TransferService
from corra.services.auth import AuthService


@pytest.fixture
def app(tmp_path):
    app = create_app({
        "TESTING": True, "DATABASE": str(tmp_path / "test.sqlite3"), "RECONCILE_EVERY": 0,
        "SECRET_KEY": "test-secret", "BANK_CLIENT": SimulatedBankClient(latency=(0, 0), settle_after=0),
        "EXPORT_DIR": tmp_path / "exports",
    })
    yield app


@pytest.fixture
def conn(app):
    c = app.extensions["corra_db"].connect()
    yield c
    c.close()


@pytest.fixture
def service(app, conn):
    return TransferService(conn, app.extensions["corra_bank"], CircuitBreaker(), bank_timeout=2)


def make_user(conn, phone="08030000001", name="Ada Test", pin="4829", fund_naira=None, tier=1):
    auth = AuthService(conn)
    user = auth.register({"full_name": name, "phone": phone, "password": "Password1", "confirm_password": "Password1"})
    auth.set_pin(user.id, pin, pin)
    conn.execute("UPDATE accounts SET tier = ? WHERE user_id = ?", (tier, user.id))
    number = conn.execute("SELECT account_number FROM accounts WHERE user_id = ?", (user.id,)).fetchone()[0]
    if fund_naira:
        svc = TransferService(conn, SimulatedBankClient(latency=(0, 0)), CircuitBreaker())
        svc.fund(number, Money.from_naira(str(fund_naira)), f"seed-{phone}")
    return user, number


def balance(conn, number) -> int:
    return conn.execute("SELECT balance_kobo FROM accounts WHERE account_number = ?", (number,)).fetchone()[0]


def books_balanced(conn) -> bool:
    mismatches = conn.execute("SELECT COUNT(*) FROM ledger_health").fetchone()[0]
    total = conn.execute("SELECT COALESCE(SUM(amount_kobo), 0) FROM ledger_entries").fetchone()[0]
    return mismatches == 0 and total == 0


TOKEN_IN_FORM = re.compile(rb'name="csrf_token" value="([^"]*)"')
TOKEN_IN_HEAD = re.compile(rb'name="csrf-token" content="([^"]+)"')


class Browser:
    """Test client that submits the CSRF token the page's own form carries, like a real browser.
    (Falls back to the <meta> tag on pages without a form, which is what app.js sends with fetch.)"""

    def __init__(self, client):
        self.client = client
        self.token = ""

    def get(self, url, **kw):
        r = self.client.get(url, **kw)
        self._remember(r)
        return r

    def _remember(self, r):
        m = TOKEN_IN_FORM.search(r.data) or TOKEN_IN_HEAD.search(r.data)
        if m:
            self.token = m.group(1).decode()

    def post(self, url, data=None, **kw):
        data = dict(data or {})
        data.setdefault("csrf_token", self.token)
        r = self.client.post(url, data=data, **kw)
        self._remember(r)
        return r

    def login(self, phone="08030000001", password="Password1"):
        self.get("/login")
        return self.post("/login", {"phone": phone, "password": password})


@pytest.fixture
def browser(app):
    return Browser(app.test_client())
