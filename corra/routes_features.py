"""Pages for Payments, Notifications, Bills, Cards, Savings, Account and Security.

Same rules as routes.py: every page needs a login, every POST is CSRF-checked (in __init__.py),
and anything that moves money carries a one-time idempotency key so a double-tap can't pay twice.
"""
from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone

from flask import abort, current_app, flash, g, redirect, render_template, request, url_for

from .db import get_db
from .exceptions import CardDeclinedError, CorraError, PinError, ValidationError
from .models import POCKET_ICONS, Money
from .repositories import (AccountRepository, BeneficiaryRepository, NotificationRepository, TransactionRepository,
                           UserRepository)
from .routes import login_required, web
from .services.bills import DISCOS, NETWORKS, BillService, SimulatedBiller, plans_for
from .services.cards import MERCHANTS, PHYSICAL_CARD_FEE, CardService
from .services.rewards import RewardsService
from .services.savings import SavingsService
from .services.security import SecurityService
from .validators import amount, idempotency_key


def new_key() -> str:
    return secrets.token_urlsafe(24)


def bills() -> BillService:
    return BillService(get_db(), SimulatedBiller(current_app.config["SECRET_KEY"]))


def cards() -> CardService:
    return CardService(get_db(), current_app.config["SECRET_KEY"])


def form_key() -> str:
    key = idempotency_key(request.form.get("idempotency_key"))
    if not key:
        abort(400)
    return key


# ------------------------------------------------------------------- payments hub
@web.route("/payments")
@login_required
def payments():
    txs = TransactionRepository(get_db())
    return render_template("payments.html", recent=txs.recent_people(g.account.id),
                           saved=BeneficiaryRepository(get_db()).list(g.user.id))


# ------------------------------------------------------------------ notifications
@web.route("/notifications", methods=["GET", "POST"])
@login_required
def notifications():
    repo = NotificationRepository(get_db())
    if request.method == "POST":
        repo.mark_all_read(g.user.id)
        return redirect(url_for("web.notifications", kind=request.args.get("kind")))
    kind = request.args.get("kind") if request.args.get("kind") in ("money", "security", "savings", "bill", "card", "reward") else None
    items = repo.list(g.user.id, kind)
    return render_template("notifications.html", items=items, kind=kind)


# -------------------------------------------------------------------------- bills
@web.route("/bills")
@login_required
def bills_home():
    recent = TransactionRepository(get_db()).list_for_user(g.user.id, kind="bills", limit=5)
    return render_template("bills/index.html", recent=recent)


def _bill_page(kind: str, template: str, **extra):
    errors, form = {}, request.form.to_dict() if request.method == "POST" else request.args.to_dict()
    if request.method == "POST":
        try:
            tx = bills().pay(user_id=g.user.id, pin=form.get("pin", ""), kind=kind, form=form, idempotency_key=form_key())
            flash(f"Paid {tx.amount} for {tx.counterparty_name}.", "success")
            return redirect(url_for("web.transaction_detail", tx_id=tx.id))
        except ValidationError as exc:
            errors = exc.fields
        except PinError as exc:
            errors = {"pin": exc.user_message}
        except CorraError as exc:
            errors = {"form": exc.user_message}
    return render_template(template, form=form, errors=errors, key=form.get("idempotency_key") or new_key(),
                           networks=NETWORKS, **extra), (400 if errors else 200)


@web.route("/bills/airtime", methods=["GET", "POST"])
@login_required
def bills_airtime():
    return _bill_page("airtime", "bills/airtime.html", amounts=["100", "200", "500", "1000", "2000", "5000"])


@web.route("/bills/data", methods=["GET", "POST"])
@login_required
def bills_data():
    src = request.form if request.method == "POST" else request.args
    network = src.get("network") if src.get("network") in NETWORKS else "MTN"
    period = src.get("period") if src.get("period") in ("daily", "weekly", "monthly") else "monthly"
    return _bill_page("data", "bills/data.html", network=network, period=period, plans=plans_for(network, period))


@web.route("/bills/electricity", methods=["GET", "POST"])
@login_required
def bills_electricity():
    if request.method == "POST" and request.form.get("step") == "check":     # look up the meter, no money moves
        form, errors, customer = request.form.to_dict(), {}, None
        try:
            customer = bills().check_power({**form, "amount": form.get("amount") or "1000"})["customer"]
        except ValidationError as exc:
            errors = {k: v for k, v in exc.fields.items() if k != "amount"}
        return render_template("bills/electricity.html", form=form, errors=errors, key=form.get("idempotency_key") or new_key(),
                               discos=DISCOS, customer=customer), (400 if errors else 200)
    return _bill_page("electricity", "bills/electricity.html", discos=DISCOS, customer=None)


# -------------------------------------------------------------------------- cards
def _cards_page(details=None, errors=None, status=200):
    svc = cards()
    all_cards = svc.all(g.user.id)
    return render_template("cards/index.html", virtual=next(c for c in all_cards if c.kind == "virtual"),
                           physical=next((c for c in all_cards if c.kind == "physical"), None),
                           payments=svc.payments(g.user.id), details=details, errors=errors or {},
                           merchants=MERCHANTS, key=new_key(),
                           tab="physical" if request.args.get("tab") == "physical" else "virtual"), status


@web.route("/cards")
@login_required
def cards_home():
    return _cards_page()


web.add_url_rule("/cards", endpoint="cards", view_func=cards_home)   # the tab bar's name for it


@web.route("/cards/details", methods=["POST"])
@login_required
def cards_details():
    try:
        details = cards().details(g.user.id, "virtual", request.form.get("pin", ""))
    except PinError as exc:
        return _cards_page(errors={"pin": exc.user_message}, status=exc.status)
    return _cards_page(details=details)


@web.route("/cards/freeze", methods=["POST"])
@login_required
def cards_freeze():
    kind = request.form.get("kind") if request.form.get("kind") in ("virtual", "physical") else "virtual"
    frozen = request.form.get("frozen") == "1"
    cards().set_frozen(g.user.id, kind, frozen)
    flash("Card frozen. Payments will be declined until you unfreeze it." if frozen else "Card unfrozen.", "info" if frozen else "success")
    return redirect(url_for("web.cards"))


@web.route("/cards/switch", methods=["POST"])
@login_required
def cards_switch():
    try:
        cards().set_switch(g.user.id, "virtual", request.form.get("switch", ""), request.form.get("on") == "1")
    except ValidationError:
        abort(400)
    return redirect(url_for("web.cards"))


@web.route("/cards/order", methods=["GET", "POST"])
@login_required
def cards_order():
    errors, form = {}, request.form.to_dict()
    if request.method == "POST":
        try:
            cards().order_physical(g.user.id, form.get("pin", ""), form.get("address", ""), form_key())
            flash("Physical card ordered. It arrives in 3–5 working days.", "success")
            return redirect(url_for("web.cards"))
        except ValidationError as exc:
            errors = exc.fields
        except PinError as exc:
            errors = {"pin": exc.user_message}
        except CorraError as exc:
            errors = {"form": exc.user_message}
    return render_template("cards/order.html", form=form, errors=errors, fee=PHYSICAL_CARD_FEE,
                           key=form.get("idempotency_key") or new_key()), (400 if errors else 200)


@web.route("/cards/simulate", methods=["POST"])
@login_required
def cards_simulate():
    """Prototype only: pretend the card was used at a shop, to show freeze and the online switch working."""
    if not current_app.config["DEV_TOOLS"]:
        abort(404)
    value = amount(request.form.get("amount")) or Money(250_000)
    try:
        tx = cards().pay(g.user.id, request.form.get("merchant", ""), value, form_key())
        flash(f"{tx.counterparty_name} charged {tx.amount} to your card.", "success")
    except CardDeclinedError as exc:
        flash(exc.user_message, "warning")
    except CorraError as exc:
        flash(exc.user_message, "danger")
    return redirect(url_for("web.cards"))


# ------------------------------------------------------------------------ savings
@web.route("/savings")
@login_required
def savings_home():
    svc = SavingsService(get_db())
    pockets = svc.pockets(g.user.id)
    return render_template("savings/index.html", pockets=pockets, total=Money(sum(p.balance.kobo for p in pockets)))


web.add_url_rule("/savings", endpoint="savings", view_func=savings_home)


@web.route("/savings/new", methods=["GET", "POST"])
@login_required
def savings_new():
    errors, form = {}, request.form.to_dict() if request.method == "POST" else {"icon": "piggybank"}
    if request.method == "POST":
        try:
            pocket = SavingsService(get_db()).create(g.user.id, form)
            flash(f"{pocket.name} pocket created. Add some money to get started.", "success")
            return redirect(url_for("web.savings_pocket", pocket_id=pocket.id))
        except ValidationError as exc:
            errors = exc.fields
    return render_template("savings/new.html", form=form, errors=errors, icons=POCKET_ICONS), (400 if errors else 200)


@web.route("/savings/<int:pocket_id>")
@login_required
def savings_pocket(pocket_id: int):
    svc = SavingsService(get_db())
    pocket = AccountRepository(get_db()).pocket(g.user.id, pocket_id)
    return render_template("savings/pocket.html", pocket=pocket, history=svc.history(pocket), key=new_key(),
                           errors={}, icons=POCKET_ICONS)


@web.route("/savings/<int:pocket_id>/move", methods=["POST"])
@login_required
def savings_move(pocket_id: int):
    svc = SavingsService(get_db())
    into = request.form.get("direction") == "in"
    value = amount(request.form.get("amount"))
    try:
        if not value:
            raise ValidationError({"amount": "Enter an amount, e.g. 5000."})
        svc.move(g.user.id, pocket_id, value, into, form_key())
        flash(f"{value} {'added to' if into else 'moved out of'} this pocket.", "success")
        return redirect(url_for("web.savings_pocket", pocket_id=pocket_id))
    except CorraError as exc:
        pocket = AccountRepository(get_db()).pocket(g.user.id, pocket_id)
        errors = exc.fields if isinstance(exc, ValidationError) else {"amount": exc.user_message}
        return render_template("savings/pocket.html", pocket=pocket, history=svc.history(pocket), key=new_key(),
                               errors=errors, direction="in" if into else "out", icons=POCKET_ICONS), 400


@web.route("/savings/<int:pocket_id>/edit", methods=["POST"])
@login_required
def savings_edit(pocket_id: int):
    try:
        SavingsService(get_db()).edit(g.user.id, pocket_id, request.form.to_dict())
        flash("Pocket updated.", "success")
    except ValidationError as exc:
        flash(next(iter(exc.fields.values())), "danger")
    return redirect(url_for("web.savings_pocket", pocket_id=pocket_id))


@web.route("/savings/<int:pocket_id>/close", methods=["POST"])
@login_required
def savings_close(pocket_id: int):
    moved = SavingsService(get_db()).close(g.user.id, pocket_id, form_key())
    flash(f"Pocket closed. {moved} moved back to Main." if moved else "Pocket closed.", "info")
    return redirect(url_for("web.savings"))


# ------------------------------------------------------------------------ account
@web.route("/account")
@login_required
def account():
    sec = SecurityService(get_db())
    return render_template("account/index.html", checklist=sec.checklist(g.user.id),
                           linked=BeneficiaryRepository(get_db()).list(g.user.id)[:1])


@web.route("/limits")
@login_required
def limits():
    spent = TransactionRepository(get_db()).spent_today_kobo(g.account.id)
    return render_template("account/limits.html", spent_today=Money(spent))


@web.route("/statement")
@login_required
def statement():
    return render_template("account/statement.html")


# ----------------------------------------------------------------------- security
@web.route("/security")
@login_required
def security():
    sec = SecurityService(get_db())
    return render_template("security/index.html", checklist=sec.checklist(g.user.id),
                           devices=sec.devices(g.user.id, g.session_id), errors={})


def _security_error(errors: dict, status: int = 400):
    sec = SecurityService(get_db())
    return render_template("security/index.html", checklist=sec.checklist(g.user.id),
                           devices=sec.devices(g.user.id, g.session_id), errors=errors), status


@web.route("/security/devices/<int:session_id>/logout", methods=["POST"])
@login_required
def security_device_logout(session_id: int):
    if session_id == g.session_id:
        abort(400)
    SecurityService(get_db()).log_out(g.user.id, session_id)
    flash("That device has been logged out.", "success")
    return redirect(url_for("web.security"))


@web.route("/security/devices/logout-others", methods=["POST"])
@login_required
def security_logout_others():
    n = SecurityService(get_db()).log_out_others(g.user.id, g.session_id)
    flash(f"Logged out {n} other device{'s' if n != 1 else ''}." if n else "No other devices were signed in.", "success")
    return redirect(url_for("web.security"))


@web.route("/security/freeze", methods=["POST"])
@login_required
def security_freeze():
    try:
        SecurityService(get_db()).freeze(g.user.id, request.form.get("pin", ""))
    except PinError as exc:
        return _security_error({"freeze_pin": exc.user_message}, exc.status)
    flash("Account frozen. Nothing can leave it until you unfreeze it with your password.", "warning")
    return redirect(url_for("web.security"))


@web.route("/security/unfreeze", methods=["POST"])
@login_required
def security_unfreeze():
    try:
        SecurityService(get_db()).unfreeze(g.user.id, request.form.get("password", ""))
    except ValidationError as exc:
        return _security_error(exc.fields)
    flash("Account unfrozen.", "success")
    return redirect(url_for("web.security"))


@web.route("/security/pin", methods=["POST"])
@login_required
def security_pin():
    f = request.form
    try:
        SecurityService(get_db()).change_pin(g.user.id, f.get("current_pin", ""), f.get("new_pin", ""), f.get("confirm_pin", ""))
    except PinError as exc:
        return _security_error({"current_pin": exc.user_message}, exc.status)
    except ValidationError as exc:
        return _security_error(exc.fields)
    flash("Transaction PIN changed.", "success")
    return redirect(url_for("web.security"))


# ------------------------------------------------------------------------ rewards
@web.route("/rewards")
@login_required
def rewards():
    svc = RewardsService(get_db())
    goals = svc.goals(g.user.id)            # pays any goal finished since the last visit (once)
    return render_template("rewards/index.html", s=svc.summary(g.user.id), goals=goals, history=svc.history(g.user.id, 8),
                           tab=request.args.get("tab") if request.args.get("tab") in ("promos", "referrals") else "promos",
                           invite=url_for("web.register", ref=svc.code(g.user.id), _external=True), key=new_key(),
                           friends=UserRepository(get_db()).referrals(g.user.id), rate=int(svc.cashback_rate() * 100))


@web.route("/rewards/cashout", methods=["POST"])
@login_required
def rewards_cashout():
    try:
        moved = RewardsService(get_db()).cash_out(g.user.id, form_key())
        flash(f"{moved} moved to your Main account.", "success")
    except ValidationError as exc:
        flash(next(iter(exc.fields.values())), "info")
    return redirect(url_for("web.rewards"))


# ----------------------------------------------------------------------- services
SERVICES = [   # (group, label, icon, endpoint, endpoint args, search words)
    ("Send and receive", "Transfer", "arrowsleftright", "web.transfer", {}, "send bank money nip"),
    ("Send and receive", "Corra to Corra", "users", "web.transfer", {"bank": "CORRA"}, "send free friend"),
    ("Send and receive", "Add money", "plus", "web.add_money", {}, "fund deposit receive account number"),
    ("Send and receive", "Recipients", "addressbook", "web.beneficiaries", {}, "beneficiaries saved contacts import csv"),
    ("Bills and recharges", "Airtime", "phonecall", "web.bills_airtime", {}, "recharge mtn airtel glo 9mobile top up"),
    ("Bills and recharges", "Data", "devicemobile", "web.bills_data", {}, "internet bundle mtn airtel glo"),
    ("Bills and recharges", "Electricity", "lightning", "web.bills_electricity", {}, "nepa light power token prepaid ikedc"),
    ("Bills and recharges", "Bill history", "receipt", "web.transactions", {"kind": "bills"}, "receipts tokens"),
    ("Cards", "Virtual card", "creditcard", "web.cards", {}, "online netflix freeze details"),
    ("Cards", "Physical card", "package", "web.cards_order", {}, "order delivery verve atm pos"),
    ("Finance", "Savings", "piggybank", "web.savings", {}, "pockets goals save"),
    ("Finance", "Rewards", "gift", "web.rewards", {}, "cashback referral invite earn"),
    ("Finance", "Insights", "chartbar", "web.insights", {}, "spending analysis chart"),
    ("Accounts and settings", "Statement", "filetext", "web.statement", {}, "csv download export history"),
    ("Accounts and settings", "Limits", "gauge", "web.limits", {}, "tier daily kyc bvn"),
    ("Accounts and settings", "Security", "shieldcheck", "web.security", {}, "pin devices freeze password"),
    ("Accounts and settings", "Profile", "usercircle", "web.account", {}, "settings details email name"),
    ("Accounts and settings", "Notifications", "bell", "web.notifications", {}, "alerts messages"),
]


@web.route("/services")
@login_required
def services():
    q = (request.args.get("q") or "").strip().lower()[:40]
    items = [dict(group=gp, label=lb, icon=ic, href=url_for(ep, **args), words=f"{lb} {gp} {w}".lower())
             for gp, lb, ic, ep, args, w in SERVICES]
    shown = [i for i in items if all(part in i["words"] for part in q.split())] if q else items
    groups: dict[str, list] = {}
    for i in shown:
        groups.setdefault(i["group"], []).append(i)
    return render_template("services.html", groups=groups, q=q)
