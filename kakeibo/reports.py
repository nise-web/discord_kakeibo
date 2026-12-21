"""週報・月報・予算通知の組み立て。数字はすべて SQL で集計し、AIには集計値だけを渡す。"""
from __future__ import annotations

import calendar
import io
import logging
from dataclasses import dataclass, field
from datetime import date, timedelta

from . import charts, stats
from . import subscriptions as subs
from .ai import AI, AIError
from .db import DB

log = logging.getLogger(__name__)


@dataclass
class Report:
    title: str
    body: str
    images: list[tuple[str, io.BytesIO]] = field(default_factory=list)


def _bar(rate: float, width: int = 10) -> str:
    filled = max(0, min(width, int(round(rate * width))))  # 返金で負になっても崩さない
    return "█" * filled + "░" * (width - filled)


def _budget_lines(rows: list[dict]) -> list[str]:
    lines = []
    for b in rows:
        mark = "🔴" if b["rate"] >= 1 else ("🟡" if b["rate"] >= 0.8 else "🟢")
        lines.append(f"{mark} {b['category']} `{_bar(b['rate'])}` {b['rate'] * 100:.0f}%"
                     f"（¥{b['spent']:,} / ¥{b['budget']:,}）")
    return lines


def _cat_lines(rows: list[tuple[str, int]], total: int) -> list[str]:
    if not rows:
        return ["・支出なし"]
    if total <= 0:
        # 返金で合計が0以下の期間は割合を出さない
        return [f"・{n}: ¥{v:,}" for n, v in rows]
    return [f"・{n}: ¥{v:,}（{v / total * 100:.0f}%）" for n, v in rows]


def _refund_line(db: DB, p: stats.Period) -> list[str]:
    amount, n = stats.refund_summary(db, p)
    return [f"うち返金 −¥{amount:,}（{n}件）"] if n else []


async def weekly(db: DB, ai: AI | None, today: date) -> Report:
    p = stats.last_week(today)
    prev = stats.Period(p.start - timedelta(days=7), p.start - timedelta(days=1))  # 前々週の月〜日
    total = stats.total(db, p)
    prev_total = stats.total(db, prev)
    cats = stats.by_category(db, p)
    disc = stats.discount_total(db, p)
    budgets = stats.budget_status(db, today.year, today.month)

    lines = [
        f"**期間**: {p.start:%m/%d}（月）〜 {p.end:%m/%d}（日）",
        f"**合計**: ¥{total:,}（{stats.entry_count(db, p)}件）　前週比 {stats.pct_change(total, prev_total)}"
        f"（前週 ¥{prev_total:,}）",
        *_refund_line(db, p),
        "",
        "**カテゴリ別**",
        *_cat_lines(cats, total),
        "",
        f"**値引き合計**: ¥{disc:,}",
    ]
    if budgets:
        lines += ["", f"**今月の予算の消化率**（{today.month}月{today.day}日時点）", *_budget_lines(budgets)]

    if ai and total:
        data = {"期間": f"{p.start}〜{p.end}", "合計": total, "前週合計": prev_total,
                "前週比": stats.pct_change(total, prev_total), "カテゴリ別": dict(cats), "値引き合計": disc,
                "今月の予算": [{k: b[k] for k in ("category", "budget", "spent")} for b in budgets]}
        try:
            lines += ["", "**🤖 まとめ**", await ai.comment("weekly", data)]
        except AIError as e:
            log.warning("weekly comment failed: %s", e)
    return Report(title=f"📅 週報 {p.start:%Y/%m/%d}〜{p.end:%m/%d}", body="\n".join(lines))


async def monthly(db: DB, ai: AI | None, year: int, month: int, with_ai: bool = True,
                  today: date | None = None) -> Report:
    """year/month の月報（/summary でも使う）。"""
    p = stats.month_period(year, month)
    py, pm = stats.prev_month(year, month)
    prev_total = stats.total(db, stats.month_period(py, pm))
    yoy_total = stats.total(db, stats.month_period(year - 1, month))
    total = stats.total(db, p)
    cats = stats.by_category(db, p)
    disc = stats.discount_total(db, p)
    disc_stores = stats.top_discount_stores(db, p)
    stores = stats.top_stores(db, p, 5)
    pays = stats.by_payment(db, p)
    budgets = stats.budget_status(db, year, month)
    sub_rows = db.subscriptions(include_cancelled=True)
    sub_confirmed = db.q1(
        "SELECT COALESCE(SUM(total),0) AS amount, COUNT(*) AS n FROM entries "
        "WHERE status='confirmed' AND source='subscription' AND date BETWEEN ? AND ?",
        p.args,
    )
    sub_monthly = subs.monthly_equivalent(sub_rows)
    sub_annual = subs.annual_equivalent(sub_rows)
    sub_next_amount, sub_next_count = subs.scheduled_next_days(sub_rows, today or date.today(), 30)
    sub_active_count = sum(1 for r in sub_rows if r["status"] == "active")

    lines = [
        f"**合計**: ¥{total:,}（{stats.entry_count(db, p)}件）",
        f"前月比 {stats.pct_change(total, prev_total)}（¥{prev_total:,}）／"
        f"前年同月比 {stats.pct_change(total, yoy_total)}（¥{yoy_total:,}）",
        *_refund_line(db, p),
        "",
        "**カテゴリ別**",
        *_cat_lines(cats, total),
        "",
        f"**値引き合計**: ¥{disc:,}",
    ]
    if disc_stores:
        lines.append("値引きが多い店: " + "、".join(f"{n}（¥{v:,}）" for n, v in disc_stores))
    if stores:
        lines += ["", "**よく使った店 TOP5**",
                  *[f"{i}. {n}: ¥{s:,}（{c}回）" for i, (n, s, c) in enumerate(stores, 1)]]
    if budgets:
        lines += ["", "**予算の消化率**", *_budget_lines(budgets)]
    if sub_rows or sub_confirmed["n"]:
        lines += [
            "",
            "**🔁 サブスク**",
            f"・この月の確定請求: ¥{sub_confirmed['amount']:,}（{sub_confirmed['n']}件）",
            f"・現在の月換算固定費: ¥{sub_monthly:,}（年換算 ¥{sub_annual:,}、有効 {sub_active_count}件）",
            f"・今後30日の請求予定: ¥{sub_next_amount:,}（{sub_next_count}回）",
        ]

    images = []
    colors = charts.category_colors(db.category_names())
    for name, img in (
        ("category.png", charts.category_pie(cats, f"{year}年{month}月 カテゴリ別", colors)),
        ("daily.png", charts.daily_bars(stats.by_day(db, p), f"{year}年{month}月 日別の支出")),
        ("payment.png", charts.payment_bars(pays, f"{year}年{month}月 支払方法別")),
    ):
        if img:
            images.append((name, img))

    if ai and with_ai and total:
        data = {"対象月": f"{year}-{month:02d}", "合計": total, "前月合計": prev_total,
                "前月比": stats.pct_change(total, prev_total), "前年同月合計": yoy_total,
                "前年同月比": stats.pct_change(total, yoy_total), "カテゴリ別": dict(cats),
                "前月カテゴリ別": dict(stats.by_category(db, stats.month_period(py, pm))),
                "値引き合計": disc, "値引きが多い店": dict(disc_stores),
                "よく使った店": [{"店": n, "金額": s, "回数": c} for n, s, c in stores],
                "支払方法別": dict(pays),
                "予算": [{k: b[k] for k in ("category", "budget", "spent")} for b in budgets],
                "サブスク": {"この月の確定請求": sub_confirmed["amount"],
                            "現在の月換算固定費": sub_monthly,
                            "今後30日の請求予定": sub_next_amount}}
        try:
            lines += ["", "**🤖 分析と改善の提案**", await ai.comment("monthly", data)]
        except AIError as e:
            log.warning("monthly comment failed: %s", e)
    return Report(title=f"📊 {year}年{month}月の家計簿", body="\n".join(lines), images=images)


# ---- 予算通知 ----

def budget_alerts(db: DB, entry_id: int, today: date) -> list[tuple[list[tuple[str, str]], str]]:
    """確定した支出のカテゴリについて、80%・100%・ペース超過を判定する。

    戻り値は (送信成功後に notification_log へ記録するキー一覧, 本文) の一覧。
    ここでは記録しない。送信前に記録すると、送信失敗時に通知が失われるため、
    記録は呼び出し側が送信成功後に行う。重複判定は既存の記録で行う。
    """
    e = db.entry(entry_id)
    if not e:
        return []
    d = date.fromisoformat(e["date"])
    if (d.year, d.month) != (today.year, today.month):
        return []  # 過去月の登録では通知しない
    ym = f"{d.year}-{d.month:02d}"
    cat_ids = {r["category_id"] for r in db.items(entry_id) if r["category_id"]}
    budgets = {b["category_id"]: b for b in db.budgets()}
    p = stats.month_period(d.year, d.month)
    days_in_month = calendar.monthrange(d.year, d.month)[1]
    out = []
    for cid in cat_ids:
        b = budgets.get(cid)
        if not b:
            continue
        budget = b["monthly_amount"]
        spent = stats.category_spent(db, cid, p)
        rate = spent / budget
        if rate >= 1 and not db.was_notified("budget100", f"{ym}:{cid}"):
            # 100%を送ったら80%も済んだ扱いにするため、両方のキーを返す
            out.append(([("budget100", f"{ym}:{cid}"), ("budget80", f"{ym}:{cid}")],
                        f"🔴 **{b['name']}** が今月の予算を超えました：¥{spent:,} / ¥{budget:,}（{rate * 100:.0f}%）"))
        elif 0.8 <= rate < 1 and not db.was_notified("budget80", f"{ym}:{cid}"):
            out.append(([("budget80", f"{ym}:{cid}")],
                        f"🟡 **{b['name']}** が今月の予算の80%に達しました：¥{spent:,} / ¥{budget:,}"
                        f"（残り ¥{budget - spent:,}）"))
        elif rate < 0.8 and today.day >= 5:
            projected = spent / today.day * days_in_month
            if projected > budget and not db.was_notified("pace", f"{ym}:{cid}"):
                out.append(([("pace", f"{ym}:{cid}")],
                            f"⚠️ **{b['name']}** はこのペースだと月末に約 ¥{projected:,.0f} になり、"
                            f"予算 ¥{budget:,} を超えそうです（今 ¥{spent:,}、{today.day}/{days_in_month}日）。"))
    return out
