"""File handling: export statements to CSV, import recipients from CSV.

Export writes a real file into the instance/exports folder (an audit copy) and also returns
the text for download. Import reads an uploaded CSV, validates every row and reports problems
per line instead of crashing on the first bad one.
"""
from __future__ import annotations

import csv
import io
from datetime import datetime
from pathlib import Path

from ..models import Transaction
from ..validators import account_number, clean_name
from .bank_client import BANK_NAMES

STATEMENT_COLUMNS = ["Date", "Reference", "Description", "Category", "Money in (₦)", "Money out (₦)", "Fee (₦)", "Status"]
IMPORT_COLUMNS = {"name", "bank_code", "account_number"}


def statement_csv(transactions: list[Transaction], export_dir: Path | None = None, owner: str = "statement") -> tuple[str, str]:
    """Returns (filename, csv_text). Also saves a copy when export_dir is given."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(STATEMENT_COLUMNS)
    for t in transactions:
        who = t.counterparty_name or ""
        writer.writerow([
            t.created_at.strftime("%Y-%m-%d %H:%M"), t.reference,
            f"{'From' if t.is_credit else 'To'} {who}".strip(), t.category,
            t.amount.naira if t.is_credit else "", "" if t.is_credit else t.amount.naira,
            t.fee.naira if t.fee else "", t.status,
        ])
    filename = f"corra-{owner}-{datetime.now():%Y%m%d-%H%M%S}.csv"
    text = buf.getvalue()
    if export_dir is not None:
        export_dir.mkdir(parents=True, exist_ok=True)
        (export_dir / filename).write_text(text, encoding="utf-8")
    return filename, text


def parse_beneficiaries_csv(raw: bytes, max_rows: int = 200) -> tuple[list[dict], list[str]]:
    """Read recipients from a CSV with columns name, bank_code, account_number (nickname optional).
    Returns (valid_rows, problems)."""
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return [], ["The file isn’t a UTF-8 text CSV."]
    reader = csv.DictReader(io.StringIO(text))
    headers = {h.strip().lower() for h in (reader.fieldnames or [])}
    if not IMPORT_COLUMNS.issubset(headers):
        return [], [f"The CSV needs these columns: {', '.join(sorted(IMPORT_COLUMNS))}."]
    rows, problems = [], []
    for line, raw_row in enumerate(reader, start=2):
        if line - 1 > max_rows:
            problems.append(f"Only the first {max_rows} rows were read.")
            break
        row = {k.strip().lower(): (v or "").strip() for k, v in raw_row.items() if k}
        name, code, number = clean_name(row.get("name")), row.get("bank_code"), account_number(row.get("account_number"))
        if not name or code not in BANK_NAMES or not number:
            problems.append(f"Line {line}: needs a valid name, bank code and 10-digit account number.")
            continue
        rows.append({"name": name, "bank_code": code, "bank_name": BANK_NAMES[code], "account_number": number,
                     "nickname": row.get("nickname") or None})
    return rows, problems
