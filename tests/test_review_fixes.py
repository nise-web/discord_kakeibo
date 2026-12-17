"""最終レビュー指摘（M1〜M3・L1〜L4・L6・L7）の修正のテスト。"""
import asyncio
import json
import re
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import discord
import pytest

from kakeibo import diffing
from kakeibo.ai import TransientAIError
from kakeibo.ai_gemini import GeminiAI
from kakeibo.bot import KakeiboBot
from kakeibo.db import DB, EditConflict
from kakeibo.util import TEXT_INPUT_MAX, keep_if_untouched, text_input_fit
from kakeibo.views import (BasicModal, ItemModal, RereadApplyButton, SubConfirmButton,
                           SubConfirmDupButton, SubscriptionChargeModal, SubSkipButton, _fit,
                           entry_embed, proposal_template, strip_message_view, sub_template)

TZ = ZoneInfo("Asia/Tokyo")


def make_sub(db, **overrides):
    data = {"name": "動画サービス", "amount": 720, "interval_months": 1,
            "next_billing_date": date(2027, 1, 31), "category_id": db.category_id("通信")}
    data.update(overrides)
    return db.create_subscription(data)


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


class FakeResponse:
    def __init__(self):
        self.sent = []
        self.edited = []
        self.deferred = False

    async def send_message(self, *args, **kwargs):
        self.sent.append((args, kwargs))

    async def edit_message(self, **kwargs):
        self.edited.append(kwargs)

    async def defer(self, **kwargs):
        self.deferred = True


class FakeFollowup:
    def __init__(self):
        self.sent = []

    async def send(self, *args, **kwargs):
        self.sent.append((args, kwargs))


def fake_bot(db):
    called = []

    async def after_confirm(entry_id):
        called.append(entry_id)

    bot = SimpleNamespace(db=db, cfg=SimpleNamespace(guild_id=None, owner_id=None),
                          today=lambda: date(2027, 1, 31), after_confirm=after_confirm)
    return bot, called


def interaction_for(bot):
    return SimpleNamespace(client=bot, response=FakeResponse(), followup=FakeFollowup(),
                           message=None, user=SimpleNamespace(id=1))


# ---- M1: サブスク削除後の旧ボタン ----

def test_sub_button_custom_id_new_and_old_format():
    new = SubConfirmButton(5, 2, 40)
    assert new.item.custom_id == "kb:subconfirm:5:2:40"
    m = re.fullmatch(sub_template("subconfirm"), new.item.custom_id)
    assert m and (m["id"], m["sub"], m["entry"]) == ("5", "2", "40")
    # デプロイ前に投稿された旧形式もそのまま受け付ける（照合なし）
    old = re.fullmatch(sub_template("subconfirm"), "kb:subconfirm:5")
    assert old and old["sub"] is None and old["entry"] is None
    btn = asyncio.run(SubConfirmButton.from_custom_id(None, None, old))
    assert btn.subscription_id is None and btn.entry_id is None
    assert btn.item.custom_id == "kb:subconfirm:5"
    # 「重複ではないので登録」とは混ざらない
    assert re.fullmatch(sub_template("subconfirm"), "kb:subconfirmdup:5:2:40") is None
    assert SubConfirmDupButton(5, 2, 40).item.custom_id == "kb:subconfirmdup:5:2:40"


def test_reused_charge_id_is_rejected_by_db_check():
    db = DB(":memory:")
    old_sub = make_sub(db)
    old_charge, _ = db.create_subscription_charge(old_sub, date(2027, 1, 31))
    db.update_subscription_charge_message(old_charge["id"], 100, 200)
    assert [(m["channel_id"], m["message_id"]) for m in db.pending_charge_messages(old_sub)] == [(100, 200)]
    assert db.delete_subscription(old_sub)
    assert db.pending_charge_messages(old_sub) == []

    # 削除→再登録で、契約IDも請求IDも同じ番号が使われる（AUTOINCREMENT なし）
    new_sub = make_sub(db, name="別のサブスク")
    new_charge, _ = db.create_subscription_charge(new_sub, date(2027, 1, 31))
    assert new_sub == old_sub and new_charge["id"] == old_charge["id"]
    assert new_charge["entry_id"] != old_charge["entry_id"]  # entry ID は再利用しない

    cid = old_charge["id"]
    assert db.subscription_charge_checked(cid, old_sub, old_charge["entry_id"]) is None
    assert not db.confirm_subscription_charge(cid, subscription_id=old_sub,
                                              entry_id=old_charge["entry_id"])
    assert not db.skip_subscription_charge(cid, subscription_id=old_sub,
                                           entry_id=old_charge["entry_id"])
    assert db.subscription_charge(cid)["status"] == "pending"
    # 旧形式（照合なし）と正しいIDなら通る
    assert db.subscription_charge_checked(cid) is not None
    assert db.subscription_charge_checked(cid, new_sub, new_charge["entry_id"]) is not None


def test_old_message_button_after_delete_shows_deleted_and_does_nothing():
    db = DB(":memory:")
    old_sub = make_sub(db)
    old_charge, _ = db.create_subscription_charge(old_sub, date(2027, 1, 31))
    db.delete_subscription(old_sub)
    new_sub = make_sub(db, name="別のサブスク")
    new_charge, _ = db.create_subscription_charge(new_sub, date(2027, 1, 31))
    bot, called = fake_bot(db)

    async def run():
        inters = []
        for cls in (SubConfirmButton, SubSkipButton):
            inter = interaction_for(bot)
            await cls(old_charge["id"], old_sub, old_charge["entry_id"]).callback(inter)
            inters.append(inter)
        return inters

    for inter in asyncio.run(run()):
        assert "削除済み" in inter.response.edited[0]["content"]
        assert inter.response.edited[0]["view"] is None
    assert db.subscription_charge(new_charge["id"])["status"] == "pending"
    assert db.entry(new_charge["entry_id"])["status"] == "pending"
    assert called == []


def test_strip_message_view_edits_or_logs_only():
    edited = []

    class Msg:
        async def edit(self, **kwargs):
            edited.append(kwargs)

    class Channel:
        async def fetch_message(self, message_id):
            if message_id == 404:
                raise RuntimeError("message not found")
            return Msg()

    async def fetch_channel(cid):
        return Channel()

    bot = SimpleNamespace(get_channel=lambda cid: None, fetch_channel=fetch_channel)
    assert asyncio.run(strip_message_view(bot, 1, 2, "削除されました"))
    assert edited == [{"content": "削除されました", "embed": None, "view": None}]
    assert not asyncio.run(strip_message_view(bot, 1, 404, "削除されました"))  # 例外にしない


# ---- M2: 長い品名・店名でも Modal が開け、黙って短くならない ----

def test_text_input_fit_and_keep_if_untouched():
    assert text_input_fit("短い", 100) == ("短い", 100)
    assert text_input_fit(None, 100) == ("", 100)
    long_name = "あ" * 150
    assert text_input_fit(long_name, 100) == (long_name, 150)
    huge = "x" * 5000
    shown, mx = text_input_fit(huge, 100)
    assert mx == TEXT_INPUT_MAX and shown == huge[:TEXT_INPUT_MAX]
    assert keep_if_untouched(shown, shown, huge) == huge  # そのまま送信 → 元の値
    assert keep_if_untouched("新しい名前", shown, huge) == "新しい名前"
    assert keep_if_untouched("", shown, huge) == ""  # 空にして削除する操作は残す
    assert keep_if_untouched("同じ", "同じ", "同じ") == "同じ"


def test_long_store_and_item_name_fit_modal_and_survive_submit():
    db = DB(":memory:")
    long_store = "店" * 180
    long_item = "品" * 250
    eid = make_entry(db, store=long_store, items=[(long_item, 300, "食費")], confirmed=False)
    bot, _ = fake_bot(db)
    item = db.q1("SELECT i.*, c.name AS category FROM items i LEFT JOIN categories c ON c.id=i.category_id "
                 "WHERE i.entry_id=?", (eid,))

    async def run():
        basic = BasicModal(bot, db.entry(eid), mode="pending")
        assert basic.store.max_length >= len(long_store) and basic.store.default == long_store
        basic.total._value = "300"
        await basic.on_submit(interaction_for(bot))
        modal = ItemModal(bot, eid, item, mode="pending")
        assert modal.name.max_length >= len(long_item) and modal.name.default == long_item
        modal.price._value = "350"
        inter = interaction_for(bot)
        await modal.on_submit(inter)

    asyncio.run(run())
    assert db.entry(eid)["store"] == long_store
    it = db.items(eid)[0]
    assert it["name"] == long_item and it["list_price"] == 350


# ---- M3: 未確定の Modal を開いたまま内容が変わったら書き込まない ----

def test_check_pending_unchanged():
    db = DB(":memory:")
    eid = make_entry(db, confirmed=False)
    fp = db.entry_fingerprint(eid)
    assert db.check_pending_unchanged(eid, fp)["id"] == eid
    db.update_entry(eid, store="再読み取りで変わった")
    with pytest.raises(EditConflict, match="内容が変わった"):
        db.check_pending_unchanged(eid, fp)
    db.check_pending_unchanged(eid, None)  # 指紋なしなら状態だけ見る
    db.confirm_entry(eid)
    with pytest.raises(EditConflict, match="確定"):
        db.check_pending_unchanged(eid, db.entry_fingerprint(eid))


def test_pending_basic_modal_does_not_overwrite_changed_content():
    db = DB(":memory:")
    eid = make_entry(db, confirmed=False)
    bot, _ = fake_bot(db)

    async def run():
        modal = BasicModal(bot, db.entry(eid), mode="pending")
        modal.total._value = "1"
        db.update_entry(eid, store="読み直した店名", total=1200)  # 開いている間に再読み取りを適用
        inter = interaction_for(bot)
        await modal.on_submit(inter)
        return inter

    inter = asyncio.run(run())
    e = db.entry(eid)
    assert e["store"] == "読み直した店名" and e["total"] == 1200
    assert "書き込みませんでした" in inter.response.sent[0][0][0]


def test_pending_item_modal_does_not_overwrite_changed_content():
    db = DB(":memory:")
    eid = make_entry(db, confirmed=False)
    bot, _ = fake_bot(db)
    item = db.q1("SELECT i.*, c.name AS category FROM items i LEFT JOIN categories c ON c.id=i.category_id "
                 "WHERE i.entry_id=? ORDER BY i.id LIMIT 1", (eid,))

    async def run():
        modal = ItemModal(bot, eid, item, mode="pending")
        modal.price._value = "999"
        db.update_item(item["id"], "牛乳（読み直し）", 1, 320, 0, item["category_id"])
        inter = interaction_for(bot)
        await modal.on_submit(inter)
        add = ItemModal(bot, eid, None, mode="pending")
        add.name._value, add.price._value = "卵", "250"
        db.update_entry(eid, total=1500)
        inter2 = interaction_for(bot)
        await add.on_submit(inter2)
        return inter, inter2

    inter, inter2 = asyncio.run(run())
    it = db.items(eid)[0]
    assert it["name"] == "牛乳（読み直し）" and it["list_price"] == 320
    assert len(db.items(eid)) == 2
    assert "書き込みませんでした" in inter.response.sent[0][0][0]
    assert "書き込みませんでした" in inter2.response.sent[0][0][0]


# ---- L1: 返金の削除・修正が元の支出の /history に出る ----

def test_refund_edit_and_delete_are_logged_on_original():
    db = DB(":memory:")
    orig = make_entry(db)
    rid = db.create_refund(orig, "2026-11-12", amount=300)
    assert db.confirm_refund(rid)
    db.edit_confirmed_entry(rid, {"op": "refund_update", "date": "2026-11-13", "amount": 200,
                                  "today": date(2026, 11, 30)}, db.entry_fingerprint(rid))
    db.delete_entry(rid)
    log = db.audit_log(orig)
    assert [r["action"] for r in log] == ["refund_delete", "refund_edit", "refund_create"]
    assert f"返金 #{rid}" in log[0]["note"] and "¥200" in log[0]["note"]
    assert json.loads(log[1]["after_json"])["entry"]["total"] == -200
    summaries = [diffing.audit_summary(r) for r in log]
    assert "返金を削除" in summaries[0] and f"#{rid}" in summaries[0]
    assert "返金を修正" in summaries[1]
    # 返金自身のログも従来どおり
    assert [r["action"] for r in db.audit_log(rid)] == ["delete", "edit"]


def test_pending_refund_discard_is_not_logged_on_original():
    db = DB(":memory:")
    orig = make_entry(db)
    rid = db.create_refund(orig, "2026-11-12", amount=300)
    db.delete_entry(rid)
    assert db.audit_log(orig) == []


# ---- L2: 再読み取りの提案IDが再利用されても古いボタンで適用しない ----

def _proposal_payload():
    return {"entry": {"date": "2026-11-15", "store": "読み直し", "total": 100, "points_used": 0,
                      "payment_method_id": None},
            "items": [{"name": "a", "quantity": 1, "list_price": 100, "discount": 0, "paid": 100,
                       "tax_rate": 10, "category_id": None}],
            "discounts": []}


def test_reused_proposal_id_is_not_applied_from_old_button():
    db = DB(":memory:")
    a = make_entry(db, confirmed=False)
    p_old = db.create_reread_proposal(a, None, _proposal_payload(), db.entry_fingerprint(a))
    db.delete_entry(a)  # 提案も一緒に消える
    b = make_entry(db, store="スーパーB", confirmed=False)
    p_new = db.create_reread_proposal(b, None, _proposal_payload(), db.entry_fingerprint(b))
    assert p_new == p_old  # 同じ番号が使われる
    snap = db.snapshot_entry(b)
    with pytest.raises(EditConflict):
        db.apply_reread(p_old, entry_id=a)
    assert not db.discard_reread(p_old, entry_id=a)
    assert db.snapshot_entry(b) == snap
    assert db.reread_proposal(p_new)["status"] == "pending"
    # 正しい entry ID（新形式）と照合なし（旧形式）は通る
    assert db.apply_reread(p_new, entry_id=b)["entry_id"] == b


def test_proposal_button_custom_id_new_and_old_format():
    btn = RereadApplyButton(7, 40)
    assert btn.item.custom_id == "kb:rrapply:7:40"
    m = re.fullmatch(proposal_template("rrapply"), "kb:rrapply:7")
    assert m and m["entry"] is None
    assert asyncio.run(RereadApplyButton.from_custom_id(None, None, m)).entry_id is None


# ---- L3: AIの呼び出し回数と回数制限中フラグ ----

def _gemini_with(generate):
    ai = GeminiAI.__new__(GeminiAI)
    ai.model = "test-model"
    calls = []
    ai.on_call = lambda: calls.append(1)
    ai.client = SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=generate)))
    return ai, calls


def test_gemini_counts_failed_calls_too():
    async def fail(**kwargs):
        raise RuntimeError("connection reset")

    async def ok(**kwargs):
        return SimpleNamespace(text="こんにちは", candidates=[])

    ai, calls = _gemini_with(fail)
    with pytest.raises(TransientAIError):
        asyncio.run(ai._generate(system="s", contents=["c"], max_tokens=10))
    assert calls == [1]
    ai, calls = _gemini_with(ok)
    assert asyncio.run(ai._generate(system="s", contents=["c"], max_tokens=10)) == "こんにちは"
    assert calls == [1]


def test_quota_block_is_persisted_and_restored():
    db = DB(":memory:")
    now = datetime(2026, 12, 17, 12, 0, tzinfo=TZ)
    until = now + timedelta(hours=5)
    bot = KakeiboBot.__new__(KakeiboBot)
    bot.db = db
    bot.cfg = SimpleNamespace(timezone=TZ)
    bot._set_quota_block(until)
    assert bot._quota_blocked_until == until
    # 再起動後（__init__ と同じ読み方）
    assert db.ai_quota_until(now) == until
    assert db.ai_quota_until(until + timedelta(seconds=1)) is None  # 過ぎたら無効
    bot._set_quota_block(None)
    assert db.ai_quota_until(now) is None


# ---- L4: 説明文の4096字制限 ----

def test_fit_keeps_description_within_4096():
    em = _fit(discord.Embed(title="t", description="x" * 5000))
    assert len(em.description) <= 4096
    db = DB(":memory:")
    eid = db.create_entry({"date": "2026-11-10", "store": "店", "total": 100, "source": "receipt"},
                          [{"name": "a", "list_price": 300, "discount": 200, "paid": 100}],
                          [{"name": f"全体値引き{i}" + "ー" * 30, "amount": 1, "item_index": None}
                           for i in range(200)])
    bot, _ = fake_bot(db)
    em = entry_embed(bot, eid)
    assert len(em.description) <= 4096
    assert len(em) <= 6000


# ---- L6: サブスク請求日の許容範囲 ----

def test_charge_date_range_is_enforced():
    db = DB(":memory:")
    sub_id = make_sub(db)  # 毎月31日
    charge, _ = db.create_subscription_charge(sub_id, date(2027, 1, 31))
    lo, hi = db.charge_date_range(db.subscription_charge(charge["id"]))
    assert (lo, hi) == (date(2027, 1, 24), date(2027, 2, 27))
    for bad in (date(2027, 2, 28), date(2027, 1, 23)):
        with pytest.raises(ValueError, match="範囲"):
            db.confirm_subscription_charge(charge["id"], billing_date=bad)
    assert db.subscription_charge(charge["id"])["status"] == "pending"
    assert db.confirm_subscription_charge(charge["id"], billing_date=date(2027, 2, 27))
    # 次回予定日の確認待ちは作られる
    _, created = db.create_subscription_charge(sub_id, date(2027, 2, 28))
    assert created


def test_charge_modal_shows_range_error_and_does_not_confirm():
    db = DB(":memory:")
    sub_id = make_sub(db)
    charge, _ = db.create_subscription_charge(sub_id, date(2027, 1, 31))
    bot, called = fake_bot(db)

    async def run():
        modal = SubscriptionChargeModal(bot, db.subscription_charge(charge["id"]))
        modal.billing_date._value = "2027-02-28"
        inter = interaction_for(bot)
        await modal.on_submit(inter)
        return inter

    inter = asyncio.run(run())
    assert "範囲" in inter.followup.sent[0][0][0]
    assert db.subscription_charge(charge["id"])["status"] == "pending"
    assert called == []


# ---- L7: サブスク請求の確定前の重複確認 ----

def _receipt_for_sub(db, d="2027-01-31", store="動画サービス", total=720):
    return make_entry(db, d=d, store=store, items=[("動画サービス 月額", total, "通信")])


def test_sub_confirm_stops_on_duplicate_then_confirms_with_dup_ok():
    db = DB(":memory:")
    receipt = _receipt_for_sub(db)
    sub_id = make_sub(db)
    charge, _ = db.create_subscription_charge(sub_id, date(2027, 1, 31))
    eid = charge["entry_id"]
    cands = db.subscription_duplicate_candidates(charge["id"])
    assert [c["entry"]["id"] for c in cands] == [receipt]
    bot, called = fake_bot(db)

    async def run():
        first = interaction_for(bot)
        await SubConfirmButton(charge["id"], sub_id, eid).callback(first)
        second = interaction_for(bot)
        await SubConfirmDupButton(charge["id"], sub_id, eid).callback(second)
        return first, second

    first, second = asyncio.run(run())
    stopped = first.response.edited[0]
    assert any("重複" in f.name for f in stopped["embed"].fields)
    assert isinstance(stopped["view"].children[0], SubConfirmDupButton)
    assert db.subscription_charge(charge["id"])["status"] == "confirmed"
    assert db.was_notified("dup_ok", DB.pair_key(eid, receipt))
    assert called == [eid]
    assert db.subscription_duplicate_candidates(charge["id"]) == []


def test_sub_duplicate_check_uses_edited_amount_and_skips_dup_ok():
    db = DB(":memory:")
    receipt = _receipt_for_sub(db, total=800)
    sub_id = make_sub(db)
    charge, _ = db.create_subscription_charge(sub_id, date(2027, 1, 31))
    assert db.subscription_duplicate_candidates(charge["id"]) == []  # 予定額720では一致しない
    cands = db.subscription_duplicate_candidates(charge["id"], amount=800)
    assert [c["entry"]["id"] for c in cands] == [receipt]
    assert db.entry(charge["entry_id"])["total"] == 720  # 判定は書き込まない
    assert db.items(charge["entry_id"])[0]["paid"] == 720
    db.mark_not_duplicate(charge["entry_id"], [receipt])
    assert db.subscription_duplicate_candidates(charge["id"], amount=800) == []


def test_sub_modal_with_duplicate_asks_before_confirming():
    db = DB(":memory:")
    _receipt_for_sub(db, total=800)
    sub_id = make_sub(db)
    charge, _ = db.create_subscription_charge(sub_id, date(2027, 1, 31))
    bot, called = fake_bot(db)

    async def run():
        modal = SubscriptionChargeModal(bot, db.subscription_charge(charge["id"]))
        modal.amount._value = "800"
        inter = interaction_for(bot)
        await modal.on_submit(inter)
        return inter

    inter = asyncio.run(run())
    kwargs = inter.followup.sent[0][1]
    assert kwargs["ephemeral"] is True and kwargs["view"] is not None
    assert db.subscription_charge(charge["id"])["status"] == "pending"
    assert called == []


def test_subscription_entries_are_not_duplicates_of_each_other():
    db = DB(":memory:")
    a = make_sub(db)
    b = make_sub(db)  # 同名・同額の別契約（家族分など）
    ca, _ = db.create_subscription_charge(a, date(2027, 1, 31))
    db.confirm_subscription_charge(ca["id"])
    cb, _ = db.create_subscription_charge(b, date(2027, 1, 31))
    assert db.subscription_duplicate_candidates(cb["id"]) == []
