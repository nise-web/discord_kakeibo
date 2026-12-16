"""金額入力の解析と USD→JPY 換算。

円入力はそのまま整数円として扱う。ドル入力（``$22`` / ``22USD`` /
``22ドル`` など）は、入力時点の最新参照レートで円に換算する。
レートは Frankfurter（ECB参照レート）を主、ExchangeRate-API open access を
予備として取得し、6時間キャッシュする。カード会社の為替手数料は含まない。
"""
from __future__ import annotations

import asyncio
import json
import re
import time
import unicodedata
import urllib.request
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

MAX_YEN = 100_000_000
_CACHE_TTL_SECONDS = 6 * 60 * 60
_cache: tuple[float, "ExchangeRate"] | None = None
_cache_lock = asyncio.Lock()


@dataclass(frozen=True)
class ParsedAmount:
    yen: int | None = None
    usd: Decimal | None = None


@dataclass(frozen=True)
class ExchangeRate:
    jpy_per_usd: Decimal
    as_of: str
    source: str


@dataclass(frozen=True)
class ResolvedAmount:
    yen: int
    note: str | None = None


class ExchangeRateError(RuntimeError):
    pass


def _norm(s: str | None) -> str:
    return unicodedata.normalize("NFKC", s or "").strip()


def parse_amount_input(s: str | int | None) -> ParsedAmount | None:
    """円またはドルの金額入力を解析する。不正なら None。"""
    if isinstance(s, int):
        return ParsedAmount(yen=s) if 0 <= s <= MAX_YEN else None
    text = _norm(s).replace(",", "").replace(" ", "")
    if not text:
        return None

    # ドル: $22 / US$22 / USD22 / 22USD / 22ドル / 22.50$
    usd_match = re.fullmatch(
        r"(?:(?:US)?\$|USD)(\d+(?:\.\d+)?)|(\d+(?:\.\d+)?)(?:USD|ドル|\$)",
        text,
        flags=re.IGNORECASE,
    )
    if usd_match:
        raw = usd_match.group(1) or usd_match.group(2)
        try:
            usd = Decimal(raw)
        except InvalidOperation:
            return None
        if usd < 0 or usd > Decimal(MAX_YEN):
            return None
        return ParsedAmount(usd=usd)

    yen_text = text.replace("¥", "").replace("円", "")
    if re.fullmatch(r"\d+", yen_text):
        yen = int(yen_text)
        return ParsedAmount(yen=yen) if yen <= MAX_YEN else None
    return None



def convert_usd_to_yen(usd: Decimal, rate: ExchangeRate) -> int:
    yen = int((usd * rate.jpy_per_usd).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    if yen > MAX_YEN:
        raise ExchangeRateError("換算後の金額が大きすぎます。")
    return yen


def _fetch_json(url: str) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "discord-kakeibo-bot/1.0"})
    with urllib.request.urlopen(req, timeout=8) as response:
        return json.loads(response.read().decode("utf-8"))


def _valid_rate(value: object) -> Decimal:
    rate = Decimal(str(value))
    if not Decimal("50") <= rate <= Decimal("300"):
        raise ExchangeRateError(f"為替レートが想定範囲外です: {rate}")
    return rate


def _fetch_usd_jpy_rate() -> ExchangeRate:
    errors: list[str] = []

    try:
        data = _fetch_json(
            "https://api.frankfurter.dev/v1/latest?base=USD&symbols=JPY")
        return ExchangeRate(
            jpy_per_usd=_valid_rate(data["rates"]["JPY"]),
            as_of=str(data.get("date") or "最新"),
            source="Frankfurter/ECB",
        )
    except Exception as e:  # 予備APIへ切り替える
        errors.append(f"Frankfurter: {e}")

    try:
        data = _fetch_json("https://open.er-api.com/v6/latest/USD")
        if data.get("result") != "success":
            raise ExchangeRateError(str(data.get("error-type") or "取得失敗"))
        return ExchangeRate(
            jpy_per_usd=_valid_rate(data["rates"]["JPY"]),
            as_of=str(data.get("time_last_update_utc") or "最新"),
            source="ExchangeRate-API",
        )
    except Exception as e:
        errors.append(f"ExchangeRate-API: {e}")

    raise ExchangeRateError("為替レートを取得できませんでした（" + " / ".join(errors) + "）")


async def get_usd_jpy_rate() -> ExchangeRate:
    global _cache
    now = time.monotonic()
    if _cache and now - _cache[0] < _CACHE_TTL_SECONDS:
        return _cache[1]
    async with _cache_lock:
        now = time.monotonic()
        if _cache and now - _cache[0] < _CACHE_TTL_SECONDS:
            return _cache[1]
        rate = await asyncio.to_thread(_fetch_usd_jpy_rate)
        _cache = (time.monotonic(), rate)
        return rate


def format_usd(usd: Decimal) -> str:
    return f"${usd:,.2f}"


async def resolve_amount_input(s: str | int | None) -> ResolvedAmount:
    """金額入力を円に確定する。ドルなら最新レートで換算し、根拠メモを返す。"""
    parsed = parse_amount_input(s)
    if parsed is None:
        raise ValueError("金額は円（例: 720）またはドル（例: $22 / 22USD / 22ドル）で入力してください。")
    if parsed.yen is not None:
        return ResolvedAmount(yen=parsed.yen)
    assert parsed.usd is not None
    rate = await get_usd_jpy_rate()
    yen = convert_usd_to_yen(parsed.usd, rate)
    note = (
        f"為替換算: {format_usd(parsed.usd)} × ¥{rate.jpy_per_usd:,.2f}"
        f"（{rate.as_of}、{rate.source}）＝ ¥{yen:,}（換算目安）"
    )
    return ResolvedAmount(yen=yen, note=note)


def merge_conversion_memo(existing: str | None, note: str | None) -> str | None:
    """既存メモへ換算根拠を入れる。古い「為替換算:」行は置き換える。"""
    if not note:
        return existing
    lines = [line for line in (existing or "").splitlines()
             if not line.startswith("為替換算:")]
    lines.append(note)
    return "\n".join(line for line in lines if line.strip()) or note
