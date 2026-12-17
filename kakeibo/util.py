"""入力のパース。"""
from __future__ import annotations

import re
import unicodedata
from datetime import date, timedelta


def _norm(s: str) -> str:
    return unicodedata.normalize("NFKC", s or "").strip()


TEXT_INPUT_MAX = 4000  # Discord の TextInput の max_length の上限


def text_input_fit(current: str | None, base_max: int) -> tuple[str, int]:
    """Modal の TextInput に入れる (default, max_length)。

    max_length より長い既存値を default に入れると Modal 自体が開けないので、
    既存値が base_max を超えるときは max_length をその長さまで広げる（Discord の上限 4000 まで）。
    4000字を超える異常な値だけは切り詰める（keep_if_untouched で元の値を守る）。
    """
    text = current or ""
    max_length = min(TEXT_INPUT_MAX, max(base_max, len(text)))
    return text[:max_length], max_length


def keep_if_untouched(submitted: str, shown_default: str, original: str | None) -> str:
    """切り詰めた default をそのまま送り返されたら、元の値に戻す（意図しない短縮を防ぐ）。"""
    original = original or ""
    if shown_default != original and submitted == shown_default:
        return original
    return submitted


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


def parse_future_date(s: str | None, today: date) -> date | None:
    """次回請求日など、未来寄りの日付を解釈する。

    年付きはそのまま（過去日も、過ぎた請求の確認待ちを作る用途で許す）。
    年なしの月日は次に来るその日、「15日」は次に来る15日として扱う。
    """
    s = _norm(s or "")
    if not s or s == "今日":
        return today
    rel = {"明日": 1, "あした": 1, "明後日": 2, "あさって": 2}
    if s in rel:
        return today + timedelta(days=rel[s])
    m = re.fullmatch(r"(\d{4})[-/.年](\d{1,2})[-/.月](\d{1,2})日?", s)
    if m:
        try:
            return date(int(m[1]), int(m[2]), int(m[3]))
        except ValueError:
            return None
    m = re.fullmatch(r"(\d{1,2})[-/.月](\d{1,2})日?", s)
    if m:
        month, day = int(m[1]), int(m[2])
        for year in range(today.year, today.year + 5):
            try:
                d = date(year, month, day)
            except ValueError:
                continue
            if d >= today:
                return d
        return None
    m = re.fullmatch(r"(\d{1,2})日?", s)
    if m:
        day = int(m[1])
        if not 1 <= day <= 31:
            return None
        year, month = today.year, today.month
        for _ in range(24):
            try:
                d = date(year, month, day)
            except ValueError:
                d = None
            if d is not None and d >= today:
                return d
            month += 1
            if month == 13:
                year, month = year + 1, 1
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
