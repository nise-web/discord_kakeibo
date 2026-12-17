"""変更前後の差分の文章化（確定済みの修正・再読み取り・/history で共用）。

入力は DB.snapshot_entry() と同じ形の dict（entry / items / discounts）。DBには触らない。
"""
from __future__ import annotations

import json
import unicodedata
from difflib import SequenceMatcher

BASIC_FIELDS = (
    ("date", "日付", None),
    ("store", "店名", None),
    ("total", "合計", "yen"),
    ("points_used", "ポイント", "yen"),
    ("payment_name", "支払方法", None),
)

ACTION_LABEL = {"edit": "✏️ 修正", "reread": "🔄 再読み取り", "delete": "🗑 削除",
                "refund_create": "↩️ 返金を登録", "refund_edit": "↩️ 返金を修正",
                "refund_delete": "↩️ 返金を削除"}


def _yen(v) -> str:
    try:
        return f"¥{int(v):,}"
    except (TypeError, ValueError):
        return str(v)


def _fmt(v, kind: str | None) -> str:
    if v is None or v == "":
        return "未設定" if kind is None else "¥0"
    return _yen(v) if kind == "yen" else str(v)


def item_key(it: dict) -> tuple[str, int]:
    """品目の照合キー（正規化した品名, 支払額）。"""
    name = unicodedata.normalize("NFKC", it.get("name") or "").lower()
    name = "".join(name.split())
    return name, int(it.get("paid") or 0)


def item_text(it: dict) -> str:
    qty = f" ×{it['quantity']}" if int(it.get("quantity") or 1) != 1 else ""
    disc = int(it.get("discount") or 0)
    price = f"{_yen(it['paid'])}（定価{_yen(it['list_price'])} −{disc:,}）" if disc else _yen(it["paid"])
    name = it.get("name") or ""
    if len(name) > 30:
        name = name[:29] + "…"
    return f"{name}{qty} {price} [{it.get('category') or '未分類'}]"


def basic_diff(before: dict, after: dict) -> list[str]:
    out = []
    for key, label, kind in BASIC_FIELDS:
        b, a = before.get(key), after.get(key)
        if (b or None) != (a or None) and not (kind == "yen" and int(b or 0) == int(a or 0)):
            out.append(f"・{label}: {_fmt(b, kind)} → {_fmt(a, kind)}")
    return out


def items_diff(before: list[dict], after: list[dict]) -> list[str]:
    """＝ 同じ／− 消える／＋ 増える／✏️ 支払額は同じで他（カテゴリ・数量・値引き）が変わる。"""
    out = []
    sm = SequenceMatcher(None, [item_key(i) for i in before], [item_key(i) for i in after], autojunk=False)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            for b, a in zip(before[i1:i2], after[j1:j2]):
                if item_text(b) != item_text(a):
                    out.append(f"✏️ {item_text(b)} → {item_text(a)}")
                else:
                    out.append(f"＝ {item_text(a)}")
        else:
            out += [f"− {item_text(b)}" for b in before[i1:i2]]
            out += [f"＋ {item_text(a)}" for a in after[j1:j2]]
    return out


def totals_check(snap: dict) -> str:
    total = int(snap["entry"].get("total") or 0)
    s = sum(int(i.get("paid") or 0) for i in snap["items"])
    if s == total:
        return f"検算: 品目合計 {_yen(s)} ＝ 合計 {_yen(total)} ✅"
    return f"検算: ⚠️ 品目合計 {_yen(s)} と合計 {_yen(total)} が ¥{total - s:+,} 合いません"


def snapshot_diff(before: dict, after: dict, *, include_equal: bool = True) -> dict[str, list[str]]:
    """{'basic': [...], 'items': [...]} を返す。include_equal=False なら ＝ 行を省く。"""
    items = items_diff(before["items"], after["items"])
    if not include_equal:
        items = [ln for ln in items if not ln.startswith("＝")]
    return {"basic": basic_diff(before["entry"], after["entry"]), "items": items}


def clip_lines(lines: list[str], limit: int) -> str:
    """Discord の文字数制限に収まるよう行単位で切る。"""
    out: list[str] = []
    used = 0
    for i, ln in enumerate(lines):
        if used + len(ln) + 1 > limit - 20:
            out.append(f"…ほか {len(lines) - i} 行")
            break
        out.append(ln)
        used += len(ln) + 1
    return "\n".join(out)


def _load(text: str | None) -> dict | None:
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def audit_summary(row) -> str:
    """/history 用の1件分の説明。"""
    action = row["action"]
    head = f"`{(row['created_at'] or '')[:16].replace('T', ' ')}` {ACTION_LABEL.get(action, action)}"
    before, after = _load(row["before_json"]), _load(row["after_json"])
    note = f"（{row['note']}）" if row["note"] else ""
    if action == "delete" and before:
        e = before["entry"]
        return (f"{head}{note}\n　削除前: {e.get('date')} {e.get('store') or '（店名なし）'} "
                f"{_yen(e.get('total'))}・品目{len(before['items'])}件")
    if action in ("refund_create", "refund_delete") and (after or before):
        e = (after or before)["entry"]
        return f"{head}{note}\n　#{e.get('id')} {e.get('date')} {_yen(e.get('total'))}"
    if before and after:
        d = snapshot_diff(before, after, include_equal=False)
        lines = d["basic"] + d["items"]
        body = "\n".join("　" + ln for ln in lines[:8])
        if len(lines) > 8:
            body += f"\n　…ほか {len(lines) - 8} 件"
        return f"{head}{note}\n{body or '　（表示できる差分なし）'}"
    return f"{head}{note}"
