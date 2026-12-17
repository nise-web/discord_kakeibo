import asyncio
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from kakeibo import quality
from kakeibo.db import DB
from kakeibo.views import ConfirmDuplicateButton

TODAY = date(2026, 12, 17)
NOW = datetime(2026, 12, 17, 12, 0, tzinfo=ZoneInfo("Asia/Tokyo"))


def make_entry(db, d="2026-12-10", store="スーパーA", total=None, items=None, confirmed=True,
               payment="現金", source="receipt", **extra):
    if items is None:
        items = [("牛乳", 300, "食費")]
    rows = [{"name": n, "quantity": 1, "list_price": p, "discount": 0, "paid": p,
             "category_id": db.category_id(c)} for n, p, c in items]
    eid = db.create_entry({"date": d, "store": store,
                           "total": sum(r["paid"] for r in rows) if total is None else total,
                           "source": source, "payment_method_id": db.payment_method_id(payment),
                           **extra}, rows, [])
    if confirmed:
        assert db.confirm_entry(eid)
    return eid


def by_key(results):
    return {r.key: r for r in results}


def test_clean_data_has_no_findings_and_check_does_not_write():
    db = DB(":memory:")
    make_entry(db)
    make_entry(db, d="2026-12-11", store="本屋", items=[("本", 1500, "趣味・娯楽")])
    before = db.conn.total_changes
    res = by_key(quality.run_checks(db, TODAY, NOW, image_exists=lambda p: True))
    assert db.conn.total_changes == before  # 読み取りのみ
    for key, r in res.items():
        if key != "reference":
            assert r.count == 0, key


def test_each_check_finds_known_data():
    db = DB(":memory:")
    stale = make_entry(db, confirmed=False)
    db.conn.execute("UPDATE entries SET created_at=? WHERE id=?",
                    ((NOW - timedelta(hours=30)).isoformat(), stale))
    fresh = make_entry(db, confirmed=False, store="別の店", items=[("パン", 120, "食費")])
    no_pay = make_entry(db, payment=None, store="店B", items=[("x", 10, "食費")])
    mismatch = make_entry(db, total=999, store="店C", items=[("y", 20, "食費")])
    no_items = db.create_entry({"date": "2026-12-01", "store": "空", "total": 0, "source": "manual",
                                "payment_method_id": 1}, [], [])
    future = make_entry(db, d="2027-01-01", store="店D", items=[("z", 30, "食費")])
    ancient = make_entry(db, d="1999-12-31", store="店E", items=[("w", 40, "食費")])
    points = make_entry(db, store="店F", items=[("v", 50, "食費")], points_used=60)
    neg = make_entry(db, store="店G", items=[("u", -5, "食費")])
    img = make_entry(db, store="店H", items=[("t", 70, "食費")], image_path="/nowhere/x.jpg")
    res = by_key(quality.run_checks(db, TODAY, NOW, image_exists=lambda p: False))
    assert res["stale_pending"].ids == [stale]
    assert fresh not in res["stale_pending"].ids
    assert no_pay in res["no_payment"].ids
    assert res["total_mismatch"].ids == [mismatch]
    assert res["no_items"].ids == [no_items]
    assert set(res["bad_date"].ids) == {future, ancient}
    assert set(res["bad_amount"].ids) == {points, neg}
    assert res["missing_image"].ids == [img]
    assert res["missing_image"].dismiss[0][0] == "check_ok:missing_image"


def test_refund_is_excluded_from_negative_check_and_over_refund_detected():
    db = DB(":memory:")
    orig = make_entry(db, items=[("牛乳", 300, "食費"), ("卵", 200, "食費")])
    rid = db.create_refund(orig, "2026-12-11", amount=100)
    db.confirm_refund(rid)
    res = by_key(quality.run_checks(db, TODAY, NOW))
    assert res["bad_amount"].count == 0
    assert res["over_refund"].count == 0
    # 直接書き換えて過剰返金を作る（旧コードや手作業で起こりうる状態）
    db.conn.execute("UPDATE entries SET total=-900 WHERE id=?", (rid,))
    db.conn.commit()
    res = by_key(quality.run_checks(db, TODAY, NOW))
    assert res["over_refund"].ids == [orig]


def test_confirmed_duplicates_listed_until_marked_ok():
    db = DB(":memory:")
    a = make_entry(db)
    b = make_entry(db, store="スーパー A")
    res = by_key(quality.run_checks(db, TODAY, NOW))
    assert res["duplicate"].count == 1
    kind, target, _ = res["duplicate"].dismiss[0]
    assert (kind, target) == ("dup_ok", f"{min(a, b)}:{max(a, b)}")
    db.log_notification(kind, target)
    assert by_key(quality.run_checks(db, TODAY, NOW))["duplicate"].count == 0


def test_confirm_duplicate_button_records_dup_ok():
    db = DB(":memory:")
    first = make_entry(db)
    second = make_entry(db, confirmed=False)

    async def after_confirm(entry_id):
        pass

    bot = SimpleNamespace(db=db, cfg=SimpleNamespace(guild_id=None, owner_id=None),
                          after_confirm=after_confirm)

    class FakeResponse:
        async def edit_message(self, **kwargs):
            pass

    interaction = SimpleNamespace(client=bot, response=FakeResponse(), message=None,
                                  user=SimpleNamespace(id=1))
    asyncio.run(ConfirmDuplicateButton(second).callback(interaction))
    assert db.entry(second)["status"] == "confirmed"
    assert db.was_notified("dup_ok", DB.pair_key(first, second))
    assert by_key(quality.run_checks(db, TODAY, NOW))["duplicate"].count == 0


def test_subscription_stale_checks_and_reference_lines():
    db = DB(":memory:")
    sub_id = db.create_subscription({"name": "動画", "amount": 1000, "interval_months": 1,
                                     "next_billing_date": date(2026, 12, 1)})
    db.create_subscription_charge(sub_id, date(2026, 12, 1))  # 16日放置
    res = by_key(quality.run_checks(db, TODAY, NOW))
    lines = res["subscription"].lines
    assert any("確認待ち" in ln for ln in lines)
    assert any("次回請求日" in ln for ln in lines)
    assert any("予算" in ln for ln in res["reference"].lines)
