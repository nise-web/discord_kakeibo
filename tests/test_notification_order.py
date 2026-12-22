"""通知の記録順序（送信成功後に記録）と、週報・月報の未送信補完のテスト。"""
import asyncio
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import discord

from kakeibo.bot import KakeiboBot
from kakeibo.db import DB


def make_db_with_budget():
    db = DB(":memory:")
    food = db.category_id("食費")
    eid = db.create_entry({"date": "2026-11-05", "store": "スーパーA", "total": 3000,
                           "source": "receipt"},
                          [{"name": "x", "list_price": 3000, "discount": 0, "paid": 3000,
                            "category_id": food}], [])
    db.update_entry(eid, status="confirmed")
    db.set_budget(food, 3500)  # 86% → 80%アラート対象
    return db, eid


class FakeChannel:
    def __init__(self, fail=False, fail_at=None):
        self.sent = []
        self.fail = fail
        self.fail_at = fail_at
        self.guild = SimpleNamespace(id=1)

    async def send(self, *args, **kwargs):
        if self.fail or self.fail_at == len(self.sent) + 1:
            raise discord.HTTPException(SimpleNamespace(status=500, reason="err"), "boom")
        self.sent.append((args, kwargs))
        return SimpleNamespace(id=99, channel=SimpleNamespace(id=1))


def make_bot(db, channel, today=date(2026, 11, 9)):
    bot = KakeiboBot.__new__(KakeiboBot)
    bot.db = db
    bot.ai = None
    bot.today = lambda: today
    bot.now = lambda: datetime(today.year, today.month, today.day, 7, tzinfo=timezone.utc)
    bot.report_hour = lambda: 6

    async def get_text_channel(kind):
        return channel

    bot.get_text_channel = get_text_channel
    return bot


def test_budget_alert_logged_only_after_send():
    db, eid = make_db_with_budget()
    ch = FakeChannel()
    bot = make_bot(db, ch)
    asyncio.run(bot.after_confirm(eid))
    assert len(ch.sent) == 1 and "80%" in ch.sent[0][0][0]
    assert db.was_notified("budget80", f"2026-11:{db.category_id('食費')}")
    # 二度目は送らない
    asyncio.run(bot.after_confirm(eid))
    assert len(ch.sent) == 1


def test_budget_alert_not_logged_when_send_fails_or_no_channel():
    db, eid = make_db_with_budget()
    bot = make_bot(db, FakeChannel(fail=True))
    asyncio.run(bot.after_confirm(eid))  # 例外で落ちない
    assert not db.was_notified("budget80", f"2026-11:{db.category_id('食費')}")
    bot = make_bot(db, None)
    asyncio.run(bot.after_confirm(eid))
    assert not db.was_notified("budget80", f"2026-11:{db.category_id('食費')}")
    # 復旧後は送れる
    ch = FakeChannel()
    bot = make_bot(db, ch)
    asyncio.run(bot.after_confirm(eid))
    assert len(ch.sent) == 1


def test_pending_reminder_logged_only_after_send():
    db, _ = make_db_with_budget()
    eid = db.create_entry({"date": "2026-11-08", "store": "店B", "total": 500,
                           "source": "manual"},
                          [{"name": "y", "list_price": 500, "discount": 0, "paid": 500,
                            "category_id": None}], [])
    # created_at を25時間前にする
    old = (datetime.now().astimezone() - timedelta(hours=25)).isoformat(timespec="seconds")
    db.conn.execute("UPDATE entries SET created_at=? WHERE id=?", (old, eid))
    db.conn.commit()

    bot = make_bot(db, FakeChannel(fail=True))
    asyncio.run(bot._remind_pending())
    assert not db.was_notified("pending_reminder", str(eid))

    ch = FakeChannel()
    bot = make_bot(db, ch)
    asyncio.run(bot._remind_pending())
    assert len(ch.sent) == 1
    assert db.was_notified("pending_reminder", str(eid))


def test_pending_reminders_split_long_messages_and_log_every_sent_entry():
    db, _ = make_db_with_budget()
    entry_ids = []
    for i in range(24):
        eid = db.create_entry({"date": "2026-11-08", "store": f"店{i}-" + "あ" * 100,
                               "total": 500, "source": "manual"},
                              [{"name": "y", "list_price": 500, "discount": 0, "paid": 500,
                                "category_id": None}], [])
        entry_ids.append(eid)
    old = (datetime.now().astimezone() - timedelta(hours=25)).isoformat(timespec="seconds")
    db.conn.executemany("UPDATE entries SET created_at=? WHERE id=?", [(old, eid) for eid in entry_ids])
    db.conn.commit()
    ch = FakeChannel()
    bot = make_bot(db, ch)

    asyncio.run(bot._remind_pending())

    assert len(ch.sent) > 1
    assert all(len(args[0]) <= 2000 for args, _ in ch.sent)
    assert all(db.was_notified("pending_reminder", str(eid)) for eid in entry_ids)


def test_pending_reminder_failure_logs_only_successfully_sent_chunks():
    db, _ = make_db_with_budget()
    entry_ids = []
    for i in range(24):
        eid = db.create_entry({"date": "2026-11-08", "store": f"店{i}-" + "あ" * 100,
                               "total": 500, "source": "manual"},
                              [{"name": "y", "list_price": 500, "discount": 0, "paid": 500,
                                "category_id": None}], [])
        entry_ids.append(eid)
    old = (datetime.now().astimezone() - timedelta(hours=25)).isoformat(timespec="seconds")
    db.conn.executemany("UPDATE entries SET created_at=? WHERE id=?", [(old, eid) for eid in entry_ids])
    db.conn.commit()
    ch = FakeChannel(fail_at=2)
    bot = make_bot(db, ch)

    asyncio.run(bot._remind_pending())

    sent_ids = {int(part.split("#", 1)[1].split()[0])
                for args, _ in ch.sent for part in args[0].splitlines() if "#" in part}
    assert sent_ids
    assert all(db.was_notified("pending_reminder", str(eid)) == (eid in sent_ids)
               for eid in entry_ids)


def test_reports_catch_up_after_missed_monday_and_first():
    # 2026-12-03（木）: 月曜(11/30)と1日(12/1)を止まって逃した想定
    db, _ = make_db_with_budget()
    ch = FakeChannel()
    bot = make_bot(db, ch, today=date(2026, 12, 3))
    asyncio.run(bot._run_reports())
    assert db.was_notified("weekly_report", "2026-11-23")   # 直近の完了週 11/23〜11/29
    assert db.was_notified("monthly_report", "2026-11")     # 前月分
    sent = len(ch.sent)
    assert sent >= 2
    # 二度目は送らない
    asyncio.run(bot._run_reports())
    assert len(ch.sent) == sent


def test_reports_do_not_send_before_report_hour():
    db, _ = make_db_with_budget()
    ch = FakeChannel()
    bot = make_bot(db, ch, today=date(2026, 12, 3))
    bot.now = lambda: datetime(2026, 12, 3, 5, tzinfo=timezone.utc)
    asyncio.run(bot._run_reports())
    assert ch.sent == []
