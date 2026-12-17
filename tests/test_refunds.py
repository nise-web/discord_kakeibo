import asyncio
from datetime import date

import pytest

from kakeibo import reports, stats
from kakeibo import subscriptions as subs
from kakeibo.db import DB, EditError, RefundError


def make_confirmed(db, d="2026-11-10", store="スーパーA", items=None, payment="現金"):
    if items is None:
        items = [("牛乳", 300, "食費"), ("洗剤", 700, "日用品")]
    rows = [{"name": n, "quantity": 1, "list_price": p, "discount": 0, "paid": p,
             "category_id": db.category_id(c)} for n, p, c in items]
    eid = db.create_entry({"date": d, "store": store, "total": sum(r["paid"] for r in rows),
                           "source": "receipt", "payment_method_id": db.payment_method_id(payment)},
                          rows, [])
    assert db.confirm_entry(eid)
    return eid


def refund(db, orig, d="2026-11-20", **kw):
    rid = db.create_refund(orig, d, today=date(2026, 12, 31), **kw)
    assert db.confirm_refund(rid)
    return rid


def test_full_refund_offsets_totals_categories_budget_and_payment():
    db = DB(":memory:")
    food = db.category_id("食費")
    db.set_budget(food, 1000)
    orig = make_confirmed(db)
    p = stats.month_period(2026, 11)
    assert stats.total(db, p) == 1000
    rid = refund(db, orig)

    e = db.entry(rid)
    assert e["kind"] == "refund" and e["total"] == -1000 and e["refund_of"] == orig
    assert e["source"] == "manual" and e["points_used"] == 0
    assert e["payment_method_id"] == db.payment_method_id("現金")
    assert all(i["paid"] < 0 and i["discount"] == 0 for i in db.items(rid))
    assert stats.total(db, p) == 0
    assert dict(stats.by_category(db, p)) == {}
    assert stats.budget_status(db, 2026, 11)[0]["spent"] == 0
    assert dict(stats.by_payment(db, p)) == {}
    assert stats.entry_count(db, p) == 1  # 返金は件数に数えない
    assert stats.refund_summary(db, p) == (1000, 1)


def test_partial_refund_is_allocated_by_remaining_and_sums_exactly():
    db = DB(":memory:")
    orig = make_confirmed(db, items=[("A", 333, "食費"), ("B", 333, "食費"), ("C", 334, "日用品")])
    rid = refund(db, orig, amount=100)
    paid = [-i["paid"] for i in db.items(rid)]
    assert sum(paid) == 100
    assert sorted(paid) == [33, 33, 34]
    assert all(i["refund_of_item"] for i in db.items(rid))
    state = db.refund_state(orig)
    assert state["refunded_total"] == 100 and state["remaining"] == 900


def test_amount_omitted_refunds_the_rest():
    db = DB(":memory:")
    orig = make_confirmed(db)
    refund(db, orig, amount=400)
    rid = refund(db, orig)
    assert db.entry(rid)["total"] == -600
    assert db.refund_state(orig)["remaining"] == 0


def test_over_refund_and_double_refund_are_rejected_including_pending():
    db = DB(":memory:")
    orig = make_confirmed(db)
    with pytest.raises(RefundError):
        db.create_refund(orig, "2026-11-20", amount=1001)
    pending = db.create_refund(orig, "2026-11-20")  # 全額（未確定）
    with pytest.raises(RefundError):
        db.create_refund(orig, "2026-11-21", amount=1)  # 未確定分も数える
    assert db.confirm_refund(pending)
    assert not db.confirm_refund(pending)  # 二重押しは何もしない
    with pytest.raises(RefundError):
        db.create_refund(orig, "2026-11-21")


def test_item_refund_is_capped_by_item_remaining():
    db = DB(":memory:")
    orig = make_confirmed(db)
    milk = db.items(orig)[0]["id"]
    with pytest.raises(RefundError):
        db.create_refund(orig, "2026-11-20", amount=301, item_id=milk)
    rid = refund(db, orig, item_id=milk)
    assert db.entry(rid)["total"] == -300
    assert [i["refund_of_item"] for i in db.items(rid)] == [milk]
    assert db.items(rid)[0]["category_id"] == db.category_id("食費")
    with pytest.raises(RefundError):
        db.create_refund(orig, "2026-11-20", item_id=milk)


def test_refund_is_counted_in_refund_month_not_original_month():
    db = DB(":memory:")
    orig = make_confirmed(db, d="2026-11-28")
    refund(db, orig, d="2026-12-02", amount=300)
    assert stats.total(db, stats.month_period(2026, 11)) == 1000
    assert stats.total(db, stats.month_period(2026, 12)) == -300


def test_refund_guards_date_kind_and_status():
    db = DB(":memory:")
    orig = make_confirmed(db, d="2026-11-10")
    with pytest.raises(RefundError):
        db.create_refund(orig, "2026-11-09")  # 元の日付より前
    with pytest.raises(RefundError):
        db.create_refund(orig, "2027-01-01", today=date(2026, 12, 1))  # 未来
    rid = refund(db, orig, amount=100)
    with pytest.raises(RefundError):
        db.create_refund(rid, "2026-11-20")  # 返金の返金
    pending = db.create_entry({"date": "2026-11-10", "store": "B", "total": 100, "source": "manual"},
                              [{"name": "x", "list_price": 100, "paid": 100}], [])
    with pytest.raises(RefundError):
        db.create_refund(pending, "2026-11-20")  # 未確定は破棄で消す


def test_original_with_refund_cannot_be_deleted_until_refund_is_removed():
    db = DB(":memory:")
    orig = make_confirmed(db)
    rid = refund(db, orig, amount=100)
    with pytest.raises(RefundError):
        db.delete_entry(orig)
    assert db.entry(orig) is not None
    db.delete_entry(rid)
    db.delete_entry(orig)
    assert db.entry(orig) is None
    actions = [r["action"] for r in db.audit_log(orig)]
    assert actions[0] == "delete" and "refund_create" in actions


def test_refund_is_not_a_duplicate_candidate():
    db = DB(":memory:")
    orig = make_confirmed(db)
    r1 = refund(db, orig, amount=100)
    r2 = db.create_refund(orig, "2026-11-20", amount=100)
    assert db.duplicate_candidates(r2) == []
    assert r1 not in [c["entry"]["id"] for c in db.duplicate_candidates(orig)]


def test_monthly_and_weekly_report_with_negative_month_total():
    db = DB(":memory:")
    orig = make_confirmed(db, d="2026-10-30")
    refund(db, orig, d="2026-11-03")  # 11月は −1000 だけ
    rep = asyncio.run(reports.monthly(db, None, 2026, 11, today=date(2026, 12, 1)))
    assert "うち返金 −¥1,000（1件）" in rep.body
    assert "%" not in rep.body.split("**カテゴリ別**")[1].split("**値引き合計**")[0]
    wk = asyncio.run(reports.weekly(db, None, date(2026, 11, 9)))
    assert "うち返金 −¥1,000（1件）" in wk.body


def test_confirm_refund_writes_audit_on_original():
    db = DB(":memory:")
    orig = make_confirmed(db)
    rid = db.create_refund(orig, "2026-11-20", amount=100, memo="不良品")
    assert db.audit_log(orig) == []
    assert db.confirm_refund(rid)
    log = db.audit_log(orig)
    assert log[0]["action"] == "refund_create"
    assert "不良品" in log[0]["note"] and f"#{rid}" in log[0]["note"]
    assert DB.refund_memo(db.entry(rid)) == "不良品"


def test_editing_original_respects_refunds_and_propagates_category():
    db = DB(":memory:")
    orig = make_confirmed(db)
    milk = db.items(orig)[0]
    rid = refund(db, orig, amount=200, item_id=milk["id"])
    fp = db.entry_fingerprint(orig)
    base = {"op": "item_update", "item_id": milk["id"], "name": "牛乳", "quantity": 1, "discount": 0}
    with pytest.raises(EditError):
        db.edit_confirmed_entry(orig, {**base, "list_price": 150,
                                       "category_id": milk["category_id"]}, fp)
    with pytest.raises(EditError):
        db.edit_confirmed_entry(orig, {"op": "item_delete", "item_id": milk["id"]}, fp)
    other = db.category_id("外食")
    db.edit_confirmed_entry(orig, {**base, "list_price": 300, "category_id": other}, fp)
    assert db.items(rid)[0]["category_id"] == other
    assert db.audit_log(rid)[0]["action"] == "edit"
    with pytest.raises(EditError):
        db.edit_confirmed_entry(orig, {"op": "basic", "store": "x", "date": "2026-11-25", "total": 1000,
                                       "points_used": 0, "payment_method_id": None},
                                db.entry_fingerprint(orig))  # 返金日より後


def test_refund_update_reallocates_and_is_capped():
    db = DB(":memory:")
    orig = make_confirmed(db)
    rid = refund(db, orig, amount=100)
    fp = db.entry_fingerprint(rid)
    op = {"op": "refund_update", "date": "2026-11-21", "amount": 500, "today": date(2026, 12, 1)}
    before, after = db.edit_confirmed_entry(rid, op, fp)
    assert db.entry(rid)["total"] == -500 and db.entry(rid)["date"] == "2026-11-21"
    assert sum(i["paid"] for i in db.items(rid)) == -500
    with pytest.raises(EditError):
        db.edit_confirmed_entry(rid, {**op, "amount": 1001}, db.entry_fingerprint(rid))
    with pytest.raises(EditError):  # 返金は返金専用の修正だけ
        db.edit_confirmed_entry(rid, {"op": "item_delete", "item_id": db.items(rid)[0]["id"]},
                                db.entry_fingerprint(rid))


def test_refund_of_subscription_entry_keeps_charges_and_fixed_cost():
    db = DB(":memory:")
    sub_id = db.create_subscription({"name": "動画", "amount": 1000, "interval_months": 1,
                                     "next_billing_date": date(2026, 11, 5)})
    charge, _ = db.create_subscription_charge(sub_id, date(2026, 11, 5))
    assert db.confirm_subscription_charge(charge["id"])
    before_monthly = subs.monthly_equivalent(db.subscriptions(include_cancelled=True))
    refund(db, charge["entry_id"], d="2026-11-06")
    assert db.subscription_charge(charge["id"])["amount"] == 1000
    assert db.subscription_charge(charge["id"])["status"] == "confirmed"
    assert subs.monthly_equivalent(db.subscriptions(include_cancelled=True)) == before_monthly
    rep = asyncio.run(reports.monthly(db, None, 2026, 11, today=date(2026, 12, 1)))
    assert "この月の確定請求: ¥1,000（1件）" in rep.body
    assert "うち返金 −¥1,000（1件）" in rep.body
