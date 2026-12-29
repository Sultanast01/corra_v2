"""End-to-end tests through the web interface (Flask test client)."""
import io
import re

from corra.models import Money

from .conftest import Browser, balance, books_balanced, make_user


def test_register_set_pin_and_land_on_home(browser):
    browser.get("/register")
    r = browser.post("/register", {"full_name": "Foyin Test", "phone": "0812 345 6789", "email": "f@example.com",
                                   "password": "Corra2026!", "confirm_password": "Corra2026!"})
    assert r.status_code == 302 and r.location.endswith("/set-pin")
    browser.get("/set-pin")
    assert b"too easy" in browser.post("/set-pin", {"pin": "1234", "confirm_pin": "1234"}).data
    r = browser.post("/set-pin", {"pin": "4829", "confirm_pin": "4829"})
    assert r.location.endswith("/home")
    assert b"Foyin" in browser.get("/home").data


def test_register_shows_field_errors(browser):
    browser.get("/register")
    r = browser.post("/register", {"full_name": "A", "phone": "123", "password": "weak", "confirm_password": "weak"})
    assert r.status_code == 200
    assert b"valid 11-digit" in r.data and b"at least 8 characters" in r.data


def test_login_rate_limit(browser, conn):
    make_user(conn)
    for _ in range(5):
        assert b"incorrect" in browser.login(password="Wrong123").data
    assert b"Too many attempts" in browser.login().data          # even the right password is blocked for now


def test_pages_require_login(browser):
    r = browser.get("/home")
    assert r.status_code == 302 and "/login" in r.location
    assert browser.client.post("/api/name-enquiry", json={}).status_code in (400, 401)


def test_csrf_blocks_forged_posts(app, conn):
    make_user(conn)
    client = app.test_client()
    r = client.post("/login", data={"phone": "08030000001", "password": "Password1"})   # no token
    assert r.status_code == 400 and b"Session expired" in r.data


def test_full_transfer_flow_and_refresh_safety(browser, conn):
    _, ada_no = make_user(conn, fund_naira=100000)
    browser.login()
    browser.get("/transfer")
    form = {"bank_code": "058", "account_number": "0123456789", "amount": "5,000", "category": "Food", "narration": "Lunch"}
    r = browser.post("/transfer/review", form)
    assert r.status_code == 200 and b"Review transfer" in r.data
    key = re.search(rb'name="idempotency_key" value="([^"]+)"', r.data).group(1).decode()
    send = {**form, "amount": "5000.00", "idempotency_key": key, "pin": "4829"}
    r1 = browser.post("/transfer/send", send)
    r2 = browser.post("/transfer/send", send)                   # the form submitted twice
    assert r1.status_code == r2.status_code == 302 and r1.location == r2.location
    assert b"Transfer successful" in browser.get(r1.location).data
    assert balance(conn, ada_no) == 10_000_000 - 500_000 - 1_000  # charged once, ₦10 fee
    assert books_balanced(conn)


def test_wrong_pin_shows_message_and_keeps_money(browser, conn):
    _, ada_no = make_user(conn, fund_naira=100000)
    browser.login()
    browser.get("/transfer")
    r = browser.post("/transfer/send", {"bank_code": "058", "account_number": "0123456789", "amount": "1000", "category": "Other",
                                        "idempotency_key": "abcdefgh1234", "pin": "0000"})
    assert r.status_code == 401 and b"2 attempts left" in r.data
    assert balance(conn, ada_no) == 10_000_000


def test_unknown_account_is_reported_on_the_form(browser, conn):
    make_user(conn, fund_naira=100000)
    browser.login()
    browser.get("/transfer")
    r = browser.post("/transfer/review", {"bank_code": "058", "account_number": "0000000000", "amount": "100", "category": "Other"})
    assert r.status_code == 404 and b"couldn\xe2\x80\x99t find" in r.data


def test_name_enquiry_api(browser, conn):
    make_user(conn)
    browser.login()
    browser.get("/transfer")
    r = browser.client.post("/api/name-enquiry", json={"bank_code": "058", "account_number": "0123456789"},
                            headers={"X-CSRF-Token": browser.token})
    assert r.status_code == 200 and r.get_json()["bank_name"] == "GTBank"


def test_beneficiary_crud_and_csv_import(browser, conn):
    make_user(conn)
    browser.login()
    browser.get("/beneficiaries")
    r = browser.post("/beneficiaries", {"bank_code": "058", "account_number": "0123456789", "nickname": "Ngozi"})   # Create
    assert r.status_code == 302
    page = browser.get("/beneficiaries").data                                                                    # Read
    assert b"Ngozi" in page
    ben_id = re.search(rb"/beneficiaries/(\d+)/edit", page).group(1).decode()
    browser.post(f"/beneficiaries/{ben_id}/edit", {"nickname": "Ngozi GTB"})                                       # Update
    assert b"Ngozi GTB" in browser.get("/beneficiaries").data
    browser.post(f"/beneficiaries/{ben_id}/delete")                                                              # Delete
    assert b"Ngozi GTB" not in browser.get("/beneficiaries").data
    csv_bytes = b"name,bank_code,account_number,nickname\nTunde Bakare,999992,8031234567,Tunde\nBad Row,999,12,\n"
    r = browser.post("/beneficiaries/import", {"file": (io.BytesIO(csv_bytes), "people.csv")}, content_type="multipart/form-data")
    assert r.status_code == 302
    page = browser.get("/beneficiaries").data
    assert b"Tunde" in page


def test_statement_export_writes_a_file(app, browser, conn):
    make_user(conn, fund_naira=2500)
    browser.login()
    r = browser.get("/transactions/export.csv")
    assert r.status_code == 200 and r.mimetype == "text/csv"
    assert b"Reference" in r.data and b"2500.00" in r.data
    assert list(app.config["EXPORT_DIR"].glob("*.csv"))         # audit copy saved to disk


def test_insights_and_chart(browser, conn):
    make_user(conn, fund_naira=100000)
    browser.login()
    assert b"Money in" in browser.get("/insights").data
    png = browser.get("/insights/chart.png")
    assert png.mimetype == "image/png" and png.data[:8] == b"\x89PNG\r\n\x1a\n"


def test_health_endpoint_and_security_headers(browser):
    r = browser.get("/api/health")
    assert "script-src 'self'" in r.headers["Content-Security-Policy"]
    assert r.headers["X-Frame-Options"] == "DENY" and r.headers["Cache-Control"] == "no-store"
    data = r.get_json()
    assert data["ok"] is True and data["ledger_mismatches"] == 0


def test_errors_are_friendly(browser, conn):
    make_user(conn)
    browser.login()
    r = browser.get("/transactions/999999")
    assert r.status_code == 404 and b"Transaction not found" in r.data
    assert browser.get("/no-such-page").status_code == 404


def test_opening_animation_plays_once_per_session(app, conn):
    make_user(conn)
    app.config["SPLASH"] = True
    b = Browser(app.test_client())
    assert b"data-splash" in b.get("/welcome").data          # first page: plays
    assert b"data-splash" not in b.get("/login").data        # second page: doesn't
    b.post("/login", {"phone": "08030000001", "password": "Password1"})
    assert b"data-splash" not in b.get("/home").data         # nor after login (the session is renewed)
    fresh = Browser(app.test_client())
    assert b"data-splash" in fresh.get("/login").data        # a new visit plays it again
