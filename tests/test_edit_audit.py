import asyncio
import json
from datetime import date
from types import SimpleNamespace

import pytest

from kakeibo import diffing, stats
from kakeibo.db import DB, EditConflict, EditError
from kakeibo.views import AuditConfirmView, BasicModal, ItemModal


def make_entry(db, d="2026-11-10", store="スーパーA", items=None, source="receipt",
               confirmed=True, payment="現金"):
    if items is None:
        items = [("牛乳", 300, "食費"), ("洗剤", 700, "日用品")]
    rows = [{"name": n, "quantity": 1, "list_price": p, "discount": 0, "paid": p,
             "category_id": db.category_id(c)} for n, p, c in items]
    eid = db.create_entry({"date": d, "store": store, "total": sum(r["paid"] for r in rows),
                           "source": source, "payment_method_id": db.payment_method_id(payment)},
                          rows, [])
    if confirmed:
        assert db.confirm_entry(eid)
    return eid


def basic_op(db, eid, **kw):
    e = db.entry(eid)
    op = {"op": "basic", "store": e["store"], "date": e["date"], "total": e["total"],
          "points_used": e["points_used"], "payment_method_id": e["payment_method_id"]}
    op.update(kw)
    return op


# ---- 確定済みの修正と監査ログ ----

def test_edit_confirmed_writes_audit_with_before_and_after_and_stats_follow():
    db = DB(":memory:")
    eid = make_entry(db)
    fp = db.entry_fingerprint(eid)
    item = db.items(eid)[0]
    db.edit_confirmed_entry(eid, {"op": "item_update", "item_id": item["id"], "name": "牛乳",
                                  "quantity": 1, "list_price": 300, "discount": 50,
                                  "category_id": db.category_id("外食")}, fp)
    db.edit_confirmed_entry(eid, basic_op(db, eid, total=950, store="スーパーB"),
                            db.entry_fingerprint(eid))
    log = db.audit_log(eid)
    assert [r["action"] for r in log] == ["edit", "edit"]
    before, after = json.loads(log[0]["before_json"]), json.loads(log[0]["after_json"])
    assert before["entry"]["total"] == 1000 and after["entry"]["total"] == 950
    assert after["entry"]["store"] == "スーパーB"
    assert db.entry(eid)["status"] == "confirmed"
    p = stats.month_period(2026, 11)
    assert stats.total(db, p) == 950
    assert dict(stats.by_category(db, p)) == {"日用品": 700, "外食": 250}
    assert db.discounts(eid)[0]["amount"] == 50


def test_preview_does_not_change_db():
    db = DB(":memory:")
    eid = make_entry(db)
    snap = db.snapshot_entry(eid)
    before, after = db.preview_edit(eid, basic_op(db, eid, total=1, store="X"), db.entry_fingerprint(eid))
    assert after["entry"]["total"] == 1
    assert db.snapshot_entry(eid) == snap
    assert db.audit_log(eid) == []
    lines = diffing.snapshot_diff(before, after)["basic"]
    assert "・合計: ¥1,000 → ¥1" in lines


def test_stale_fingerprint_and_pending_and_deleted_are_rejected():
    db = DB(":memory:")
    eid = make_entry(db)
    fp = db.entry_fingerprint(eid)
    db.edit_confirmed_entry(eid, basic_op(db, eid, store="B"), fp)
    with pytest.raises(EditConflict):
        db.edit_confirmed_entry(eid, basic_op(db, eid, store="C"), fp)  # 古い指紋
    assert db.entry(eid)["store"] == "B"
    pending = make_entry(db, confirmed=False)
    with pytest.raises(EditConflict):
        db.edit_confirmed_entry(pending, basic_op(db, pending, store="X"), None)
    with pytest.raises(EditConflict):
        db.edit_confirmed_entry(9999, {"op": "basic"}, None)
    with pytest.raises(EditError):
        db.edit_confirmed_entry(eid, basic_op(db, eid), db.entry_fingerprint(eid))  # 変更なし


def test_subscription_entry_only_allows_store_payment_category():
    db = DB(":memory:")
    sub_id = db.create_subscription({"name": "動画", "amount": 1000, "interval_months": 1,
                                     "next_billing_date": date(2026, 11, 5)})
    charge, _ = db.create_subscription_charge(sub_id, date(2026, 11, 5))
    db.confirm_subscription_charge(charge["id"])
    eid = charge["entry_id"]
    with pytest.raises(EditError, match="サブスク"):
        db.edit_confirmed_entry(eid, basic_op(db, eid, total=900), db.entry_fingerprint(eid))
    with pytest.raises(EditError, match="サブスク"):
        db.edit_confirmed_entry(eid, basic_op(db, eid, date="2026-11-06"), db.entry_fingerprint(eid))
    it = db.items(eid)[0]
    with pytest.raises(EditError, match="サブスク"):
        db.edit_confirmed_entry(eid, {"op": "item_update", "item_id": it["id"], "name": it["name"],
                                      "quantity": 1, "list_price": 900, "discount": 0,
                                      "category_id": it["category_id"]}, db.entry_fingerprint(eid))
    db.edit_confirmed_entry(eid, basic_op(db, eid, store="動画サービス"), db.entry_fingerprint(eid))
    db.edit_confirmed_entry(eid, {"op": "item_update", "item_id": it["id"], "name": it["name"],
                                  "quantity": 1, "list_price": 1000, "discount": 0,
                                  "category_id": db.category_id("通信")}, db.entry_fingerprint(eid))
    assert db.entry(eid)["total"] == 1000
    assert db.subscription_charge(charge["id"])["amount"] == 1000


def test_last_item_cannot_be_deleted_but_others_can():
    db = DB(":memory:")
    eid = make_entry(db)
    first, second = db.items(eid)
    db.edit_confirmed_entry(eid, {"op": "item_delete", "item_id": first["id"]}, db.entry_fingerprint(eid))
    with pytest.raises(EditError, match="最後の品目"):
        db.edit_confirmed_entry(eid, {"op": "item_delete", "item_id": second["id"]},
                                db.entry_fingerprint(eid))
    assert len(db.items(eid)) == 1


def test_item_add_on_confirmed_is_audited():
    db = DB(":memory:")
    eid = make_entry(db)
    db.edit_confirmed_entry(eid, {"op": "item_add", "name": "卵", "quantity": 1, "list_price": 250,
                                  "discount": 0, "category_id": db.category_id("食費")},
                            db.entry_fingerprint(eid))
    assert [i["name"] for i in db.items(eid)] == ["牛乳", "洗剤", "卵"]
    summary = diffing.audit_summary(db.audit_log(eid)[0])
    assert "＋ 卵" in summary


def test_delete_confirmed_keeps_before_json_but_pending_does_not_audit():
    db = DB(":memory:")
    eid = make_entry(db)
    db.delete_entry(eid)
    log = db.audit_log(eid)
    assert len(log) == 1 and log[0]["action"] == "delete"
    before = json.loads(log[0]["before_json"])
    assert before["entry"]["id"] == eid and len(before["items"]) == 2
    assert "削除前" in diffing.audit_summary(log[0])
    pending = make_entry(db, confirmed=False)
    db.delete_entry(pending)
    assert db.audit_log(pending) == []


# ---- F5: Modal を開いた後に状態が変わったら書き込まない ----

class FakeResponse:
    def __init__(self):
        self.sent = []
        self.edited = []

    async def send_message(self, *args, **kwargs):
        self.sent.append((args, kwargs))

    async def edit_message(self, **kwargs):
        self.edited.append(kwargs)


def fake_bot(db):
    called = []

    async def after_confirm(entry_id):
        called.append(entry_id)

    bot = SimpleNamespace(db=db, cfg=SimpleNamespace(guild_id=None, owner_id=None),
                          today=lambda: date(2026, 11, 30), after_confirm=after_confirm)
    return bot, called


def interaction_for(bot):
    return SimpleNamespace(client=bot, response=FakeResponse(), message=None, user=SimpleNamespace(id=1))


def test_basic_modal_opened_on_pending_does_not_write_after_confirm():
    db = DB(":memory:")
    eid = make_entry(db, confirmed=False)
    bot, _ = fake_bot(db)

    async def run():
        modal = BasicModal(bot, db.entry(eid), mode="pending")
        modal.total._value = "1"
        db.confirm_entry(eid)  # 別の画面で確定された
        inter = interaction_for(bot)
        await modal.on_submit(inter)
        return inter

    inter = asyncio.run(run())
    assert db.entry(eid)["total"] == 1000
    assert db.audit_log(eid) == []
    assert "書き込みませんでした" in inter.response.sent[0][0][0]


def test_item_modal_opened_on_pending_does_not_write_after_confirm():
    db = DB(":memory:")
    eid = make_entry(db, confirmed=False)
    bot, _ = fake_bot(db)
    item = db.q1("SELECT i.*, c.name AS category FROM items i LEFT JOIN categories c ON c.id=i.category_id "
                 "WHERE i.entry_id=? ORDER BY i.id LIMIT 1", (eid,))

    async def run():
        modal = ItemModal(bot, eid, item, mode="pending")
        modal.name._value = ""  # 削除しようとした
        db.confirm_entry(eid)
        inter = interaction_for(bot)
        await modal.on_submit(inter)
        return inter

    inter = asyncio.run(run())
    assert len(db.items(eid)) == 2
    assert "書き込みませんでした" in inter.response.sent[0][0][0]


def test_confirmed_modal_shows_diff_then_applies_once_with_audit():
    db = DB(":memory:")
    eid = make_entry(db, d="2026-11-10")
    bot, called = fake_bot(db)

    async def run():
        modal = BasicModal(bot, db.entry(eid), mode="confirmed", fingerprint=db.entry_fingerprint(eid))
        modal.total._value = "900"
        inter = interaction_for(bot)
        await modal.on_submit(inter)
        kwargs = inter.response.sent[0][1]
        assert kwargs["ephemeral"] is True
        assert "¥1,000 → ¥900" in kwargs["embed"].description
        assert db.entry(eid)["total"] == 1000  # 確認前は変えない
        view = kwargs["view"]
        assert isinstance(view, AuditConfirmView)
        await view.apply.callback(interaction_for(bot))
        # 二度押しは指紋が変わっているので適用されない
        second = interaction_for(bot)
        await view.apply.callback(second)
        return second

    second = asyncio.run(run())
    assert db.entry(eid)["total"] == 900
    assert [r["action"] for r in db.audit_log(eid)] == ["edit"]
    assert called == [eid]
    assert "何も変えていません" in second.response.edited[0]["content"]


# ---- /search ----

def test_search_filters_and_escape_and_nfkc():
    db = DB(":memory:")
    a = make_entry(db, d="2026-11-01", store="ＡＢＣストア", items=[("100%ジュース", 200, "食費")])
    b = make_entry(db, d="2026-11-02", store="abc_mart", items=[("靴", 5000, "衣服・美容")],
                   payment="現金")
    c = make_entry(db, d="2026-10-05", store="八百屋", items=[("キャベツ", 150, "食費")], payment=None)
    d = make_entry(db, d="2026-11-03", store="八百屋", items=[("トマト", 300, "食費")], confirmed=False)

    assert {r["id"] for r in db.search_entries(keyword="abc")["rows"]} == {a, b}
    assert [r["id"] for r in db.search_entries(keyword="_")["rows"]] == [b]  # _ はワイルドカードにしない
    assert [r["id"] for r in db.search_entries(keyword="100%")["rows"]] == [a]
    assert [r["id"] for r in db.search_entries(keyword="ｷｬﾍﾞﾂ")["rows"]] == [c]
    month = db.search_entries(start="2026-11-01", end="2026-11-30")
    assert {r["id"] for r in month["rows"]} == {a, b, d}
    assert month["total"] == 5500 and month["count"] == 3
    assert [r["id"] for r in db.search_entries(min_total=1000)["rows"]] == [b]
    assert [r["id"] for r in db.search_entries(max_total=200, min_total=200)["rows"]] == [a]
    food = db.search_entries(category_id=db.category_id("食費"))
    assert {r["id"] for r in food["rows"]} == {a, c, d} and food["category_total"] == 650
    assert [r["id"] for r in db.search_entries(payment_unset=True)["rows"]] == [c]
    assert [r["id"] for r in db.search_entries(status="pending")["rows"]] == [d]
    assert db.search_entries(source="online")["count"] == 0
    limited = db.search_entries(limit=2)
    assert len(limited["rows"]) == 2 and limited["count"] == 4
