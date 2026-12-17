"""データ品質チェック（/check）。読み取りのみで、AIは使わない。

run_checks は DB を読むだけで書き込まない。「問題なし」と判断済みのものは
notification_log の kind='dup_ok'（重複ではないペア）と 'check_ok:<種類>' で除く。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable

from . import stats
from .db import DB

LEVEL_ACTION = "要対応"
LEVEL_REVIEW = "要確認"
LEVEL_INFO = "参考"

# (key, 表示名, 区分)。表示もこの順。
CHECKS: list[tuple[str, str, str]] = [
    ("stale_pending", "24時間を過ぎた未確定", LEVEL_ACTION),
    ("no_payment", "確定済みで支払方法が未設定", LEVEL_ACTION),
    ("total_mismatch", "品目合計と合計が合わない", LEVEL_ACTION),
    ("no_items", "品目が0件", LEVEL_ACTION),
    ("bad_date", "未来・2000年より前の日付", LEVEL_ACTION),
    ("bad_amount", "ポイント>合計・値引き>定価・金額の符号", LEVEL_ACTION),
    ("over_refund", "返金が元の支出を超えている", LEVEL_ACTION),
    ("duplicate", "確定済み同士の重複候補", LEVEL_REVIEW),
    ("missing_image", "元画像のファイルが無い", LEVEL_REVIEW),
    ("subscription", "サブスクの確認待ち放置・次回請求日が過去", LEVEL_REVIEW),
    ("reference", "参考（予算・分類）", LEVEL_INFO),
]
CHECK_LABEL = {k: label for k, label, _ in CHECKS}
# 「問題なし」として今後出さないようにできる種類
DISMISSABLE = {"duplicate", "missing_image"}


@dataclass
class CheckResult:
    key: str
    label: str
    level: str
    ids: list[int] = field(default_factory=list)          # 対象の entry ID
    lines: list[str] = field(default_factory=list)        # ID 以外の説明
    dismiss: list[tuple[str, str, str]] = field(default_factory=list)  # (kind, target, 表示名)

    @property
    def count(self) -> int:
        """件数。重複はペア数、サブスク・参考は行数。"""
        if self.key in ("duplicate", "subscription", "reference"):
            return len(self.lines)
        return len(self.ids)


def _parse_dt(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.astimezone()


def run_checks(db: DB, today: date, now: datetime | None = None,
               image_exists: Callable[[str], bool] | None = None) -> list[CheckResult]:
    now = now or datetime.now().astimezone()
    image_exists = image_exists or (lambda p: Path(p).exists())
    results = {k: CheckResult(k, label, level) for k, label, level in CHECKS}
    ok = {k: db.notified_targets(f"check_ok:{k}") for k in results}

    def add(key: str, entry_id: int) -> None:
        r = results[key]
        if str(entry_id) not in ok[key] and entry_id not in r.ids:
            r.ids.append(entry_id)

    rows = db.q(
        "SELECT e.*, (SELECT COALESCE(SUM(i.paid),0) FROM items i WHERE i.entry_id=e.id) AS items_paid, "
        "(SELECT COUNT(*) FROM items i WHERE i.entry_id=e.id) AS n_items FROM entries e ORDER BY e.id")
    for e in rows:
        eid = e["id"]
        refund = e["kind"] == "refund"
        if e["status"] == "pending":
            created = _parse_dt(e["created_at"])
            if created is not None and now - created > timedelta(hours=24):
                add("stale_pending", eid)
        if e["status"] == "confirmed" and e["payment_method_id"] is None:
            add("no_payment", eid)
        if e["n_items"] == 0:
            add("no_items", eid)
        elif int(e["items_paid"]) != int(e["total"]):
            add("total_mismatch", eid)
        try:
            d = date.fromisoformat(e["date"])
            if d > today or d < date(2000, 1, 1):
                add("bad_date", eid)
        except (TypeError, ValueError):
            add("bad_date", eid)
        if refund:
            if int(e["total"]) > 0:
                add("bad_amount", eid)
        elif int(e["points_used"]) > int(e["total"]) or int(e["points_used"]) < 0 or int(e["total"]) < 0:
            add("bad_amount", eid)
        if e["image_path"] and not image_exists(e["image_path"]):
            add("missing_image", eid)

    # 品目単位：値引き>定価、符号の誤り（返金は負が正しい）
    for r in db.q("SELECT i.entry_id, i.list_price, i.discount, i.paid, e.kind FROM items i "
                  "JOIN entries e ON e.id=i.entry_id"):
        if r["kind"] == "refund":
            if int(r["paid"]) > 0:
                add("bad_amount", r["entry_id"])
        elif int(r["discount"]) > int(r["list_price"]) or int(r["paid"]) < 0 or int(r["discount"]) < 0:
            add("bad_amount", r["entry_id"])

    # 返金が元の支出・品目を超えていないか（未確定の返金も含める）
    for o in db.q("SELECT DISTINCT refund_of AS id FROM entries WHERE refund_of IS NOT NULL"):
        state = db.refund_state(o["id"])
        if state is None:
            continue
        if state["refunded_total"] > int(state["entry"]["total"]) or any(
                i["refunded"] > i["paid"] for i in state["items"]):
            add("over_refund", o["id"])

    # 確定済み同士の重複候補（「重複ではない」と判断済みのペアは除く）
    dup_ok = db.notified_targets("dup_ok") | ok["duplicate"]
    seen_pairs: set[str] = set()
    for e in rows:
        if e["status"] != "confirmed" or e["kind"] != "expense":
            continue
        for c in db.duplicate_candidates(e["id"], limit=5):
            other = c["entry"]
            if other["status"] != "confirmed":
                continue
            key = DB.pair_key(e["id"], other["id"])
            if key in dup_ok or key in seen_pairs:
                continue
            seen_pairs.add(key)
            r = results["duplicate"]
            a, b = sorted((e["id"], other["id"]))
            r.lines.append(f"#{a} と #{b}（{'・'.join(c['reasons'])}）")
            for x in (a, b):
                if x not in r.ids:
                    r.ids.append(x)
            r.dismiss.append(("dup_ok", key, f"#{a} と #{b} は別の買い物"))
    for eid in results["missing_image"].ids:
        results["missing_image"].dismiss.append(("check_ok:missing_image", str(eid), f"#{eid} の画像は無くてよい"))

    # サブスク：7日以上放置の確認待ち／有効なのに次回請求日が過去
    sub = results["subscription"]
    for ch in db.pending_subscription_charges():
        try:
            billing = date.fromisoformat(ch["billing_date"])
        except ValueError:
            continue
        if (today - billing).days >= 7:
            sub.lines.append(f"確認待ち {ch['billing_date']} {ch['subscription_name']}（#{ch['entry_id']}）")
    for s in db.subscriptions():
        if s["status"] == "active" and s["next_billing_date"] < today.isoformat():
            sub.lines.append(f"サブスク #{s['id']} {s['name']} の次回請求日 {s['next_billing_date']} が過去")

    # 参考：予算の有無、「その他」「未分類」の比率
    ref = results["reference"]
    if not db.budgets():
        ref.lines.append("カテゴリ予算が1件も設定されていません（`/budget`）")
    p = stats.month_period(today.year, today.month)
    total = stats.total(db, p)
    other = sum(v for n, v in stats.by_category(db, p) if n in ("その他", "未分類"))
    if total > 0 and other:
        ref.lines.append(f"今月の「その他・未分類」: ¥{other:,}（{other / total * 100:.0f}%）")
    uncategorized = db.q1("SELECT COUNT(*) AS n FROM items i JOIN entries e ON e.id=i.entry_id "
                          "WHERE e.status='confirmed' AND i.category_id IS NULL")["n"]
    if uncategorized:
        ref.lines.append(f"カテゴリ未設定の品目: {uncategorized}件")

    return [results[k] for k, _, _ in CHECKS]
