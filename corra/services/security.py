"""Signed-in devices, account freeze and the security checklist.

Each login creates a row in ``sessions`` holding a hash of a random token; the browser keeps the token in
its (signed, HttpOnly) session cookie. Every request checks the row still exists and isn't revoked, so
logging a device out really ends it, even if someone copied the cookie.
"""
from __future__ import annotations

import hashlib
import re
import secrets
import sqlite3
from dataclasses import dataclass

from werkzeug.security import check_password_hash, generate_password_hash

from ..db import Database
from ..exceptions import ValidationError
from ..models import Device
from ..repositories import AccountRepository, NotificationRepository, SessionRepository, UserRepository
from ..validators import pin_problem
from .auth import AuthService


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def describe_device(user_agent: str) -> str:
    """'Mozilla/5.0 (Windows NT 10.0…) Chrome/120…' → 'Chrome on Windows'. Good enough to recognise a device."""
    ua = user_agent or ""
    browser = next((name for pat, name in [(r"Edg/", "Edge"), (r"OPR/|Opera", "Opera"), (r"Firefox/", "Firefox"),
                                           (r"Chrome/", "Chrome"), (r"Safari/", "Safari")] if re.search(pat, ua)), "Browser")
    system = next((name for pat, name in [(r"iPhone|iPad", "iPhone"), (r"Android", "Android"), (r"Windows", "Windows"),
                                          (r"Mac OS X|Macintosh", "Mac"), (r"Linux", "Linux")] if re.search(pat, ua)), "unknown device")
    return f"{browser} on {system}"


@dataclass
class Checklist:
    items: list[tuple[str, str, bool]]          # (title, detail, done)

    @property
    def done(self) -> int:
        return sum(1 for *_, ok in self.items if ok)


class SecurityService:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn
        self.sessions = SessionRepository(conn)
        self.users = UserRepository(conn)
        self.accounts = AccountRepository(conn)
        self.notes = NotificationRepository(conn)
        self.auth = AuthService(conn)

    # ------------------------------------------------------------------ sessions
    def start(self, user_id: int, user_agent: str, ip: str | None) -> tuple[str, int]:
        token = secrets.token_urlsafe(32)
        device = describe_device(user_agent)
        known = self.conn.execute("SELECT 1 FROM sessions WHERE user_id = ? AND device = ? LIMIT 1", (user_id, device)).fetchone()
        sid = self.sessions.create(user_id, hash_token(token), device, ip)
        if not known and self.conn.execute("SELECT COUNT(*) FROM sessions WHERE user_id = ?", (user_id,)).fetchone()[0] > 1:
            self.notes.add(user_id, "security", f"New sign-in on {device}",
                           "If this wasn’t you, log it out in Security centre and freeze your account.", "/security")
        return token, sid

    def check(self, token: str | None) -> dict | None:
        row = self.sessions.active(hash_token(token)) if token else None
        if row:
            self.sessions.touch(row["id"])
        return dict(row) if row else None

    def devices(self, user_id: int, current_id: int | None) -> list[Device]:
        return self.sessions.list_active(user_id, current_id)

    def log_out(self, user_id: int, session_id: int) -> None:
        self.sessions.revoke(user_id, session_id)

    def log_out_others(self, user_id: int, keep_id: int) -> int:
        return self.sessions.revoke_others(user_id, keep_id)

    # -------------------------------------------------------------- freeze / PIN
    def freeze(self, user_id: int, pin: str) -> None:
        self.auth.verify_pin(user_id, pin)
        account = self.accounts.for_user(user_id)
        self.accounts.set_status(account.id, "frozen")
        self.notes.add(user_id, "security", "Account frozen", "Transfers, bills and card payments are blocked until you unfreeze.", "/security")

    def unfreeze(self, user_id: int, password: str) -> None:
        """Unfreezing needs the password, not just the PIN, in case the PIN was what leaked."""
        row = self.users.get(user_id)
        if not check_password_hash(row["password_hash"], password or ""):
            raise ValidationError({"password": "That password is incorrect."})
        account = self.accounts.for_user(user_id)
        self.accounts.set_status(account.id, "active")
        self.notes.add(user_id, "security", "Account unfrozen", "Payments work again.", "/security")

    def change_pin(self, user_id: int, current: str, new: str, confirm: str) -> None:
        self.auth.verify_pin(user_id, current)
        problem = pin_problem(new or "")
        if problem:
            raise ValidationError({"new_pin": problem})
        if new != confirm:
            raise ValidationError({"confirm_pin": "The two PINs don’t match."})
        if new == current:
            raise ValidationError({"new_pin": "Choose a PIN you haven’t used just now."})
        with Database.write_transaction(self.conn):
            self.users.set_pin(user_id, generate_password_hash(new))
        self.notes.add(user_id, "security", "Transaction PIN changed", "If this wasn’t you, freeze your account now.", "/security")

    def checklist(self, user_id: int) -> Checklist:
        row = self.users.get(user_id)
        devices = len(self.sessions.list_active(user_id))
        return Checklist([
            ("Transaction PIN", "Set · needed for every payment", row["pin_hash"] is not None),
            ("Strong password", "8+ characters with a capital letter and a number", True),
            ("Recovery email", "Helps you get back in if you lose your phone" if not row["email"] else row["email"], bool(row["email"])),
            ("One device signed in", f"{devices} signed in" + ("" if devices <= 1 else " · log out the ones you don’t use"), devices <= 1),
        ])
