from datetime import date

from kakeibo.processing import allocate, normalize

CATS = ["食費", "外食", "日用品", "その他"]
TODAY = date(2026, 11, 9)


def line(kind, name, amount, qty=1, rate=10, cat="食費"):
    return {"kind": kind, "name": name, "amount": amount, "quantity": qty, "tax_rate": rate, "category": cat}


def raw(lines, total, mode="inclusive", **kw):
    return {"document_type": "receipt", "store": "テストマート", "date": "2026-11-08",
            "payment_method": None, "payment_text": "VISA", "points_used": 0,
            "tax_mode": mode, "total": total, "lines": lines, "notes": None, **kw}


def test_allocate_sums_exactly():
    assert sum(allocate(100, [333, 333, 334])) == 100
    assert allocate(10, [100, 0]) == [10, 0]
    assert allocate(0, [1, 2]) == [0, 0]


def test_inclusive_with_item_discount_attaches_to_previous():
    n = normalize(raw([line("item", "牛乳", 198, rate=8), line("item_discount", "値引", 50),
                       line("item", "洗剤", 300, cat="日用品")], 448), TODAY, CATS)
    milk, soap = n.items
    assert (milk["list_price"], milk["discount"], milk["paid"]) == (198, 50, 148)
    assert soap["paid"] == 300 and soap["category"] == "日用品"
    assert n.entry["total"] == 448 and not n.warnings
    assert n.discounts == [{"name": "値引", "amount": 50, "item_index": 0}]


def test_receipt_wide_coupon_allocated_by_ratio():
    n = normalize(raw([line("item", "A", 300), line("item", "B", 100),
                       line("total_discount", "クーポン", 100)], 300), TODAY, CATS)
    a, b = n.items
    assert (a["discount"], b["discount"]) == (75, 25)
    assert a["paid"] + b["paid"] == 300
    assert {"name": "クーポン", "amount": 100, "item_index": None} in n.discounts


def test_exclusive_tax_converted_and_rounding_adjusted_on_largest():
    # 外税: 8%の 101円 と 10%の 333円 → 税込 109.08 + 366.3。レシートは 税計算をまとめて 476 とする
    n = normalize(raw([line("item", "パン", 101, rate=8), line("item", "電池", 333, rate=10, cat="日用品")],
                      476, mode="exclusive"), TODAY, CATS)
    pan, bat = n.items
    assert pan["paid"] == 109
    assert bat["paid"] == 367  # 366 + 端数1 を最大の品目で調整
    assert sum(i["paid"] for i in n.items) == 476
    assert all(i["list_price"] - i["discount"] == i["paid"] for i in n.items)
    assert not n.warnings


def test_mismatch_is_warned_not_hidden():
    n = normalize(raw([line("item", "A", 100), line("item", "B", 200)], 500), TODAY, CATS)
    assert n.entry["total"] == 500
    assert any("合いません" in w for w in n.warnings)


def test_online_fee_is_own_item_and_source_online():
    n = normalize(raw([line("item", "本", 1500, cat="その他"), line("fee", "送料", 400, cat="その他")],
                      1900, document_type="online"), TODAY, CATS)
    assert n.entry["source"] == "online"
    assert [i["name"] for i in n.items] == ["本", "送料"]


def test_unknown_category_and_missing_date_fallback():
    r = raw([line("item", "謎", 100, cat="存在しない")], 100)
    r["date"] = None
    n = normalize(r, TODAY, CATS)
    assert n.items[0]["category"] == "その他"
    assert n.entry["date"] == "2026-11-09"
    assert any("日付" in w for w in n.warnings)
