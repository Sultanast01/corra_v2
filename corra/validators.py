"""Input validation. Every form value is checked here before it reaches the database.

``Validator`` collects all problems at once so the user can fix every field in one go.
"""
from __future__ import annotations

import re
from typing import Any, Callable

from .exceptions import ValidationError
from .models import CATEGORIES, Money

PHONE = re.compile(r"^0[789][01]\d{8}$")
EMAIL = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]{2,}$")
EASY_PINS = {"1234", "4321", "0123", "9876", "0000", "1111", "2222", "3333", "4444", "5555", "6666", "7777", "8888", "9999"}


def clean_phone(value: Any) -> str | None:
    v = re.sub(r"[\s-]", "", str(value or ""))
    if v.startswith("+234"):
        v = "0" + v[4:]
    return v if PHONE.match(v) else None


def clean_name(value: Any) -> str | None:
    v = " ".join(str(value or "").split())
    return v if 2 <= len(v) <= 120 and re.fullmatch(r"[A-Za-zÀ-ÿ' .-]+", v) else None


def clean_email(value: Any) -> str | None:
    v = str(value or "").strip().lower()
    return v if v and len(v) <= 200 and EMAIL.match(v) else None


def password_problem(value: str) -> str | None:
    if len(value) < 8:
        return "Use at least 8 characters."
    if not re.search(r"[A-Z]", value) or not re.search(r"\d", value):
        return "Include at least one capital letter and one number."
    if len(value) > 128:
        return "That password is too long."
    return None


def pin_problem(value: str) -> str | None:
    if not re.fullmatch(r"\d{4}", value or ""):
        return "Your PIN must be exactly 4 digits."
    if value in EASY_PINS:
        return "That PIN is too easy to guess. Avoid 1234, 0000 and similar."
    return None


class Validator:
    """Collects field errors, then raises them together."""

    def __init__(self, data: dict):
        self.data = data or {}
        self.errors: dict[str, str] = {}
        self.clean: dict[str, Any] = {}

    def field(self, name: str, fn: Callable[[Any], Any], message: str, required: bool = True) -> "Validator":
        raw = self.data.get(name)
        if not required and (raw is None or str(raw).strip() == ""):
            self.clean[name] = None
            return self
        value = fn(raw)
        if value is None:
            self.errors[name] = message
        else:
            self.clean[name] = value
        return self

    def check(self, name: str, problem: str | None) -> "Validator":
        if problem:
            self.errors[name] = problem
        else:
            self.clean[name] = self.data.get(name)
        return self

    def done(self) -> dict:
        if self.errors:
            raise ValidationError(self.errors)
        return self.clean


def amount(value: Any) -> Money | None:
    m = Money.from_naira(value) if value not in (None, "") else None
    return m if m and m.kobo >= 100 else None   # minimum ₦1


def account_number(value: Any) -> str | None:
    v = str(value or "").strip()
    return v if re.fullmatch(r"\d{10}", v) else None


def narration(value: Any) -> str | None:
    v = " ".join(str(value or "").split())
    return v[:100] if v else None


def category(value: Any) -> str | None:
    return value if value in CATEGORIES else None


def idempotency_key(value: Any) -> str | None:
    v = str(value or "")
    return v if re.fullmatch(r"[A-Za-z0-9_-]{8,80}", v) else None
