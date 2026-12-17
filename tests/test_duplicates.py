import asyncio
import hashlib
import io
import sqlite3
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import discord
import pytest
from PIL import Image

from kakeibo.bot import DuplicateReceiptError, KakeiboBot, webhook_view
from kakeibo.db import DB
from kakeibo.views import ConfirmButton, ConfirmDuplicateButton, entry_embed


def make_entry(db, **overrides):
    entry = {
        "date": "2026-12-17",
        "store": "スーパーA",
        "total": 1200,
        "source": "receipt",
        "payment_method_id": db.payment_method_id("現金"),
        "points_used": 0,
    }
    items = overrides.pop("items", None)
    entry.update(overrides)
    if items is None:
        items = [{
            "name": "牛乳", "quantity": 1, "list_price": 1200,
            "discount": 0, "paid": 1200, "tax_rate": 8,
            "category_id": db.category_id("食費"),
        }]
    return db.create_entry(entry, items, [])


def test_same_image_hash_is_found_and_read_receipt_stops_before_ai():
    db = DB(":memory:")
    data = b"same receipt image"
    digest = hashlib.sha256(data).hexdigest()
    entry_id = make_entry(db, image_hash=digest)

    assert db.entry_by_image_hash(digest)["id"] == entry_id

    bot = KakeiboBot.__new__(KakeiboBot)
    bot.db = db
    with pytest.raises(DuplicateReceiptError) as exc:
        asyncio.run(bot.read_receipt(data, "receipt.jpg", "image/jpeg"))
    assert exc.value.entry_id == entry_id


def test_image_hash_backfill_finds_moved_image(tmp_path):
    db_path = tmp_path / "kakeibo.db"
    image_path = tmp_path / "images" / "2026" / "12" / "receipt.jpg"
    image_path.parent.mkdir(parents=True)
    data = b"moved receipt"
    image_path.write_bytes(data)

    db = DB(db_path)
    entry_id = make_entry(
        db, image_path="/mnt/disk1/kakeibo/images/2026/12/receipt.jpg")
    db.conn.close()

    reopened = DB(db_path)
    entry = reopened.entry(entry_id)
    assert entry["image_hash"] == hashlib.sha256(data).hexdigest()
    assert entry["image_path"] == str(image_path)


def test_duplicate_candidate_by_date_store_total_and_items():
    db = DB(":memory:")
    first = make_entry(db)
    second = make_entry(db, store="スーパー A")
    db.update_entry(first, status="confirmed")

    candidates = db.duplicate_candidates(second)
    assert [c["entry"]["id"] for c in candidates] == [first]
    assert "日付一致" in candidates[0]["reasons"]
    assert "店名一致" in candidates[0]["reasons"]
    assert "品目構成一致" in candidates[0]["reasons"]


def test_near_date_needs_store_and_two_items_to_match():
    db = DB(":memory:")
    # 毎日の同じ1品購入は、1日違いでは候補にしない
    one_item_first = make_entry(db, date="2026-12-16", store="コンビニ", total=150,
                                items=[{
                                    "name": "コーヒー", "quantity": 1, "list_price": 150,
                                    "discount": 0, "paid": 150, "tax_rate": 8,
                                    "category_id": db.category_id("食費"),
                                }])
    one_item_second = make_entry(db, date="2026-12-17", store="コンビニ", total=150,
                                 items=[{
                                     "name": "コーヒー", "quantity": 1, "list_price": 150,
                                     "discount": 0, "paid": 150, "tax_rate": 8,
                                     "category_id": db.category_id("食費"),
                                 }])
    assert one_item_first not in [
        c["entry"]["id"] for c in db.duplicate_candidates(one_item_second)]

    two_items = [
        {"name": "牛乳", "quantity": 1, "list_price": 600, "discount": 0,
         "paid": 600, "tax_rate": 8, "category_id": db.category_id("食費")},
        {"name": "パン", "quantity": 1, "list_price": 600, "discount": 0,
         "paid": 600, "tax_rate": 8, "category_id": db.category_id("食費")},
    ]
    first = make_entry(db, date="2026-12-16", items=two_items)
    second = make_entry(db, date="2026-12-17", items=two_items)
    assert [c["entry"]["id"] for c in db.duplicate_candidates(second)] == [first]

    different_items = [{
        "name": "パン", "quantity": 1, "list_price": 1200,
        "discount": 0, "paid": 1200, "tax_rate": 8,
        "category_id": db.category_id("食費"),
    }]
    third = make_entry(db, date="2026-12-17", items=different_items)
    # third は second と同日・同店・同合計なので候補になるが、first とは品目が違うため出ない
    assert first not in [c["entry"]["id"] for c in db.duplicate_candidates(third)]


def test_same_date_and_total_alone_is_not_enough():
    db = DB(":memory:")
    make_entry(db)
    other_items = [{
        "name": "映画", "quantity": 1, "list_price": 1200,
        "discount": 0, "paid": 1200, "tax_rate": 10,
        "category_id": db.category_id("趣味・娯楽"),
    }]
    second = make_entry(db, store="映画館B", items=other_items)
    assert db.duplicate_candidates(second) == []


def test_entry_embed_warns_and_confirm_requires_second_press():
    db = DB(":memory:")
    first = make_entry(db)
    second = make_entry(db)
    db.update_entry(first, status="confirmed")
    bot = SimpleNamespace(db=db, cfg=SimpleNamespace(guild_id=123, owner_id=None))

    embed = entry_embed(bot, second)
    assert any(field.name == "⚠️ 重複の可能性" for field in embed.fields)

    edited = {}

    class FakeResponse:
        async def edit_message(self, **kwargs):
            edited.update(kwargs)

    interaction = SimpleNamespace(
        client=bot,
        response=FakeResponse(),
        message=None,
        user=SimpleNamespace(id=1),
    )
    asyncio.run(ConfirmButton(second).callback(interaction))

    assert db.entry(second)["status"] == "pending"
    labels = [item.label for item in edited["view"].children]
    assert "重複ではないので登録" in labels


def test_manual_entries_do_not_match_each_other_but_match_receipt():
    db = DB(":memory:")
    manual = make_entry(db, source="manual", store="電車", total=200)
    manual2 = make_entry(db, source="manual", store="電車", total=200)
    assert db.duplicate_candidates(manual2) == []

    receipt = make_entry(db, source="receipt", store="電車", total=200)
    assert manual in [c["entry"]["id"] for c in db.duplicate_candidates(receipt)]


def test_subscription_charge_can_be_duplicate_candidate_for_receipt():
    db = DB(":memory:")
    charge = make_entry(db, source="subscription", store="Claude Pro", total=3564)
    receipt = make_entry(db, source="receipt", store="Claude Pro", total=3564)
    assert charge in [c["entry"]["id"] for c in db.duplicate_candidates(receipt)]
    assert db.duplicate_candidates(charge) == []


def test_confirm_duplicate_button_confirms_and_calls_after_confirm():
    db = DB(":memory:")
    first = make_entry(db)
    second = make_entry(db)
    db.update_entry(first, status="confirmed")
    called = []

    async def after_confirm(entry_id):
        called.append(entry_id)

    bot = SimpleNamespace(
        db=db,
        cfg=SimpleNamespace(guild_id=123, owner_id=None),
        after_confirm=after_confirm,
    )

    class FakeResponse:
        async def edit_message(self, **kwargs):
            pass

    interaction = SimpleNamespace(
        client=bot, response=FakeResponse(), message=None,
        user=SimpleNamespace(id=1))
    asyncio.run(ConfirmDuplicateButton(second).callback(interaction))
    assert db.entry(second)["status"] == "confirmed"
    assert called == [second]


def test_webhook_view_none_becomes_missing():
    assert webhook_view(None) is discord.utils.MISSING


def test_old_db_migration_adds_image_hash_and_backfills(tmp_path):
    db_path = tmp_path / "kakeibo.db"
    image_path = tmp_path / "images" / "2026" / "12" / "receipt.jpg"
    image_path.parent.mkdir(parents=True)
    data = b"old receipt"
    image_path.write_bytes(data)

    conn = sqlite3.connect(db_path)
    conn.executescript("""
        CREATE TABLE entries (
            id INTEGER PRIMARY KEY,
            date TEXT NOT NULL,
            store TEXT NOT NULL DEFAULT '',
            total INTEGER NOT NULL DEFAULT 0,
            source TEXT NOT NULL CHECK (source IN ('receipt','manual','online')),
            payment_method_id INTEGER,
            points_used INTEGER NOT NULL DEFAULT 0,
            image_path TEXT,
            ai_raw TEXT,
            status TEXT NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending','confirmed')),
            created_at TEXT NOT NULL,
            confirmed_at TEXT,
            channel_id INTEGER,
            message_id INTEGER
        );
        INSERT INTO entries(date, store, total, source, image_path, status, created_at)
        VALUES ('2026-12-17', '店', 100, 'receipt',
                '/old/images/2026/12/receipt.jpg', 'confirmed', '2026-12-17T00:00:00+09:00');
    """)
    conn.commit()
    conn.close()

    db = DB(db_path)
    entry = db.entry(1)
    assert entry["image_hash"] == hashlib.sha256(data).hexdigest()
    assert entry["image_path"] == str(image_path)


def test_concurrent_same_image_calls_ai_once(tmp_path):
    db = DB(":memory:")
    calls = 0

    class FakeAI:
        async def extract_receipt(self, data, media, cats, pays, today):
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.05)
            raw = {
                "document_type": "receipt", "store": "テストマート",
                "date": "2026-12-17", "payment_method": "現金",
                "payment_text": "現金", "points_used": 0,
                "tax_mode": "inclusive", "total": 198,
                "lines": [{
                    "kind": "item", "name": "牛乳", "amount": 198,
                    "quantity": 1, "tax_rate": 8, "category": "食費",
                }],
                "notes": None,
            }
            return raw, "{}"

    bot = KakeiboBot.__new__(KakeiboBot)
    bot.db = db
    bot.ai = FakeAI()
    bot.cfg = SimpleNamespace(
        image_dir=tmp_path / "images", max_image_px=100,
        timezone=ZoneInfo("Asia/Tokyo"))
    bot._reading_image_hashes = {}

    buf = io.BytesIO()
    Image.new("RGB", (10, 10), "white").save(buf, format="PNG")
    data = buf.getvalue()

    async def run_both():
        return await asyncio.gather(
            bot.read_receipt(data, "receipt.png", "image/png"),
            bot.read_receipt(data, "receipt.png", "image/png"),
            return_exceptions=True,
        )

    results = asyncio.run(run_both())
    assert calls == 1
    assert sum(isinstance(r, tuple) for r in results) == 1
    assert sum(isinstance(r, DuplicateReceiptError) for r in results) == 1
    assert len(db.recent_entries(10)) == 1
