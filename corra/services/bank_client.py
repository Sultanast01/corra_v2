"""Connection to other Nigerian banks.

``BankClient`` is an abstract base class describing what any bank connection must do.
``SimulatedBankClient`` implements it for the prototype; a real provider (Nomba, Monnify,
Paystack…) would be another subclass, e.g. ``HttpBankClient`` using the ``requests`` library,
and nothing else in the app would change. That's inheritance and polymorphism doing real work.

Simulator test values (so every screen can be triggered on purpose):
    account 0000000000        → name enquiry: not found
    account 1111111111        → transfer fails ("Beneficiary bank unavailable")
    amount ending in ₦…99     → transfer stays pending; settles on a later status check
    anything else             → successful
"""
from __future__ import annotations

import random
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass

BANKS: list[dict[str, str]] = [
    {"code": "CORRA", "name": "Corra"},
    {"code": "058", "name": "GTBank"}, {"code": "044", "name": "Access Bank"}, {"code": "999992", "name": "Opay"},
    {"code": "50211", "name": "Kuda"}, {"code": "50515", "name": "Moniepoint"}, {"code": "011", "name": "First Bank"},
    {"code": "033", "name": "UBA"}, {"code": "057", "name": "Zenith Bank"}, {"code": "999991", "name": "PalmPay"},
    {"code": "035", "name": "Wema Bank"},
]
BANK_NAMES = {b["code"]: b["name"] for b in BANKS}


@dataclass(frozen=True)
class BankAnswer:
    status: str              # 'successful' | 'failed' | 'pending' | 'not_found'
    reason: str | None = None


class BankClient(ABC):
    """What Corra needs from any interbank connection."""

    @abstractmethod
    def name_enquiry(self, bank_code: str, account_number: str) -> str | None:
        """Return the account holder's name, or None if the account doesn't exist."""

    @abstractmethod
    def send_transfer(self, reference: str, bank_code: str, account_number: str, amount_kobo: int) -> BankAnswer:
        """Ask the other bank to credit the account."""

    @abstractmethod
    def transfer_status(self, reference: str) -> BankAnswer:
        """Ask again what happened to a transfer we sent earlier."""


_FIRST = ["Chidinma", "Tunde", "Emeka", "Fatima", "Ibrahim", "Ngozi", "Seun", "Halima", "Kelechi", "Aisha"]
_LAST = ["Okafor", "Bakare", "Eze", "Bello", "Musa", "Adeyemi", "Ogunleye", "Yusuf", "Nwosu", "Abubakar"]


class SimulatedBankClient(BankClient):
    """Behaves like a real bank link: a little slow, sometimes failing, sometimes pending."""

    def __init__(self, latency: tuple[float, float] = (0.05, 0.3), settle_after: float = 60.0):
        self.latency = latency
        self.settle_after = settle_after
        self._sent: dict[str, tuple[BankAnswer, float]] = {}
        self._lock = threading.Lock()

    def _wait(self) -> None:
        time.sleep(random.uniform(*self.latency))

    def name_enquiry(self, bank_code: str, account_number: str) -> str | None:
        self._wait()
        if bank_code not in BANK_NAMES or account_number == "0000000000":
            return None
        n = sum(int(d) for d in account_number)
        return f"{_FIRST[n % 10]} {_LAST[(n * 7) % 10]}".upper()

    def send_transfer(self, reference: str, bank_code: str, account_number: str, amount_kobo: int) -> BankAnswer:
        self._wait()
        if account_number == "1111111111":
            answer = BankAnswer("failed", "Beneficiary bank unavailable (91)")
        elif (amount_kobo // 100) % 100 == 99:
            answer = BankAnswer("pending")
        else:
            answer = BankAnswer("successful")
        with self._lock:
            self._sent[reference] = (answer, time.monotonic())
        return answer

    def transfer_status(self, reference: str) -> BankAnswer:
        self._wait()
        with self._lock:
            entry = self._sent.get(reference)
        if not entry:
            return BankAnswer("not_found")
        answer, at = entry
        if answer.status == "pending" and time.monotonic() - at >= self.settle_after:
            return BankAnswer("successful")
        return answer
