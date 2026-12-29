"""Registration, login, password and transaction PIN (with lockout)."""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

from werkzeug.security import check_password_hash, generate_password_hash

from ..db import Database
from ..exceptions import AuthenticationError, PinError, PinLockedError, PinNotSetError, ValidationError
from ..models import User
from ..repositories import AccountRepository, UserRepository
from ..validators import Validator, clean_email, clean_name, clean_phone, password_problem, pin_problem

# A real hash of a random value, checked when the phone number doesn't exist,
# so a wrong phone and a wrong password take the same time (no account discovery).
_DUMMY_HASH = generate_password_hash("corra-timing-guard-value")


class AuthService:
    MAX_PIN_ATTEMPTS = 3
    PIN_LOCK_MINUTES = 30

    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.users = UserRepository(conn)
        self.accounts = AccountRepository(conn)

    # ---------------------------------------------------------------- register / login
    def register(self, form: dict) -> User:
        data = (Validator(form)
                .field("full_name", clean_name, "Enter your full name as it appears on your BVN.")
                .field("phone", clean_phone, "Enter a valid 11-digit Nigerian phone number.")
                .field("email", clean_email, "Enter a valid email address.", required=False)
                .check("password", password_problem(str(form.get("password") or "")))
                .done())
        if form.get("password") != form.get("confirm_password"):
            raise ValidationError({"confirm_password": "The two passwords don’t match."})
        from .rewards import RewardsService                     # imported here to avoid a circular import
        referrer = RewardsService(self.conn).find_referrer(form.get("referral_code"))

        with Database.write_transaction(self.conn):
            user_id = self.users.create(data["full_name"], data["phone"], data["email"], generate_password_hash(data["password"]))
            self.accounts.create_for_user(user_id, data["full_name"])
            self.users.ensure_referral_code(user_id)
            if referrer:
                self.users.set_referred_by(user_id, referrer)
        return self.users.get_user(user_id)

    def login(self, phone: str, password: str) -> User:
        clean = clean_phone(phone)
        row = self.users.get_by_phone(clean) if clean else None
        ok = check_password_hash(row["password_hash"] if row else _DUMMY_HASH, password or "")
        if not row or not ok:
            raise AuthenticationError()
        return User.from_row(row)

    def change_password(self, user_id: int, current: str, new: str) -> None:
        row = self.users.get(user_id)
        if not check_password_hash(row["password_hash"], current or ""):
            raise ValidationError({"current_password": "Your current password is incorrect."})
        Validator({"new_password": new}).check("new_password", password_problem(new or "")).done()
        self.users.set_password(user_id, generate_password_hash(new))

    # ---------------------------------------------------------------------------- PIN
    def set_pin(self, user_id: int, pin: str, confirm: str) -> None:
        Validator({"pin": pin}).check("pin", pin_problem(pin or "")).done()
        if pin != confirm:
            raise ValidationError({"confirm_pin": "The two PINs don’t match."})
        self.users.set_pin(user_id, generate_password_hash(pin))

    def verify_pin(self, user_id: int, pin: str, now: datetime | None = None) -> None:
        """Raises unless the PIN is right. 3 wrong tries lock it for 30 minutes.
        Runs under the write lock so two quick guesses can't both slip through."""
        now = now or datetime.now(timezone.utc)
        with Database.write_transaction(self.conn):
            row = self.users.get(user_id)
            if not row or not row["pin_hash"]:
                raise PinNotSetError()
            if row["pin_locked_until"] and datetime.fromisoformat(row["pin_locked_until"]) > now:
                raise PinLockedError()
            if check_password_hash(row["pin_hash"], pin or ""):
                if row["pin_failed_count"]:
                    self.users.record_pin_failure(user_id, 0, None)
                return
            failed = row["pin_failed_count"] + 1
            locked = None
            if failed >= self.MAX_PIN_ATTEMPTS:
                locked = (now + timedelta(minutes=self.PIN_LOCK_MINUTES)).isoformat()
                failed = 0
            self.users.record_pin_failure(user_id, failed, locked)
        # Raised after COMMIT so the attempt counter is saved.
        if locked:
            raise PinLockedError()
        left = self.MAX_PIN_ATTEMPTS - failed
        raise PinError(f"Incorrect PIN. {left} attempt{'s' if left != 1 else ''} left.", attempts_left=left)
