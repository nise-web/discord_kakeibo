"""入力のパース。"""
from __future__ import annotations

import re
import unicodedata
from datetime import date, timedelta


def _norm(s: str) -> str:
    return unicodedata.normalize("NFKC", s or "").strip()


def parse_yen(s: str | None) -> int | None:
    s = _norm(s or "").replace(",", "").replace("¥", "").replace("円", "").replace(" ", "")
    if not re.fullmatch(r"-?\d+", s):
        return None
    return int(s)


def parse_date(s: str | None, today: date) -> date | None:
    s = _norm(s or "")
    if not s or s == "今日":
        return today
    rel = {"昨日": 1, "きのう": 1, "一昨日": 2, "おととい": 2}
    if s in rel:
        return today - timedelta(days=rel[s])
    m = re.fullmatch(r"(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})日?", s)
    try:
        if m:
            return date(int(m[1]), int(m[2]), int(m[3]))
        m = re.fullmatch(r"(\d{1,2})[-/.月](\d{1,2})日?", s)
        if m:
            d = date(today.year, int(m[1]), int(m[2]))
            # 年をまたいだ直後に「12/30」と入れたら去年とみなす
            return d.replace(year=today.year - 1) if d > today + timedelta(days=31) else d
    except ValueError:
        return None
    return None


def parse_month(s: str | None, today: date) -> tuple[int, int] | None:
    s = _norm(s or "")
    if not s:
        return today.year, today.month
    if s in ("先月", "前月"):
        return (today.year - 1, 12) if today.month == 1 else (today.year, today.month - 1)
    m = re.fullmatch(r"(\d{4})[-/.年]?(\d{1,2})月?", s)
    if m and 1 <= int(m[2]) <= 12:
        return int(m[1]), int(m[2])
    m = re.fullmatch(r"(\d{1,2})月?", s)
    if m and 1 <= int(m[1]) <= 12:
        mo = int(m[1])
        return (today.year if mo <= today.month else today.year - 1), mo
    return None
