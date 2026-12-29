"""Custom exceptions. Each carries a stable code, an HTTP status and a message a customer can read.

Using our own exception classes (instead of generic errors) lets every layer raise a precise
problem, and lets the web layer turn it into a friendly message in one place.
"""
from __future__ import annotations


class CorraError(Exception):
    """Base class for every expected, user-facing error."""

    code = "ERROR"
    status = 400
    message = "Something went wrong. Please try again."

    def __init__(self, message: str | None = None, **details):
        super().__init__(message or self.message)
        self.user_message = message or self.message
        self.details = details


class ValidationError(CorraError):
    code, status, message = "VALIDATION_ERROR", 400, "Some details are missing or invalid."

    def __init__(self, fields: dict[str, str]):
        super().__init__(self.message, fields=fields)
        self.fields = fields


class AuthenticationError(CorraError):
    code, status, message = "INVALID_CREDENTIALS", 401, "Phone number or password is incorrect."


class NotFoundError(CorraError):
    code, status, message = "NOT_FOUND", 404, "Not found."


class AlreadyExistsError(CorraError):
    code, status, message = "ALREADY_EXISTS", 409, "That already exists."


class InsufficientFundsError(CorraError):
    code, status, message = "INSUFFICIENT_FUNDS", 422, "You don’t have enough money for this payment and its fee."


class DailyLimitError(CorraError):
    code, status, message = "DAILY_LIMIT_EXCEEDED", 422, "This would go over your daily transfer limit. Upgrade your tier to send more."


class AccountFrozenError(CorraError):
    code, status, message = "ACCOUNT_FROZEN", 403, "This account is frozen. Unfreeze it to make payments."


class SameAccountError(CorraError):
    code, status, message = "SAME_ACCOUNT", 422, "You can’t send money to your own account."


class PinError(CorraError):
    code, status, message = "PIN_INCORRECT", 401, "Incorrect PIN."


class PinLockedError(PinError):
    code, status, message = "PIN_LOCKED", 423, "Your PIN is locked after too many wrong attempts. Try again in 30 minutes."


class PinNotSetError(PinError):
    code, status, message = "PIN_NOT_SET", 409, "Set a transaction PIN first."


class RateLimitedError(CorraError):
    code, status, message = "RATE_LIMITED", 429, "Too many attempts. Please wait a few minutes and try again."


class BankUnavailableError(CorraError):
    code, status, message = "BANK_UNAVAILABLE", 503, "Bank services are unavailable right now. Please try again shortly."


class LedgerError(CorraError):
    """Raised if a posting would leave the books unbalanced. Should never reach a customer."""
    code, status, message = "LEDGER_ERROR", 500, "We couldn’t complete this safely. Your money hasn’t moved."


class CardDeclinedError(CorraError):
    code, status, message = "CARD_DECLINED", 402, "Card payment declined."


class BillerError(CorraError):
    code, status, message = "BILLER_ERROR", 422, "We couldn’t verify that with the biller. Check the details and try again."
