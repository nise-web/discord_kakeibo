"""AIが読んだ「書いてある数字」から、税込換算・値引きの振り分け・検算を行う。

AIは計算しない。ここで全部計算する。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from fractions import Fraction


REFUND_WORDS = ("返品", "返金", "取消", "取り消し")
REFUND_WARNING = ("↩️ 返品レシートの可能性があります。このまま登録すると支出として計上されます。"
                  "返金は元の支出に対して /refund で登録してください。")


def round_yen(x: Fraction | Decimal | int) -> int:
    if isinstance(x, Fraction):
        x = Decimal(x.numerator) / Decimal(x.denominator)
    return int(Decimal(x).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def allocate(amount: int, weights: list[int]) -> list[int]:
    """amount を weights の比率で整数に振り分ける（最大剰余法、合計は必ず amount）。"""
    n = len(weights)
    if n == 0:
        return []
    total_w = sum(max(w, 0) for w in weights)
    if total_w <= 0:
        weights = [1] * n
        total_w = n
    exact = [Fraction(amount * max(w, 0), total_w) if total_w else Fraction(0) for w in weights]
    base = [int(e) for e in exact]  # amount >= 0 前提で切り捨て
    rest = amount - sum(base)
    order = sorted(range(n), key=lambda i: (exact[i] - base[i], weights[i]), reverse=True)
    for i in order[:rest]:
        base[i] += 1
    return base


@dataclass
class Normalized:
    entry: dict
    items: list[dict]
    discounts: list[dict]  # {"name", "amount", "item_index"(None=全体)}
    warnings: list[str] = field(default_factory=list)


def _int(v, default: int = 0) -> int:
    try:
        return int(round(float(v)))
    except (TypeError, ValueError):
        return default


def normalize(raw: dict, today: date, category_names: list[str]) -> Normalized:
    """AIの読み取り結果（extract スキーマ）を、保存できる形に整える。"""
    warnings: list[str] = []
    exclusive = raw.get("tax_mode") == "exclusive"
    fallback_cat = "その他" if "その他" in category_names else (category_names[-1] if category_names else None)

    # 1. 行を順に見て、品目値引きは直前の品目にひも付ける
    items: list[dict] = []
    item_discount_lines: list[tuple[int, str, int]] = []   # (item_index, name, 金額(印字のまま))
    wide_discount_lines: list[tuple[str, int]] = []
    negative_item = False
    for line in raw.get("lines") or []:
        kind = line.get("kind")
        name = (line.get("name") or "").strip()
        if kind in ("item", "fee") and _int(line.get("amount")) < 0:
            negative_item = True
        amount = abs(_int(line.get("amount")))
        if kind in ("item", "fee"):
            rate = _int(line.get("tax_rate"), 10)
            if rate not in (0, 8, 10):
                rate = 10
            cat = line.get("category")
            if cat not in category_names:
                cat = fallback_cat
            items.append({
                "name": name or ("送料・手数料" if kind == "fee" else "品目"),
                "quantity": max(1, _int(line.get("quantity"), 1)),
                "price": amount,          # 印字の行金額（数量込み）
                "tax_rate": rate,
                "category": cat,
                "item_discount": 0,
            })
        elif kind == "item_discount":
            if items:
                idx = len(items) - 1
                items[idx]["item_discount"] += amount
                item_discount_lines.append((idx, name or "値引き", amount))
            else:
                wide_discount_lines.append((name or "値引き", amount))
        elif kind == "total_discount":
            wide_discount_lines.append((name or "値引き", amount))

    if not items:
        total = _int(raw.get("total"))
        items.append({"name": raw.get("store") or "支出", "quantity": 1, "price": total,
                      "tax_rate": 10, "category": fallback_cat, "item_discount": 0})
        warnings.append("品目を読み取れなかったので、合計を1品目として登録しました。")

    for it in items:
        if it["item_discount"] > it["price"]:
            warnings.append(f"「{it['name']}」の値引きが金額を超えています。")
            it["item_discount"] = it["price"]

    # 2. レシート全体の値引きを、品目値引き後の金額の比率で振り分ける
    wide_total = sum(a for _, a in wide_discount_lines)
    net_before_wide = [it["price"] - it["item_discount"] for it in items]
    if wide_total > sum(net_before_wide):
        warnings.append("全体の値引きが品目の合計を超えています。")
        wide_total = sum(net_before_wide)
    wide_shares = allocate(wide_total, net_before_wide)

    # 3. 税込に換算（外税なら品目ごとの税率で）
    out_items: list[dict] = []
    for it, share in zip(items, wide_shares):
        factor = Fraction(100 + it["tax_rate"], 100) if exclusive else Fraction(1)
        list_incl = round_yen(it["price"] * factor)
        paid = round_yen((it["price"] - it["item_discount"] - share) * factor)
        out_items.append({
            "name": it["name"],
            "quantity": it["quantity"],
            "list_price": list_incl,
            "discount": list_incl - paid,
            "paid": paid,
            "tax_rate": it["tax_rate"],
            "category": it["category"],
            "_item_discount_incl": round_yen(it["item_discount"] * factor),
            "_wide_incl_exact": share * factor,
        })

    # 値引き行の記録（税込換算後）
    discounts: list[dict] = []
    for idx, name, amt in item_discount_lines:
        factor = Fraction(100 + items[idx]["tax_rate"], 100) if exclusive else Fraction(1)
        discounts.append({"name": name, "amount": round_yen(amt * factor), "item_index": idx})
    if wide_discount_lines:
        wide_incl_total = round_yen(sum((o["_wide_incl_exact"] for o in out_items), Fraction(0)))
        printed_sum = sum(a for _, a in wide_discount_lines)
        # 複数の全体値引きは、印字額の比率で税込額を割り当てる
        for (name, amt), incl in zip(wide_discount_lines,
                                     allocate(wide_incl_total, [a for _, a in wide_discount_lines])):
            discounts.append({"name": name, "amount": incl if printed_sum else amt, "item_index": None})

    # 4. レシートの合計と照合し、端数は金額が最大の品目で調整
    printed_total = raw.get("total")
    paid_sum = sum(o["paid"] for o in out_items)
    if printed_total is None:
        total = paid_sum
        warnings.append("レシートの合計を読み取れませんでした。品目の合計を使っています。")
    else:
        total = _int(printed_total)
        diff = total - paid_sum
        if diff != 0:
            # 外税の端数（品目ごとの四捨五入とレシートの税計算の差）だけを自動調整する
            tolerance = max(2, len(out_items)) if exclusive else 0
            if abs(diff) <= tolerance:
                big = max(range(len(out_items)), key=lambda i: out_items[i]["paid"])
                out_items[big]["paid"] += diff
                out_items[big]["list_price"] += diff
            else:
                warnings.append(
                    f"⚠️ 品目の合計（¥{paid_sum:,}）とレシートの合計（¥{total:,}）が"
                    f" ¥{diff:+,} 合いません。読み取りを確認してください。"
                )

    for o in out_items:
        o.pop("_item_discount_incl", None)
        o.pop("_wide_incl_exact", None)

    # 5. 日付
    d = raw.get("date")
    try:
        entry_date = date.fromisoformat(d) if d else None
    except ValueError:
        entry_date = None
    if entry_date is None:
        entry_date = today
        warnings.append("日付を読み取れなかったので、今日の日付にしています。")
    elif entry_date > today:
        warnings.append("日付が未来になっています。確認してください。")

    points = max(0, _int(raw.get("points_used")))
    if points > total:
        warnings.append("ポイント利用額が合計を超えています。")

    # 金額は abs() で正にしているので、返品レシートは正の支出として読まれる。気づけるように警告だけ出す。
    texts = [raw.get("store") or ""] + [it["name"] for it in out_items]
    if (negative_item or (raw.get("total") is not None and _int(raw.get("total")) < 0)
            or any(any(w in t for w in REFUND_WORDS) for t in texts)):
        warnings.append(REFUND_WARNING)

    entry = {
        "date": entry_date.isoformat(),
        "store": (raw.get("store") or "").strip(),
        "total": total,
        "source": "online" if raw.get("document_type") == "online" else "receipt",
        "points_used": points,
        "payment_hint": raw.get("payment_method"),
        "payment_text": raw.get("payment_text"),
    }
    return Normalized(entry=entry, items=out_items, discounts=discounts, warnings=warnings)


def check_totals(total: int, items: list) -> list[str]:
    """確認画面用の検算（修正後にも使う）。"""
    s = sum(int(i["paid"]) for i in items)
    if s != total:
        return [f"⚠️ 品目の合計（¥{s:,}）とレシートの合計（¥{total:,}）が ¥{total - s:+,} 合いません。"]
    return []
