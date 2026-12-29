"""Corra: a Nigerian digital banking app (prototype). Flask application factory."""
from __future__ import annotations

import logging
import os
import secrets
import threading
from logging.handlers import RotatingFileHandler
from pathlib import Path

from flask import Flask, jsonify, render_template, request, session

from .db import Database, close_db, get_db
from .exceptions import CorraError
from .services.bank_client import SimulatedBankClient
from .services.resilience import CircuitBreaker

__version__ = "1.0.0"


class Config:
    SECRET_KEY = os.environ.get("CORRA_SECRET_KEY") or secrets.token_hex(32)
    DATABASE = os.environ.get("CORRA_DATABASE")          # default: instance/corra.sqlite3
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    SESSION_COOKIE_SECURE = os.environ.get("CORRA_SECURE_COOKIES") == "1"
    PERMANENT_SESSION_LIFETIME = 15 * 60                 # log out after 15 minutes idle
    MAX_CONTENT_LENGTH = 256 * 1024                      # uploads up to 256 KB
    BANK_TIMEOUT = 8.0
    RECONCILE_EVERY = 30                                 # seconds; 0 disables the background job
    DEV_TOOLS = os.environ.get("CORRA_DEV_TOOLS", "1") == "1"   # "Add test money" button
    TESTING = False


CSP = ("default-src 'self'; script-src 'self'; "
       "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
       "font-src 'self' https://fonts.gstatic.com; img-src 'self' data:; connect-src 'self'; "
       "frame-ancestors 'none'; form-action 'self'; base-uri 'self'")


def create_app(overrides: dict | None = None) -> Flask:
    app = Flask(__name__, instance_relative_config=True)
    app.config.from_object(Config)
    if overrides:
        app.config.update(overrides)
    Path(app.instance_path).mkdir(parents=True, exist_ok=True)
    app.config["DATABASE"] = app.config["DATABASE"] or str(Path(app.instance_path) / "corra.sqlite3")
    app.config.setdefault("EXPORT_DIR", Path(app.instance_path) / "exports")

    _configure_logging(app)

    db = Database(app.config["DATABASE"])
    db.init_schema()
    app.extensions["corra_db"] = db
    app.extensions["corra_bank"] = app.config.get("BANK_CLIENT") or SimulatedBankClient()
    app.extensions["corra_breaker"] = CircuitBreaker(failures=5, cooldown=30)
    app.teardown_appcontext(close_db)

    _register_security(app)
    _register_errors(app)

    from .routes import register_blueprints
    register_blueprints(app)
    _register_cli(app)

    if app.config["RECONCILE_EVERY"] and not app.config["TESTING"]:
        _start_reconciler(app)
    return app


def _configure_logging(app: Flask) -> None:
    """Logs go to instance/logs/corra.log (rotated at 1 MB, 5 files kept) and the console."""
    log_dir = Path(app.instance_path) / "logs"
    log_dir.mkdir(exist_ok=True)
    handler = RotatingFileHandler(log_dir / "corra.log", maxBytes=1_000_000, backupCount=5, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger("corra")
    root.setLevel(logging.INFO)
    if not any(isinstance(h, RotatingFileHandler) for h in root.handlers):
        root.addHandler(handler)


def _register_security(app: Flask) -> None:
    @app.before_request
    def protect():
        session.permanent = True
        session.setdefault("csrf", secrets.token_urlsafe(32))
        # Every form post and API call must carry the session's CSRF token.
        if request.method in ("POST", "PUT", "PATCH", "DELETE") and not app.config.get("WTF_CSRF_DISABLED"):
            sent = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token")
            if not sent or not secrets.compare_digest(sent, session["csrf"]):
                if request.path.startswith("/api/"):
                    return jsonify(error={"code": "CSRF", "message": "Your session expired. Refresh the page."}), 400
                return render_template("errors/error.html", code=400, title="Session expired",
                                       message="Please go back, refresh the page and try again."), 400

    @app.after_request
    def headers(resp):
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        resp.headers.setdefault("Content-Security-Policy", CSP)
        if request.endpoint != "static":
            resp.headers["Cache-Control"] = "no-store"    # never cache balances or statements
        return resp

    @app.context_processor
    def inject():
        # The opening animation plays once per browser session, on the first full page someone sees.
        show_splash = (not session.get("splashed") and request.method == "GET" and app.config.get("SPLASH", not app.config["TESTING"])
                       and request.endpoint not in (None, "static") and not request.path.startswith("/api"))
        if show_splash:
            session["splashed"] = True
        return {"csrf_token": session.get("csrf", ""), "app_version": __version__, "dev_tools": app.config["DEV_TOOLS"],
                "show_splash": show_splash}


def _register_errors(app: Flask) -> None:
    log = logging.getLogger("corra.errors")

    @app.errorhandler(CorraError)
    def corra_error(err: CorraError):
        if request.path.startswith("/api/"):
            return jsonify(error={"code": err.code, "message": err.user_message, "details": err.details}), err.status
        return render_template("errors/error.html", code=err.status, title="We couldn’t do that", message=err.user_message), err.status

    @app.errorhandler(404)
    def not_found(_e):
        if request.path.startswith("/api/"):
            return jsonify(error={"code": "NOT_FOUND", "message": "Not found."}), 404
        return render_template("errors/error.html", code=404, title="Page not found", message="That page doesn’t exist."), 404

    @app.errorhandler(413)
    def too_large(_e):
        return render_template("errors/error.html", code=413, title="File too large", message="Upload a file smaller than 256 KB."), 413

    @app.errorhandler(Exception)
    def unexpected(err):
        # Anything we didn't plan for: log the details, show a calm message, never a stack trace.
        if hasattr(err, "code") and isinstance(getattr(err, "code"), int) and err.code < 500:
            return err
        log.exception("unhandled error on %s", request.path)
        if request.path.startswith("/api/"):
            return jsonify(error={"code": "INTERNAL", "message": "Something went wrong on our side."}), 500
        return render_template("errors/error.html", code=500, title="Something went wrong",
                               message="Your money is safe and nothing was sent twice. Please try again."), 500


def _register_cli(app: Flask) -> None:
    @app.cli.command("seed")
    def seed():
        """Create demo customers (Adaeze: 08034567812 / Corra2026! / PIN 4829)."""
        from .seed import seed_demo
        with app.app_context():
            for line in seed_demo(get_db(), app.config["SECRET_KEY"]):
                print(line)

    @app.cli.command("reconcile")
    def reconcile():
        """Settle pending transfers once (for a cron job)."""
        from .services.transfers import TransferService
        with app.app_context():
            n = TransferService(get_db(), app.extensions["corra_bank"], app.extensions["corra_breaker"]).reconcile()
            print(f"settled {n} transfer(s)")


def _start_reconciler(app: Flask) -> None:
    """Background thread that settles pending transfers every 30 s. Errors are logged, never fatal."""
    from .services.transfers import TransferService
    log = logging.getLogger("corra.reconciler")
    stop = threading.Event()

    def loop():
        while not stop.wait(app.config["RECONCILE_EVERY"]):
            conn = app.extensions["corra_db"].connect()
            try:
                n = TransferService(conn, app.extensions["corra_bank"], app.extensions["corra_breaker"]).reconcile()
                if n:
                    log.info("settled %d pending transfer(s)", n)
            except Exception:   # noqa: BLE001 — the job must never die
                log.exception("reconcile run failed")
            finally:
                conn.close()

    threading.Thread(target=loop, name="corra-reconciler", daemon=True).start()
    app.extensions["corra_reconciler_stop"] = stop
