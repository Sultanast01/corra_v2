"""Money rules: the most important tests in the project."""
import threading
import time

import pytest

from corra.exceptions import (AccountFrozenError, DailyLimitError, InsufficientFundsError, NotFoundError,
                              PinError, PinLockedError, SameAccountError)
from corra.models import Money
from corra.services.bank_client import BankAnswer, SimulatedBankClient
from corra.services.resilience import CircuitBreaker
from corra.services.transfers import TransferService

from .conftest import balance, books_balanced, make_user


def send(service, user, **kw):
    args = dict(user_id=user.id, pin="4829", bank_code="058", account_number="0123456789", account_name="NGOZI ADEYEMI",
                amount=Money(1_000_000), narration=None, category="Other", idempotency_key="key-00000001")
    args.update(kw)
    return service.send(**args)


def test_internal_transfer_moves_money_both_sides(conn, service):
    ada, ada_no = make_user(conn, fund_naira=100000)
    _, bayo_no = make_user(conn, phone="08030000002", name="Bayo Test")
    tx = send(service, ada, bank_code="CORRA", account_number=bayo_no, amount=Money(2_500_000))
    assert tx.status == "successful" and tx.fee.kobo == 0
    assert balance(conn, ada_no) == 7_500_000 and balance(conn, bayo_no) == 2_500_000
    assert books_balanced(conn)


def test_same_request_twice_charges_once(conn, service):
    ada, ada_no = make_user(conn, fund_naira=100000)
    first = send(service, ada)
    second = send(service, ada)                               # double-tap / retry with the same key
    assert first.id == second.id
    assert balance(conn, ada_no) == 10_000_000 - 1_000_000 - 2_500
    assert books_balanced(conn)


def test_refusals(conn, service):
    ada, ada_no = make_user(conn, fund_naira=100000)
    with pytest.raises(InsufficientFundsError):
        send(service, ada, amount=Money(10_000_000), idempotency_key="key-insufficient")
    with pytest.raises(DailyLimitError):                       # tier 1 = ₦50,000 per day
        send(service, ada, amount=Money(6_000_000), idempotency_key="key-overlimit")
    with pytest.raises(SameAccountError):
        send(service, ada, bank_code="CORRA", account_number=ada_no, idempotency_key="key-self")
    with pytest.raises(NotFoundError):
        send(service, ada, bank_code="CORRA", account_number="8000000000", idempotency_key="key-nobody")
    conn.execute("UPDATE accounts SET status = 'frozen' WHERE account_number = ?", (ada_no,))
    with pytest.raises(AccountFrozenError):
        send(service, ada, idempotency_key="key-frozen")
    assert balance(conn, ada_no) == 10_000_000                 # nothing moved
    assert books_balanced(conn)


def test_failed_external_transfer_is_refunded_with_fee(conn, service):
    ada, ada_no = make_user(conn, fund_naira=100000)
    tx = send(service, ada, account_number="1111111111")
    assert tx.status == "failed" and "unavailable" in tx.failure_reason
    assert balance(conn, ada_no) == 10_000_000
    assert service.finalize(tx.id, "failed").status == "failed"  # duplicate callback: no second refund
    assert balance(conn, ada_no) == 10_000_000
    assert books_balanced(conn)


def test_pending_transfer_is_settled_by_reconciler(conn, service):
    ada, ada_no = make_user(conn, fund_naira=100000)
    tx = send(service, ada, amount=Money(9_900))               # ₦99 → simulator leaves it pending
    assert tx.status == "pending"
    conn.execute("UPDATE transactions SET created_at = '2000-01-01T00:00:00Z' WHERE id = ?", (tx.id,))
    assert service.reconcile(older_than_seconds=0) == 1
    assert conn.execute("SELECT status FROM transactions WHERE id = ?", (tx.id,)).fetchone()[0] == "successful"
    assert books_balanced(conn)


class SlowBank(SimulatedBankClient):
    def send_transfer(self, *a, **k):
        time.sleep(1)
        return BankAnswer("successful")


class BrokenBank(SimulatedBankClient):
    calls = 0

    def send_transfer(self, *a, **k):
        BrokenBank.calls += 1
        raise OSError("connection refused")


def test_slow_bank_leaves_transfer_pending_not_guessed(conn):
    ada, ada_no = make_user(conn, fund_naira=100000)
    svc = TransferService(conn, SlowBank(latency=(0, 0)), CircuitBreaker(), bank_timeout=0.2)
    tx = send(svc, ada)
    assert tx.status == "pending"                              # money held safely, not lost, not double-sent
    assert balance(conn, ada_no) == 10_000_000 - 1_002_500


def test_circuit_breaker_stops_hammering_a_dead_bank(conn):
    ada, _ = make_user(conn, fund_naira=100000, tier=2)
    breaker = CircuitBreaker(failures=2, cooldown=60)
    svc = TransferService(conn, BrokenBank(latency=(0, 0)), breaker, bank_timeout=1)
    BrokenBank.calls = 0
    for i in range(4):
        assert send(svc, ada, amount=Money(10_000), idempotency_key=f"key-broken-{i}").status == "pending"
    assert breaker.state == "open" and BrokenBank.calls == 2


def test_pin_lockout(conn, service):
    ada, ada_no = make_user(conn, fund_naira=100000)
    with pytest.raises(PinError, match="2 attempts left"):
        send(service, ada, pin="0000", idempotency_key="key-pin-1")
    with pytest.raises(PinError, match="1 attempt left"):
        send(service, ada, pin="0000", idempotency_key="key-pin-2")
    with pytest.raises(PinLockedError):
        send(service, ada, pin="0000", idempotency_key="key-pin-3")
    with pytest.raises(PinLockedError):                        # even the right PIN is refused while locked
        send(service, ada, pin="4829", idempotency_key="key-pin-4")
    assert balance(conn, ada_no) == 10_000_000


def test_ledger_cannot_be_edited(conn, service):
    ada, _ = make_user(conn, fund_naira=1000)
    import sqlite3
    with pytest.raises(sqlite3.IntegrityError, match="LEDGER_IS_APPEND_ONLY"):
        conn.execute("UPDATE ledger_entries SET amount_kobo = 1")
    with pytest.raises(sqlite3.IntegrityError, match="LEDGER_IS_APPEND_ONLY"):
        conn.execute("DELETE FROM ledger_entries")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE accounts SET balance_kobo = -1 WHERE kind = 'customer'")


def test_parallel_transfers_never_overspend(app):
    """30 threads each try to send ₦500 from an account holding ₦10,000: exactly 20 may succeed."""
    db = app.extensions["corra_db"]
    setup = db.connect()
    ada, ada_no = make_user(setup, fund_naira=10000, tier=3)
    _, bayo_no = make_user(setup, phone="08030000002", name="Bayo Test")
    results, lock = [], threading.Lock()

    def worker(i):
        c = db.connect()
        try:
            svc = TransferService(c, SimulatedBankClient(latency=(0, 0)), CircuitBreaker())
            svc.auth.verify_pin = lambda *a, **k: None         # skip scrypt so the race is tight
            svc.send(user_id=ada.id, pin="4829", bank_code="CORRA", account_number=bayo_no, account_name="BAYO",
                     amount=Money(50_000), narration=None, category="Other", idempotency_key=f"race-{i:04d}")
            out = "ok"
        except InsufficientFundsError:
            out = "insufficient"
        finally:
            c.close()
        with lock:
            results.append(out)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(30)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count("ok") == 20 and results.count("insufficient") == 10
    assert balance(setup, ada_no) == 0
    assert books_balanced(setup)
    setup.close()
