import asyncio
import sqlite3
from datetime import date, datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from kakeibo import reports, subscriptions as subs
from kakeibo.bot import KakeiboBot
from kakeibo.db import DB
from kakeibo.util import parse_future_date


def make_sub(db, **overrides):
    data = {
        "name": "Google AI Pro",
        "amount": 720,
        "interval_months": 1,
        "next_billing_date": date(2027, 1, 31),
        "category_id": db.category_id("通信"),
        "payment_method_id": None,
    }
    data.update(overrides)
    return db.create_subscription(data)


def test_add_months_keeps_anchor_day():
    jan31 = date(2027, 1, 31)
    feb = subs.next_billing_date(jan31, 1, 31)
    mar = subs.next_billing_date(feb, 1, 31)
    assert feb == date(2027, 2, 28)
    assert mar == date(2027, 3, 31)

    leap = date(2028, 2, 29)
    assert subs.next_billing_date(leap, 12, 29) == date(2029, 2, 28)
    # 毎年なら2029→2030→2031→2032と進み、うるう年で29日に戻る
    d = leap
    for _ in range(4):
        d = subs.next_billing_date(d, 12, 29)
    assert d == date(2032, 2, 29)


def test_parse_future_date():
    today = date(2026, 12, 16)
    assert parse_future_date("2027-01-12", today) == date(2027, 1, 12)
    assert parse_future_date("1/12", today) == date(2027, 1, 12)
    assert parse_future_date("12/20", today) == date(2026, 12, 20)
    assert parse_future_date("15日", today) == date(2027, 1, 15)
    assert parse_future_date("明日", today) == date(2026, 12, 17)
    assert parse_future_date("2/30", today) is None


def test_charge_is_created_once_and_confirmed():
    db = DB(":memory:")
    sub_id = make_sub(db)
    charge, created = db.create_subscription_charge(sub_id, date(2027, 1, 31))
    again, created_again = db.create_subscription_charge(sub_id, date(2027, 1, 31))

    assert created and not created_again
    assert charge["id"] == again["id"]
    entry = db.entry(charge["entry_id"])
    assert entry["source"] == "subscription"
    assert entry["status"] == "pending"
    assert entry["total"] == 720

    assert db.confirm_subscription_charge(charge["id"], amount=800, apply_future_amount=True)
    assert not db.confirm_subscription_charge(charge["id"])
    assert db.entry(charge["entry_id"])["status"] == "confirmed"
    assert db.entry(charge["entry_id"])["total"] == 800
    assert db.items(charge["entry_id"])[0]["paid"] == 800
    assert db.subscription(sub_id)["amount"] == 800


def test_skip_and_cancel_remove_pending_entry():
    db = DB(":memory:")
    sub_id = make_sub(db)
    charge, _ = db.create_subscription_charge(sub_id, date(2027, 1, 31))
    entry_id = charge["entry_id"]

    assert db.skip_subscription_charge(charge["id"], cancel_subscription=True)
    assert db.entry(entry_id) is None
    assert db.subscription_charge(charge["id"])["status"] == "cancelled"
    assert db.subscription(sub_id)["status"] == "cancelled"


def test_billing_date_can_be_changed():
    db = DB(":memory:")
    sub_id = make_sub(db)
    new_date = parse_future_date("2/15", date(2026, 12, 16))
    assert db.update_subscription(
        sub_id, next_billing_date=new_date, anchor_day=new_date.day)
    r = db.subscription(sub_id)
    assert r["next_billing_date"] == "2027-02-15"
    assert r["anchor_day"] == 15
    assert subs.next_billing_date(new_date, r["interval_months"], r["anchor_day"]) == date(2027, 3, 15)


def test_totals_and_scheduled_next_30_days():
    db = DB(":memory:")
    make_sub(db, name="月額", amount=1000, next_billing_date=date(2026, 12, 20))
    make_sub(db, name="年額", amount=12000, interval_months=12,
             next_billing_date=date(2027, 1, 10))
    make_sub(db, name="停止中", amount=5000, next_billing_date=date(2026, 12, 18),
             status="paused")
    rows = db.subscriptions(include_cancelled=True)

    assert subs.monthly_equivalent(rows) == 2000
    assert subs.annual_equivalent(rows) == 24000
    # 12/16〜1/15: 月額12/20、年額1/10。停止中は含めない
    assert subs.scheduled_next_days(rows, date(2026, 12, 16), 30) == (13000, 2)


def test_monthly_report_includes_subscriptions():
    db = DB(":memory:")
    sub_id = make_sub(db, next_billing_date=date(2026, 12, 20))
    charge, _ = db.create_subscription_charge(sub_id, date(2026, 11, 20))
    assert db.confirm_subscription_charge(charge["id"])

    rep = asyncio.run(reports.monthly(db, None, 2026, 11, today=date(2026, 12, 16)))
    assert "サブスク" in rep.body
    assert "この月の確定請求: ¥720（1件）" in rep.body
    assert "現在の月換算固定費: ¥720" in rep.body


def test_old_entries_table_migrates_to_subscription_source(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE categories (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE,
                                 sort_order INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE payment_methods (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE,
                                      kind TEXT NOT NULL DEFAULT 'その他');
        CREATE TABLE entries (
            id INTEGER PRIMARY KEY, date TEXT NOT NULL, store TEXT NOT NULL DEFAULT '',
            total INTEGER NOT NULL DEFAULT 0,
            source TEXT NOT NULL CHECK (source IN ('receipt','manual','online')),
            payment_method_id INTEGER REFERENCES payment_methods(id),
            points_used INTEGER NOT NULL DEFAULT 0, image_path TEXT, ai_raw TEXT,
            status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','confirmed')),
            created_at TEXT NOT NULL, confirmed_at TEXT, channel_id INTEGER, message_id INTEGER
        );
        CREATE TABLE items (
            id INTEGER PRIMARY KEY, entry_id INTEGER NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
            position INTEGER NOT NULL DEFAULT 0, name TEXT NOT NULL,
            quantity INTEGER NOT NULL DEFAULT 1, list_price INTEGER NOT NULL,
            discount INTEGER NOT NULL DEFAULT 0, paid INTEGER NOT NULL,
            tax_rate INTEGER NOT NULL DEFAULT 10, category_id INTEGER REFERENCES categories(id)
        );
        CREATE TABLE discounts (
            id INTEGER PRIMARY KEY, entry_id INTEGER NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
            name TEXT NOT NULL, amount INTEGER NOT NULL,
            item_id INTEGER REFERENCES items(id) ON DELETE CASCADE
        );
        CREATE TABLE budgets (category_id INTEGER PRIMARY KEY REFERENCES categories(id) ON DELETE CASCADE,
                              monthly_amount INTEGER NOT NULL);
        CREATE TABLE notification_log (id INTEGER PRIMARY KEY, kind TEXT NOT NULL,
                                       target TEXT NOT NULL, sent_at TEXT NOT NULL,
                                       UNIQUE (kind, target));
        CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
        INSERT INTO entries(id, date, store, total, source, status, created_at)
        VALUES (42, '2026-11-01', '旧データ', 100, 'manual', 'confirmed', '2026-11-01T00:00:00+09:00');
        INSERT INTO items(entry_id, name, list_price, paid) VALUES (42, '旧品目', 100, 100);
        """
    )
    conn.commit()
    conn.close()

    db = DB(path)
    assert db.entry(42)["store"] == "旧データ"
    assert db.items(42)[0]["name"] == "旧品目"
    sub_id = make_sub(db)
    charge, created = db.create_subscription_charge(sub_id, date(2027, 1, 31))
    assert created
    assert db.entry(charge["entry_id"])["source"] == "subscription"
    assert db.q("PRAGMA foreign_key_check") == []


def test_scheduler_notifies_and_creates_due_charge_once():
    db = DB(":memory:")
    due_id = make_sub(
        db, name="今日請求", next_billing_date=date(2026, 12, 16),
        trial_end_date=date(2026, 12, 19))
    make_sub(db, name="3日後請求", amount=1000, next_billing_date=date(2026, 12, 19))

    sent = {"alert": [], "receipt": []}

    class FakeChannel:
        def __init__(self, kind):
            self.kind = kind
            self.id = 100 if kind == "alert" else 200
            self.guild = SimpleNamespace(id=999)

        async def send(self, content=None, **kwargs):
            sent[self.kind].append((content, kwargs))
            return SimpleNamespace(channel=self, id=1000 + len(sent[self.kind]))

    bot = KakeiboBot.__new__(KakeiboBot)
    bot.db = db
    bot.cfg = SimpleNamespace(timezone=ZoneInfo("Asia/Tokyo"))
    bot.now = lambda: datetime(2026, 12, 16, 9, 0, tzinfo=ZoneInfo("Asia/Tokyo"))
    bot.report_hour = lambda: 6

    async def get_text_channel(kind):
        return FakeChannel(kind)

    bot.get_text_channel = get_text_channel

    asyncio.run(bot._run_subscriptions())
    asyncio.run(bot._run_subscriptions())

    assert len(sent["alert"]) == 1
    assert "無料期間" in sent["alert"][0][0]
    assert "3日後請求" in sent["alert"][0][0]
    assert len(sent["receipt"]) == 1
    assert db.subscription(due_id)["next_billing_date"] == "2027-01-16"
    charges = db.subscription_charges(due_id)
    assert len(charges) == 1
    assert charges[0]["status"] == "pending"
    assert charges[0]["message_id"] is not None
