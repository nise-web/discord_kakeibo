import asyncio
import hashlib
import io
from datetime import datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from PIL import Image

from kakeibo import diffing
from kakeibo.ai import AIError, QuotaError
from kakeibo.bot import KakeiboBot
from kakeibo.db import DB, EditConflict
from kakeibo.views import reread_diff_embed

TZ = ZoneInfo("Asia/Tokyo")


def png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (10, 10), "white").save(buf, format="PNG")
    return buf.getvalue()


def raw_receipt(lines, total, store="テストマート", payment="現金"):
    return {
        "document_type": "receipt", "store": store, "date": "2026-12-15",
        "payment_method": payment, "payment_text": payment, "points_used": 0,
        "tax_mode": "inclusive", "total": total,
        "lines": [{"kind": "item", "name": n, "amount": a, "quantity": 1, "tax_rate": 8,
                   "category": c} for n, a, c in lines],
        "notes": None,
    }


class FakeAI:
    def __init__(self, raw=None, exc=None):
        self.raw = raw
        self.exc = exc
        self.calls = 0

    async def extract_receipt(self, data, media, cats, pays, today):
        self.calls += 1
        await asyncio.sleep(0.01)
        if self.exc:
            raise self.exc
        return self.raw, "{\"raw\": true}"


def make_bot(tmp_path, ai):
    db = DB(":memory:")
    bot = KakeiboBot.__new__(KakeiboBot)
    bot.db = db
    bot.ai = ai
    bot.cfg = SimpleNamespace(image_dir=tmp_path / "images", queue_dir=tmp_path / "queue",
                              max_image_px=100, timezone=TZ, ai_provider="gemini",
                              guild_id=None, owner_id=None)
    bot._quota_blocked_until = None
    bot._queue_paused_until = None
    bot._rereading_entries = set()
    bot._reading_image_hashes = {}
    return bot


def make_receipt_entry(bot, tmp_path, status="pending", payment="現金"):
    db = bot.db
    img = tmp_path / "r.png"
    data = png_bytes()
    img.write_bytes(data)
    eid = db.create_entry(
        {"date": "2026-12-14", "store": "テストマ", "total": 500, "source": "receipt",
         "payment_method_id": db.payment_method_id(payment) if payment else None,
         "image_path": str(img), "image_hash": hashlib.sha256(data).hexdigest()},
        [{"name": "牛乳", "list_price": 200, "paid": 200, "category_id": db.category_id("外食")},
         {"name": "パン", "list_price": 300, "paid": 300, "category_id": db.category_id("食費")}],
        [])
    if status == "confirmed":
        assert db.confirm_entry(eid)
    return eid


NEW_LINES = [("牛乳", 200, "食費"), ("卵", 250, "食費"), ("パン", 300, "食費")]


def test_items_diff_marks_same_added_removed_changed():
    before = [{"name": "A", "paid": 100, "list_price": 100, "discount": 0, "quantity": 1, "category": "食費"},
              {"name": "B", "paid": 200, "list_price": 200, "discount": 0, "quantity": 1, "category": "食費"},
              {"name": "C", "paid": 300, "list_price": 300, "discount": 0, "quantity": 1, "category": "食費"}]
    after = [{"name": "A", "paid": 100, "list_price": 100, "discount": 0, "quantity": 1, "category": "外食"},
             {"name": "B", "paid": 250, "list_price": 250, "discount": 0, "quantity": 1, "category": "食費"},
             {"name": "D", "paid": 50, "list_price": 50, "discount": 0, "quantity": 1, "category": "食費"},
             {"name": "C", "paid": 300, "list_price": 300, "discount": 0, "quantity": 1, "category": "食費"}]
    lines = diffing.items_diff(before, after)
    assert lines[0].startswith("✏️") and "外食" in lines[0]
    assert any(ln.startswith("− B") for ln in lines)
    assert any(ln.startswith("＋ B") for ln in lines)
    assert any(ln.startswith("＋ D") for ln in lines)
    assert lines[-1].startswith("＝ C")
    assert diffing.items_diff(before, before) == [f"＝ {diffing.item_text(i)}" for i in before]


def test_reread_creates_proposal_without_changing_entry_and_calls_ai_once(tmp_path):
    ai = FakeAI(raw_receipt(NEW_LINES, 750))
    bot = make_bot(tmp_path, ai)
    eid = make_receipt_entry(bot, tmp_path)
    before = bot.db.snapshot_entry(eid)
    pid = asyncio.run(bot.reread_entry(eid))
    assert ai.calls == 1
    assert bot.db.snapshot_entry(eid) == before
    assert bot.db.reread_proposal(pid)["status"] == "pending"
    em = reread_diff_embed(bot, pid)
    assert "＋ 卵" in em.description
    assert any("手で直した内容も含めて" in f.value for f in em.fields)
    assert len(em) <= 6000


def test_apply_replaces_items_keeps_id_image_and_carries_category_and_payment(tmp_path):
    bot = make_bot(tmp_path, FakeAI(raw_receipt(NEW_LINES, 750, payment="現金")))
    db = bot.db
    eid = make_receipt_entry(bot, tmp_path, payment=None)
    old = db.entry(eid)
    pid = asyncio.run(bot.reread_entry(eid))
    res = db.apply_reread(pid)
    e = db.entry(eid)
    assert res["entry_id"] == eid
    assert e["image_hash"] == old["image_hash"] and e["image_path"] == old["image_path"]
    assert e["total"] == 750 and e["date"] == "2026-12-15" and e["store"] == "テストマート"
    items = db.items(eid)
    assert [i["name"] for i in items] == ["牛乳", "卵", "パン"]
    # 手で直した「牛乳=外食」を引き継ぐ。新しい「卵」は読み取り値
    assert items[0]["category"] == "外食"
    assert items[1]["category"] == "食費"
    # 支払方法が未設定だったので読み取り値で埋める
    assert e["payment_method_id"] == db.payment_method_id("現金")
    assert db.reread_proposal(pid)["status"] == "applied"
    assert db.audit_log(eid) == []  # 未確定は監査ログ不要


def test_apply_keeps_existing_payment(tmp_path):
    db_payment = "楽天カード"
    bot = make_bot(tmp_path, FakeAI(raw_receipt(NEW_LINES, 750, payment="現金")))
    bot.db.add_payment_method(db_payment, "カード")
    eid = make_receipt_entry(bot, tmp_path, payment=db_payment)
    pid = asyncio.run(bot.reread_entry(eid))
    bot.db.apply_reread(pid)
    assert bot.db.entry(eid)["payment_method_id"] == bot.db.payment_method_id(db_payment)


def test_fingerprint_mismatch_and_double_apply_do_nothing(tmp_path):
    bot = make_bot(tmp_path, FakeAI(raw_receipt(NEW_LINES, 750)))
    db = bot.db
    eid = make_receipt_entry(bot, tmp_path)
    pid = asyncio.run(bot.reread_entry(eid))
    db.update_entry(eid, store="手で直した店名")
    snap = db.snapshot_entry(eid)
    with pytest.raises(EditConflict):
        db.apply_reread(pid)
    assert db.snapshot_entry(eid) == snap

    pid2 = asyncio.run(bot.reread_entry(eid))
    db.apply_reread(pid2)
    snap2 = db.snapshot_entry(eid)
    with pytest.raises(EditConflict):
        db.apply_reread(pid2)
    assert db.snapshot_entry(eid) == snap2


def test_proposal_made_while_pending_is_not_applied_after_confirm(tmp_path):
    bot = make_bot(tmp_path, FakeAI(raw_receipt(NEW_LINES, 750)))
    eid = make_receipt_entry(bot, tmp_path)
    pid = asyncio.run(bot.reread_entry(eid))
    assert bot.db.confirm_entry(eid)
    with pytest.raises(EditConflict):
        bot.db.apply_reread(pid)
    assert bot.db.entry(eid)["total"] == 500


def test_confirmed_reread_writes_audit(tmp_path):
    bot = make_bot(tmp_path, FakeAI(raw_receipt(NEW_LINES, 750)))
    eid = make_receipt_entry(bot, tmp_path, status="confirmed")
    pid = asyncio.run(bot.reread_entry(eid))
    bot.db.apply_reread(pid)
    log = bot.db.audit_log(eid)
    assert [r["action"] for r in log] == ["reread"]
    assert '"total":500' in log[0]["before_json"] and '"total":750' in log[0]["after_json"]


def test_expired_proposal_is_not_applied(tmp_path):
    bot = make_bot(tmp_path, FakeAI(raw_receipt(NEW_LINES, 750)))
    eid = make_receipt_entry(bot, tmp_path)
    pid = asyncio.run(bot.reread_entry(eid))
    later = datetime.now().astimezone() + timedelta(hours=25)
    with pytest.raises(EditConflict):
        bot.db.apply_reread(pid, now=later)
    assert bot.db.reread_proposal(pid)["status"] == "discarded"
    pid2 = asyncio.run(bot.reread_entry(eid))
    assert bot.db.expire_reread_proposals(now=later) == 1
    assert bot.db.reread_proposal(pid2)["status"] == "discarded"


def test_quota_error_leaves_nothing_in_queue_or_db_and_blocks_next_call(tmp_path):
    ai = FakeAI(exc=QuotaError("limit"))
    bot = make_bot(tmp_path, ai)
    bot.now = lambda: datetime.now(TZ)
    eid = make_receipt_entry(bot, tmp_path)
    before = bot.db.snapshot_entry(eid)
    with pytest.raises(AIError):
        asyncio.run(bot.reread_entry(eid))
    assert bot._quota_blocked_until is not None
    assert bot.db.q("SELECT * FROM reread_proposals") == []
    assert not (tmp_path / "queue").exists() or not any((tmp_path / "queue").iterdir())
    assert bot.db.snapshot_entry(eid) == before
    with pytest.raises(AIError, match="回数制限"):
        asyncio.run(bot.reread_entry(eid))
    assert ai.calls == 1  # 枠の制限中は AI を呼ばない


def test_concurrent_reread_calls_ai_once(tmp_path):
    ai = FakeAI(raw_receipt(NEW_LINES, 750))
    bot = make_bot(tmp_path, ai)
    eid = make_receipt_entry(bot, tmp_path)

    async def both():
        return await asyncio.gather(bot.reread_entry(eid), bot.reread_entry(eid),
                                    return_exceptions=True)

    results = asyncio.run(both())
    assert ai.calls == 1
    assert sum(isinstance(r, int) for r in results) == 1
    assert sum(isinstance(r, AIError) for r in results) == 1


def test_not_receipt_and_missing_image_make_no_proposal(tmp_path):
    raw = raw_receipt(NEW_LINES, 750)
    raw["document_type"] = "not_receipt"
    bot = make_bot(tmp_path, FakeAI(raw))
    eid = make_receipt_entry(bot, tmp_path)
    with pytest.raises(AIError):
        asyncio.run(bot.reread_entry(eid))
    assert bot.db.q("SELECT * FROM reread_proposals") == []
    (tmp_path / "r.png").unlink()
    with pytest.raises(AIError, match="元画像"):
        asyncio.run(bot.reread_entry(eid))


def test_entry_with_refund_cannot_be_reread(tmp_path):
    bot = make_bot(tmp_path, FakeAI(raw_receipt(NEW_LINES, 750)))
    eid = make_receipt_entry(bot, tmp_path, status="confirmed")
    rid = bot.db.create_refund(eid, "2026-12-15", amount=100)
    with pytest.raises(AIError, match="返金"):
        asyncio.run(bot.reread_entry(eid))
    with pytest.raises(AIError):
        asyncio.run(bot.reread_entry(rid))
