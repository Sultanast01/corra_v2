"""The v3 screens, driven through the web app the way a person would use them."""
import re

import pytest

from .conftest import Browser, balance, books_balanced, make_user

TAB_PAGES = ["/home", "/services", "/services?q=airtime", "/rewards", "/rewards?tab=referrals", "/cards?tab=physical", "/payments", "/bills", "/bills/airtime", "/bills/data", "/bills/electricity", "/cards", "/cards/order",
             "/savings", "/savings/new", "/account", "/limits", "/statement", "/security", "/insights", "/profile", "/beneficiaries"]
FLOW_PAGES = ["/notifications", "/transactions", "/transactions?kind=bills", "/transfer", "/add-money"]   # focused screens, no tab bar


@pytest.fixture
def ada(conn, browser):
    user, number = make_user(conn, fund_naira=100_000)
    browser.login()
    return user.id, number


def test_every_screen_renders_with_tab_bar_and_form_tokens(ada, browser):
    for page in TAB_PAGES + FLOW_PAGES:
        r = browser.get(page)
        assert r.status_code == 200, page
        html = r.get_data(as_text=True)
        assert ('class="tabbar"' in html) == (page in TAB_PAGES), page
        assert 'name="csrf_token" value=""' not in html, f"{page} has a form without a CSRF token"
        assert "cdn.jsdelivr" not in html and "bootstrap" not in html.lower(), page


def test_buy_airtime_from_the_page(ada, browser, conn):
    _, number = ada
    browser.get("/bills/airtime")
    r = browser.post("/bills/airtime", {"network": "MTN", "phone": "08030000001", "amount": "1500", "pin": "4829",
                                         "idempotency_key": "web-air-1"})
    assert r.status_code == 302 and "/transactions/" in r.headers["Location"]
    assert balance(conn, number) == 100_000_00 - 1_500_00
    assert "MTN airtime" in browser.get(r.headers["Location"]).get_data(as_text=True)
    # pressing pay twice does not charge twice
    browser.get("/bills/airtime")
    browser.post("/bills/airtime", {"network": "MTN", "phone": "08030000001", "amount": "1500", "pin": "4829",
                                    "idempotency_key": "web-air-1"})
    assert balance(conn, number) == 100_000_00 - 1_500_00 and books_balanced(conn)


def test_wrong_pin_on_bill_keeps_the_form(ada, browser):
    browser.get("/bills/airtime")
    r = browser.post("/bills/airtime", {"network": "GLO", "phone": "08030000001", "amount": "500", "pin": "0000",
                                             "idempotency_key": "web-air-2"})
    html = r.get_data(as_text=True)
    assert r.status_code in (400, 401, 403) and "incorrect" in html.lower() and 'value="500"' in html


def test_meter_check_then_token_on_receipt(ada, browser):
    browser.get("/bills/electricity")
    r = browser.post("/bills/electricity", {"disco": "IKEDC", "meter_type": "prepaid", "meter": "45067812341", "step": "check"})
    assert r.status_code == 200 and "OLUWASEUN ADEBAYO" in r.get_data(as_text=True)
    r = browser.post("/bills/electricity", {"disco": "IKEDC", "meter_type": "prepaid", "meter": "45067812341",
                                             "amount": "5000", "pin": "4829", "idempotency_key": "web-power-1"})
    receipt = browser.get(r.headers["Location"]).get_data(as_text=True)
    assert "Your electricity token" in receipt and re.search(r'class="token">\d{4}-\d{4}-\d{4}-\d{4}-\d{4}<', receipt)


def test_pocket_create_move_and_close(ada, browser, conn):
    _, number = ada
    browser.get("/savings/new")
    r = browser.post("/savings/new", {"name": "School fees", "icon": "graduationcap", "goal": "60000"})
    pocket_url = r.headers["Location"]
    browser.get(pocket_url)
    browser.post(pocket_url + "/move", {"direction": "in", "amount": "30000", "idempotency_key": "web-test-p-1"})
    html = browser.get(pocket_url).get_data(as_text=True)
    assert "50% of ₦60,000.00" in html and balance(conn, number) == 70_000_00
    assert "School fees" in browser.get("/home").get_data(as_text=True) or "1 pocket" in browser.get("/home").get_data(as_text=True)
    browser.get(pocket_url)
    browser.post(pocket_url + "/close", {"idempotency_key": "web-test-p-2"})
    assert balance(conn, number) == 100_000_00 and books_balanced(conn)


def test_card_freeze_from_the_page_blocks_payments(ada, browser, app):
    app.config["DEV_TOOLS"] = True
    browser.get("/cards")
    browser.post("/cards/freeze", {"kind": "virtual", "frozen": "1"})
    html = browser.get("/cards").get_data(as_text=True)
    assert "Unfreeze" in html and "Frozen" in html
    browser.post("/cards/simulate", {"merchant": "netflix", "amount": "4400", "idempotency_key": "web-test-c-1"})
    assert "declined" in browser.get("/cards").get_data(as_text=True).lower()


def test_card_details_need_the_pin(ada, browser):
    browser.get("/cards")
    assert "Copy number" not in browser.post("/cards/details", {"pin": "1111"}).get_data(as_text=True)
    browser.get("/cards")
    html = browser.post("/cards/details", {"pin": "4829"}).get_data(as_text=True)
    assert "Copy number" in html and re.search(r"5399 23\d\d \d{4} \d{4}", html)


def test_log_out_other_devices_really_ends_their_session(app, conn, ada, browser):
    phone_b = Browser(app.test_client())
    phone_b.login()
    assert phone_b.get("/home").status_code == 200
    browser.get("/security")
    browser.post("/security/devices/logout-others")
    r = phone_b.get("/home")
    assert r.status_code == 302 and "/login" in r.headers["Location"]
    assert browser.get("/home").status_code == 200


def test_notifications_mark_read(ada, browser, conn):
    from corra.repositories import NotificationRepository
    uid, _ = ada
    NotificationRepository(conn).add(uid, "money", "Test", "Body")
    assert '<span class="dot">' in browser.get("/home").get_data(as_text=True)
    browser.get("/notifications")
    browser.post("/notifications")
    assert '<span class="dot">' not in browser.get("/home").get_data(as_text=True)


def test_services_search_finds_by_meaning(ada, browser):
    html = browser.get("/services?q=nepa").get_data(as_text=True)
    assert ">Electricity<" in html.replace("</svg>", ">") and "Airtime" not in html.split('id="services"')[1]
    assert "Nothing matches" in browser.get("/services?q=zzzz").get_data(as_text=True)


def test_rewards_cashback_then_cash_out_from_the_page(ada, browser, conn):
    _, number = ada
    browser.get("/bills/airtime")
    browser.post("/bills/airtime", {"network": "MTN", "phone": "08030000001", "amount": "2000", "pin": "4829",
                                    "idempotency_key": "web-rw-bill-1"})
    html = browser.get("/rewards").get_data(as_text=True)
    assert "Cashback" in html and "cashback earned today" in html
    before = balance(conn, number)
    browser.post("/rewards/cashout", {"idempotency_key": "web-rw-cash-1"})
    assert balance(conn, number) > before and books_balanced(conn)
    assert "moved to your Main account" in browser.get("/rewards").get_data(as_text=True)


def test_invite_link_prefills_the_code_and_links_the_friend(app, conn, ada, browser):
    from corra.services.rewards import RewardsService
    uid, _ = ada
    code = RewardsService(conn).code(uid)
    assert code in browser.get("/rewards?tab=referrals").get_data(as_text=True)
    friend = Browser(app.test_client())
    assert f'value="{code}"' in friend.get(f"/register?ref={code}").get_data(as_text=True)
    friend.post("/register", {"full_name": "Bola Ade", "phone": "08030000009", "password": "Password1",
                              "confirm_password": "Password1", "referral_code": code})
    assert conn.execute("SELECT referred_by FROM users WHERE phone = '08030000009'").fetchone()[0] == uid


def test_card_switches_turn_on_and_off_from_the_page(ada, browser, conn):
    uid, _ = ada
    for switch in ("abroad_enabled", "online_enabled"):
        for on in ("1", "0"):
            browser.get("/cards")
            r = browser.post("/cards/switch", {"switch": switch, "on": on})
            assert r.status_code == 302, (switch, on)
            assert conn.execute(f"SELECT {switch} FROM cards WHERE user_id = ? AND kind = 'virtual'", (uid,)).fetchone()[0] == int(on)
    html = browser.get("/cards").get_data(as_text=True)          # the page must send exactly what the server accepts
    assert 'name="switch" value="abroad_enabled"' in html and 'name="switch" value="online_enabled"' in html


def test_tab_bar_is_pinned_to_the_screen():
    css = open("corra/static/css/corra.css", encoding="utf-8").read()
    last = css[css.rindex(".tabbar { position:"):]
    assert "position: fixed" in last


def test_notifications_page_shows_every_kind(ada, browser, conn):
    """Every kind the database allows must have an icon, or the page breaks for the person who received it."""
    from corra.repositories import NotificationRepository
    uid, _ = ada
    schema = open("corra/schema.sql", encoding="utf-8").read()
    allowed = re.search(r"notifications.*?CHECK \(kind IN \(([^)]*)\)\)", schema, re.S).group(1)
    kinds = re.findall(r"'(\w+)'", allowed)
    assert "reward" in kinds
    for k in kinds:
        NotificationRepository(conn).add(uid, k, f"Test {k}", "Body")
    r = browser.get("/notifications")
    assert r.status_code == 200
    html = r.get_data(as_text=True)
    assert all(f"Test {k}" in html for k in kinds)
    only = browser.get("/notifications?kind=reward").get_data(as_text=True)
    assert "Test reward" in only and "Test money" not in only


def test_welcome_page_and_opening_animation(app):
    """The first page a visitor sees: it must render, play the cowry intro, and the intro can't be tapped away."""
    app.config["SPLASH"] = True            # the intro is off by default in tests; switch it on here
    c = app.test_client()
    html = c.get("/welcome").get_data(as_text=True)
    assert "Open an account" in html and "hero-cowries" in html
    assert "data-splash" in html and 'class="pearl"' in html and "Tap to skip" not in html
    js = open("corra/static/js/app.js", encoding="utf-8").read()
    assert 'splash.addEventListener("click"' not in js


def test_every_template_compiles(app):
    """Catch template syntax errors in pages the other tests don't open."""
    import pathlib
    root = pathlib.Path("corra/templates")
    for path in root.rglob("*.html"):
        app.jinja_env.get_template(str(path.relative_to(root)).replace("\\", "/"))


def test_tab_bar_icons_are_built_for_animation(ada, browser):
    """Five tabs, each icon drawn in the named parts app.js animates, and the pill starts on the current tab."""
    html = browser.get("/savings").get_data(as_text=True)
    bar = html[html.index('<nav class="tabbar"'):html.index("</nav>", html.index('<nav class="tabbar"'))]
    assert 'data-active="3"' in bar and "--i: 3" in bar
    for k, part in [("home", "roof"), ("pay", "a1"), ("card", "flip"), ("save", "coin"), ("me", "head")]:
        assert f'data-k="{k}"' in bar and f'class="{part}"' in bar, k
    assert bar.count('aria-current="page"') == 1
    js = open("corra/static/js/app.js", encoding="utf-8").read()
    for k in ("home:", "pay:", "card:", "save:", "me:"):
        assert k in js
    assert "prefers-reduced-motion" in js


def test_demo_people_show_photos_and_others_show_initials(app):
    """The five demo people get their photo in the round avatar; anyone else keeps their initials."""
    with app.test_request_context():
        face = app.jinja_env.filters["face"]
        assert face("NGOZI ADEYEMI").endswith("img/people/ngozi.jpg")
        assert face("  adaeze   nwosu ") .endswith("img/people/adaeze.jpg")
        assert face("Bola Ahmed") is None
    client = app.test_client()
    for n in ("adaeze", "chidinma", "fatima", "ngozi", "tunde"):
        assert client.get(f"/static/img/people/{n}.jpg").status_code == 200
