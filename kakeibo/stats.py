"""集計クエリ。確定（confirmed）したデータだけを使う。

手入力もレシートも items に入っているので、集計は入力元に関係なく items を見るだけでよい。
返金は負の entry（kind='refund'、items.paid も負）なので、合計・カテゴリ別・予算・支払方法別は
クエリを変えずに返金日の期間で相殺される。
"""
from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date, timedelta

from .db import DB

BASE = "FROM items i JOIN entries e ON e.id=i.entry_id WHERE e.status='confirmed' AND e.date BETWEEN ? AND ?"


@dataclass(frozen=True)
class Period:
    start: date
    end: date  # 含む

    @property
    def args(self) -> tuple[str, str]:
        return self.start.isoformat(), self.end.isoformat()

    @property
    def days(self) -> int:
        return (self.end - self.start).days + 1


def month_period(year: int, month: int) -> Period:
    return Period(date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1]))


def prev_month(year: int, month: int) -> tuple[int, int]:
    return (year - 1, 12) if month == 1 else (year, month - 1)


def last_week(today: date) -> Period:
    """today を含む週の前週（月〜日）。"""
    monday = today - timedelta(days=today.weekday())
    return Period(monday - timedelta(days=7), monday - timedelta(days=1))


def total(db: DB, p: Period) -> int:
    return db.q1(f"SELECT COALESCE(SUM(i.paid),0) AS s {BASE}", p.args)["s"]


def discount_total(db: DB, p: Period) -> int:
    return db.q1(f"SELECT COALESCE(SUM(i.discount),0) AS s {BASE}", p.args)["s"]


def entry_count(db: DB, p: Period) -> int:
    """支出の件数（返金は数えない）。"""
    return db.q1("SELECT COUNT(*) AS n FROM entries e WHERE e.status='confirmed' AND e.kind='expense' "
                 "AND e.date BETWEEN ? AND ?", p.args)["n"]


def refund_summary(db: DB, p: Period) -> tuple[int, int]:
    """期間中（返金日基準）の確定した返金の (合計額（正の数）, 件数)。"""
    r = db.q1("SELECT COALESCE(-SUM(e.total),0) AS s, COUNT(*) AS n FROM entries e "
              "WHERE e.status='confirmed' AND e.kind='refund' AND e.date BETWEEN ? AND ?", p.args)
    return int(r["s"]), int(r["n"])


def by_category(db: DB, p: Period) -> list[tuple[str, int]]:
    rows = db.q(
        "SELECT COALESCE(c.name,'未分類') AS name, SUM(i.paid) AS s "
        "FROM items i JOIN entries e ON e.id=i.entry_id LEFT JOIN categories c ON c.id=i.category_id "
        "WHERE e.status='confirmed' AND e.date BETWEEN ? AND ? GROUP BY c.id ORDER BY s DESC",
        p.args,
    )
    return [(r["name"], r["s"]) for r in rows if r["s"]]


def category_spent(db: DB, category_id: int, p: Period) -> int:
    return db.q1(f"SELECT COALESCE(SUM(i.paid),0) AS s {BASE} AND i.category_id=?",
                 (*p.args, category_id))["s"]


def by_day(db: DB, p: Period) -> list[tuple[date, int]]:
    rows = {r["date"]: r["s"] for r in db.q(
        f"SELECT e.date AS date, SUM(i.paid) AS s {BASE} GROUP BY e.date", p.args)}
    return [(p.start + timedelta(days=k), rows.get((p.start + timedelta(days=k)).isoformat(), 0))
            for k in range(p.days)]


def by_payment(db: DB, p: Period) -> list[tuple[str, int]]:
    rows = db.q(
        "SELECT COALESCE(pm.name,'未設定') AS name, SUM(e.total) AS s FROM entries e "
        "LEFT JOIN payment_methods pm ON pm.id=e.payment_method_id "
        "WHERE e.status='confirmed' AND e.date BETWEEN ? AND ? GROUP BY pm.id ORDER BY s DESC",
        p.args,
    )
    out = [(r["name"], r["s"]) for r in rows if r["s"]]
    pts = db.q1("SELECT COALESCE(SUM(points_used),0) AS s FROM entries e "
                "WHERE e.status='confirmed' AND e.date BETWEEN ? AND ?", p.args)["s"]
    if pts:
        # ポイント利用分は各支払方法の金額に含まれる内数として別に出す
        out.append(("うちポイント利用", pts))
    return out


def top_stores(db: DB, p: Period, limit: int = 5) -> list[tuple[str, int, int]]:
    rows = db.q(
        "SELECT CASE WHEN e.store='' THEN '（店名なし）' ELSE e.store END AS name, "
        "SUM(e.total) AS s, SUM(CASE WHEN e.kind='refund' THEN 0 ELSE 1 END) AS n FROM entries e "
        "WHERE e.status='confirmed' AND e.date BETWEEN ? AND ? GROUP BY name ORDER BY s DESC LIMIT ?",
        (*p.args, limit),
    )
    return [(r["name"], r["s"], r["n"]) for r in rows]


def top_discount_stores(db: DB, p: Period, limit: int = 3) -> list[tuple[str, int]]:
    rows = db.q(
        "SELECT CASE WHEN e.store='' THEN '（店名なし）' ELSE e.store END AS store_name, SUM(i.discount) AS s "
        f"{BASE} GROUP BY store_name HAVING s > 0 ORDER BY s DESC LIMIT ?",
        (*p.args, limit),
    )
    return [(r["store_name"], r["s"]) for r in rows]


def budget_status(db: DB, year: int, month: int) -> list[dict]:
    p = month_period(year, month)
    out = []
    for b in db.budgets():
        spent = category_spent(db, b["category_id"], p)
        out.append({"category": b["name"], "category_id": b["category_id"],
                    "budget": b["monthly_amount"], "spent": spent,
                    "rate": spent / b["monthly_amount"] if b["monthly_amount"] else 0})
    return out


def pct_change(cur: int, prev: int) -> str:
    if not prev:
        return "—"
    return f"{(cur - prev) / prev * 100:+.1f}%"


def monthly_series(db: DB, end_year: int, end_month: int, months: int = 12) -> list[dict]:
    """/ask 用：月ごとのカテゴリ別合計。"""
    out = []
    y, m = end_year, end_month
    for _ in range(months):
        p = month_period(y, m)
        t = total(db, p)
        if t:
            out.append({"month": f"{y}-{m:02d}", "total": t, "discount": discount_total(db, p),
                        "by_category": dict(by_category(db, p))})
        y, m = prev_month(y, m)
    return list(reversed(out))
