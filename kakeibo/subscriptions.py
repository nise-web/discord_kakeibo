"""サブスクリプションの周期計算。

請求日は「基準日（anchor_day）」を保持する。たとえば毎月31日請求なら
1/31 → 2/28 → 3/31 となり、2月で丸めた日がその後の基準にはならない。
"""
from __future__ import annotations

import calendar
from datetime import date, timedelta
from typing import Iterable, Mapping


def add_months(d: date, months: int, anchor_day: int | None = None) -> date:
    """d の months か月後。月末に無い日はその月の末日に丸める。"""
    if months < 0:
        raise ValueError("months must be >= 0")
    anchor = anchor_day or d.day
    if not 1 <= anchor <= 31:
        raise ValueError("anchor_day must be 1..31")
    total = d.year * 12 + (d.month - 1) + months
    year, month0 = divmod(total, 12)
    month = month0 + 1
    day = min(anchor, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def next_billing_date(current: date, interval_months: int, anchor_day: int | None = None) -> date:
    if interval_months < 1:
        raise ValueError("interval_months must be >= 1")
    return add_months(current, interval_months, anchor_day)


def advance_until(current: date, interval_months: int, anchor_day: int,
                  not_before: date) -> date:
    """current から周期を進め、not_before 以降の最初の請求日を返す。"""
    d = current
    # 周期は最低1か月なので、通常は数回で届く。異常データでも無限ループにしない。
    for _ in range(1200):
        if d >= not_before:
            return d
        d = next_billing_date(d, interval_months, anchor_day)
    raise ValueError("billing date is too far in the past")


def occurrences(next_date: date, interval_months: int, anchor_day: int,
                start: date, end: date) -> list[date]:
    """start〜end（両端含む）に来る請求日。next_date が過去でも周期から数える。"""
    if end < start:
        return []
    d = advance_until(next_date, interval_months, anchor_day, start)
    out: list[date] = []
    while d <= end and len(out) < 1200:
        out.append(d)
        d = next_billing_date(d, interval_months, anchor_day)
    return out


def cycle_label(interval_months: int) -> str:
    return {1: "毎月", 12: "毎年"}.get(interval_months, f"{interval_months}か月ごと")


def monthly_equivalent(subscriptions: Iterable[Mapping]) -> int:
    """有効な契約の月換算固定費（円未満は四捨五入）。"""
    total = sum(int(s["amount"]) / int(s["interval_months"])
                for s in subscriptions if s["status"] == "active")
    return int(total + 0.5)


def annual_equivalent(subscriptions: Iterable[Mapping]) -> int:
    total = sum(int(s["amount"]) * 12 / int(s["interval_months"])
                for s in subscriptions if s["status"] == "active")
    return int(total + 0.5)


def scheduled_between(subscriptions: Iterable[Mapping], start: date, end: date) -> tuple[int, int]:
    """期間中の請求予定（合計金額, 回数）。一時停止・解約済みは含めない。"""
    amount = 0
    count = 0
    for s in subscriptions:
        if s["status"] != "active":
            continue
        dates = occurrences(
            date.fromisoformat(s["next_billing_date"]),
            int(s["interval_months"]),
            int(s["anchor_day"]),
            start,
            end,
        )
        amount += int(s["amount"]) * len(dates)
        count += len(dates)
    return amount, count


def scheduled_next_days(subscriptions: Iterable[Mapping], today: date, days: int = 30) -> tuple[int, int]:
    """今日から days 日以内（今日を含む）の請求予定。"""
    return scheduled_between(subscriptions, today, today + timedelta(days=days))
