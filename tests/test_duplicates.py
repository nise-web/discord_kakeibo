import asyncio
import hashlib
from types import SimpleNamespace

import pytest

from kakeibo.bot import DuplicateReceiptError, KakeiboBot
from kakeibo.db import DB
from kakeibo.views import ConfirmButton, entry_embed


def make_entry(db, **overrides):
    entry = {
        "date": "2026-12-17",
        "store": "スーパーA",
        "total": 1200,
        "source": "receipt",
        "payment_method_id": db.payment_method_id("現金"),
        "points_used": 0,
    }
    entry.update(overrides)
    items = overrides.pop("items", None) if "items" in overrides else None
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


def test_near_date_needs_store_and_items_to_match():
    db = DB(":memory:")
    first = make_entry(db, date="2026-12-16")
    second = make_entry(db, date="2026-12-17")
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
