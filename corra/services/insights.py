"""Spending insights with Pandas (data analysis) and Matplotlib (visualisation)."""
from __future__ import annotations

import io
import sqlite3
from dataclasses import dataclass

import matplotlib

matplotlib.use("Agg")   # draw to images, no screen needed (safe on servers)
import matplotlib.pyplot as plt  # noqa: E402
import pandas as pd  # noqa: E402

from ..models import Money  # noqa: E402

BLUE, NAVY, GREEN, GREY = "#1556F0", "#0B1B3F", "#16B364", "#E3E8F2"


@dataclass
class Summary:
    money_in: Money
    money_out: Money
    by_category: list[tuple[str, Money, float]]   # (category, amount, share %)
    monthly: pd.DataFrame
    count: int


class InsightsService:
    def __init__(self, conn: sqlite3.Connection):
        self.conn = conn

    def frame(self, user_id: int) -> pd.DataFrame:
        """Successful transactions for one user as a DataFrame, amounts in naira."""
        df = pd.read_sql_query(
            """SELECT t.created_at, t.direction, t.type, t.category, t.amount_kobo, t.fee_kobo
                 FROM transactions t JOIN accounts a ON a.id = t.account_id
                WHERE a.user_id = ? AND a.kind = 'customer' AND t.status = 'successful'
                  AND t.type NOT IN ('reversal', 'pocket_transfer')""",
            self.conn, params=(user_id,))
        if df.empty:
            return df
        df["created_at"] = pd.to_datetime(df["created_at"], utc=True).dt.tz_convert("Africa/Lagos")
        df["month"] = df["created_at"].dt.strftime("%Y-%m")
        df["naira"] = (df["amount_kobo"] + df["fee_kobo"].where(df["direction"] == "debit", 0)) / 100
        return df

    def summary(self, user_id: int) -> Summary:
        df = self.frame(user_id)
        if df.empty:
            return Summary(Money(0), Money(0), [], pd.DataFrame(columns=["month", "in", "out"]), 0)
        money_in = int(df.loc[df.direction == "credit", "amount_kobo"].sum())
        out = df[df.direction == "debit"]
        money_out = int((out["amount_kobo"] + out["fee_kobo"]).sum())
        cats = out.groupby("category")["naira"].sum().sort_values(ascending=False)
        total = cats.sum() or 1
        by_category = [(c, Money(int(round(v * 100))), round(v / total * 100, 1)) for c, v in cats.items()]
        monthly = (df.pivot_table(index="month", columns="direction", values="naira", aggfunc="sum", fill_value=0)
                     .reindex(columns=["credit", "debit"], fill_value=0)
                     .rename(columns={"credit": "in", "debit": "out"})
                     .reset_index().tail(6))
        return Summary(Money(money_in), Money(money_out), by_category, monthly, len(df))

    def chart_png(self, user_id: int) -> bytes:
        """Bar chart of money in vs out per month, in Corra colours."""
        s = self.summary(user_id)
        fig, ax = plt.subplots(figsize=(4.8, 3.0), dpi=160)
        fig.patch.set_alpha(0); ax.set_facecolor("none")      # sits on the dark card
        if s.count == 0:
            ax.text(0.5, 0.5, "No transactions yet", ha="center", va="center", color=NAVY, fontsize=12)
            ax.axis("off")
        else:
            # Always show the last 6 months, with empty months as zero, so one busy month isn't one fat bar.
            this_month = pd.Timestamp.now(tz="Africa/Lagos").tz_localize(None).to_period("M")
            months = [this_month - i for i in range(5, -1, -1)]
            m = s.monthly.assign(month=s.monthly["month"].map(lambda v: pd.Period(v, "M"))).set_index("month")
            m = m.reindex(months, fill_value=0)
            x = range(len(months))
            ax.bar([i - 0.2 for i in x], m["in"], width=0.38, color=GREEN, label="Money in")
            ax.bar([i + 0.2 for i in x], m["out"], width=0.38, color=BLUE, label="Money out")
            ax.set_xticks(list(x), [p.strftime("%b") for p in months])
            ax.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(
                lambda v, _: f"₦{v / 1000:,.0f}k" if v >= 1000 else f"₦{v:,.0f}"))
            for side in ("top", "right"):
                ax.spines[side].set_visible(False)
            ax.spines["left"].set_color(GREY)
            ax.spines["bottom"].set_color(GREY)
            ax.tick_params(colors=NAVY, labelsize=10, length=0)
            ax.grid(axis="y", color=GREY, linewidth=0.8)
            ax.set_axisbelow(True)
            ax.legend(frameon=False, fontsize=10, labelcolor=NAVY, loc="lower left", bbox_to_anchor=(0, 1.0), ncol=2, handlelength=1, borderaxespad=0.2)
        fig.tight_layout()
        buf = io.BytesIO()
        fig.savefig(buf, format="png", transparent=True)
        plt.close(fig)   # free memory; charts are drawn per request
        return buf.getvalue()
