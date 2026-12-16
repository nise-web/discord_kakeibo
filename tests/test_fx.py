import asyncio
from decimal import Decimal

from kakeibo import fx
from kakeibo.bot import help_embeds


def test_parse_yen_and_usd_inputs():
    assert fx.parse_amount_input("720").yen == 720
    assert fx.parse_amount_input("¥1,200").yen == 1200
    assert fx.parse_amount_input("$22").usd == Decimal("22")
    assert fx.parse_amount_input("22USD").usd == Decimal("22")
    assert fx.parse_amount_input("11.86ドル").usd == Decimal("11.86")
    assert fx.parse_amount_input("US$22.50").usd == Decimal("22.50")
    assert fx.parse_amount_input("22.5") is None
    assert fx.parse_amount_input("-$22") is None
    assert fx.parse_amount_input("abc") is None


def test_convert_usd_to_yen_rounds_half_up():
    rate = fx.ExchangeRate(Decimal("161.845"), "2026-12-16", "test")
    assert fx.convert_usd_to_yen(Decimal("22"), rate) == 3561
    assert fx.convert_usd_to_yen(Decimal("11.86"), rate) == 1919


def test_resolve_usd_input_uses_latest_rate(monkeypatch):
    async def fake_rate():
        return fx.ExchangeRate(Decimal("162.00"), "2026-12-16", "Frankfurter/ECB")

    monkeypatch.setattr(fx, "get_usd_jpy_rate", fake_rate)
    resolved = asyncio.run(fx.resolve_amount_input("$22"))
    assert resolved.yen == 3564
    assert resolved.note == (
        "為替換算: $22.00 × ¥162.00（2026-12-16、Frankfurter/ECB）"
        "＝ ¥3,564（換算目安）"
    )


def test_merge_conversion_memo_replaces_old_rate():
    old = "月額$22\n為替換算: old"
    merged = fx.merge_conversion_memo(old, "為替換算: new")
    assert merged == "月額$22\n為替換算: new"


def test_help_mentions_usd_input():
    text = "\n".join(
        field.value
        for embed in help_embeds("all")
        for field in embed.fields
    )
    assert "$22" in text
    assert "最新為替で円換算" in text
