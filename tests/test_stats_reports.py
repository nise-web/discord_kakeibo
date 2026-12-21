import asyncio
from datetime import date

from kakeibo import reports, stats
from kakeibo.db import DB
from kakeibo.util import parse_date, parse_month


def make_db():
    db = DB(":memory:")
    food = db.category_id("食費")
    for d, total, paid_disc in [("2026-11-02", 1000, 100), ("2026-11-05", 2000, 0), ("2026-10-10", 500, 0)]:
        eid = db.create_entry({"date": d, "store": "スーパーA", "total": total, "source": "receipt"},
                              [{"name": "x", "list_price": total + paid_disc, "discount": paid_disc,
                                "paid": total, "category_id": food}], [])
        db.update_entry(eid, status="confirmed")
    # 未確定は集計に入らない
    db.create_entry({"date": "2026-11-03", "store": "B", "total": 9999, "source": "manual"},
                    [{"name": "y", "list_price": 9999, "paid": 9999, "category_id": food}], [])
    return db, food


def test_totals_only_confirmed():
    db, _ = make_db()
    p = stats.month_period(2026, 11)
    assert stats.total(db, p) == 3000
    assert stats.discount_total(db, p) == 100
    assert stats.top_stores(db, p)[0] == ("スーパーA", 3000, 2)


def test_budget_alerts_once():
    db, food = make_db()
    db.set_budget(food, 3500)  # 3000/3500 = 86%
    eid = db.q1("SELECT id FROM entries WHERE date='2026-11-05'")["id"]
    notices = reports.budget_alerts(db, eid, date(2026, 11, 9))
    assert len(notices) == 1 and "80%" in notices[0][1]
    # 判定だけでは記録されない（送信成功後に呼び出し側が記録する）
    assert reports.budget_alerts(db, eid, date(2026, 11, 9)) == notices
    for kind, target in notices[0][0]:
        db.log_notification(kind, target)
    assert reports.budget_alerts(db, eid, date(2026, 11, 9)) == []  # 記録後は出ない


def test_pace_warning():
    db, food = make_db()
    db.set_budget(food, 8000)  # 3000 / 9日 * 30日 = 10000 > 8000
    eid = db.q1("SELECT id FROM entries WHERE date='2026-11-05'")["id"]
    notices = reports.budget_alerts(db, eid, date(2026, 11, 9))
    assert len(notices) == 1 and "ペース" in notices[0][1]


def test_monthly_report_builds_with_charts():
    db, _ = make_db()
    rep = asyncio.run(reports.monthly(db, None, 2026, 11))
    assert "¥3,000" in rep.body and "前月比 +500.0%" in rep.body
    assert {n for n, _ in rep.images} == {"category.png", "daily.png", "payment.png"}


def test_weekly_period():
    p = stats.last_week(date(2026, 11, 9))  # 月曜
    assert (p.start, p.end) == (date(2026, 11, 2), date(2026, 11, 8))


def test_parsers():
    t = date(2026, 11, 9)
    assert parse_date("昨日", t) == date(2026, 11, 8)
    assert parse_date("11/1", t) == date(2026, 11, 1)
    assert parse_date("12/30", date(2027, 1, 2)) == date(2026, 12, 30)
    assert parse_date("２０２６－１０－０５", t) == date(2026, 10, 5)
    assert parse_month("先月", t) == (2026, 10)
    assert parse_month("2026-03", t) == (2026, 3)


def test_discount_stores_grouped_by_store_not_item():
    db = DB(":memory:")
    for store in ("A", "B"):
        eid = db.create_entry({"date": "2026-11-02", "store": store, "total": 100, "source": "receipt"},
                              [{"name": "同じ品名", "list_price": 130, "discount": 30, "paid": 100}], [])
        db.update_entry(eid, status="confirmed")
    assert sorted(stats.top_discount_stores(db, stats.month_period(2026, 11))) == [("A", 30), ("B", 30)]
