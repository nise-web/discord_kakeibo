"""確認画面（Embed）とボタン・プルダウン・Modal。

確認メッセージに付くボタンは DynamicItem なので、Botを再起動しても押せる。
自分にだけ見える（ephemeral）確認画面のボタンは、短時間だけ有効な通常の View でよい。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from pathlib import Path
from typing import TYPE_CHECKING

import discord

from . import diffing
from .db import EditConflict, EditError, RefundError
from .fx import ExchangeRateError, merge_conversion_memo, resolve_amount_input
from .processing import check_totals
from .util import keep_if_untouched, parse_date, parse_yen, text_input_fit

if TYPE_CHECKING:
    from .bot import KakeiboBot

log = logging.getLogger(__name__)

SOURCE_LABEL = {"receipt": "レシート", "manual": "手入力", "online": "ネット",
                "subscription": "サブスク"}
REREAD_SOURCES = ("receipt", "online")
EMBED_TOTAL_LIMIT = 6000
EMBED_DESCRIPTION_LIMIT = 4096


def _trim(s: str, n: int) -> str:
    return s if len(s) <= n else s[: n - 1] + "…"


def webhook_view(view: discord.ui.View | None):
    """Webhook.send は view=None を受け付けないため、未指定を表す MISSING に変える。"""
    return view if view is not None else discord.utils.MISSING


def _fit(em: discord.Embed) -> discord.Embed:
    """説明文の4096字制限と Embed 全体の6000字制限を超えたら、説明文を削って収める。"""
    if em.description and len(em.description) > EMBED_DESCRIPTION_LIMIT:
        em.description = _trim(em.description, EMBED_DESCRIPTION_LIMIT)
    over = len(em) - EMBED_TOTAL_LIMIT
    if over > 0 and em.description:
        em.description = _trim(em.description, max(1, len(em.description) - over - 10))
    return em


def can_reread(e) -> bool:
    """再読み取りボタンを出せるか（画像のあるレシート・ネット注文の支出だけ）。"""
    if e is None or e["kind"] != "expense" or e["source"] not in REREAD_SOURCES:
        return False
    return bool(e["image_path"]) and Path(e["image_path"]).exists()


def _refund_lines(db, entry_id: int) -> list[str]:
    state = db.refund_state(entry_id)
    if not state or not state["refunds"]:
        return []
    lines = []
    for r in state["refunds"][:5]:
        st = "登録済み" if r["status"] == "confirmed" else "未確定"
        lines.append(f"・#{r['id']} {r['date']} −¥{-int(r['total']):,}（{st}）")
    if len(state["refunds"]) > 5:
        lines.append(f"…ほか {len(state['refunds']) - 5} 件")
    lines.append(f"返金済み ¥{state['confirmed_refunded']:,} ／ 返金できる残り ¥{state['remaining']:,}")
    return lines


def _add_duplicate_field(bot: "KakeiboBot", em: discord.Embed, duplicates: list[dict],
                         lead: str) -> None:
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
    em.add_field(name="⚠️ 重複の可能性", value=_trim(lead + "\n" + "\n".join(lines), 1024),
                 inline=False)


def entry_embed(bot: "KakeiboBot", entry_id: int, notes: list[str] | None = None) -> discord.Embed:
    db = bot.db
    e = db.entry(entry_id)
    items = db.items(entry_id)
    discounts = db.discounts(entry_id)
    confirmed = e["status"] == "confirmed"
    refund = e["kind"] == "refund"

    mark = "↩️ 返金 " if refund else ""
    title = f"{'✅ 登録済み' if confirmed else '📝 未確定'} {mark}#{e['id']}  {e['store'] or '（店名なし）'}"
    if refund:
        color = discord.Color.teal() if confirmed else discord.Color.orange()
    else:
        color = discord.Color.green() if confirmed else discord.Color.orange()
    em = discord.Embed(title=_trim(title, 256), color=color)

    pay = e["payment_name"]
    if not pay:
        hint = None
        if e["ai_raw"] and not refund:
            try:
                hint = json.loads(e["ai_raw"]).get("payment_text")
            except (ValueError, AttributeError):
                hint = None
        pay = f"未設定（レシート表記: {hint}）" if hint else "未設定"
    em.add_field(name="返金日" if refund else "日付", value=e["date"])
    em.add_field(name="支払方法", value=_trim(pay, 1024))
    em.add_field(name="入力元", value="返金" if refund else SOURCE_LABEL.get(e["source"], e["source"]))

    lines = []
    for n, it in enumerate(items, 1):
        qty = f" ×{it['quantity']}" if it["quantity"] != 1 else ""
        tax = "※" if it["tax_rate"] == 8 else ""
        if refund:
            price = f"**−¥{-it['paid']:,}**"
        else:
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

    if refund:
        orig = db.entry(e["refund_of"]) if e["refund_of"] else None
        src = (f"#{orig['id']} {orig['date']} {orig['store'] or '（店名なし）'} ¥{orig['total']:,}"
               if orig else f"#{e['refund_of']}（見つかりません）")
        em.add_field(name="返金額", value=f"**−¥{-e['total']:,}**", inline=False)
        em.add_field(name="返金元", value=_trim(src, 1024), inline=False)
        memo = db.refund_memo(e)
        if memo:
            em.add_field(name="メモ", value=_trim(memo, 1024), inline=False)
    else:
        disc_total = sum(it["discount"] for it in items)
        summary = f"**¥{e['total']:,}**"
        if disc_total:
            summary += f"（値引き計 ¥{disc_total:,}）"
        if e["points_used"]:
            summary += f"\nうちポイント利用 ¥{e['points_used']:,}"
        em.add_field(name="合計（税込）", value=summary, inline=False)
        rlines = _refund_lines(db, entry_id)
        if rlines:
            em.add_field(name="↩️ 返金", value=_trim("\n".join(rlines), 1024), inline=False)

    if not confirmed and e["source"] != "subscription" and not refund:
        duplicates = db.duplicate_candidates(entry_id, limit=3)
        if duplicates:
            _add_duplicate_field(
                bot, em, duplicates,
                "過去の登録と一致するものがあります。同じレシートなら破棄してください。")

    warns = list(notes or [])
    for w in check_totals(e["total"], items):
        if not any("合いません" in x for x in warns):
            warns.append(w)
    if warns:
        em.add_field(name="確認してください", value=_trim("\n".join(warns), 1024), inline=False)
    if not confirmed:
        if refund:
            em.set_footer(text=f"「登録」で返金日（{e['date']}）の月に計上します ／ 間違いなら「破棄」")
        elif e["source"] == "subscription":
            em.set_footer(text="請求されたら「登録」、請求がなければ「今回は請求なし」を押してください")
        else:
            em.set_footer(text="※は軽減税率8% ／ 内容を確認して「登録」を押してください")
    return _fit(em)


def pending_view(db, entry_id: int) -> discord.ui.View | None:
    """未確定の登録に付けるボタン。確定済み・削除済みなら None。"""
    e = db.entry(entry_id)
    if not e or e["status"] != "pending":
        return None
    if e["kind"] == "refund":
        return refund_view(entry_id)
    charge = db.subscription_charge_by_entry(entry_id)
    if charge and charge["status"] == "pending":
        return subscription_charge_view(charge["id"], charge["subscription_id"], charge["entry_id"])
    return entry_view(entry_id, reread=can_reread(e))


def show_view(db, entry_id: int) -> discord.ui.View | None:
    """/show に付けるボタン。未確定は確認画面と同じ、確定済みは［修正］。"""
    e = db.entry(entry_id)
    if not e:
        return None
    if e["status"] == "pending":
        return pending_view(db, entry_id)
    v = discord.ui.View(timeout=None)
    v.add_item(EditConfirmedButton(entry_id))
    return v


async def refresh_message(bot: "KakeiboBot", entry_id: int, notes: list[str] | None = None) -> None:
    """保存済みの確認メッセージを最新の内容に書き換える。"""
    e = bot.db.entry(entry_id)
    if not e or not e["channel_id"] or not e["message_id"]:
        return
    try:
        ch = bot.get_channel(e["channel_id"]) or await bot.fetch_channel(e["channel_id"])
        msg = await ch.fetch_message(e["message_id"])
        await msg.edit(embed=entry_embed(bot, entry_id, notes), view=pending_view(bot.db, entry_id))
    except discord.HTTPException as ex:
        log.warning("確認メッセージの更新に失敗 #%s: %s", entry_id, ex)


def entry_view(entry_id: int, reread: bool = False) -> discord.ui.View:
    v = discord.ui.View(timeout=None)
    v.add_item(ConfirmButton(entry_id))
    v.add_item(EditBasicButton(entry_id))
    v.add_item(EditItemsButton(entry_id))
    v.add_item(DiscardButton(entry_id))
    if reread:
        v.add_item(RereadButton(entry_id))  # 5個目（1行に5個まで入る）
    return v


def duplicate_entry_view(entry_id: int) -> discord.ui.View:
    v = discord.ui.View(timeout=None)
    v.add_item(ConfirmDuplicateButton(entry_id))
    v.add_item(EditBasicButton(entry_id))
    v.add_item(EditItemsButton(entry_id))
    v.add_item(DiscardButton(entry_id))
    return v


def refund_view(entry_id: int) -> discord.ui.View:
    v = discord.ui.View(timeout=None)
    v.add_item(RefundConfirmButton(entry_id))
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


async def _after_confirm(bot: "KakeiboBot", entry_id: int) -> None:
    try:
        await bot.after_confirm(entry_id)
    except Exception:
        log.exception("予算チェックの通知に失敗 #%s", entry_id)


async def _confirm_entry(interaction: discord.Interaction, entry_id: int,
                         mark_dup_ok: bool = False) -> None:
    bot: KakeiboBot = interaction.client  # type: ignore[assignment]
    e = await _load_pending(interaction, entry_id)
    if not e:
        return
    if e["kind"] == "refund":
        await _confirm_refund(interaction, entry_id)
        return
    if not bot.db.items(entry_id):
        await _send(interaction, "品目が1つもありません。")
        return
    # 「重複ではないので登録」を押したら、その時点の候補ごとに判断を記録する（/check で再表示しない）
    dup_ids = ([c["entry"]["id"] for c in bot.db.duplicate_candidates(entry_id, limit=20)]
               if mark_dup_ok else [])
    if not bot.db.confirm_entry(entry_id):
        await _edit(interaction, embed=entry_embed(bot, entry_id), view=None)
        return
    if dup_ids:
        bot.db.mark_not_duplicate(entry_id, dup_ids)
    await _edit(interaction, embed=entry_embed(bot, entry_id), view=None)
    await _after_confirm(bot, entry_id)


class ConfirmButton(_EntryButton, discord.ui.DynamicItem[discord.ui.Button], template=r"kb:confirm:(?P<id>\d+)"):
    action, label, style, emoji = "confirm", "登録", discord.ButtonStyle.success, "✅"

    async def callback(self, interaction: discord.Interaction):
        bot: KakeiboBot = interaction.client  # type: ignore[assignment]
        e = await _load_pending(interaction, self.entry_id)
        if not e:
            return
        if e["kind"] == "expense" and bot.db.duplicate_candidates(self.entry_id, limit=1):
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
        await _confirm_entry(interaction, self.entry_id, mark_dup_ok=True)


class EditBasicButton(_EntryButton, discord.ui.DynamicItem[discord.ui.Button], template=r"kb:basic:(?P<id>\d+)"):
    action, label, emoji = "basic", "基本情報を修正", "✏️"

    async def callback(self, interaction: discord.Interaction):
        e = await _load_pending(interaction, self.entry_id)
        if not e:
            return
        if e["kind"] == "refund":
            await _send(interaction, "返金は「破棄」して作り直してください。")
            return
        await interaction.response.send_modal(BasicModal(interaction.client, e, mode="pending"))


class EditItemsButton(_EntryButton, discord.ui.DynamicItem[discord.ui.Button], template=r"kb:items:(?P<id>\d+)"):
    action, label, emoji = "items", "品目を修正", "🧾"

    async def callback(self, interaction: discord.Interaction):
        e = await _load_pending(interaction, self.entry_id)
        if not e:
            return
        if e["kind"] == "refund":
            await _send(interaction, "返金の品目は直せません。「破棄」して作り直してください。")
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
        try:
            bot.delete_entry_with_image(self.entry_id)
        except RefundError as ex:
            await _send(interaction, f"❌ {ex}")
            return
        await _edit(interaction, content=f"🗑 #{self.entry_id} を破棄しました。", embed=None, view=None)


# ---- 返金の確認 ----

async def _confirm_refund(interaction: discord.Interaction, entry_id: int) -> None:
    bot: KakeiboBot = interaction.client  # type: ignore[assignment]
    try:
        ok = bot.db.confirm_refund(entry_id)
    except RefundError as ex:
        await _send(interaction, f"❌ {ex}")
        return
    if not ok:
        e = bot.db.entry(entry_id)
        if e is None:
            await _edit(interaction, content=f"#{entry_id} は見つかりません（削除済み）。", embed=None, view=None)
        else:
            await _edit(interaction, embed=entry_embed(bot, entry_id), view=None)
        return
    await _edit(interaction, embed=entry_embed(bot, entry_id), view=None)
    # 元の支出の確認メッセージにも返金を反映する（下がる方向の予算通知はしない）
    e = bot.db.entry(entry_id)
    if e and e["refund_of"]:
        await refresh_message(bot, e["refund_of"])


class RefundConfirmButton(_EntryButton, discord.ui.DynamicItem[discord.ui.Button],
                          template=r"kb:rfconfirm:(?P<id>\d+)"):
    action, label, style, emoji = "rfconfirm", "登録", discord.ButtonStyle.success, "✅"

    async def callback(self, interaction: discord.Interaction):
        e = await _load_pending(interaction, self.entry_id)
        if not e:
            return
        await _confirm_refund(interaction, self.entry_id)


# ---- 再読み取り ----

def reread_problem(bot: "KakeiboBot", entry_id: int) -> str | None:
    """再読み取りできない理由。できるなら None（AIを呼ぶ前のチェック）。"""
    e = bot.db.entry(entry_id)
    if e is None:
        return f"#{entry_id} は見つかりません（削除済み）。"
    if e["kind"] != "expense":
        return "返金の登録は再読み取りできません。"
    if e["source"] not in REREAD_SOURCES:
        return "再読み取りできるのは、画像のあるレシート・ネット注文だけです。"
    if not e["image_path"] or not Path(e["image_path"]).exists():
        return "元画像が見つからないため、再読み取りできません。"
    if bot.db.refunds_of(entry_id):
        return "返金が付いている支出は再読み取りで置き換えられません。"
    until = bot._quota_until()
    if until is not None:
        return f"⏸ 無料枠の回数制限中です。{until:%m/%d %H:%M} 以降にもう一度押してください（キューには入れません）。"
    if entry_id in getattr(bot, "_rereading_entries", set()):
        return "この登録は読み直し中です。少し待ってください。"
    return None


class RereadButton(_EntryButton, discord.ui.DynamicItem[discord.ui.Button], template=r"kb:reread:(?P<id>\d+)"):
    action, label, emoji = "reread", "再読み取り", "🔄"

    async def callback(self, interaction: discord.Interaction):
        bot: KakeiboBot = interaction.client  # type: ignore[assignment]
        problem = reread_problem(bot, self.entry_id)
        if problem:
            await _send(interaction, problem)
            return
        n = bot.ai_calls_today() + 1
        limit = "／目安20" if bot.cfg.ai_provider == "gemini" else ""
        e = bot.db.entry(self.entry_id)
        extra = "\n確定済みのため、置き換えると監査ログに残ります。" if e["status"] == "confirmed" else ""
        await interaction.response.send_message(
            f"🔄 #{self.entry_id} の元画像をAIで読み直します。AIを1回使います"
            f"（今日のAI使用 {n}回目{limit}）。読み直しますか？\n"
            f"読み直した結果は差分を見てから、置き換えるかどうか選べます。{extra}",
            view=RereadAskView(bot, self.entry_id), ephemeral=True)


class RereadAskView(discord.ui.View):
    """押し間違いで無料枠を使わないための確認（ephemeral、短時間だけ有効）。"""

    def __init__(self, bot: "KakeiboBot", entry_id: int):
        super().__init__(timeout=180)
        self.bot = bot
        self.entry_id = entry_id
        self.used = False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await _owner_ok(interaction)

    @discord.ui.button(label="読み直す", style=discord.ButtonStyle.primary, emoji="🔄")
    async def go(self, interaction: discord.Interaction, _):
        if self.used:
            await _send(interaction, "すでに読み直しを始めています。")
            return
        self.used = True
        self.stop()
        problem = reread_problem(self.bot, self.entry_id)
        if problem:
            await _edit(interaction, content=problem, embed=None, view=None)
            return
        await _edit(interaction, content="🔄 読み直しています…（AIを1回使います）", embed=None, view=None)
        from .ai import AIError
        try:
            proposal_id = await self.bot.reread_entry(self.entry_id)
        except AIError as ex:
            await interaction.edit_original_response(content=f"❌ {ex}")
            return
        except Exception:
            log.exception("再読み取りに失敗 #%s", self.entry_id)
            await interaction.edit_original_response(content="❌ 再読み取り中にエラーが起きました。何も変えていません。")
            return
        await interaction.edit_original_response(
            content=None, embed=reread_diff_embed(self.bot, proposal_id),
            view=reread_result_view(proposal_id, self.entry_id))

    @discord.ui.button(label="やめる", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, _):
        self.used = True
        self.stop()
        await _edit(interaction, content="読み直しをやめました（AIは使っていません）。", embed=None, view=None)


def _report_notice(db, dates: list[str]) -> str | None:
    months = sorted({d[:7] for d in dates if d})
    sent = [m for m in months if db.was_notified("monthly_report", m)]
    if sent:
        return f"📨 {'・'.join(sent)} の月報は送信済みです。送信済みの月報と数字が変わります。"
    return None


def reread_diff_embed(bot: "KakeiboBot", proposal_id: int) -> discord.Embed:
    preview = bot.db.reread_preview(proposal_id)
    if preview is None:
        return discord.Embed(title="読み直し結果が見つかりません", color=discord.Color.red())
    before, after, payload = preview
    eid = before["entry"]["id"]
    d = diffing.snapshot_diff(before, after)
    em = discord.Embed(title=_trim(f"🔄 読み直し結果 #{eid}（今 → 読み直し）", 256),
                       color=discord.Color.blurple())
    em.description = diffing.clip_lines(d["items"] or ["品目なし"], 3500)
    em.add_field(name="基本情報", value=_trim("\n".join(d["basic"]) or "変更なし", 1024), inline=False)
    em.add_field(name="検算", value=diffing.totals_check(after), inline=False)
    notes = [
        "⚠️ 置き換えると、手で直した内容も含めて品目・値引き・日付・店名・合計が読み直した内容に変わります。",
        "支払方法は今の値を残し（未設定のときだけ読み取り値で埋める）、品名が一致する品目は今のカテゴリを引き継ぎます。",
    ]
    if before["entry"]["status"] == "confirmed":
        notes.append("確定済みのため、置き換えると監査ログに残ります（/history）。")
        notice = _report_notice(bot.db, [before["entry"]["date"], after["entry"]["date"]])
        if notice:
            notes.append(notice)
    em.add_field(name="注意", value=_trim("\n".join(notes), 1024), inline=False)
    warns = list(payload.get("notes") or [])
    if warns:
        em.add_field(name="読み取りのメモ", value=_trim("\n".join(warns), 1024), inline=False)
    em.set_footer(text=f"提案 #{proposal_id}（24時間有効。AIは呼び直しません）")
    return _fit(em)


def reread_result_view(proposal_id: int, entry_id: int) -> discord.ui.View:
    v = discord.ui.View(timeout=None)
    v.add_item(RereadApplyButton(proposal_id, entry_id))
    v.add_item(RereadCancelButton(proposal_id, entry_id))
    return v


def _opt_int(text: str | None) -> int | None:
    return int(text) if text else None


def proposal_template(action: str) -> str:
    """提案ボタンの custom_id。新形式 kb:<action>:<提案ID>:<entry ID>、旧形式 kb:<action>:<提案ID> も受け付ける。"""
    return rf"kb:{action}:(?P<id>\d+)(?::(?P<entry>\d+))?"


class _ProposalButton:
    action = ""
    label = ""
    style = discord.ButtonStyle.secondary
    emoji: str | None = None

    def __init__(self, proposal_id: int, entry_id: int | None = None):
        self.proposal_id = proposal_id
        self.entry_id = entry_id  # None は旧形式のボタン（照合しない）
        custom_id = f"kb:{self.action}:{proposal_id}"
        if entry_id is not None:
            custom_id += f":{entry_id}"
        super().__init__(discord.ui.Button(
            label=self.label, style=self.style, emoji=self.emoji, custom_id=custom_id))

    @classmethod
    async def from_custom_id(cls, interaction, item, match: re.Match[str]):
        return cls(int(match["id"]), _opt_int(match["entry"]))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await _owner_ok(interaction)


class RereadApplyButton(_ProposalButton, discord.ui.DynamicItem[discord.ui.Button],
                        template=proposal_template("rrapply")):
    action, label, style, emoji = "rrapply", "この内容に置き換える", discord.ButtonStyle.success, "✅"

    async def callback(self, interaction: discord.Interaction):
        bot: KakeiboBot = interaction.client  # type: ignore[assignment]
        try:
            res = bot.db.apply_reread(self.proposal_id, entry_id=self.entry_id)
        except EditConflict as ex:
            await _edit(interaction, content=f"⚠️ {ex}（何も変えていません）", embed=None, view=None)
            return
        eid = res["entry_id"]
        confirmed = res["status"] == "confirmed"
        text = f"✅ #{eid} を読み直した内容に置き換えました。"
        if confirmed:
            text += f"監査ログに記録しました（`/history {eid}`）。"
        await _edit(interaction, content=text, embed=entry_embed(bot, eid), view=None)
        await refresh_message(bot, eid)
        if confirmed:
            await _after_confirm(bot, eid)


class RereadCancelButton(_ProposalButton, discord.ui.DynamicItem[discord.ui.Button],
                         template=proposal_template("rrcancel")):
    action, label, emoji = "rrcancel", "やめる", "✖️"

    async def callback(self, interaction: discord.Interaction):
        bot: KakeiboBot = interaction.client  # type: ignore[assignment]
        bot.db.discard_reread(self.proposal_id, entry_id=self.entry_id)
        await _edit(interaction, content="置き換えをやめました。登録は変わっていません。", embed=None, view=None)


# ---- 確定済みの修正（差分確認＋監査ログ） ----

def edit_diff_embed(bot: "KakeiboBot", before: dict, after: dict) -> discord.Embed:
    eid = before["entry"]["id"]
    d = diffing.snapshot_diff(before, after, include_equal=False)
    em = discord.Embed(title=f"✏️ 変更内容の確認 #{eid}", color=discord.Color.gold())
    lines = []
    if d["basic"]:
        lines += ["**基本情報**", *d["basic"]]
    if d["items"]:
        lines += ["**品目**", *d["items"]]
    em.description = diffing.clip_lines(lines or ["変更点はありません"], 3500)
    em.add_field(name="変更後の検算", value=diffing.totals_check(after), inline=False)
    notes = ["確定済みのまま直します。適用すると変更前後を監査ログに残します（/history）。"]
    notice = _report_notice(bot.db, [before["entry"]["date"], after["entry"]["date"]])
    if notice:
        notes.append(notice)
    em.add_field(name="注意", value="\n".join(notes), inline=False)
    return _fit(em)


async def _preview_and_ask(interaction: discord.Interaction, bot: "KakeiboBot", entry_id: int,
                           op: dict, fingerprint: str | None) -> None:
    try:
        before, after = bot.db.preview_edit(entry_id, op, fingerprint)
    except EditError as ex:
        await _send(interaction, f"❌ {ex}")
        return
    await interaction.response.send_message(
        embed=edit_diff_embed(bot, before, after),
        view=AuditConfirmView(bot, entry_id, op, fingerprint), ephemeral=True)


class AuditConfirmView(discord.ui.View):
    """差分を見てから確定済みへの変更を適用する（ephemeral なので非永続）。"""

    def __init__(self, bot: "KakeiboBot", entry_id: int, op: dict, fingerprint: str | None):
        super().__init__(timeout=600)
        self.bot = bot
        self.entry_id = entry_id
        self.op = op
        self.fingerprint = fingerprint

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await _owner_ok(interaction)

    @discord.ui.button(label="この内容で修正", style=discord.ButtonStyle.success, emoji="✅")
    async def apply(self, interaction: discord.Interaction, _):
        self.stop()
        try:
            self.bot.db.edit_confirmed_entry(self.entry_id, self.op, self.fingerprint)
        except EditError as ex:
            await _edit(interaction, content=f"❌ {ex}（何も変えていません）", embed=None, view=None)
            return
        await _edit(interaction, content=f"✅ #{self.entry_id} を修正しました。監査ログに記録しました（`/history {self.entry_id}`）。",
                    embed=entry_embed(self.bot, self.entry_id), view=None)
        await refresh_message(self.bot, self.entry_id)
        e = self.bot.db.entry(self.entry_id)
        if e and e["kind"] == "expense":
            await _after_confirm(self.bot, self.entry_id)
        elif e and e["refund_of"]:
            await refresh_message(self.bot, e["refund_of"])

    @discord.ui.button(label="やめる", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, _):
        self.stop()
        await _edit(interaction, content="修正をやめました。", embed=None, view=None)


def edit_panel(bot: "KakeiboBot", entry_id: int):
    """/edit と［修正］ボタンで出す画面 (content, embed, view)。"""
    e = bot.db.entry(entry_id)
    if not e:
        return f"#{entry_id} は見つかりません。", None, None
    em = entry_embed(bot, entry_id)
    if e["status"] == "pending":
        return ("未確定の登録です。下のボタン（確認画面と同じ）で直してください。", em,
                pending_view(bot.db, entry_id))
    if e["kind"] == "refund":
        text = "確定済みの返金です。返金日と金額だけ直せます（差分を確認してから適用）。"
    elif e["source"] == "subscription":
        text = "サブスク由来の登録です。店名・支払方法・カテゴリだけ直せます（金額・日付は変更不可）。"
    else:
        text = "確定済みのまま直します。送信すると差分が出るので、確認してから適用してください。"
    return text, em, ConfirmedEditView(bot, entry_id)


class EditConfirmedButton(_EntryButton, discord.ui.DynamicItem[discord.ui.Button],
                          template=r"kb:edit:(?P<id>\d+)"):
    action, label, emoji = "edit", "修正", "✏️"

    async def callback(self, interaction: discord.Interaction):
        bot: KakeiboBot = interaction.client  # type: ignore[assignment]
        content, em, view = edit_panel(bot, self.entry_id)
        kwargs = {"embed": em} if em else {}
        if view is not None:
            kwargs["view"] = view
        await interaction.response.send_message(content, ephemeral=True, **kwargs)


class ConfirmedEditView(discord.ui.View):
    """確定済みの修正の入口（ephemeral）。"""

    def __init__(self, bot: "KakeiboBot", entry_id: int):
        super().__init__(timeout=900)
        self.bot = bot
        self.entry_id = entry_id
        e = bot.db.entry(entry_id)
        if e["kind"] == "refund":
            self._button("返金を修正", "↩️", self.on_refund_edit)
            return
        sub = e["source"] == "subscription"
        self._button("店名・支払方法を修正" if sub else "基本情報を修正", "✏️", self.on_basic)
        self._button("カテゴリを修正" if sub else "品目を修正", "🧾", self.on_items)
        self._button("返金・返品", "↩️", self.on_refund)
        if can_reread(e) and not bot.db.refunds_of(entry_id):
            self.add_item(RereadButton(entry_id))

    def _button(self, label: str, emoji: str, cb) -> None:
        b = discord.ui.Button(label=label, emoji=emoji, style=discord.ButtonStyle.secondary)
        b.callback = cb
        self.add_item(b)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await _owner_ok(interaction)

    def _load(self):
        e = self.bot.db.entry(self.entry_id)
        if e is None or e["status"] != "confirmed":
            return None
        return e

    async def on_basic(self, interaction: discord.Interaction):
        e = self._load()
        if not e:
            await _send(interaction, "この登録は確定済みではなくなりました（削除・変更）。")
            return
        await interaction.response.send_modal(BasicModal(
            self.bot, e, mode="confirmed", fingerprint=self.bot.db.entry_fingerprint(self.entry_id)))

    async def on_items(self, interaction: discord.Interaction):
        if not self._load():
            await _send(interaction, "この登録は確定済みではなくなりました（削除・変更）。")
            return
        await interaction.response.send_message(
            "直す品目を選んでください（品名を空にして送信すると削除。最後の1品は削除できません）",
            view=ItemPickerView(self.bot, self.entry_id, mode="confirmed"), ephemeral=True)

    async def on_refund(self, interaction: discord.Interaction):
        e = self._load()
        if not e:
            await _send(interaction, "この登録は確定済みではなくなりました（削除・変更）。")
            return
        state = self.bot.db.refund_state(self.entry_id)
        if not state or state["remaining"] <= 0:
            await _send(interaction, "すでに全額返金済みです（未確定の返金も含む）。")
            return
        await interaction.response.send_modal(RefundModal(self.bot, self.entry_id, state["remaining"]))

    async def on_refund_edit(self, interaction: discord.Interaction):
        e = self._load()
        if not e:
            await _send(interaction, "この返金は確定済みではなくなりました（削除・変更）。")
            return
        await interaction.response.send_modal(RefundEditModal(
            self.bot, e, self.bot.db.entry_fingerprint(self.entry_id)))


# ---- サブスク請求の確認 ----

SUB_DUPLICATE_LEAD = ("同じ支払いをレシート・領収画面で登録済みかもしれません（二重計上になります）。"
                      "そちらを残すなら「今回は請求なし」、別の支払いなら「重複ではないので登録」を押してください。")


def subscription_charge_embed(bot: "KakeiboBot", charge_id: int,
                              duplicates: list[dict] | None = None) -> discord.Embed:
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
    if duplicates:
        _add_duplicate_field(bot, em, duplicates, SUB_DUPLICATE_LEAD)
    return _fit(em)


def subscription_charge_view(charge_id: int, subscription_id: int, entry_id: int,
                             duplicate: bool = False) -> discord.ui.View:
    """サブスク請求の確認ボタン。custom_id に契約IDと entry ID も入れて、押したときに照合する。"""
    v = discord.ui.View(timeout=None)
    first = SubConfirmDupButton if duplicate else SubConfirmButton
    v.add_item(first(charge_id, subscription_id, entry_id))
    v.add_item(SubEditConfirmButton(charge_id, subscription_id, entry_id))
    v.add_item(SubSkipButton(charge_id, subscription_id, entry_id))
    v.add_item(SubCancelButton(charge_id, subscription_id, entry_id))
    return v


async def strip_message_view(bot: "KakeiboBot", channel_id: int, message_id: int, content: str) -> bool:
    """投稿済みメッセージのボタンを外して一言に置き換える。失敗してもログだけ残して False。"""
    try:
        ch = bot.get_channel(channel_id) or await bot.fetch_channel(channel_id)
        msg = await ch.fetch_message(message_id)
        await msg.edit(content=content, embed=None, view=None)
        return True
    except Exception as ex:  # 通信失敗・権限・削除済みなど。呼び出し側の処理は成功扱いにする
        log.warning("メッセージのボタンを外せませんでした (%s/%s): %s", channel_id, message_id, ex)
        return False


async def _load_pending_charge(interaction: discord.Interaction, button: "_SubButton"):
    """押されたボタンの請求を読む。ID が合わない（削除後の再利用）なら削除済みとして表示を直す。"""
    bot: KakeiboBot = interaction.client  # type: ignore[assignment]
    charge = bot.db.subscription_charge_checked(
        button.charge_id, button.subscription_id, button.entry_id)
    if not charge:
        await _edit(interaction, content="このサブスク請求は見つかりません（削除済み）。",
                    embed=None, view=None)
        return None
    if charge["status"] != "pending":
        await _edit(interaction, embed=subscription_charge_embed(bot, button.charge_id), view=None)
        return None
    return charge


def sub_template(action: str) -> str:
    """請求ボタンの custom_id。新形式 kb:<action>:<請求ID>:<契約ID>:<entry ID>、
    旧形式 kb:<action>:<請求ID>（デプロイ前の投稿。照合なし）も受け付ける。"""
    return rf"kb:{action}:(?P<id>\d+)(?::(?P<sub>\d+):(?P<entry>\d+))?"


class _SubButton:
    action = ""
    label = ""
    style = discord.ButtonStyle.secondary
    emoji: str | None = None

    def __init__(self, charge_id: int, subscription_id: int | None = None,
                 entry_id: int | None = None):
        self.charge_id = charge_id
        # どちらも None は旧形式のボタン（照合しない）
        if subscription_id is None or entry_id is None:
            subscription_id = entry_id = None
        self.subscription_id = subscription_id
        self.entry_id = entry_id
        custom_id = f"kb:{self.action}:{charge_id}"
        if subscription_id is not None:
            custom_id += f":{subscription_id}:{entry_id}"
        super().__init__(discord.ui.Button(
            label=self.label, style=self.style, emoji=self.emoji, custom_id=custom_id))

    @classmethod
    async def from_custom_id(cls, interaction, item, match: re.Match[str]):
        return cls(int(match["id"]), _opt_int(match["sub"]), _opt_int(match["entry"]))

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await _owner_ok(interaction)


async def _confirm_charge_button(interaction: discord.Interaction, button: "_SubButton",
                                 mark_dup_ok: bool) -> None:
    bot: KakeiboBot = interaction.client  # type: ignore[assignment]
    charge = await _load_pending_charge(interaction, button)
    if not charge:
        return
    cands = bot.db.subscription_duplicate_candidates(button.charge_id, limit=20)
    if cands and not mark_dup_ok:
        # 通常の「登録」と同じく、重複候補があれば確定を止めて確認してもらう
        await _edit(interaction,
                    embed=subscription_charge_embed(bot, button.charge_id, duplicates=cands[:3]),
                    view=subscription_charge_view(button.charge_id, charge["subscription_id"],
                                                  charge["entry_id"], duplicate=True))
        return
    if not bot.db.confirm_subscription_charge(
            button.charge_id, subscription_id=charge["subscription_id"], entry_id=charge["entry_id"]):
        await _edit(interaction, embed=subscription_charge_embed(bot, button.charge_id), view=None)
        return
    if cands:
        bot.db.mark_not_duplicate(charge["entry_id"], [c["entry"]["id"] for c in cands])
    await _edit(interaction, embed=subscription_charge_embed(bot, button.charge_id), view=None)
    try:
        await bot.after_confirm(charge["entry_id"])
    except Exception:
        log.exception("予算チェックの通知に失敗（サブスク請求 #%s）", button.charge_id)


class SubConfirmButton(_SubButton, discord.ui.DynamicItem[discord.ui.Button],
                       template=sub_template("subconfirm")):
    action, label, style, emoji = "subconfirm", "登録", discord.ButtonStyle.success, "✅"

    async def callback(self, interaction: discord.Interaction):
        await _confirm_charge_button(interaction, self, mark_dup_ok=False)


class SubConfirmDupButton(_SubButton, discord.ui.DynamicItem[discord.ui.Button],
                          template=sub_template("subconfirmdup")):
    action, label, style, emoji = (
        "subconfirmdup", "重複ではないので登録", discord.ButtonStyle.success, "✅")

    async def callback(self, interaction: discord.Interaction):
        await _confirm_charge_button(interaction, self, mark_dup_ok=True)


class SubEditConfirmButton(_SubButton, discord.ui.DynamicItem[discord.ui.Button],
                           template=sub_template("subedit")):
    action, label, emoji = "subedit", "金額を修正して登録", "✏️"

    async def callback(self, interaction: discord.Interaction):
        charge = await _load_pending_charge(interaction, self)
        if charge:
            await interaction.response.send_modal(
                SubscriptionChargeModal(interaction.client, charge))


class SubSkipButton(_SubButton, discord.ui.DynamicItem[discord.ui.Button],
                    template=sub_template("subskip")):
    action, label, emoji = "subskip", "今回は請求なし", "⏭️"

    async def callback(self, interaction: discord.Interaction):
        bot: KakeiboBot = interaction.client  # type: ignore[assignment]
        charge = await _load_pending_charge(interaction, self)
        if not charge:
            return
        bot.db.skip_subscription_charge(self.charge_id, subscription_id=charge["subscription_id"],
                                        entry_id=charge["entry_id"])
        await _edit(interaction, embed=subscription_charge_embed(bot, self.charge_id), view=None)


class SubCancelButton(_SubButton, discord.ui.DynamicItem[discord.ui.Button],
                      template=sub_template("subcancel")):
    action, label, style, emoji = "subcancel", "解約した", discord.ButtonStyle.danger, "🛑"

    async def callback(self, interaction: discord.Interaction):
        bot: KakeiboBot = interaction.client  # type: ignore[assignment]
        charge = await _load_pending_charge(interaction, self)
        if not charge:
            return
        bot.db.skip_subscription_charge(self.charge_id, cancel_subscription=True,
                                        subscription_id=charge["subscription_id"],
                                        entry_id=charge["entry_id"])
        await _edit(interaction, embed=subscription_charge_embed(bot, self.charge_id), view=None)


async def _finish_charge_edit(bot: "KakeiboBot", reply, charge_id: int, subscription_id: int,
                              entry_id: int, yen: int, note: str | None, billing_date,
                              apply_future: bool, channel_message, dup_ids: list[int]) -> None:
    """「金額を修正して登録」の確定処理（重複確認の後からも呼ぶ）。reply は自分にだけ見える返信。"""
    db = bot.db
    try:
        ok = db.confirm_subscription_charge(
            charge_id, amount=yen, billing_date=billing_date, apply_future_amount=apply_future,
            subscription_id=subscription_id, entry_id=entry_id)
    except ValueError as ex:
        await reply(str(ex))
        return
    except Exception:
        log.exception("サブスク請求の修正登録に失敗 #%s", charge_id)
        await reply("登録できませんでした。同じ請求日の履歴が既にある可能性があります。")
        return
    if not ok:
        await reply("この請求は既に処理済みです。")
        return
    if dup_ids:
        db.mark_not_duplicate(entry_id, dup_ids)
    if apply_future and note:
        sub = db.subscription(subscription_id)
        if sub:
            db.update_subscription(sub["id"], memo=merge_conversion_memo(sub["memo"], note))
    if channel_message is not None:
        try:
            await channel_message.edit(embed=subscription_charge_embed(bot, charge_id), view=None)
        except discord.HTTPException as ex:
            log.warning("サブスク請求の確認メッセージの更新に失敗 #%s: %s", charge_id, ex)
    else:
        await refresh_message(bot, entry_id)
    await reply("登録しました。" + (f"\n{note}" if note else ""))
    try:
        await bot.after_confirm(entry_id)
    except Exception:
        log.exception("予算チェックの通知に失敗（サブスク請求 #%s）", charge_id)


class SubDuplicateAskView(discord.ui.View):
    """「金額を修正して登録」で重複候補があったときの確認（ephemeral なので非永続）。"""

    def __init__(self, bot: "KakeiboBot", params: dict, dup_ids: list[int]):
        super().__init__(timeout=600)
        self.bot = bot
        self.params = params
        self.dup_ids = dup_ids
        self.used = False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await _owner_ok(interaction)

    @discord.ui.button(label="重複ではないので登録", style=discord.ButtonStyle.success, emoji="✅")
    async def go(self, interaction: discord.Interaction, _):
        if self.used:
            await _send(interaction, "すでに処理しました。")
            return
        self.used = True
        self.stop()
        await _edit(interaction, content="登録しています…", embed=None, view=None)

        async def reply(text: str) -> None:
            try:
                await interaction.edit_original_response(content=text)
            except discord.HTTPException as ex:
                log.warning("応答できませんでした（%s）: %s", ex, text)

        await _finish_charge_edit(self.bot, reply, dup_ids=self.dup_ids, **self.params)

    @discord.ui.button(label="やめる", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, _):
        self.used = True
        self.stop()
        await _edit(interaction, content="登録をやめました。請求は確認待ちのままです。", embed=None, view=None)


class SubscriptionChargeModal(discord.ui.Modal, title="サブスク請求を修正して登録"):
    def __init__(self, bot: "KakeiboBot", charge):
        super().__init__(timeout=900)
        self.bot = bot
        self.charge = charge
        self.charge_id = charge["id"]
        self.subscription_id = charge["subscription_id"]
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
        if d:
            try:
                self.bot.db.check_charge_date(self.charge, d)
            except ValueError as ex:
                errors.append(str(ex))
        if errors:
            await interaction.followup.send("\n".join(errors), ephemeral=True)
            return
        assert resolved is not None

        async def reply(text: str) -> None:
            await interaction.followup.send(text, ephemeral=True)

        params = {"charge_id": self.charge_id, "subscription_id": self.subscription_id,
                  "entry_id": self.entry_id, "yen": resolved.yen, "note": resolved.note,
                  "billing_date": d, "apply_future": apply_future,
                  "channel_message": interaction.message}
        if self.bot.db.subscription_charge_checked(
                self.charge_id, self.subscription_id, self.entry_id) is None:
            await reply("このサブスク請求は見つかりません（削除済み）。")
            return
        cands = self.bot.db.subscription_duplicate_candidates(
            self.charge_id, amount=resolved.yen, billing_date=d, limit=20)
        if cands:
            # 確定を止め、重複ではないと確かめてから登録する（通常の「登録」と同じ流れ）
            em = discord.Embed(title=_trim(f"⚠️ 重複の可能性　{self.charge['subscription_name']}", 256),
                               description=f"請求日: {d.isoformat()}\n金額: **¥{resolved.yen:,}**",
                               color=discord.Color.orange())
            _add_duplicate_field(self.bot, em, cands[:3], SUB_DUPLICATE_LEAD)
            await interaction.followup.send(
                embed=_fit(em), view=SubDuplicateAskView(self.bot, params, [c["entry"]["id"] for c in cands]),
                ephemeral=True)
            return
        await _finish_charge_edit(self.bot, reply, dup_ids=[], **params)


DYNAMIC_ITEMS = (ConfirmButton, ConfirmDuplicateButton, EditBasicButton, EditItemsButton,
                 DiscardButton, SubConfirmButton, SubConfirmDupButton, SubEditConfirmButton,
                 SubSkipButton, SubCancelButton, RefundConfirmButton, RereadButton,
                 RereadApplyButton, RereadCancelButton, EditConfirmedButton)


# ---- 基本情報の Modal ----

async def _changed_since_open(interaction: discord.Interaction, bot: "KakeiboBot", entry_id: int,
                              fingerprint: str | None):
    """未確定用の Modal の送信時に、開いたときから状態・内容が変わっていないか確かめる（F5 対策）。

    削除・確定・内容の変化（開いた時点の指紋と比較）があれば、書き込まずに知らせて None を返す。
    """
    try:
        return bot.db.check_pending_unchanged(entry_id, fingerprint)
    except EditConflict as ex:
        await _send(interaction, str(ex))
        return None


class BasicModal(discord.ui.Modal, title="基本情報を修正"):
    def __init__(self, bot: "KakeiboBot", e, mode: str = "pending", fingerprint: str | None = None):
        super().__init__(timeout=900)
        self.bot = bot
        self.entry_id = e["id"]
        self.mode = mode
        # 未確定でも開いた時点の指紋を持ち、送信時に内容が変わっていたら書き込まない
        if fingerprint is None and mode == "pending":
            fingerprint = bot.db.entry_fingerprint(e["id"])
        self.fingerprint = fingerprint
        self.opened = {k: e[k] for k in ("date", "total", "points_used")}
        self.subscription = mode == "confirmed" and e["source"] == "subscription"
        if mode == "confirmed":
            self.title = "店名・支払方法を修正（確定済み）" if self.subscription else "基本情報を修正（確定済み）"
        # 長い既存値でも Modal が開けるよう max_length を合わせる（util.text_input_fit）
        self.store_original = e["store"] or ""
        store_default, store_max = text_input_fit(self.store_original, 100)
        self.store = discord.ui.TextInput(label="店名", default=store_default, required=False,
                                          max_length=store_max)
        self.date = discord.ui.TextInput(label="日付（YYYY-MM-DD）", default=e["date"], max_length=20)
        self.total = discord.ui.TextInput(label="合計（税込・ポイント利用前）", default=str(e["total"]), max_length=12)
        pay_default, pay_max = text_input_fit(e["payment_name"], 50)
        self.payment = discord.ui.TextInput(
            label="支払方法", default=pay_default, required=False, max_length=pay_max,
            placeholder="登録済みの名前: " + "、".join(r["name"] for r in bot.db.payment_methods())[:80])
        self.points = discord.ui.TextInput(label="ポイント利用額", default=str(e["points_used"]), max_length=12)
        inputs = (self.store, self.payment) if self.subscription else \
            (self.store, self.date, self.total, self.payment, self.points)
        for x in inputs:
            self.add_item(x)

    async def on_submit(self, interaction: discord.Interaction):
        db = self.bot.db
        errors = []
        if self.subscription:
            d = None
            total, points = int(self.opened["total"]), int(self.opened["points_used"])
        else:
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
        date_text = self.opened["date"] if self.subscription else d.isoformat()
        store = keep_if_untouched(self.store.value, self.store.default or "", self.store_original).strip()
        if self.mode == "confirmed":
            op = {"op": "basic", "store": store, "date": date_text,
                  "total": total, "points_used": points, "payment_method_id": pid}
            await _preview_and_ask(interaction, self.bot, self.entry_id, op, self.fingerprint)
            return
        if not await _changed_since_open(interaction, self.bot, self.entry_id, self.fingerprint):
            return
        db.update_entry(self.entry_id, store=store, date=date_text,
                        total=total, points_used=points, payment_method_id=pid)
        if interaction.message:
            await _edit(interaction, embed=entry_embed(self.bot, self.entry_id),
                        view=pending_view(db, self.entry_id))
        else:
            await _send(interaction, "修正しました。")
            await refresh_message(self.bot, self.entry_id)


# ---- 品目の選択と Modal ----

class ItemPickerView(discord.ui.View):
    def __init__(self, bot: "KakeiboBot", entry_id: int, mode: str = "pending"):
        super().__init__(timeout=600)
        self.bot = bot
        self.entry_id = entry_id
        self.mode = mode
        e = bot.db.entry(entry_id)
        self.subscription = bool(e) and e["source"] == "subscription"
        items = bot.db.items(entry_id)
        options = [] if self.subscription else [discord.SelectOption(label="＋ 品目を追加", value="new")]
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
            if self.mode == "pending":
                if not await _load_pending(interaction, self.entry_id):
                    return
            else:
                e = self.bot.db.entry(self.entry_id)
                if not e or e["status"] != "confirmed":
                    await _send(interaction, "この登録は確定済みではなくなりました（削除・変更）。")
                    return
            v = sel.values[0]
            item = None if v == "new" else self.bot.db.q1("SELECT i.*, c.name AS category FROM items i "
                                                          "LEFT JOIN categories c ON c.id=i.category_id "
                                                          "WHERE i.id=? AND i.entry_id=?",
                                                          (int(v), self.entry_id))
            if v != "new" and item is None:
                await _send(interaction, "この品目は削除されています。開き直してください。")
                return
            fp = self.bot.db.entry_fingerprint(self.entry_id)  # 未確定でも送信時の比較に使う
            await interaction.response.send_modal(ItemModal(
                self.bot, self.entry_id, item, mode=self.mode, fingerprint=fp,
                category_only=self.mode == "confirmed" and self.subscription))
        return cb


class ItemModal(discord.ui.Modal):
    def __init__(self, bot: "KakeiboBot", entry_id: int, item, mode: str = "pending",
                 fingerprint: str | None = None, category_only: bool = False):
        title = "品目を追加" if item is None else ("カテゴリを修正" if category_only else "品目を修正")
        if mode == "confirmed":
            title += "（確定済み）"
        super().__init__(title=title, timeout=900)
        self.bot = bot
        self.entry_id = entry_id
        self.item = item
        self.mode = mode
        # 未確定でも開いた時点の指紋を持ち、送信時に内容が変わっていたら書き込まない
        if fingerprint is None and mode == "pending":
            fingerprint = bot.db.entry_fingerprint(entry_id)
        self.fingerprint = fingerprint
        self.category_only = category_only
        cats = bot.db.category_names()
        # 既存の品目は空にして送ると削除なので任意入力、追加のときは必須
        # 長い既存の品名でも Modal が開けるよう max_length を合わせる（util.text_input_fit）
        self.name_original = item["name"] if item else ""
        name_default, name_max = text_input_fit(self.name_original, 100)
        self.name = discord.ui.TextInput(label="品名（空にすると削除）" if item else "品名",
                                         default=name_default,
                                         required=item is None, max_length=name_max)
        self.price = discord.ui.TextInput(label="定価（税込・数量込み）", default=str(item["list_price"]) if item else "",
                                          max_length=12)
        self.qty = discord.ui.TextInput(label="数量", default=str(item["quantity"]) if item else "1", max_length=6)
        self.discount = discord.ui.TextInput(label="値引き（税込）", default=str(item["discount"]) if item else "0",
                                             max_length=12)
        self.category = discord.ui.TextInput(
            label="カテゴリ", default=(item["category"] or "") if item else "その他", max_length=30,
            placeholder=_trim("、".join(cats), 100))
        inputs = (self.category,) if category_only else \
            (self.name, self.price, self.qty, self.discount, self.category)
        for x in inputs:
            self.add_item(x)

    async def on_submit(self, interaction: discord.Interaction):
        db = self.bot.db
        cid = db.category_id(self.category.value)
        if self.category_only:
            if not cid:
                await _send(interaction, f"カテゴリ「{self.category.value}」はありません（{'、'.join(db.category_names())}）。")
                return
            it = self.item
            op = {"op": "item_update", "item_id": it["id"], "name": it["name"], "quantity": it["quantity"],
                  "list_price": it["list_price"], "discount": it["discount"], "category_id": cid}
            await _preview_and_ask(interaction, self.bot, self.entry_id, op, self.fingerprint)
            return
        name = keep_if_untouched(self.name.value, self.name.default or "", self.name_original).strip()
        if self.item is not None and not name:
            if self.mode == "confirmed":
                await _preview_and_ask(interaction, self.bot, self.entry_id,
                                       {"op": "item_delete", "item_id": self.item["id"]}, self.fingerprint)
                return
            if not await _changed_since_open(interaction, self.bot, self.entry_id, self.fingerprint):
                return
            db.delete_item(self.item["id"])
            await _edit(interaction, content=f"「{self.item['name']}」を削除しました。", view=None)
            await refresh_message(self.bot, self.entry_id)
            return
        price, qty, disc = parse_yen(self.price.value), parse_yen(self.qty.value), parse_yen(self.discount.value or "0")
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
        if self.mode == "confirmed":
            if self.item is None:
                op = {"op": "item_add", "name": name, "quantity": qty, "list_price": price,
                      "discount": disc, "category_id": cid}
            else:
                op = {"op": "item_update", "item_id": self.item["id"], "name": name, "quantity": qty,
                      "list_price": price, "discount": disc, "category_id": cid}
            await _preview_and_ask(interaction, self.bot, self.entry_id, op, self.fingerprint)
            return
        if not await _changed_since_open(interaction, self.bot, self.entry_id, self.fingerprint):
            return
        if self.item is None:
            db.add_item(self.entry_id, name, qty, price, disc, cid)
            msg = f"「{name}」を追加しました。"
        else:
            if db.q1("SELECT 1 FROM items WHERE id=? AND entry_id=?", (self.item["id"], self.entry_id)) is None:
                await _send(interaction, "この品目は開いている間に削除されたため、書き込みませんでした。")
                return
            db.update_item(self.item["id"], name, qty, price, disc, cid)
            msg = f"「{name}」を修正しました。"
        await _edit(interaction, content=msg + "（続けて直すときは、もう一度「品目を修正」）", view=None)
        await refresh_message(self.bot, self.entry_id)


# ---- 返金の Modal ----

async def post_refund(interaction: discord.Interaction, bot: "KakeiboBot", refund_id: int,
                      followup: bool = False) -> None:
    """未確定の返金の確認画面をチャンネルに出し、メッセージIDを保存する。"""
    em = entry_embed(bot, refund_id)
    view = refund_view(refund_id)
    text = "↩️ 返金を作りました（未確定）。内容を確認して「登録」を押してください。"
    if followup:
        msg = await interaction.followup.send(text, embed=em, view=webhook_view(view), wait=True)
    else:
        await interaction.response.send_message(text, embed=em, view=view)
        msg = await interaction.original_response()
    bot.db.update_entry(refund_id, channel_id=msg.channel.id, message_id=msg.id)


class RefundModal(discord.ui.Modal, title="返金・返品を登録"):
    def __init__(self, bot: "KakeiboBot", entry_id: int, remaining: int):
        super().__init__(timeout=900)
        self.bot = bot
        self.entry_id = entry_id
        self.amount = discord.ui.TextInput(
            label=_trim(f"返金額（空欄で残り全額 ¥{remaining:,}）", 45), required=False, max_length=12)
        self.refund_date = discord.ui.TextInput(
            label="返金日（お金が戻った日。空欄で今日）", required=False, max_length=20)
        self.item_no = discord.ui.TextInput(
            label="品目番号（空欄なら全体に按分）", required=False, max_length=4,
            placeholder="確認画面の品目の番号（1, 2, …）")
        self.memo = discord.ui.TextInput(label="メモ（任意）", required=False, max_length=100)
        for x in (self.amount, self.refund_date, self.item_no, self.memo):
            self.add_item(x)

    async def on_submit(self, interaction: discord.Interaction):
        db = self.bot.db
        errors = []
        amount = None
        if self.amount.value.strip():
            amount = parse_yen(self.amount.value)
            if amount is None or amount < 1:
                errors.append("返金額は1円以上の数字で入力してください。")
        d = parse_date(self.refund_date.value, self.bot.today())
        if not d:
            errors.append("返金日の形式が正しくありません。")
        item_id = None
        if self.item_no.value.strip():
            n = parse_yen(self.item_no.value)
            items = db.items(self.entry_id)
            if n is None or not 1 <= n <= len(items):
                errors.append(f"品目番号は 1〜{len(items)} で入力してください。")
            else:
                item_id = items[n - 1]["id"]
        if errors:
            await _send(interaction, "\n".join(errors))
            return
        try:
            rid = db.create_refund(self.entry_id, d, amount=amount, item_id=item_id,
                                   memo=self.memo.value, today=self.bot.today())
        except RefundError as ex:
            await _send(interaction, f"❌ {ex}")
            return
        await post_refund(interaction, self.bot, rid)


class RefundEditModal(discord.ui.Modal, title="返金を修正（確定済み）"):
    def __init__(self, bot: "KakeiboBot", e, fingerprint: str | None):
        super().__init__(timeout=900)
        self.bot = bot
        self.entry_id = e["id"]
        self.fingerprint = fingerprint
        self.refund_date = discord.ui.TextInput(label="返金日（YYYY-MM-DD）", default=e["date"], max_length=20)
        self.amount = discord.ui.TextInput(label="返金額（正の数で）", default=str(-int(e["total"])), max_length=12)
        for x in (self.refund_date, self.amount):
            self.add_item(x)

    async def on_submit(self, interaction: discord.Interaction):
        d = parse_date(self.refund_date.value, self.bot.today())
        amount = parse_yen(self.amount.value)
        errors = []
        if not d:
            errors.append("返金日の形式が正しくありません。")
        if amount is None or amount < 1:
            errors.append("返金額は1円以上の数字（正の数）で入力してください。")
        if errors:
            await _send(interaction, "\n".join(errors))
            return
        op = {"op": "refund_update", "date": d.isoformat(), "amount": amount, "today": self.bot.today()}
        await _preview_and_ask(interaction, self.bot, self.entry_id, op, self.fingerprint)


# ---- /check の「問題なし」 ----

class CheckDismissView(discord.ui.View):
    """/check の要確認のうち、問題なしと判断したものを記録して次回から出さない。"""

    def __init__(self, bot: "KakeiboBot", targets: list[tuple[str, str, str]]):
        super().__init__(timeout=600)
        self.bot = bot
        options = [discord.SelectOption(label=_trim(label, 100), value=_trim(f"{kind}|{target}", 100))
                   for kind, target, label in targets[:25]]
        sel = discord.ui.Select(placeholder="問題なしとして今後出さないもの（複数可）",
                                options=options, min_values=1, max_values=len(options))
        sel.callback = self._make_cb(sel)
        self.add_item(sel)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await _owner_ok(interaction)

    def _make_cb(self, sel: discord.ui.Select):
        async def cb(interaction: discord.Interaction):
            n = 0
            for v in sel.values:
                kind, _, target = v.partition("|")
                if kind == "dup_ok" or kind.startswith("check_ok:"):
                    n += int(self.bot.db.log_notification(kind, target))
            self.stop()
            await _edit(interaction, content=f"✅ {n}件を「問題なし」として記録しました。次回の /check から出しません。",
                        view=None)
        return cb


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
        try:
            self.bot.delete_entry_with_image(self.entry_id)
        except RefundError as ex:
            await interaction.response.edit_message(content=f"❌ {ex}", embed=None, view=None)
            return
        done = f"🗑 #{self.entry_id} を削除しました。"
        if e["status"] == "confirmed":
            done += f"削除前の内容は監査ログに残しました（`/history {self.entry_id}`）。"
        await interaction.response.edit_message(content=done, embed=None, view=None)
        if e["refund_of"]:
            await refresh_message(self.bot, e["refund_of"])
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
