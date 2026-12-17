"""確認画面（Embed）とボタン・プルダウン・Modal。

ボタンは DynamicItem なので、Botを再起動しても押せる。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import TYPE_CHECKING

import discord

from .fx import ExchangeRateError, merge_conversion_memo, resolve_amount_input
from .processing import check_totals
from .util import parse_date, parse_yen

if TYPE_CHECKING:
    from .bot import KakeiboBot

log = logging.getLogger(__name__)

SOURCE_LABEL = {"receipt": "レシート", "manual": "手入力", "online": "ネット",
                "subscription": "サブスク"}


def _trim(s: str, n: int) -> str:
    return s if len(s) <= n else s[: n - 1] + "…"


def entry_embed(bot: "KakeiboBot", entry_id: int, notes: list[str] | None = None) -> discord.Embed:
    db = bot.db
    e = db.entry(entry_id)
    items = db.items(entry_id)
    discounts = db.discounts(entry_id)
    confirmed = e["status"] == "confirmed"

    title = f"{'✅ 登録済み' if confirmed else '📝 未確定'} #{e['id']}  {e['store'] or '（店名なし）'}"
    color = discord.Color.green() if confirmed else discord.Color.orange()
    em = discord.Embed(title=_trim(title, 256), color=color)

    pay = e["payment_name"]
    if not pay:
        hint = None
        if e["ai_raw"]:
            try:
                hint = json.loads(e["ai_raw"]).get("payment_text")
            except (ValueError, AttributeError):
                hint = None
        pay = f"未設定（レシート表記: {hint}）" if hint else "未設定"
    em.add_field(name="日付", value=e["date"])
    em.add_field(name="支払方法", value=_trim(pay, 1024))
    em.add_field(name="入力元", value=SOURCE_LABEL.get(e["source"], e["source"]))

    lines = []
    for n, it in enumerate(items, 1):
        qty = f" ×{it['quantity']}" if it["quantity"] != 1 else ""
        tax = "※" if it["tax_rate"] == 8 else ""
        price = (f"~~¥{it['list_price']:,}~~ −{it['discount']:,} → **¥{it['paid']:,}**"
                 if it["discount"] else f"**¥{it['paid']:,}**")
        lines.append(f"`{n:>2}` {tax}{_trim(it['name'], 40)}{qty}　{price}　[{it['category'] or '未分類'}]")
    body = []
    total_len = 0
    for i, ln in enumerate(lines):
        if total_len + len(ln) > 3300:
            body.append(f"…ほか {len(lines) - i} 品目")
            break
        body.append(ln)
        total_len += len(ln) + 1
    wide = [d for d in discounts if d["item_id"] is None]
    if wide:
        body.append("")
        body += [f"🏷 {d['name']}: −¥{d['amount']:,}（各品目に按分済み）" for d in wide]
    em.description = "\n".join(body) or "品目なし"

    disc_total = sum(it["discount"] for it in items)
    summary = f"**¥{e['total']:,}**"
    if disc_total:
        summary += f"（値引き計 ¥{disc_total:,}）"
    if e["points_used"]:
        summary += f"\nうちポイント利用 ¥{e['points_used']:,}"
    em.add_field(name="合計（税込）", value=summary, inline=False)

    if not confirmed and e["source"] != "subscription":
        duplicates = db.duplicate_candidates(entry_id, limit=3)
        if duplicates:
            lines = []
            for dup in duplicates:
                r = dup["entry"]
                status = "登録済み" if r["status"] == "confirmed" else "未確定"
                link = ""
                guild_id = getattr(bot.cfg, "guild_id", None)
                if guild_id and r["channel_id"] and r["message_id"]:
                    link = (
                        f" [確認画面](https://discord.com/channels/"
                        f"{guild_id}/{r['channel_id']}/{r['message_id']})"
                    )
                lines.append(
                    f"・#{r['id']} {r['date']} {r['store'] or '（店名なし）'} "
                    f"¥{r['total']:,}（{status}）{link}\n"
                    f"　{'・'.join(dup['reasons'])}"
                )
            em.add_field(
                name="⚠️ 重複の可能性",
                value=_trim(
                    "過去の登録と一致するものがあります。同じレシートなら破棄してください。\n"
                    + "\n".join(lines),
                    1024,
                ),
                inline=False,
            )

    warns = list(notes or [])
    for w in check_totals(e["total"], items):
        if not any("合いません" in x for x in warns):
            warns.append(w)
    if warns:
        em.add_field(name="確認してください", value=_trim("\n".join(warns), 1024), inline=False)
    if not confirmed:
        if e["source"] == "subscription":
            em.set_footer(text="請求されたら「登録」、請求がなければ「今回は請求なし」を押してください")
        else:
            em.set_footer(text="※は軽減税率8% ／ 内容を確認して「登録」を押してください")
    return em


async def refresh_message(bot: "KakeiboBot", entry_id: int, notes: list[str] | None = None) -> None:
    """保存済みの確認メッセージを最新の内容に書き換える。"""
    e = bot.db.entry(entry_id)
    if not e or not e["channel_id"] or not e["message_id"]:
        return
    try:
        ch = bot.get_channel(e["channel_id"]) or await bot.fetch_channel(e["channel_id"])
        msg = await ch.fetch_message(e["message_id"])
        charge = bot.db.subscription_charge_by_entry(entry_id)
        if e["status"] == "confirmed":
            view = None
        elif charge and charge["status"] == "pending":
            view = subscription_charge_view(charge["id"])
        else:
            view = entry_view(entry_id)
        await msg.edit(embed=entry_embed(bot, entry_id, notes), view=view)
    except discord.HTTPException as ex:
        log.warning("確認メッセージの更新に失敗 #%s: %s", entry_id, ex)


def entry_view(entry_id: int) -> discord.ui.View:
    v = discord.ui.View(timeout=None)
    v.add_item(ConfirmButton(entry_id))
    v.add_item(EditBasicButton(entry_id))
    v.add_item(EditItemsButton(entry_id))
    v.add_item(DiscardButton(entry_id))
    return v


def duplicate_entry_view(entry_id: int) -> discord.ui.View:
    v = discord.ui.View(timeout=None)
    v.add_item(ConfirmDuplicateButton(entry_id))
    v.add_item(EditBasicButton(entry_id))
    v.add_item(EditItemsButton(entry_id))
    v.add_item(DiscardButton(entry_id))
    return v


async def _owner_ok(interaction: discord.Interaction) -> bool:
    bot: KakeiboBot = interaction.client  # type: ignore[assignment]
    if bot.cfg.owner_id and interaction.user.id != bot.cfg.owner_id:
        await interaction.response.send_message("このBotは持ち主専用です。", ephemeral=True)
        return False
    return True


async def _send(interaction: discord.Interaction, text: str) -> None:
    """一言だけ返す。応答期限（3秒）を過ぎていても例外にしない。"""
    try:
        await interaction.response.send_message(text, ephemeral=True)
    except discord.HTTPException as ex:
        log.warning("応答できませんでした（%s）: %s", ex, text)


async def _edit(interaction: discord.Interaction, **kwargs) -> None:
    """ボタンの付いたメッセージを書き換える。

    応答期限（3秒）に間に合わなかったり通信が切れたりしたら、メッセージを直接編集する
    （こちらは期限がない）。DBはすでに更新済みなので、表示だけ追いつかせる。
    """
    try:
        await interaction.response.edit_message(**kwargs)
        return
    except discord.HTTPException as ex:
        log.warning("応答が間に合わなかったので直接編集します: %s", ex)
    if interaction.message is None or interaction.message.flags.ephemeral:
        return  # 自分にだけ見えるメッセージは直接編集できない
    for _ in range(3):
        try:
            await interaction.message.edit(**kwargs)
            return
        except discord.HTTPException as ex:
            log.warning("メッセージの直接編集に失敗: %s", ex)
            await asyncio.sleep(3)


async def _load_pending(interaction: discord.Interaction, entry_id: int):
    bot: KakeiboBot = interaction.client  # type: ignore[assignment]
    e = bot.db.entry(entry_id)
    if not e:
        await _edit(interaction, content=f"#{entry_id} は見つかりません（削除済み）。", embed=None, view=None)
        return None
    if e["status"] == "confirmed":
        # 前に押したときに表示の更新だけ失敗していた場合。エラーにせず、登録済みの表示に直す
        await _edit(interaction, embed=entry_embed(bot, entry_id), view=None)
        return None
    return e


class _EntryButton:
    """各ボタン共通の処理（DynamicItem と一緒に継承する）。"""
    action = ""
    label = ""
    style = discord.ButtonStyle.secondary
    emoji: str | None = None

    def __init__(self, entry_id: int):
        self.entry_id = entry_id
        super().__init__(discord.ui.Button(label=self.label, style=self.style, emoji=self.emoji,
                                           custom_id=f"kb:{self.action}:{entry_id}"))

    @classmethod
    async def from_custom_id(cls, interaction, item, match: re.Match[str]):
        return cls(int(match["id"]))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await _owner_ok(interaction)


async def _confirm_entry(interaction: discord.Interaction, entry_id: int) -> None:
    bot: KakeiboBot = interaction.client  # type: ignore[assignment]
    if not await _load_pending(interaction, entry_id):
        return
    if not bot.db.items(entry_id):
        await _send(interaction, "品目が1つもありません。")
        return
    from .db import now_iso
    bot.db.update_entry(entry_id, status="confirmed", confirmed_at=now_iso())
    await _edit(interaction, embed=entry_embed(bot, entry_id), view=None)
    try:
        await bot.after_confirm(entry_id)
    except Exception:
        log.exception("予算チェックの通知に失敗 #%s", entry_id)


class ConfirmButton(_EntryButton, discord.ui.DynamicItem[discord.ui.Button], template=r"kb:confirm:(?P<id>\d+)"):
    action, label, style, emoji = "confirm", "登録", discord.ButtonStyle.success, "✅"

    async def callback(self, interaction: discord.Interaction):
        bot: KakeiboBot = interaction.client  # type: ignore[assignment]
        if not await _load_pending(interaction, self.entry_id):
            return
        if bot.db.duplicate_candidates(self.entry_id, limit=1):
            await _edit(
                interaction,
                embed=entry_embed(
                    bot,
                    self.entry_id,
                    ["重複候補があります。別物の買い物なら「重複ではないので登録」を押してください。"],
                ),
                view=duplicate_entry_view(self.entry_id),
            )
            return
        await _confirm_entry(interaction, self.entry_id)


class ConfirmDuplicateButton(
        _EntryButton, discord.ui.DynamicItem[discord.ui.Button],
        template=r"kb:confirmdup:(?P<id>\d+)"):
    action, label, style, emoji = (
        "confirmdup", "重複ではないので登録", discord.ButtonStyle.success, "✅")

    async def callback(self, interaction: discord.Interaction):
        await _confirm_entry(interaction, self.entry_id)


class EditBasicButton(_EntryButton, discord.ui.DynamicItem[discord.ui.Button], template=r"kb:basic:(?P<id>\d+)"):
    action, label, emoji = "basic", "基本情報を修正", "✏️"

    async def callback(self, interaction: discord.Interaction):
        e = await _load_pending(interaction, self.entry_id)
        if e:
            await interaction.response.send_modal(BasicModal(interaction.client, e))


class EditItemsButton(_EntryButton, discord.ui.DynamicItem[discord.ui.Button], template=r"kb:items:(?P<id>\d+)"):
    action, label, emoji = "items", "品目を修正", "🧾"

    async def callback(self, interaction: discord.Interaction):
        if not await _load_pending(interaction, self.entry_id):
            return
        bot: KakeiboBot = interaction.client  # type: ignore[assignment]
        await interaction.response.send_message(
            "直す品目を選んでください（品名を空にして保存すると削除）",
            view=ItemPickerView(bot, self.entry_id), ephemeral=True)


class DiscardButton(_EntryButton, discord.ui.DynamicItem[discord.ui.Button], template=r"kb:discard:(?P<id>\d+)"):
    action, label, style, emoji = "discard", "破棄", discord.ButtonStyle.danger, "🗑"

    async def callback(self, interaction: discord.Interaction):
        bot: KakeiboBot = interaction.client  # type: ignore[assignment]
        if not await _load_pending(interaction, self.entry_id):
            return
        bot.delete_entry_with_image(self.entry_id)
        await _edit(interaction, content=f"🗑 #{self.entry_id} を破棄しました。", embed=None, view=None)


# ---- サブスク請求の確認 ----

def subscription_charge_embed(bot: "KakeiboBot", charge_id: int) -> discord.Embed:
    charge = bot.db.subscription_charge(charge_id)
    if charge is None:
        return discord.Embed(title="サブスク請求が見つかりません", color=discord.Color.red())
    if charge["entry_id"] and bot.db.entry(charge["entry_id"]):
        em = entry_embed(bot, charge["entry_id"])
        title_label = "サブスク請求の確認" if charge["status"] == "pending" else "登録済み"
        em.title = _trim(f"🔁 {title_label}　{charge['subscription_name']}", 256)
    else:
        label = {"skipped": "今回は請求なし", "cancelled": "解約済み",
                 "confirmed": "登録済み", "pending": "確認待ち"}.get(charge["status"], charge["status"])
        em = discord.Embed(
            title=_trim(f"🔁 {label}　{charge['subscription_name']}", 256),
            description=f"請求予定日: {charge['billing_date']}\n金額: **¥{charge['amount']:,}**",
            color=discord.Color.green() if charge["status"] == "confirmed" else discord.Color.greyple(),
        )
    if charge["status"] == "pending":
        em.add_field(name="次回請求予定", value=charge["next_billing_date"], inline=True)
        if charge["cancel_url"]:
            em.add_field(name="解約・管理ページ", value=_trim(charge["cancel_url"], 1024), inline=False)
        if charge["memo"]:
            em.add_field(name="メモ", value=_trim(charge["memo"], 1024), inline=False)
    elif charge["subscription_status"] == "active":
        em.add_field(name="次回請求予定", value=charge["next_billing_date"], inline=True)
    return em


def subscription_charge_view(charge_id: int) -> discord.ui.View:
    v = discord.ui.View(timeout=None)
    v.add_item(SubConfirmButton(charge_id))
    v.add_item(SubEditConfirmButton(charge_id))
    v.add_item(SubSkipButton(charge_id))
    v.add_item(SubCancelButton(charge_id))
    return v


async def _load_pending_charge(interaction: discord.Interaction, charge_id: int):
    bot: KakeiboBot = interaction.client  # type: ignore[assignment]
    charge = bot.db.subscription_charge(charge_id)
    if not charge:
        await _edit(interaction, content="このサブスク請求は見つかりません（削除済み）。",
                    embed=None, view=None)
        return None
    if charge["status"] != "pending":
        await _edit(interaction, embed=subscription_charge_embed(bot, charge_id), view=None)
        return None
    return charge


class _SubButton:
    action = ""
    label = ""
    style = discord.ButtonStyle.secondary
    emoji: str | None = None

    def __init__(self, charge_id: int):
        self.charge_id = charge_id
        super().__init__(discord.ui.Button(
            label=self.label, style=self.style, emoji=self.emoji,
            custom_id=f"kb:{self.action}:{charge_id}"))

    @classmethod
    async def from_custom_id(cls, interaction, item, match: re.Match[str]):
        return cls(int(match["id"]))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await _owner_ok(interaction)


class SubConfirmButton(_SubButton, discord.ui.DynamicItem[discord.ui.Button],
                       template=r"kb:subconfirm:(?P<id>\d+)"):
    action, label, style, emoji = "subconfirm", "登録", discord.ButtonStyle.success, "✅"

    async def callback(self, interaction: discord.Interaction):
        bot: KakeiboBot = interaction.client  # type: ignore[assignment]
        charge = await _load_pending_charge(interaction, self.charge_id)
        if not charge:
            return
        if not bot.db.confirm_subscription_charge(self.charge_id):
            await _edit(interaction, embed=subscription_charge_embed(bot, self.charge_id), view=None)
            return
        await _edit(interaction, embed=subscription_charge_embed(bot, self.charge_id), view=None)
        try:
            await bot.after_confirm(charge["entry_id"])
        except Exception:
            log.exception("予算チェックの通知に失敗（サブスク請求 #%s）", self.charge_id)


class SubEditConfirmButton(_SubButton, discord.ui.DynamicItem[discord.ui.Button],
                           template=r"kb:subedit:(?P<id>\d+)"):
    action, label, emoji = "subedit", "金額を修正して登録", "✏️"

    async def callback(self, interaction: discord.Interaction):
        charge = await _load_pending_charge(interaction, self.charge_id)
        if charge:
            await interaction.response.send_modal(
                SubscriptionChargeModal(interaction.client, charge))


class SubSkipButton(_SubButton, discord.ui.DynamicItem[discord.ui.Button],
                    template=r"kb:subskip:(?P<id>\d+)"):
    action, label, emoji = "subskip", "今回は請求なし", "⏭️"

    async def callback(self, interaction: discord.Interaction):
        bot: KakeiboBot = interaction.client  # type: ignore[assignment]
        if not await _load_pending_charge(interaction, self.charge_id):
            return
        bot.db.skip_subscription_charge(self.charge_id)
        await _edit(interaction, embed=subscription_charge_embed(bot, self.charge_id), view=None)


class SubCancelButton(_SubButton, discord.ui.DynamicItem[discord.ui.Button],
                      template=r"kb:subcancel:(?P<id>\d+)"):
    action, label, style, emoji = "subcancel", "解約した", discord.ButtonStyle.danger, "🛑"

    async def callback(self, interaction: discord.Interaction):
        bot: KakeiboBot = interaction.client  # type: ignore[assignment]
        if not await _load_pending_charge(interaction, self.charge_id):
            return
        bot.db.skip_subscription_charge(self.charge_id, cancel_subscription=True)
        await _edit(interaction, embed=subscription_charge_embed(bot, self.charge_id), view=None)


class SubscriptionChargeModal(discord.ui.Modal, title="サブスク請求を修正して登録"):
    def __init__(self, bot: "KakeiboBot", charge):
        super().__init__(timeout=900)
        self.bot = bot
        self.charge_id = charge["id"]
        self.entry_id = charge["entry_id"]
        self.amount = discord.ui.TextInput(
            label="実際の請求額（円／$22）", default=str(charge["amount"]), max_length=20)
        self.billing_date = discord.ui.TextInput(
            label="実際の請求日（YYYY-MM-DD）", default=charge["billing_date"], max_length=20)
        self.apply_future = discord.ui.TextInput(
            label="今後もこの金額にする？（はい／いいえ）", default="いいえ", max_length=10)
        for x in (self.amount, self.billing_date, self.apply_future):
            self.add_item(x)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True, thinking=True)
        d = parse_date(self.billing_date.value, self.bot.today())
        apply_text = self.apply_future.value.strip().lower()
        apply_future = apply_text in ("はい", "yes", "y")
        errors = []
        resolved = None
        try:
            resolved = await resolve_amount_input(self.amount.value)
        except (ValueError, ExchangeRateError) as e:
            errors.append(str(e))
        if not d:
            errors.append("請求日の形式が正しくありません。")
        if apply_text not in ("はい", "いいえ", "yes", "no", "y", "n"):
            errors.append("「今後もこの金額にする？」は、はい／いいえで入力してください。")
        if errors:
            await interaction.followup.send("\n".join(errors), ephemeral=True)
            return
        assert resolved is not None
        try:
            ok = self.bot.db.confirm_subscription_charge(
                self.charge_id, amount=resolved.yen, billing_date=d,
                apply_future_amount=apply_future)
        except Exception:
            log.exception("サブスク請求の修正登録に失敗 #%s", self.charge_id)
            await interaction.followup.send(
                "登録できませんでした。同じ請求日の履歴が既にある可能性があります。",
                ephemeral=True)
            return
        if not ok:
            await interaction.followup.send("この請求は既に処理済みです。", ephemeral=True)
            return
        if apply_future and resolved.note:
            charge = self.bot.db.subscription_charge(self.charge_id)
            sub = self.bot.db.subscription(charge["subscription_id"]) if charge else None
            if sub:
                self.bot.db.update_subscription(
                    sub["id"], memo=merge_conversion_memo(sub["memo"], resolved.note))
        if interaction.message:
            await interaction.message.edit(
                embed=subscription_charge_embed(self.bot, self.charge_id), view=None)
        else:
            await refresh_message(self.bot, self.entry_id)
        await interaction.followup.send(
            "登録しました。" + (f"\n{resolved.note}" if resolved.note else ""),
            ephemeral=True)
        try:
            await self.bot.after_confirm(self.entry_id)
        except Exception:
            log.exception("予算チェックの通知に失敗（サブスク請求 #%s）", self.charge_id)


DYNAMIC_ITEMS = (ConfirmButton, ConfirmDuplicateButton, EditBasicButton, EditItemsButton,
                 DiscardButton, SubConfirmButton, SubEditConfirmButton, SubSkipButton,
                 SubCancelButton)


# ---- 基本情報の Modal ----

class BasicModal(discord.ui.Modal, title="基本情報を修正"):
    def __init__(self, bot: "KakeiboBot", e):
        super().__init__(timeout=900)
        self.bot = bot
        self.entry_id = e["id"]
        self.store = discord.ui.TextInput(label="店名", default=e["store"], required=False, max_length=100)
        self.date = discord.ui.TextInput(label="日付（YYYY-MM-DD）", default=e["date"], max_length=20)
        self.total = discord.ui.TextInput(label="合計（税込・ポイント利用前）", default=str(e["total"]), max_length=12)
        self.payment = discord.ui.TextInput(
            label="支払方法", default=e["payment_name"] or "", required=False, max_length=50,
            placeholder="登録済みの名前: " + "、".join(r["name"] for r in bot.db.payment_methods())[:80])
        self.points = discord.ui.TextInput(label="ポイント利用額", default=str(e["points_used"]), max_length=12)
        for x in (self.store, self.date, self.total, self.payment, self.points):
            self.add_item(x)

    async def on_submit(self, interaction: discord.Interaction):
        db = self.bot.db
        errors = []
        d = parse_date(self.date.value, self.bot.today())
        if not d:
            errors.append("日付の形式が正しくありません。")
        total = parse_yen(self.total.value)
        if total is None or total < 0:
            errors.append("合計は0以上の数字で入力してください。")
        points = parse_yen(self.points.value or "0")
        if points is None or points < 0:
            errors.append("ポイント利用額は0以上の数字で入力してください。")
        pid = None
        if self.payment.value.strip():
            pid = db.find_payment_method(self.payment.value)
            if not pid:
                names = "、".join(r["name"] for r in db.payment_methods())
                errors.append(f"支払方法「{self.payment.value}」は未登録です（登録済み: {names}）。"
                              "`/payment add` で追加できます。")
        if errors:
            await _send(interaction, "\n".join(errors))
            return
        db.update_entry(self.entry_id, store=self.store.value.strip(), date=d.isoformat(),
                        total=total, points_used=points, payment_method_id=pid)
        if interaction.message:
            await _edit(interaction, embed=entry_embed(self.bot, self.entry_id),
                        view=entry_view(self.entry_id))
        else:
            await _send(interaction, "修正しました。")
            await refresh_message(self.bot, self.entry_id)


# ---- 品目の選択と Modal ----

class ItemPickerView(discord.ui.View):
    def __init__(self, bot: "KakeiboBot", entry_id: int):
        super().__init__(timeout=600)
        self.bot = bot
        self.entry_id = entry_id
        items = bot.db.items(entry_id)
        options = [discord.SelectOption(label="＋ 品目を追加", value="new")]
        for n, it in enumerate(items, 1):
            options.append(discord.SelectOption(
                label=_trim(f"{n}. {it['name']}", 100),
                description=_trim(f"¥{it['paid']:,}（定価¥{it['list_price']:,} 値引¥{it['discount']:,}）"
                                  f" {it['category'] or '未分類'}", 100),
                value=str(it["id"])))
        # Discord のプルダウンは25件まで・1メッセージ5段まで
        for k in range(0, min(len(options), 125), 25):
            sel = discord.ui.Select(placeholder=f"品目を選ぶ（{k + 1}〜）", options=options[k:k + 25])
            sel.callback = self._make_cb(sel)
            self.add_item(sel)

    def _make_cb(self, sel: discord.ui.Select):
        async def cb(interaction: discord.Interaction):
            if not await _owner_ok(interaction):
                return
            if not await _load_pending(interaction, self.entry_id):
                return
            v = sel.values[0]
            item = None if v == "new" else self.bot.db.q1("SELECT i.*, c.name AS category FROM items i "
                                                          "LEFT JOIN categories c ON c.id=i.category_id "
                                                          "WHERE i.id=?", (int(v),))
            await interaction.response.send_modal(ItemModal(self.bot, self.entry_id, item))
        return cb


class ItemModal(discord.ui.Modal):
    def __init__(self, bot: "KakeiboBot", entry_id: int, item):
        super().__init__(title="品目を追加" if item is None else "品目を修正", timeout=900)
        self.bot = bot
        self.entry_id = entry_id
        self.item = item
        cats = bot.db.category_names()
        self.name = discord.ui.TextInput(label="品名（空にすると削除）", default=item["name"] if item else "",
                                         required=item is not None, max_length=100)
        self.price = discord.ui.TextInput(label="定価（税込・数量込み）", default=str(item["list_price"]) if item else "",
                                          max_length=12)
        self.qty = discord.ui.TextInput(label="数量", default=str(item["quantity"]) if item else "1", max_length=6)
        self.discount = discord.ui.TextInput(label="値引き（税込）", default=str(item["discount"]) if item else "0",
                                             max_length=12)
        self.category = discord.ui.TextInput(
            label="カテゴリ", default=(item["category"] or "") if item else "その他", max_length=30,
            placeholder=_trim("、".join(cats), 100))
        for x in (self.name, self.price, self.qty, self.discount, self.category):
            self.add_item(x)

    async def on_submit(self, interaction: discord.Interaction):
        db = self.bot.db
        name = self.name.value.strip()
        if self.item is not None and not name:
            db.delete_item(self.item["id"])
            await _edit(interaction, content=f"「{self.item['name']}」を削除しました。", view=None)
            await refresh_message(self.bot, self.entry_id)
            return
        price, qty, disc = parse_yen(self.price.value), parse_yen(self.qty.value), parse_yen(self.discount.value or "0")
        cid = db.category_id(self.category.value)
        errors = []
        if price is None or price < 0:
            errors.append("定価は0以上の数字で入力してください。")
        if qty is None or qty < 1:
            errors.append("数量は1以上の数字で入力してください。")
        if disc is None or disc < 0 or (price is not None and disc > price):
            errors.append("値引きは0以上、定価以下で入力してください。")
        if not cid:
            errors.append(f"カテゴリ「{self.category.value}」はありません（{'、'.join(db.category_names())}）。")
        if errors:
            await _send(interaction, "\n".join(errors))
            return
        if self.item is None:
            db.add_item(self.entry_id, name, qty, price, disc, cid)
            msg = f"「{name}」を追加しました。"
        else:
            db.update_item(self.item["id"], name, qty, price, disc, cid)
            msg = f"「{name}」を修正しました。"
        await _edit(interaction, content=msg + "（続けて直すときは、もう一度「品目を修正」）", view=None)
        await refresh_message(self.bot, self.entry_id)


# ---- 削除の確認 ----

class DeleteConfirmView(discord.ui.View):
    def __init__(self, bot: "KakeiboBot", entry_id: int):
        super().__init__(timeout=120)
        self.bot = bot
        self.entry_id = entry_id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await _owner_ok(interaction)

    @discord.ui.button(label="削除する", style=discord.ButtonStyle.danger, emoji="🗑")
    async def yes(self, interaction: discord.Interaction, _):
        e = self.bot.db.entry(self.entry_id)
        if not e:
            await interaction.response.edit_message(content="既に削除されています。", embed=None, view=None)
            return
        self.bot.delete_entry_with_image(self.entry_id)
        await interaction.response.edit_message(content=f"🗑 #{self.entry_id} を削除しました。", embed=None, view=None)
        if e["channel_id"] and e["message_id"]:
            try:
                ch = self.bot.get_channel(e["channel_id"]) or await self.bot.fetch_channel(e["channel_id"])
                msg = await ch.fetch_message(e["message_id"])
                await msg.edit(content=f"🗑 #{self.entry_id} は削除されました。", embed=None, view=None)
            except discord.HTTPException:
                pass

    @discord.ui.button(label="やめる", style=discord.ButtonStyle.secondary)
    async def no(self, interaction: discord.Interaction, _):
        await interaction.response.edit_message(content="削除をやめました。", embed=None, view=None)

