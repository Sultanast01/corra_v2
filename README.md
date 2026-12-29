<p align="center"><img src="corra/static/img/corra-mark.svg" width="72" alt="Corra logo"></p>

<h1 align="center">Corra</h1>
<p align="center"><b>A simple, secure digital bank for Nigerians, built in Python.</b><br>
Prototype for coursework. No real money moves.</p>

<p align="center"><img src="docs/opening-animation.gif" width="240" alt="Corra's opening animation: the cowry shell opens, the wordmark slides in, then the app appears">
&nbsp;&nbsp;<img src="docs/screenshots/02-home.png" width="240" alt="Corra home screen with an indigo balance card, coral Add money button, service tiles, rewards and recent transactions"></p>

---

## What is Corra? (plain English)

Corra is a website that behaves like a mobile banking app. You can:

- **Open an account** with your phone number and get a 10-digit account number.
- **Add money** (simulated) and see your balance.
- **Send money** to another Corra user or to any Nigerian bank. Corra checks the recipient's name first and asks for your 4-digit PIN.
- **See your history**: search it, filter it, open receipts and download a statement as a spreadsheet (CSV).
- **Save recipients**: add, rename and delete them, or import a list from a CSV file.
- **See where your money goes**: a chart of money in and out per month, and spending by category.
- **Save in pockets**: create pockets like "Rent" with an optional goal, move money in and out for free, and watch the progress bar fill.
- **Pay bills**: airtime and data for MTN, Airtel, Glo and 9mobile, and electricity (meter check first, then a 20-digit token on the receipt).
- **Use a virtual card**: see the full number only after your PIN, freeze it, switch online or foreign payments on and off, and order a physical card.
- **Stay safe**: a Security centre with a checklist, every signed-in device (log any of them out), PIN change, and a freeze button for the whole account.
- **Notifications**: money in, bills, card declines, new sign-ins and savings goals, with an unread dot on the bell.
- **Earn rewards**: 1% cashback on airtime, data and electricity (5% on Wednesdays, up to ₦20 a payment), ₦50 weekly goals, and a referral code. When a friend joins with your code and pays their first bill of ₦300 or more, you both get ₦500. Cash out to your main account any time.
- **Find anything fast**: a Services page with every feature as a tile, and a search box that understands words like "nepa", "recharge" or "pin".

The five demo people (Adaeze, Chidinma, Ngozi, Tunde and Fatima) have profile photos from Pexels (free to use under the Pexels licence), so the screens feel real. Anyone who signs up sees their initials instead.

The look is Corra's own: a light background with indigo as the main colour and coral for the things you tap, a bold indigo balance card, and five tabs (Home, Payments, Cards, Savings, Account). The colours are a theme (`data-theme` on the page), so a different palette is a few lines of CSS.
- **An animated tab bar**: each tab icon plays its own little animation when tapped (the roof drops onto the house, the arrows swap, the card flips, a coin drops into the piggy bank, the head pops up), and a coral pill slides from the tab you left to the one you opened. It is switched off for people who turn on reduced motion.
- **A branded opening**: a three-second intro plays once per visit. The cowry shell drops in and opens, a pearl and coral light appear, small cowries burst out, and "corra." slides in. It plays through without a skip button, and it is switched off for people who turn on reduced motion.

The "other banks" are simulated, so nobody is ever charged. Some special test numbers let you see what happens when things go wrong:

| Try this | What happens |
|---|---|
| Account number `0000000000` | "We couldn't find that account" |
| Account number `1111111111` | The transfer fails and you're refunded automatically, fee included |
| An amount ending in `.99` naira, e.g. ₦99 | The transfer stays *pending*; the reconciler finishes it later |
| Meter number `00000000000` | "We couldn't find that meter number" |
| Freeze the card, then **Pay** in the Prototype box on Cards | The card payment is declined and you get a notification |

## Run it on your computer

You need **Python 3.10 or newer**.

```bash
# 1. Get the code
git clone https://github.com/Sultanast01/corra_v2.git
cd corra_v2

# 2. Create a virtual environment and install the libraries
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt

# 3. Create the database with two demo users
flask --app corra seed

# 4. Start the app
flask --app corra run
```

Open http://127.0.0.1:5000 and log in with:

- **Phone:** 08034567812
- **Password:** Corra2026!
- **Transaction PIN:** 4829

A second demo user, Chidinma (08031234567), has the same password and PIN, so you can send money between the two.

## Run the tests

```bash
pytest
```

The 81 tests cover the money rules: no overspending even with 30 transfers at once, no double charges, refunds and PIN lockout. They also cover pockets, bills, cards (valid card numbers that are never stored), rewards (cashback, referrals and goals that can never pay twice), logging out other devices, validation, file import and export, the chart, and every page of the website, submitted with the token each form carries, just like a browser.

## Technology (as recommended in the brief)

| Requirement | How Corra meets it |
|---|---|
| Python 3.10+ | Written for Python 3.10–3.13 |
| Web framework | **Flask** |
| Database | **SQLite** (built into Python, no server needed) |
| Interface | **HTML/CSS/JS** with Jinja templates (own design system, Geist font, Phosphor icons) |
| Data analysis | **Pandas / NumPy** for the insights summary |
| Charts | **Matplotlib** for the money in/out chart |
| Testing | **Pytest** |
| Version control | **Git / GitHub** |

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for how it is built and [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) to put it online.

## Project layout

```
corra/
  __init__.py        app factory, security headers, CSRF, error pages, CLI commands
  models.py          OOP domain model: Money, Account → CustomerAccount / SystemAccount / PocketAccount, User, Transaction, Card
  exceptions.py      custom exception hierarchy (CorraError and subclasses)
  validators.py      input validation
  db.py              SQLite connection and safe write transactions
  schema.sql         tables, constraints and ledger triggers
  repositories.py    CRUD classes for users, accounts, transactions, beneficiaries
  routes.py          web pages and the small JSON API
  seed.py            demo data
  services/
    auth.py          sign-up, login, PIN with lockout
    transfers.py     sending money, ledger, refunds, reconciler
    bank_client.py   simulated interbank network
    resilience.py    timeouts, circuit breaker, rate limiter
    insights.py      Pandas + Matplotlib analysis
    files.py         CSV statement export and recipient import
    money.py         double-entry ledger and spending checks shared by every payment
    savings.py       savings pockets
    bills.py         airtime, data and electricity (simulated biller)
    cards.py         virtual and physical cards
    security.py      devices, account freeze, PIN change, checklist
    rewards.py       cashback, referral bonuses, weekly goals, cash-out
  routes_features.py pages for payments, bills, cards, savings, rewards, services, account and security
  icons.py           Phosphor icons (MIT) as inline SVG
  templates/         Jinja pages
  static/            CSS, JS, logos and licences
tests/               pytest suite
docs/                architecture and deployment guides
wsgi.py              entry point for hosting
```
