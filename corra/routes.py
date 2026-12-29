"""Web pages and the small JSON API. Each view: validate input → call a service → render.

Money-changing forms use Post/Redirect/Get, so refreshing a result page never resends a transfer.
"""
from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone
from functools import wraps

from flask import (Blueprint, Response, abort, current_app, flash, g, jsonify, redirect, render_template, request,
                   session, url_for)

from .db import get_db
from .exceptions import CorraError, PinError, RateLimitedError, ValidationError
from .models import CATEGORIES, Money, transfer_fee
from .repositories import (AccountRepository, BeneficiaryRepository, NotificationRepository, TransactionRepository,
                           UserRepository)
from .services.security import SecurityService
from .services.auth import AuthService
from .services.bank_client import BANK_NAMES, BANKS
from .services.files import parse_beneficiaries_csv, statement_csv
from .services.insights import InsightsService
from .services.resilience import RateLimiter
from .services.transfers import TransferService
from .validators import Validator, account_number, amount, category, clean_email, clean_name, idempotency_key, narration

web = Blueprint("web", __name__)
api = Blueprint("api", __name__, url_prefix="/api")



def _limiter(name: str, limit: int, window: int) -> RateLimiter:
    """One limiter per app instance (so tests and workers don't share counters)."""
    ext = current_app.extensions.setdefault("corra_limiters", {})
    if name not in ext:
        ext[name] = RateLimiter(limit=limit, window=window)
    return ext[name]


def login_limiter() -> RateLimiter:            # 5 tries per 15 min per phone + IP
    return _limiter("login", 5, 15 * 60)


def transfer_limiter() -> RateLimiter:         # 10 transfers per minute per user
    return _limiter("transfer", 10, 60)


# ------------------------------------------------------------------ helpers
def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        user_id = session.get("user_id")
        # The cookie alone isn't enough: its device session must still be live (not logged out remotely).
        live = SecurityService(get_db()).check(session.get("sid")) if user_id else None
        if not live or live["user_id"] != user_id:
            if user_id:
                session.clear()
            if request.path.startswith("/api/"):
                return jsonify(error={"code": "UNAUTHORIZED", "message": "Please log in again."}), 401
            return redirect(url_for("web.login", next=request.path))
        g.session_id = live["id"]
        g.user = UserRepository(get_db()).get_user(user_id)
        g.account = AccountRepository(get_db()).for_user(user_id)
        g.unread = NotificationRepository(get_db()).unread_count(user_id)
        if not g.user.has_pin and request.endpoint not in ("web.set_pin", "web.logout"):
            return redirect(url_for("web.set_pin"))
        return view(*args, **kwargs)
    return wrapped


def transfers() -> TransferService:
    return TransferService(get_db(), current_app.extensions["corra_bank"], current_app.extensions["corra_breaker"],
                           current_app.config["BANK_TIMEOUT"])


def start_session(user_id: int) -> None:
    splashed = session.get("splashed")
    session.clear()                                   # new session id on login (prevents fixation)
    if splashed:
        session["splashed"] = True                    # don't replay the opening animation after logging in
    session["user_id"] = user_id
    session["csrf"] = secrets.token_urlsafe(32)
    token, _sid = SecurityService(get_db()).start(user_id, request.headers.get("User-Agent", ""), request.remote_addr)
    session["sid"] = token


# --------------------------------------------------------------------- auth
@web.route("/")
def index():
    return redirect(url_for("web.home") if session.get("user_id") else url_for("web.welcome"))


@web.route("/welcome")
def welcome():
    return render_template("auth/welcome.html")


@web.route("/register", methods=["GET", "POST"])
def register():
    errors, form = {}, {"referral_code": (request.args.get("ref") or "")[:12]}   # invite links: /register?ref=CRK7Q2MD
    if request.method == "POST":
        form = request.form.to_dict()
        try:
            user = AuthService(get_db()).register(form)
            start_session(user.id)
            flash("Your Corra account is ready. Now create your transaction PIN.", "success")
            return redirect(url_for("web.set_pin"))
        except ValidationError as exc:
            errors = exc.fields
        except CorraError as exc:
            errors = {"phone": exc.user_message}
    return render_template("auth/register.html", errors=errors, form=form)


@web.route("/login", methods=["GET", "POST"])
def login():
    error = None
    phone = request.form.get("phone", "")
    if request.method == "POST":
        key = f"{request.remote_addr}:{phone}"
        try:
            if not login_limiter().hit(key):
                raise RateLimitedError()
            user = AuthService(get_db()).login(phone, request.form.get("password", ""))
            login_limiter().reset(key)
            start_session(user.id)
            nxt = request.args.get("next", "")
            return redirect(nxt if nxt.startswith("/") and not nxt.startswith("//") else url_for("web.home"))
        except CorraError as exc:
            error = exc.user_message
    return render_template("auth/login.html", error=error, phone=phone)


@web.route("/logout", methods=["POST"])
def logout():
    live = SecurityService(get_db()).check(session.get("sid"))
    if live:
        SecurityService(get_db()).log_out(live["user_id"], live["id"])
    session.clear()
    flash("You’ve been logged out.", "info")
    return redirect(url_for("web.welcome"))


@web.route("/set-pin", methods=["GET", "POST"])
@login_required
def set_pin():
    errors = {}
    if request.method == "POST":
        try:
            AuthService(get_db()).set_pin(g.user.id, request.form.get("pin", ""), request.form.get("confirm_pin", ""))
            flash("Transaction PIN set. You’re all set!", "success")
            return redirect(url_for("web.home"))
        except ValidationError as exc:
            errors = exc.fields
    return render_template("auth/set_pin.html", errors=errors)


# --------------------------------------------------------------------- home
@web.route("/home")
@login_required
def home():
    from zoneinfo import ZoneInfo
    from .services.cards import CardService
    from .services.savings import SavingsService
    db, txs = get_db(), TransactionRepository(get_db())
    now = datetime.now(ZoneInfo("Africa/Lagos"))
    greeting = "Good morning" if now.hour < 12 else "Good afternoon" if now.hour < 17 else "Good evening"
    pockets = SavingsService(db).pockets(g.user.id)
    total = sum(p.balance.kobo for p in pockets)
    goals = sum(p.goal.kobo for p in pockets if p.goal)
    card = CardService(db, current_app.config["SECRET_KEY"]).virtual(g.user.id)
    _, month_out = txs.month_totals_kobo(g.account.id)
    bills = txs.list_for_user(g.user.id, kind="bills", limit=1)
    # a tiny bar chart of the last 6 days of spending, as percentages of the busiest day
    days = [db.execute("""SELECT COALESCE(SUM(amount_kobo + fee_kobo), 0) FROM transactions WHERE account_id = ? AND direction = 'debit'
                          AND type != 'pocket_transfer' AND status != 'failed' AND date(created_at, '+1 hour') = date('now', '+1 hour', ?)""",
                       (g.account.id, f"-{i} days")).fetchone()[0] for i in range(5, -1, -1)]
    spark = [round(d * 100 / max(days)) if max(days) else 0 for d in days]
    funded = db.execute("SELECT 1 FROM transactions WHERE account_id = ? AND direction = 'credit' LIMIT 1", (g.account.id,)).fetchone()
    from types import SimpleNamespace as NS
    setup = [NS(icon="lockkey", title="Create your transaction PIN", sub="Needed for every payment", done=g.user.has_pin, href=url_for("web.set_pin")),
             NS(icon="plus", title="Add money", sub="Transfer from any bank to your account number", done=bool(funded), href=url_for("web.add_money")),
             NS(icon="piggybank", title="Start a savings pocket", sub="Put money aside for rent, school fees or a trip", done=bool(pockets), href=url_for("web.savings_new")),
             NS(icon="envelope", title="Add a recovery email", sub="Helps you get back in if you lose your phone", done=bool(g.user.email), href=url_for("web.profile"))]
    from .services.rewards import RewardsService
    rewards = RewardsService(db)
    return render_template("home.html", recent=txs.list_for_user(g.user.id, limit=5), greeting=greeting, pockets=pockets,
                           rw=rewards.summary(g.user.id), rw_rate=int(rewards.cashback_rate() * 100),
                           savings_total=Money(total), savings_pct=min(100, total * 100 // goals) if goals else (100 if total else 0),
                           card=card, month_out=Money(month_out), month_name=now.strftime("%b"), last_bill=bills[0] if bills else None,
                           spark=spark, setup=setup, setup_left=any(not s.done for s in setup))


@web.route("/add-money", methods=["GET", "POST"])
@login_required
def add_money():
    if request.method == "POST":
        if not current_app.config["DEV_TOOLS"]:
            abort(404)
        value = amount(request.form.get("amount", "50000")) or Money(5_000_000)
        transfers().fund(g.account.account_number, value, f"test-{secrets.token_hex(8)}", "Test funding (prototype)")
        flash(f"{value} test money added.", "success")
        return redirect(url_for("web.home"))
    return render_template("add_money.html")


# ----------------------------------------------------------------- transfer
@web.route("/transfer", methods=["GET"])
@login_required
def transfer():
    prefill = {}
    bank = request.args.get("bank", "")
    if bank:   # from Payments: a bank code, or the bank name stored on a recent transfer
        code = bank if bank in BANK_NAMES else next((b["code"] for b in BANKS if b["name"] == bank), None)
        if code:
            prefill = {"bank_code": code, "account_number": account_number(request.args.get("account")) or ""}
    if request.args.get("beneficiary"):
        b = BeneficiaryRepository(get_db()).get(g.user.id, int(request.args["beneficiary"]))
        prefill = {"bank_code": b.bank_code, "account_number": b.account_number, "account_name": b.name}
    return render_template("transfer/form.html", banks=BANKS, categories=CATEGORIES, form=prefill, errors={},
                           beneficiaries=BeneficiaryRepository(get_db()).list(g.user.id))


@web.route("/transfer/review", methods=["POST"])
@login_required
def transfer_review():
    form = request.form.to_dict()
    try:
        data = (Validator(form)
                .field("bank_code", lambda v: v if v in BANK_NAMES else None, "Choose a bank.")
                .field("account_number", account_number, "Enter a 10-digit account number.")
                .field("amount", amount, "Enter an amount of at least ₦1, e.g. 5000 or 5000.50.")
                .field("narration", narration, "Keep the note under 100 characters.", required=False)
                .field("category", category, "Choose a category.")
                .done())
        # Verify the name on the server; never trust a name typed or sent by the browser.
        found = transfers().name_enquiry(data["bank_code"], data["account_number"], g.account.account_number)
    except ValidationError as exc:
        return render_template("transfer/form.html", banks=BANKS, categories=CATEGORIES, form=form, errors=exc.fields,
                               beneficiaries=BeneficiaryRepository(get_db()).list(g.user.id)), 400
    except CorraError as exc:
        return render_template("transfer/form.html", banks=BANKS, categories=CATEGORIES, form=form,
                               errors={"account_number": exc.user_message},
                               beneficiaries=BeneficiaryRepository(get_db()).list(g.user.id)), exc.status
    fee = transfer_fee(data["amount"], data["bank_code"] == "CORRA")
    # One key per transfer. If the form is submitted twice, the second is recognised and ignored.
    return render_template("transfer/review.html", data=data, recipient=found, fee=fee, total=data["amount"] + fee,
                           idem=secrets.token_urlsafe(24), save_default=request.form.get("save") == "1")


@web.route("/transfer/send", methods=["POST"])
@login_required
def transfer_send():
    form = request.form.to_dict()
    key = idempotency_key(form.get("idempotency_key"))
    data = (Validator(form)
            .field("bank_code", lambda v: v if v in BANK_NAMES else None, "Choose a bank.")
            .field("account_number", account_number, "Invalid account number.")
            .field("amount", amount, "Invalid amount.")
            .field("narration", narration, "", required=False)
            .field("category", category, "Choose a category.")
            .done()) if key else None
    if not data:
        abort(400)
    found = transfers().name_enquiry(data["bank_code"], data["account_number"], g.account.account_number)
    try:
        if not transfer_limiter().hit(f"tx:{g.user.id}"):
            raise RateLimitedError()
        tx = transfers().send(user_id=g.user.id, pin=form.get("pin", ""), bank_code=data["bank_code"],
                              account_number=data["account_number"], account_name=found["account_name"],
                              amount=data["amount"], narration=data["narration"], category=data["category"],
                              idempotency_key=key)
    except PinError as exc:
        fee = transfer_fee(data["amount"], data["bank_code"] == "CORRA")
        return render_template("transfer/review.html", data=data, recipient=found, fee=fee, total=data["amount"] + fee,
                               idem=key, pin_error=exc.user_message, save_default=form.get("save") == "1"), exc.status
    if form.get("save") == "1":
        try:
            BeneficiaryRepository(get_db()).create(g.user.id, found["account_name"], data["bank_code"],
                                                   found["bank_name"], data["account_number"])
        except CorraError:
            pass   # already saved; not worth bothering the user
    return redirect(url_for("web.transfer_result", tx_id=tx.id))


@web.route("/transfer/result/<int:tx_id>")
@login_required
def transfer_result(tx_id: int):
    tx = TransactionRepository(get_db()).get_for_user(tx_id, g.user.id)
    return render_template("transfer/result.html", tx=tx)


# ------------------------------------------------------------- transactions
@web.route("/transactions")
@login_required
def transactions():
    page = max(int(request.args.get("page", 1) or 1), 1)
    direction, q = request.args.get("direction") or None, (request.args.get("q") or "").strip() or None
    kind = "bills" if request.args.get("kind") == "bills" else None
    items = TransactionRepository(get_db()).list_for_user(g.user.id, direction=direction, search=q, kind=kind, limit=21, offset=(page - 1) * 20)
    return render_template("transactions/list.html", items=items[:20], has_more=len(items) > 20, page=page, direction=direction,
                           kind=kind, q=q or "")


@web.route("/transactions/<int:tx_id>")
@login_required
def transaction_detail(tx_id: int):
    return render_template("transactions/detail.html", tx=TransactionRepository(get_db()).get_for_user(tx_id, g.user.id))


@web.route("/transactions/export.csv")
@login_required
def export_csv():
    days = {"30": 30, "90": 90, "180": 180}.get(request.args.get("days", ""))
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S") if days else None
    items = TransactionRepository(get_db()).list_for_user(g.user.id, limit=5000, since=since)
    filename, text = statement_csv(items, current_app.config["EXPORT_DIR"], g.account.account_number)
    return Response(text, mimetype="text/csv", headers={"Content-Disposition": f"attachment; filename={filename}"})


# ------------------------------------------------------------ beneficiaries
@web.route("/beneficiaries", methods=["GET", "POST"])
@login_required
def beneficiaries():
    repo, errors = BeneficiaryRepository(get_db()), {}
    if request.method == "POST":                                     # Create
        form = request.form.to_dict()
        try:
            data = (Validator(form)
                    .field("bank_code", lambda v: v if v in BANK_NAMES else None, "Choose a bank.")
                    .field("account_number", account_number, "Enter a 10-digit account number.")
                    .field("nickname", lambda v: " ".join(str(v).split())[:40] or None, "", required=False)
                    .done())
            found = transfers().name_enquiry(data["bank_code"], data["account_number"], g.account.account_number)
            repo.create(g.user.id, found["account_name"], data["bank_code"], found["bank_name"], data["account_number"], data["nickname"])
            flash(f"Saved {found['account_name']}.", "success")
            return redirect(url_for("web.beneficiaries"))
        except ValidationError as exc:
            errors = exc.fields
        except CorraError as exc:
            errors = {"account_number": exc.user_message}
    return render_template("beneficiaries/list.html", items=repo.list(g.user.id), banks=BANKS, errors=errors)


@web.route("/beneficiaries/<int:ben_id>/edit", methods=["POST"])
@login_required
def beneficiary_edit(ben_id: int):                                      # Update
    nickname = " ".join(request.form.get("nickname", "").split())[:40] or None
    BeneficiaryRepository(get_db()).update_nickname(g.user.id, ben_id, nickname)
    flash("Recipient updated.", "success")
    return redirect(url_for("web.beneficiaries"))


@web.route("/beneficiaries/<int:ben_id>/delete", methods=["POST"])
@login_required
def beneficiary_delete(ben_id: int):                                    # Delete
    BeneficiaryRepository(get_db()).delete(g.user.id, ben_id)
    flash("Recipient removed.", "info")
    return redirect(url_for("web.beneficiaries"))


@web.route("/beneficiaries/import", methods=["POST"])
@login_required
def beneficiary_import():
    upload = request.files.get("file")
    if not upload or not upload.filename.lower().endswith(".csv"):
        flash("Choose a .csv file to import.", "danger")
        return redirect(url_for("web.beneficiaries"))
    rows, problems = parse_beneficiaries_csv(upload.read())
    repo, added = BeneficiaryRepository(get_db()), 0
    for r in rows:
        try:
            repo.create(g.user.id, r["name"], r["bank_code"], r["bank_name"], r["account_number"], r["nickname"]); added += 1
        except CorraError:
            problems.append(f"{r['name']} ({r['account_number']}) is already saved.")
    flash(f"Imported {added} recipient(s)." + (f" {len(problems)} line(s) skipped." if problems else ""), "success" if added else "warning")
    for p in problems[:5]:
        flash(p, "warning")
    return redirect(url_for("web.beneficiaries"))


# ------------------------------------------------------------ insights/profile
@web.route("/insights")
@login_required
def insights():
    return render_template("insights.html", s=InsightsService(get_db()).summary(g.user.id))


@web.route("/insights/chart.png")
@login_required
def insights_chart():
    return Response(InsightsService(get_db()).chart_png(g.user.id), mimetype="image/png")


@web.route("/profile", methods=["GET", "POST"])
@login_required
def profile():
    errors = {}
    if request.method == "POST":
        action = request.form.get("action")
        try:
            if action == "profile":
                data = (Validator(request.form.to_dict())
                        .field("full_name", clean_name, "Enter your full name.")
                        .field("email", clean_email, "Enter a valid email.", required=False).done())
                UserRepository(get_db()).update_profile(g.user.id, data["full_name"], data["email"])
                flash("Profile updated.", "success")
            elif action == "password":
                AuthService(get_db()).change_password(g.user.id, request.form.get("current_password", ""), request.form.get("new_password", ""))
                flash("Password changed.", "success")
            return redirect(url_for("web.profile"))
        except ValidationError as exc:
            errors = exc.fields
        except CorraError as exc:
            errors = {"email": exc.user_message}
    spent = TransactionRepository(get_db()).spent_today_kobo(g.account.id)
    return render_template("profile.html", errors=errors, spent_today=Money(spent))


# ---------------------------------------------------------------------- api
@api.route("/name-enquiry", methods=["POST"])
@login_required
def api_name_enquiry():
    body = request.get_json(silent=True) or {}
    number = account_number(body.get("account_number"))
    if not number or body.get("bank_code") not in BANK_NAMES:
        raise ValidationError({"account_number": "Choose a bank and enter a 10-digit account number."})
    found = transfers().name_enquiry(body["bank_code"], number, g.account.account_number)
    fee_for = amount(body.get("amount")) if body.get("amount") else None
    if fee_for:
        found["fee"] = str(transfer_fee(fee_for, body["bank_code"] == "CORRA"))
    return jsonify(found)


@api.route("/health")
def health():
    """Ready = database reachable and every balance matches its ledger."""
    mismatches = get_db().execute("SELECT COUNT(*) AS n FROM ledger_health").fetchone()["n"]
    ok = mismatches == 0
    return jsonify(ok=ok, ledger_mismatches=mismatches, bank_circuit=current_app.extensions["corra_breaker"].state), 200 if ok else 503


def register_blueprints(app) -> None:
    from . import routes_features  # noqa: F401  (adds its pages to the same blueprint)
    app.register_blueprint(web)
    app.register_blueprint(api)

    @app.template_filter("datetime")
    def fmt_datetime(value, fmt="%d %b %Y, %I:%M %p"):
        from zoneinfo import ZoneInfo
        out = value.astimezone(ZoneInfo("Africa/Lagos")).strftime(fmt).replace(" 0", " ")
        return out[1:] if out.startswith("0") else out

    @app.template_filter("by_day")
    def by_day(items):
        """Group transactions under Today / Yesterday / 'Mon 14 Dec' headings (Lagos time), newest first."""
        from datetime import datetime as _dt, timedelta
        from zoneinfo import ZoneInfo
        lagos = ZoneInfo("Africa/Lagos")
        today = _dt.now(lagos).date()
        groups: list[tuple[str, list]] = []
        for t in items:
            d = t.created_at.astimezone(lagos).date()
            label = ("Today" if d == today else "Yesterday" if d == today - timedelta(days=1)
                     else d.strftime("%a %d %b" if d.year == today.year else "%d %b %Y").replace(" 0", " "))
            if not groups or groups[-1][0] != label:
                groups.append((label, []))
            groups[-1][1].append(t)
        return groups

    @app.template_filter("tx_look")
    def tx_look(t):
        """How a transaction looks in a list: a monogram for people, a category icon for everything else."""
        from types import SimpleNamespace as NS
        cats = {"Food": ("food", "forkknife"), "Transport": ("move", "car"), "Entertainment": ("fun", "filmslate"),
                "Shopping": ("shop", "bag"), "Rent": ("home", "house"), "Family": ("home", "users"), "Bills": ("bill", "receipt"),
                "Savings": ("brand", "piggybank"), "Business": ("grey", "storefront")}
        if t.type == "transfer_out":
            return NS(person=True, kind="", icon="", sub=t.category if t.category != "Other" else (t.counterparty_bank or "Transfer"))
        if t.type == "transfer_in":
            return NS(person=True, kind="", icon="", sub=f"From {t.counterparty_bank or 'Corra'}")
        if t.type == "funding":
            return NS(person=False, kind="in", icon="arrowdownleft", sub="Money in")
        if t.type == "reversal":
            return NS(person=False, kind="in", icon="arrowclockwise", sub="Refund")
        if t.type == "pocket_transfer":
            return NS(person=False, kind="brand", icon="piggybank", sub="Savings")
        if t.type == "bill":
            ico = {"airtime": "devicemobile", "data": "wifihigh", "electricity": "lightning"}.get(t.counterparty_bank, "receipt")
            return NS(person=False, kind="bill", icon=ico, sub=t.counterparty_account or "Bill")
        if t.type == "fee":
            return NS(person=False, kind="grey", icon="creditcard", sub="Fee")
        if t.type == "reward":
            ico = {"Cashback": "coins", "Referral": "megaphone", "Goals": "target"}.get(t.category, "gift")
            return NS(person=False, kind="in" if t.is_credit else "brand", icon=ico, sub=t.narration or "Rewards")
        kind, ico = cats.get(t.category, ("grey", "creditcard"))
        return NS(person=False, kind=kind, icon=ico, sub=t.counterparty_bank or t.category)

    @app.template_filter("groupby_day")
    def groupby_day(items):
        return by_day(items)

    @app.template_filter("day_total")
    def day_total(rows):
        net = sum((t.total.kobo if not t.is_credit else -t.amount.kobo) * -1 for t in rows if t.status != "failed")
        return ("+" if net > 0 else "−" if net < 0 else "") + str(Money(abs(net)))

    @app.template_global("icon")
    def _icon(name, size=24, weight="regular", label=None, cls=""):
        from .icons import icon
        return icon(name, size, weight, label, cls)

    @app.template_filter("money_parts")
    def money_parts(value):
        """'₦25,000.50' -> ('₦25,000', '.50') so kobo can be drawn smaller, like Monzo and Wise."""
        whole, _, kobo = str(value).partition(".")
        return whole, ("." + kobo) if kobo else ""

    @app.template_filter("initials")
    def initials(name):
        parts = [p for p in str(name or "Corra").replace("-", " ").split() if p[0].isalpha()]
        return ("".join(p[0] for p in parts[:2]) or "C").upper()

    # Demo people only: real sign-ups keep their initials, because we have no photo of them.
    DEMO_FACES = {"ADAEZE NWOSU": "adaeze", "CHIDINMA OKAFOR": "chidinma", "NGOZI ADEYEMI": "ngozi",
                  "TUNDE BAKARE": "tunde", "FATIMA BELLO": "fatima"}

    @app.template_filter("face")
    def face(name):
        """The photo URL for one of the demo people, or None so the template falls back to initials."""
        key = " ".join(str(name or "").upper().split())
        slug = DEMO_FACES.get(key)
        return url_for("static", filename=f"img/people/{slug}.jpg") if slug else None

    @app.template_filter("tone")
    def tone(name):
        """A stable colour per counterparty, so the same person always gets the same avatar colour."""
        import zlib
        return f"tone-{zlib.crc32(str(name or '').upper().encode()) % 6}"
