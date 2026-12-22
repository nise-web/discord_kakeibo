"""Discord Bot 本体：スラッシュコマンド・画像投稿の受付・定期実行。"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import time
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands, tasks

from . import diffing, quality, reports, stats
from . import subscriptions as subs
from .ai import AI, AIError, QuotaError, RateLimitError, TransientAIError
from .config import Config
from .db import DB, PAYMENT_KINDS, RefundError
from .fx import ExchangeRateError, merge_conversion_memo, resolve_amount_input
from .imaging import PDF, guess_media_type, save_original, shrink_for_ai
from .processing import normalize
from .util import parse_date, parse_future_date, parse_month
from .views import (DYNAMIC_ITEMS, CheckDismissView, DeleteConfirmView, edit_panel, entry_embed,
                    pending_view, post_refund, reread_problem, show_view, strip_message_view,
                    subscription_charge_embed, subscription_charge_view, webhook_view)

log = logging.getLogger("kakeibo")

MAX_UPLOAD = 20 * 1024 * 1024
# キューに保存するときの、媒体に合わせた拡張子
MEDIA_EXT = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp",
             "image/gif": ".gif", "application/pdf": ".pdf"}
# 書き込み途中で残った .tmp_* をこの時間が経ったら消す
STALE_TMP_SECONDS = 24 * 60 * 60


class DuplicateReceiptError(Exception):
    """同じ画像ファイルが既に登録されている。"""

    def __init__(self, entry_id: int):
        super().__init__(f"同じ画像が既に #{entry_id} として登録されています。")
        self.entry_id = entry_id


class KakeiboBot(commands.Bot):
    def __init__(self, cfg: Config):
        intents = discord.Intents.default()
        intents.message_content = cfg.upload_by_message
        super().__init__(command_prefix=commands.when_mentioned, intents=intents)
        self.cfg = cfg
        self.db = DB(cfg.db_path)
        if cfg.ai_provider == "gemini":
            from .ai_gemini import GeminiAI
            if not cfg.gemini_api_key:
                raise SystemExit("AI_PROVIDER=gemini ですが GEMINI_API_KEY が .env にありません")
            self.ai = GeminiAI(cfg.gemini_api_key, cfg.gemini_model)
        else:
            self.ai = AI(cfg.model_extract, cfg.model_light, cfg.model_analysis)
        cfg.image_dir.mkdir(parents=True, exist_ok=True)
        cfg.queue_dir.mkdir(parents=True, exist_ok=True)
        # 回数制限の解除時刻は settings にも保存し、再起動後も引き継ぐ
        self._quota_blocked_until: datetime | None = self.db.ai_quota_until(self.now())
        self._queue_paused_until: datetime | None = None
        self._queue_lock = asyncio.Lock()
        self._reading_image_hashes: dict[str, asyncio.Event] = {}
        self._rereading_entries: set[int] = set()
        self.ai.on_call = self._record_ai_call

    # ---- 共通 ----
    def now(self) -> datetime:
        return datetime.now(self.cfg.timezone)

    def today(self) -> date:
        return self.now().date()

    def channel_id(self, kind: str) -> int | None:
        """settings テーブル優先、なければ .env の値。kind = receipt / report / alert"""
        v = self.db.get_setting(f"{kind}_channel_id")
        if v:
            return int(v)
        return getattr(self.cfg, f"{kind}_channel_id")

    def report_hour(self) -> int:
        v = self.db.get_setting("report_hour")
        return int(v) if v else self.cfg.report_hour

    async def get_text_channel(self, kind: str):
        cid = self.channel_id(kind)
        if not cid:
            return None
        try:
            return self.get_channel(cid) or await self.fetch_channel(cid)
        except discord.HTTPException:
            log.warning("チャンネル %s (%s) が見つかりません", kind, cid)
            return None

    def delete_entry_with_image(self, entry_id: int) -> None:
        """登録と元画像を消す。DBが断った場合（返金付きなど）は画像も残す。"""
        e = self.db.entry(entry_id)
        self.db.delete_entry(entry_id)  # RefundError ならここで止まる
        if e and e["image_path"]:
            try:
                Path(e["image_path"]).unlink(missing_ok=True)
            except OSError:
                pass

    # ---- AIの呼び出し回数（無料枠の目安表示用。太平洋時間の日付で数える） ----
    @staticmethod
    def _pacific_day() -> str:
        return datetime.now(ZoneInfo("America/Los_Angeles")).date().isoformat()

    def _record_ai_call(self) -> None:
        self.db.record_ai_call(self._pacific_day())

    def ai_calls_today(self) -> int:
        return self.db.ai_call_count(self._pacific_day())

    def duplicate_receipt_message(self, entry_id: int):
        e = self.db.entry(entry_id)
        status = "登録済み" if e and e["status"] == "confirmed" else "未確定"
        content = (
            f"⚠️ 同じ画像が既に #{entry_id}（{status}）としてあります。"
            "二重読み込みを避けるため、新しい登録は作りませんでした。"
        )
        if e and e["status"] == "pending":
            content += (
                f"\n下のボタンは既存の #{entry_id} に対する操作です。"
                "「破棄」を押すと既存の登録と画像が消えます。")
        else:
            content += f"\n読み直したい場合は `/edit {entry_id}` の「再読み取り」を使ってください（差分を確認してから置き換え）。"
        embed = entry_embed(
            self, entry_id,
            ["同じ画像ファイルの再投稿です。既存の登録を表示しています。"])
        view = pending_view(self.db, entry_id) if e and e["status"] == "pending" else None
        return content, embed, view

    def existing_duplicate_entry_id(self, data: bytes) -> int | None:
        existing = self.db.entry_by_image_hash(hashlib.sha256(data).hexdigest())
        return existing["id"] if existing else None

    async def setup_hook(self) -> None:
        self.add_dynamic_items(*DYNAMIC_ITEMS)
        register_commands(self)
        if self.cfg.guild_id:
            guild = discord.Object(id=self.cfg.guild_id)
            self.tree.copy_global_to(guild=guild)
            self.tree.clear_commands(guild=None)
            await self.tree.sync(guild=guild)
            await self.tree.sync()  # グローバル側を空にして二重表示を防ぐ
        else:
            await self.tree.sync()
        self.scheduler.start()
        if not self.queue_watcher.is_running():
            self.queue_watcher.start()

    async def on_ready(self) -> None:
        log.info("ログインしました: %s", self.user)

    # ---- レシートの読み取り ----
    async def read_receipt(self, data: bytes, filename: str, content_type: str | None):
        """読み取り→計算→未確定で保存。(entry_id, 注意書き) を返す。

        同じ画像が同時に投稿された場合は先行処理の完了を待ち、AIを二重に呼ばない。
        """
        media = guess_media_type(filename, content_type)
        if not media:
            raise AIError("対応していない形式です（JPEG / PNG / WebP / GIF / PDF）。")
        image_hash = hashlib.sha256(data).hexdigest()
        if not hasattr(self, "_reading_image_hashes"):
            self._reading_image_hashes = {}
        while True:
            existing = self.db.entry_by_image_hash(image_hash)
            if existing:
                raise DuplicateReceiptError(existing["id"])
            running = self._reading_image_hashes.get(image_hash)
            if running is None:
                break
            await running.wait()
        done = asyncio.Event()
        self._reading_image_hashes[image_hash] = done
        try:
            return await self._read_receipt_once(data, filename, media, image_hash)
        finally:
            self._reading_image_hashes.pop(image_hash, None)
            done.set()

    async def _extract(self, data: bytes, media: str, today: date) -> dict:
        """画像を縮小→AIで読む→正規化→品目を組み立てる（新規の読み取りと再読み取りで共用）。

        保存・重複チェックはしない。AIError（not_receipt を含む）はそのまま上げる。
        """
        if media == PDF:
            send, send_type = data, PDF
        else:
            # 縮小はPiだと重いので別スレッドで（その間もボタンに応答できるように）
            send, send_type = await asyncio.to_thread(shrink_for_ai, data, self.cfg.max_image_px)
        cats = self.db.category_names()
        pays = [r["name"] for r in self.db.payment_methods()]
        raw, raw_text = await self.ai.extract_receipt(send, send_type, cats, pays, today.isoformat())
        if raw.get("document_type") == "not_receipt":
            raise AIError("レシート・領収書・注文画面ではないようです。")
        norm = normalize(raw, today, cats)
        pid = self.db.payment_method_id(norm.entry["payment_hint"]) or \
            self.db.find_payment_method(norm.entry["payment_text"])
        items = [{**it, "category_id": self.db.category_id(it["category"])} for it in norm.items]
        notes = list(norm.warnings)
        if raw.get("notes"):
            notes.append(f"AIのメモ: {raw['notes']}")
        return {"entry": {**norm.entry, "payment_method_id": pid}, "items": items,
                "discounts": norm.discounts, "notes": notes, "raw_text": raw_text}

    async def _read_receipt_once(self, data: bytes, filename: str, media: str,
                                 image_hash: str):
        today = self.today()
        # 画像の保存はPiだと重いので別スレッドで（その間もボタンに応答できるように）
        path = await asyncio.to_thread(save_original, self.cfg.image_dir, data, filename, today)
        try:
            ext = await self._extract(data, media, today)
        except Exception:
            path.unlink(missing_ok=True)
            raise
        entry = {**ext["entry"], "image_path": str(path), "image_hash": image_hash,
                 "ai_raw": ext["raw_text"]}
        existing = self.db.entry_by_image_hash(image_hash)
        if existing:
            path.unlink(missing_ok=True)
            raise DuplicateReceiptError(existing["id"])
        entry_id = self.db.create_entry(entry, ext["items"], ext["discounts"])
        return entry_id, ext["notes"]

    async def reread_entry(self, entry_id: int) -> int:
        """保存済みの元画像をAIで1回だけ読み直し、提案として保存して提案IDを返す。

        entry 自体は変えない（差分を見て「置き換える」を押したときに apply_reread で反映）。
        新規保存・重複チェック・キューは通さない。枠の制限中は AI を呼ばずに断る。
        """
        if not hasattr(self, "_rereading_entries"):
            self._rereading_entries = set()
        problem = reread_problem(self, entry_id)
        if problem:
            raise AIError(problem)
        e = self.db.entry(entry_id)
        path = Path(e["image_path"])
        media = guess_media_type(path.name, None)
        if not media:
            raise AIError("元画像の形式が読み取りに対応していません。")
        base_fp = self.db.entry_fingerprint(entry_id)
        self._rereading_entries.add(entry_id)
        try:
            data = await asyncio.to_thread(path.read_bytes)
            try:
                ext = await self._extract(data, media, self.today())
            except QuotaError as ex:
                self._set_quota_block(self._next_quota_reset())
                raise AIError(f"⏸ 無料枠の回数制限に達しました。{self._quota_blocked_until:%m/%d %H:%M} 以降に"
                              "もう一度押してください（キューには入れていません。登録は変わっていません）。") from ex
            except RateLimitError as ex:
                self._pause_queue(timedelta(seconds=70))
                raise AIError("⏸ AIが混み合っています（レート制限）。1〜2分後にもう一度押してください"
                              "（キューには入れていません）。") from ex
            except TransientAIError as ex:
                raise AIError(f"AI側が一時的に混み合っています。少し後にもう一度押してください（{ex}）。") from ex
        except OSError as ex:
            raise AIError("元画像を読み込めませんでした。") from ex
        finally:
            self._rereading_entries.discard(entry_id)
        payload = {"entry": {k: ext["entry"].get(k) for k in
                             ("date", "store", "total", "points_used", "payment_method_id", "source")},
                   "items": ext["items"], "discounts": ext["discounts"], "notes": ext["notes"]}
        return self.db.create_reread_proposal(entry_id, ext["raw_text"], payload, base_fp)

    async def after_confirm(self, entry_id: int) -> None:
        """登録確定後：予算チェック → #alert。通知済みの記録は送信成功後。"""
        notices = reports.budget_alerts(self.db, entry_id, self.today())
        if not notices:
            return
        ch = await self.get_text_channel("alert")
        if not ch:
            return  # 記録しないので、次回の確定時に改めて判定される
        try:
            await ch.send("\n".join(msg for _, msg in notices))
        except discord.HTTPException:
            log.exception("予算アラートの送信に失敗")
            return
        for keys, _ in notices:
            for kind, target in keys:
                self.db.log_notification(kind, target)

    # ---- 画像を投稿するだけで登録 ----
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot or not self.cfg.upload_by_message:
            return
        if message.channel.id != self.channel_id("receipt") or not message.attachments:
            return
        if self.cfg.owner_id and message.author.id != self.cfg.owner_id:
            return
        for att in message.attachments:
            if not guess_media_type(att.filename, att.content_type):
                continue
            await message.add_reaction("⏳")
            data: bytes | None = None
            try:
                if att.size > MAX_UPLOAD:
                    raise AIError("ファイルが大きすぎます（20MBまで）。")
                data = await att.read()
                duplicate_id = self.existing_duplicate_entry_id(data)
                if duplicate_id is not None:
                    raise DuplicateReceiptError(duplicate_id)
                until = self._quota_until()
                if until is not None:
                    # 無料枠の制限中はAPIを叩かず、最初からキューに入れる
                    await self._enqueue_image(data, att.filename, att.content_type)
                    await message.reply(
                        f"⏸ 無料枠の回数制限中です。この画像はキューに保存しました。"
                        f"{until:%m/%d %H:%M} 以降に自動で読み込みます。")
                    await self._add_pause_reaction(message)
                    continue
                entry_id, notes = await self.read_receipt(data, att.filename, att.content_type)
            except DuplicateReceiptError as e:
                content, embed, view = self.duplicate_receipt_message(e.entry_id)
                sent = await message.reply(content=content, embed=embed, view=view)
                existing = self.db.entry(e.entry_id)
                if existing and existing["status"] == "pending":
                    self.db.update_entry(
                        e.entry_id, channel_id=sent.channel.id, message_id=sent.id)
                continue
            except AIError as e:
                # 回数制限・レート制限・一時的な障害なら、画像をキューに保存して後で自動で読み込む
                text = None
                if data is not None:
                    try:
                        text = await self._defer_to_queue(data, att.filename, att.content_type, e)
                    except Exception:
                        log.exception("キューへの退避に失敗")
                        text = None
                await message.reply(text or f"❌ {e}")
                if text and text.startswith("⏸"):
                    await self._add_pause_reaction(message)
                continue
            except Exception:
                log.exception("読み取りに失敗")
                await message.reply("❌ 読み取り中にエラーが起きました。ログを確認してください。")
                continue
            finally:
                try:
                    await message.remove_reaction("⏳", self.user)
                except discord.HTTPException:
                    pass
            sent = await message.reply(embed=entry_embed(self, entry_id, notes),
                                       view=pending_view(self.db, entry_id))
            self.db.update_entry(entry_id, channel_id=sent.channel.id, message_id=sent.id)

    # ---- シャロ経由のキュー取り込み ----
    # ~/kakeibo-queue に置かれた画像を古い順に読み取り、確認画面を #receipt に出す。
    # Discord への投稿は bot 本人が行う（on_message は bot 投稿を無視するため、
    # Webhook 等での転送では処理できないことへの対応）。
    def _next_quota_reset(self) -> datetime:
        """Gemini 無料枠の日次リセット（太平洋時間 0時）の次回 + 5分のバッファ。"""
        pt = ZoneInfo("America/Los_Angeles")
        now_pt = datetime.now(pt)
        nxt = datetime(now_pt.year, now_pt.month, now_pt.day, tzinfo=pt) + timedelta(days=1, minutes=5)
        return nxt.astimezone(self.cfg.timezone)

    def _quota_until(self) -> datetime | None:
        """回数制限で止めている間はその解除時刻、そうでなければ None。"""
        until = getattr(self, "_quota_blocked_until", None)
        if until is not None and self.now() < until:
            return until
        return None

    def _set_quota_block(self, until: datetime | None) -> None:
        """回数制限の解除時刻を設定する（None で解除）。settings にも保存して再起動後に引き継ぐ。"""
        self._quota_blocked_until = until
        try:
            self.db.set_ai_quota_until(until)
        except Exception:
            log.exception("回数制限の解除時刻を保存できませんでした")

    def _quota_blocked(self) -> bool:
        return self._quota_until() is not None

    def _pause_queue(self, delta: timedelta) -> None:
        """キュー処理を now+delta まで止める（すでにそれより後まで止めていれば変えない）。"""
        until = self.now() + delta
        if self._queue_paused_until is None or self._queue_paused_until < until:
            self._queue_paused_until = until

    async def _add_pause_reaction(self, message: discord.Message) -> None:
        try:
            await message.add_reaction("⏸")
        except discord.HTTPException:
            pass

    async def _enqueue_image(self, data: bytes, filename: str, content_type: str | None = None,
                             tag: str = "discord") -> Path:
        """その場で読み取れなかった画像をキューに保存する。

        queue_watcher が後から（無料枠のリセット後などに）自動で読み取り、
        確認画面を #receipt に出す。
        """
        qdir = self.cfg.queue_dir
        stamp = self.now().strftime("%Y%m%d%H%M%S")
        name = Path(filename).name
        if guess_media_type(name, None) is None:
            # キューでは拡張子だけで形式を判定するので、媒体に合う拡張子に付け替える（.jfif・拡張子なし等）
            ext = MEDIA_EXT.get(guess_media_type(filename, content_type) or "")
            if ext:
                name = f"{Path(name).stem}{ext}"
        token = uuid.uuid4().hex[:8]
        dest = qdir / f"{stamp}_{tag}_{token}_{name}"
        tmp = qdir / f".tmp_{dest.name}"

        def _write() -> None:
            try:
                qdir.mkdir(parents=True, exist_ok=True)
                tmp.write_bytes(data)
                tmp.rename(dest)
            except BaseException:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
                raise

        await asyncio.to_thread(_write)
        log.info("キューに保存しました: %s", dest.name)
        return dest

    async def _defer_to_queue(self, data: bytes, filename: str, content_type: str | None,
                              err: AIError) -> str | None:
        """回数制限・レート制限・一時的な障害のとき、画像をキューに保存して返信文を返す。

        それ以外のエラーなら None（呼び出し側が ❌ を返す）。
        """
        if isinstance(err, QuotaError):
            until = self._next_quota_reset()
            self._set_quota_block(until)
            text = (f"⏸ 無料枠の回数制限に達しました。この画像はキューに保存しました。"
                    f"{until:%m/%d %H:%M} 以降に自動で読み込みます。")
        elif isinstance(err, RateLimitError):
            self._pause_queue(timedelta(seconds=70))
            text = "⏸ AIが混み合っています（レート制限）。この画像はキューに保存しました。少し後に自動で読み込みます。"
        elif isinstance(err, TransientAIError):
            self._pause_queue(timedelta(minutes=10))
            text = "⏸ AI側が一時的に混み合っています。この画像はキューに保存しました。少し後に自動で読み込みます。"
        else:
            return None
        try:
            await self._enqueue_image(data, filename, content_type)
        except OSError:
            log.exception("キューへの保存に失敗 (%s)", filename)
            return "❌ キューへの保存にも失敗しました。お手数ですが、後でもう一度投稿してください。"
        return text

    @staticmethod
    def _move_queue_file(path: Path, subdir: str) -> None:
        dest_dir = path.parent / subdir
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / path.name
        if dest.exists():
            dest = dest_dir / f"{path.stem}_{int(time.time())}{path.suffix}"
        path.rename(dest)

    @tasks.loop(minutes=2)
    async def queue_watcher(self) -> None:
        if self._queue_lock.locked():
            return
        async with self._queue_lock:
            try:
                await self._process_queue()
            except Exception:
                log.exception("キュー処理でエラー")

    @queue_watcher.before_loop
    async def _wait_queue_ready(self) -> None:
        await self.wait_until_ready()

    def _cleanup_stale_tmp(self) -> None:
        """書き込み途中で残った .tmp_* のうち、24時間以上更新されていないものを消す。"""
        qdir = self.cfg.queue_dir
        if not qdir.is_dir():
            return
        cutoff = time.time() - STALE_TMP_SECONDS
        for p in qdir.iterdir():
            try:
                if p.is_file() and p.name.startswith(".tmp_") and p.stat().st_mtime <= cutoff:
                    p.unlink(missing_ok=True)
                    log.info("古い一時ファイルを削除しました: %s", p.name)
            except OSError:
                log.warning("一時ファイルを削除できませんでした: %s", p.name)

    async def _process_queue(self) -> None:
        self._cleanup_stale_tmp()
        if self._quota_blocked_until is not None:
            if self._quota_blocked():
                return
            self._set_quota_block(None)
        if self._queue_paused_until is not None:
            if self.now() < self._queue_paused_until:
                return
            self._queue_paused_until = None
        qdir = self.cfg.queue_dir
        if not qdir.is_dir():
            return
        # 書き込み途中のファイルを避けるため、30秒以上更新されていないものだけ対象にする
        cutoff = time.time() - 30
        files = sorted(
            (p for p in qdir.iterdir()
             if p.is_file() and not p.name.startswith(".")
             and guess_media_type(p.name, None) and p.stat().st_mtime <= cutoff),
            key=lambda p: p.name)
        if not files:
            return
        channel = await self.get_text_channel("receipt")
        if channel is None:
            return
        for path in files:
            if self._quota_blocked():
                break
            try:
                data = await asyncio.to_thread(path.read_bytes)
                if len(data) > MAX_UPLOAD:
                    raise AIError("ファイルが大きすぎます（20MBまで）。")
                entry_id, notes = await self.read_receipt(data, path.name, None)
            except DuplicateReceiptError as e:
                content, embed, view = self.duplicate_receipt_message(e.entry_id)
                sent = await channel.send(
                    content=f"📥 キューから取り込みました（{path.name}）\n{content}",
                    embed=embed, view=view)
                existing = self.db.entry(e.entry_id)
                if existing and existing["status"] == "pending":
                    self.db.update_entry(
                        e.entry_id, channel_id=sent.channel.id, message_id=sent.id)
                self._move_queue_file(path, "done")
                log.info("キューの重複画像を既存登録へ寄せました: %s -> entry #%s",
                         path.name, e.entry_id)
                continue
            except QuotaError:
                self._set_quota_block(self._next_quota_reset())
                log.warning("Gemini 回数制限のためキュー処理を %s まで停止", self._quota_blocked_until)
                await channel.send(
                    f"⏸ 無料枠の回数制限に達したため、キューの残りは "
                    f"{self._quota_blocked_until:%m/%d %H:%M} 以降に自動で再開します"
                    f"（残り {len(files) - files.index(path)} 件）。")
                break
            except RateLimitError as e:
                # 短時間のレート制限：ファイルをキューに残して少し後に自動で再試行する
                self._pause_queue(timedelta(seconds=70))
                log.warning("レート制限のためキュー処理を70秒停止 (%s): %s", path.name, e)
                break
            except TransientAIError as e:
                # 一時的な障害（5xx・通信エラー・タイムアウト）は失敗扱いにせず、
                # ファイルをキューに残して10分後に自動で再試行する
                self._pause_queue(timedelta(minutes=10))
                log.warning("一時的なエラーのためキュー処理を10分停止 (%s): %s", path.name, e)
                break
            except AIError as e:
                log.warning("キュー取り込み失敗 (%s): %s", path.name, e)
                await channel.send(f"❌ キュー取り込み失敗（{path.name}）: {e}")
                self._move_queue_file(path, "failed")
                continue
            except Exception:
                log.exception("キュー取り込み中にエラー (%s)", path.name)
                await channel.send(f"❌ キュー取り込み中にエラーが起きました（{path.name}）。ログを確認してください。")
                self._move_queue_file(path, "failed")
                continue
            sent = await channel.send(
                content=f"📥 キューから取り込みました（{path.name}）",
                embed=entry_embed(self, entry_id, notes), view=pending_view(self.db, entry_id))
            self.db.update_entry(entry_id, channel_id=sent.channel.id, message_id=sent.id)
            self._move_queue_file(path, "done")
            log.info("キュー取り込み完了: %s -> entry #%s", path.name, entry_id)

    # ---- 定期実行 ----
    @tasks.loop(minutes=10)
    async def scheduler(self) -> None:
        try:
            await self._run_reports()
            await self._run_subscriptions()
            await self._remind_pending()
            # 24時間を過ぎた再読み取りの提案を破棄扱いにする（/check は読み取り専用なのでここで掃除）
            self.db.expire_reread_proposals()
        except Exception:
            log.exception("定期処理でエラー")

    @scheduler.before_loop
    async def _wait_ready(self) -> None:
        await self.wait_until_ready()

    async def _run_reports(self) -> None:
        now = self.now()
        if now.hour < self.report_hour():
            return
        today = now.date()
        # 直近の完了した週・月のレポートが未送信なら、曜日・日付によらず補完する。
        # Botが月曜・1日に止まっていても、復旧後の定期処理で送る。
        # 対象は直近1期間だけなので、長期停止でも古い分が一斉送信されることはない。
        p = stats.last_week(today)
        if not self.db.was_notified("weekly_report", p.start.isoformat()):
            ch = await self.get_text_channel("report")
            if ch:
                rep = await reports.weekly(self.db, self.ai, today)
                await send_report(ch, rep)
                self.db.log_notification("weekly_report", p.start.isoformat())
        y, m = stats.prev_month(today.year, today.month)
        key = f"{y}-{m:02d}"
        if not self.db.was_notified("monthly_report", key):
            ch = await self.get_text_channel("report")
            if ch:
                rep = await reports.monthly(self.db, self.ai, y, m, today=today)
                await send_report(ch, rep)
                self.db.log_notification("monthly_report", key)

    async def _run_subscriptions(self) -> None:
        """請求前・無料期間終了前の通知と、請求日の確認待ち作成。

        レポート時刻より前には動かさない。Botが止まっていた日があっても、
        起動後の定期処理で過ぎた請求日を拾う。同じ請求日はDBのUNIQUE制約で
        二重に作らない。
        """
        now = self.now()
        if now.hour < self.report_hour():
            return
        today = now.date()
        rows = self.db.subscriptions(include_cancelled=True)

        # ---- 事前通知（#alert） ----
        notices: list[tuple[str, str, str]] = []  # kind, target, line
        for r in rows:
            if r["status"] != "active":
                continue
            next_date = date.fromisoformat(r["next_billing_date"])
            days = (next_date - today).days
            if 0 < days <= 3:
                threshold = 1 if days == 1 else 3
                when = "明日" if days == 1 else f"{days}日後"
                notices.append((
                    f"sub_reminder{threshold}", f"{r['id']}:{next_date.isoformat()}",
                    f"🔁 **{r['name']}** の請求が{when}（{next_date:%m/%d}）です：¥{r['amount']:,}",
                ))
            if r["trial_end_date"]:
                trial_end = date.fromisoformat(r["trial_end_date"])
                trial_days = (trial_end - today).days
                if 0 <= trial_days <= 7:
                    threshold = 0 if trial_days == 0 else 1 if trial_days == 1 else 3 if trial_days <= 3 else 7
                    when = "今日" if trial_days == 0 else "明日" if trial_days == 1 else f"{trial_days}日後"
                    line = (f"⚠️ **{r['name']}** の無料期間が{when}（{trial_end:%m/%d}）に終わります。"
                            f"その後の請求額は ¥{r['amount']:,}／{subs.cycle_label(r['interval_months'])} です。")
                    if r["cancel_url"]:
                        line += f" [解約・管理ページ]({r['cancel_url']})"
                    notices.append((f"sub_trial{threshold}", f"{r['id']}:{trial_end.isoformat()}", line))
        notices = [n for n in notices if not self.db.was_notified(n[0], n[1])]
        if notices:
            ch = await self.get_text_channel("alert")
            if ch:
                try:
                    # Discordの2000字制限に収まるよう分けて送る
                    chunk = ""
                    for _, _, line in notices:
                        if chunk and len(chunk) + len(line) + 1 > 1900:
                            await ch.send(chunk)
                            chunk = ""
                        chunk = f"{chunk}\n{line}" if chunk else line
                    if chunk:
                        await ch.send(chunk)
                except discord.HTTPException:
                    log.exception("サブスク事前通知の送信に失敗")
                else:
                    for kind, target, _ in notices:
                        self.db.log_notification(kind, target)

        # ---- 請求日の確認待ち（#receipt） ----
        to_post: dict[int, object] = {}
        for r in rows:
            if r["status"] != "active":
                continue
            next_date = date.fromisoformat(r["next_billing_date"])
            created_count = 0
            while next_date <= today and created_count < 24:
                charge, _created = self.db.create_subscription_charge(r["id"], next_date)
                if charge["status"] == "pending" and not charge["message_id"]:
                    to_post[charge["id"]] = charge
                next_date = subs.next_billing_date(
                    next_date, int(r["interval_months"]), int(r["anchor_day"]))
                created_count += 1
            if next_date.isoformat() != r["next_billing_date"]:
                self.db.update_subscription(r["id"], next_billing_date=next_date)
        # チャンネル未設定・送信失敗で残った確認待ちも再送する
        for charge in self.db.pending_subscription_charges():
            if not charge["message_id"]:
                to_post.setdefault(charge["id"], charge)
        if not to_post:
            return
        ch = await self.get_text_channel("receipt")
        if not ch:
            return
        for charge_id in sorted(to_post):
            charge = self.db.subscription_charge(charge_id)
            if not charge or charge["status"] != "pending" or charge["message_id"]:
                continue
            try:
                sent = await ch.send(
                    content="🔁 サブスクの請求日です。実際に請求されたか確認してください。",
                    embed=subscription_charge_embed(self, charge_id),
                    view=subscription_charge_view(charge_id, charge["subscription_id"], charge["entry_id"]),
                )
            except discord.HTTPException:
                log.exception("サブスク請求確認の送信に失敗 #%s", charge_id)
                continue
            self.db.update_subscription_charge_message(charge_id, sent.channel.id, sent.id)
            if charge["entry_id"]:
                self.db.update_entry(charge["entry_id"], channel_id=sent.channel.id, message_id=sent.id)

    async def _remind_pending(self) -> None:
        # created_at と同じ（システムのローカル時刻）基準で比べる
        limit = (datetime.now().astimezone() - timedelta(hours=24)).isoformat(timespec="seconds")
        rows = [r for r in self.db.stale_pending(limit)
                if not self.db.was_notified("pending_reminder", str(r["id"]))]
        if not rows:
            return
        ch = await self.get_text_channel("alert")
        if not ch:
            return
        header = "⏰ 未確定のままの登録があります。確認してボタンを押してください。"
        chunks: list[tuple[str, list[object]]] = []
        chunk_text = header
        chunk_rows: list[object] = []
        for r in rows:
            link = (f"https://discord.com/channels/{ch.guild.id}/{r['channel_id']}/{r['message_id']}"
                    if r["message_id"] and getattr(ch, "guild", None) else "")
            kind = ("🔁 サブスク" if r["source"] == "subscription"
                    else "↩️ 返金" if r["kind"] == "refund" else "🧾")
            line = f"・{kind} #{r['id']} {r['date']} {r['store'] or '（店名なし）'} ¥{r['total']:,} {link}"
            if len(chunk_text) + len(line) + 1 > 1900:
                chunks.append((chunk_text, chunk_rows))
                chunk_text = header
                chunk_rows = []
            chunk_text += f"\n{line}"
            chunk_rows.append(r)
        if chunk_rows:
            chunks.append((chunk_text, chunk_rows))

        for text, chunk_rows in chunks:
            try:
                await ch.send(text)
            except discord.HTTPException:
                log.exception("未確定リマインドの送信に失敗")
                return  # 未送信分は記録しないので、次回の定期処理で再送される
            for r in chunk_rows:
                self.db.log_notification("pending_reminder", str(r["id"]))


SOURCE_ICON = {"receipt": "🧾", "manual": "✍️", "online": "🛒", "subscription": "🔁"}


def entry_line(r) -> str:
    """/list・/search の1行。返金は ↩️、元の支出には返金済み額を付ける。"""
    st = "📝" if r["status"] == "pending" else "✅"
    store = (r["store"] or "（店名なし）")[:20]
    if r["kind"] == "refund":
        return (f"{st} `#{r['id']:>4}` {r['date']} ↩️ {store}　**−¥{-int(r['total']):,}**"
                f"（#{r['refund_of']} の返金）　{r['payment_name'] or ''}")
    refunded = r["refunded"] if "refunded" in r.keys() else 0
    extra = f"（返金済み ¥{refunded:,}）" if refunded else ""
    return (f"{st} `#{r['id']:>4}` {r['date']} {SOURCE_ICON.get(r['source'], '')} {store}"
            f"　**¥{r['total']:,}**{extra}　{r['payment_name'] or ''}")


async def send_report(channel, rep: reports.Report) -> None:
    em = discord.Embed(title=rep.title, description=rep.body[:4096], color=discord.Color.blurple())
    files = [discord.File(buf, filename=name) for name, buf in rep.images]
    if files:
        em.set_image(url=f"attachment://{rep.images[0][0]}")
    await channel.send(embed=em, files=files)


def help_embeds(topic: str = "all") -> list[discord.Embed]:
    """`/help` の本文。項目ごとに分け、DiscordのEmbed制限内に収める。"""
    receipt = discord.Embed(title="🧾 レシート・支出の登録", color=discord.Color.blurple())
    receipt.add_field(
        name="登録する",
        value=(
            "・`#receipt` にレシート・領収書・注文画面の画像/PDFを貼る\n"
            "・`/receipt 画像` でファイルを指定して読み取る\n"
            "・`/add 金額:1200 内容:ランチ` で手入力（カテゴリ・支払方法・日付は省略可）\n"
            "金額は `$22` / `22USD` / `22ドル` と入れると、最新為替で円換算します。\n"
            "読み取り結果は未確定で出ます。内容を見て **登録／基本情報を修正／品目を修正／破棄** を押してください。"
            "画像のある登録には **再読み取り** もあります（AIを1回使う確認→差分を見て置き換え）。\n"
            "同じ画像の再投稿は既存登録を表示して読み直しません。日付と合計が一致し、店名か品目構成も一致する過去登録がある場合は、重複候補として表示し、「登録」を押したときに再確認します。別物なら「重複ではないので登録」で確定できます。"
        ),
        inline=False,
    )
    receipt.add_field(
        name="見る・探す・消す",
        value=("`/list` 最近の登録　`/show ID` 詳細と元画像　`/search` 条件で検索　`/delete ID` 確認付き削除\n"
               "確定済みを消すと、削除前の内容を監査ログに残します（`/history ID`）。"),
        inline=False,
    )
    receipt.add_field(
        name="AIの無料枠が切れたとき",
        value="画像は捨てずにキューへ保存し、枠が戻ったら自動で読み取って確認画面を出します。",
        inline=False,
    )

    summary = discord.Embed(title="📊 集計・予算", color=discord.Color.blurple())
    summary.add_field(
        name="集計",
        value=(
            "`/summary` 今月の集計とグラフ（`年月:2026-11` / `先月` も可）\n"
            "`/ask 質問` 集計をもとにAIへ質問\n"
            "`/budget カテゴリ 金額` 月予算を設定（金額0で解除）"
        ),
        inline=False,
    )
    summary.add_field(
        name="分類",
        value=(
            "`/category list・add・rename・move` カテゴリ管理\n"
            "`/payment list・add・edit` 支払方法管理"
        ),
        inline=False,
    )
    summary.add_field(
        name="自動レポート",
        value="週報は毎週月曜、月報は毎月1日に `#report` へ送ります。予算の80%・100%・ペース超過は `#alert` へ通知します。",
        inline=False,
    )

    sub = discord.Embed(title="🔁 サブスク管理", color=discord.Color.blurple())
    sub.add_field(
        name="登録・一覧",
        value=(
            "`/sub add 名前:Google AI Pro 金額:720 次回請求日:2027-01-12 周期:毎月`\n"
            "金額は `720` のほか `$22` / `22USD` / `11.86ドル` でも入力でき、"
            "入力時点の最新為替で円換算して、レートと日付をメモに残します。\n"
            "カテゴリ・支払方法・無料期間終了日・解約URL・メモも付けられます。\n"
            "`/sub list` 次回請求順＋今後30日・月換算・年換算　`/sub show ID` 詳細と請求履歴"
        ),
        inline=False,
    )
    sub.add_field(
        name="請求日の変更・編集",
        value=(
            "`/sub edit ID 次回請求日:2027-02-15` で次回請求日を変更できます。"
            "`2/15` や `15日` と書くと、次に来るその日になります。\n"
            "名前・金額・周期・カテゴリ・支払方法・無料期間終了日・解約URL・メモも同じコマンドで変更できます。"
            "金額変更でも `$22` のようなドル入力が使えます。"
            "支払方法・無料期間・URL・メモを消すときは `なし` と入れてください。\n"
            "毎月31日請求は、2月は月末、3月は31日に戻ります。"
        ),
        inline=False,
    )
    sub.add_field(
        name="止める・再開する",
        value=(
            "`/sub pause ID` 一時停止　`/sub resume ID` 再開（次回請求日の指定も可）\n"
            "`/sub cancel ID` 解約済みにする　`/sub delete ID 確認:true` 契約自体を削除"
        ),
        inline=False,
    )
    sub.add_field(
        name="通知と請求日の確認",
        value=(
            "請求3日前・前日に `#alert` へ通知します。無料期間終了は7日前・3日前・前日・当日にも通知します。\n"
            "請求日には `#receipt` に確認画面が出ます。**登録／金額を修正して登録／今回は請求なし／解約した** "
            "から選んでください。金額修正でもドル入力でき、その時点の為替で円換算します。自動では確定しません。"
        ),
        inline=False,
    )

    edit = discord.Embed(title="✏️ 確認・修正・返金", color=discord.Color.blurple())
    edit.add_field(
        name="品質チェック",
        value=("`/check [種類]` 未確定の放置・支払方法未設定・合計の不一致・品目0件・日付や金額の異常・"
               "重複候補・元画像なし・サブスクの放置を数えて、IDを出します（読み取りのみ・自分にだけ表示）。"
               "要確認のものは「問題なし」を選ぶと次回から出しません。"),
        inline=False,
    )
    edit.add_field(
        name="確定済みを直す",
        value=("`/edit ID`（または `/show` の「修正」）→ 修正内容を送ると変更前→変更後の差分が出ます。"
               "「この内容で修正」で確定のまま直し、監査ログに残します。`/history ID` で履歴を確認できます。\n"
               "最後の1品目は消せません。サブスク由来は店名・支払方法・カテゴリだけ直せます。"),
        inline=False,
    )
    edit.add_field(
        name="キャンセル・返品・返金の使い分け",
        value=("・未確定 → 確認画面の「破棄」\n"
               "・確定済みで実際には請求されていない（注文の取消など） → `/delete ID`（監査ログあり）\n"
               "・請求された後にお金が戻った → `/refund 元のID [品目] [金額] [日付] [メモ]` または `/edit` の「返金・返品」。"
               "金額を省くと残り全額。未確定で出るので「登録」で確定し、**返金日の月**に差し引きます。"
               "返金が付いた支出は、返金を消すまで削除できません。"),
        inline=False,
    )
    edit.add_field(
        name="未実装（予定）",
        value="カード明細CSVとの照合、予定支出・イベント予算は、まだありません。",
        inline=False,
    )

    config = discord.Embed(title="⚙️ 設定", color=discord.Color.blurple())
    config.add_field(
        name="チャンネルと時刻",
        value=(
            "`/config channel 用途 チャンネル` #receipt・#report・#alert の割り当て\n"
            "`/config report_hour 時` 週報・月報とサブスク通知を始める時刻\n"
            "`/config show` 現在の設定　`/config report_now 種類` レポートを今すぐ送信"
        ),
        inline=False,
    )
    config.set_footer(text="項目を絞る: /help レシート / 修正・返金 / 集計 / サブスク / 設定")

    all_embeds = {"receipt": receipt, "edit": edit, "summary": summary, "sub": sub, "config": config}
    if topic in all_embeds:
        return [all_embeds[topic]]
    return [receipt, edit, summary, sub, config]


# =====================================================================
# スラッシュコマンド
# =====================================================================

def register_commands(bot: KakeiboBot) -> None:
    tree = bot.tree
    db = bot.db

    async def owner_check(interaction: discord.Interaction) -> bool:
        if bot.cfg.owner_id and interaction.user.id != bot.cfg.owner_id:
            raise app_commands.CheckFailure("このBotは持ち主専用です。")
        return True

    tree.interaction_check = owner_check  # type: ignore[method-assign]

    @tree.error
    async def on_error(interaction: discord.Interaction, error: app_commands.AppCommandError):
        msg = str(error) if isinstance(error, app_commands.CheckFailure) else "エラーが起きました。"
        if not isinstance(error, app_commands.CheckFailure):
            log.exception("コマンドエラー", exc_info=error)
        if interaction.response.is_done():
            await interaction.followup.send(f"❌ {msg}", ephemeral=True)
        else:
            await interaction.response.send_message(f"❌ {msg}", ephemeral=True)

    async def category_ac(_: discord.Interaction, current: str):
        return [app_commands.Choice(name=n, value=n) for n in db.category_names() if current in n][:25]

    async def payment_ac(_: discord.Interaction, current: str):
        return [app_commands.Choice(name=r["name"], value=r["name"])
                for r in db.payment_methods() if current.lower() in r["name"].lower()][:25]

    # ---- /help ----
    @tree.command(name="help", description="このBotの使い方を表示する")
    @app_commands.rename(topic="項目")
    @app_commands.choices(topic=[
        app_commands.Choice(name="すべて", value="all"),
        app_commands.Choice(name="レシート", value="receipt"),
        app_commands.Choice(name="修正・返金", value="edit"),
        app_commands.Choice(name="集計", value="summary"),
        app_commands.Choice(name="サブスク", value="sub"),
        app_commands.Choice(name="設定", value="config"),
    ])
    async def help_cmd(interaction: discord.Interaction,
                       topic: app_commands.Choice[str] | None = None):
        await interaction.response.send_message(
            embeds=help_embeds(topic.value if topic else "all"), ephemeral=True)

    # ---- /receipt ----
    @tree.command(name="receipt", description="レシート・領収書・注文画面（画像/PDF）を読み取る")
    @app_commands.rename(file="画像")
    @app_commands.describe(file="レシートの写真、ネット注文のスクショ、領収書PDF")
    async def receipt(interaction: discord.Interaction, file: discord.Attachment):
        if file.size > MAX_UPLOAD:
            await interaction.response.send_message("ファイルが大きすぎます（20MBまで）。", ephemeral=True)
            return
        await interaction.response.defer(thinking=True)
        data = await file.read()
        try:
            duplicate_id = bot.existing_duplicate_entry_id(data)
            if duplicate_id is not None:
                raise DuplicateReceiptError(duplicate_id)
            until = bot._quota_until()
            if until is not None:
                await bot._enqueue_image(data, file.filename, file.content_type)
                await interaction.followup.send(
                    f"⏸ 無料枠の回数制限中です。この画像はキューに保存しました。"
                    f"{until:%m/%d %H:%M} 以降に自動で読み込みます。")
                return
            entry_id, notes = await bot.read_receipt(data, file.filename, file.content_type)
        except DuplicateReceiptError as e:
            content, embed, view = bot.duplicate_receipt_message(e.entry_id)
            msg = await interaction.followup.send(
                content=content, embed=embed, view=webhook_view(view), wait=True)
            existing = db.entry(e.entry_id)
            if existing and existing["status"] == "pending":
                db.update_entry(e.entry_id, channel_id=msg.channel.id, message_id=msg.id)
            return
        except AIError as e:
            try:
                text = await bot._defer_to_queue(data, file.filename, file.content_type, e)
            except Exception:
                log.exception("キューへの退避に失敗")
                text = None
            await interaction.followup.send(text or f"❌ {e}")
            return
        msg = await interaction.followup.send(embed=entry_embed(bot, entry_id, notes),
                                              view=webhook_view(pending_view(db, entry_id)), wait=True)
        db.update_entry(entry_id, channel_id=msg.channel.id, message_id=msg.id)

    # ---- /add ----
    @tree.command(name="add", description="手入力で支出を登録する")
    @app_commands.rename(amount="金額", content="内容", category="カテゴリ", payment="支払方法", day="日付")
    @app_commands.describe(amount="税込金額（720 / $22 / 22USD / 22ドル）", content="何に使ったか（例: ランチ）",
                           category="省略するとAIが推定", payment="支払方法",
                           day="YYYY-MM-DD / MM/DD / 昨日（省略で今日）")
    @app_commands.autocomplete(category=category_ac, payment=payment_ac)
    async def add(interaction: discord.Interaction, amount: str,
                  content: str, category: str | None = None, payment: str | None = None,
                  day: str | None = None):
        today = bot.today()
        d = parse_date(day, today)
        if not d:
            await interaction.response.send_message("日付の形式が正しくありません。", ephemeral=True)
            return
        pid = None
        if payment:
            pid = db.find_payment_method(payment)
            if not pid:
                await interaction.response.send_message(
                    f"支払方法「{payment}」は未登録です。`/payment add` で追加してください。", ephemeral=True)
                return
        if category and not db.category_id(category):
            await interaction.response.send_message(f"カテゴリ「{category}」はありません。", ephemeral=True)
            return
        await interaction.response.defer(thinking=True)
        notes = []
        try:
            resolved = await resolve_amount_input(amount)
        except (ValueError, ExchangeRateError) as e:
            await interaction.followup.send(str(e), ephemeral=True)
            return
        amount_yen = resolved.yen
        if resolved.note:
            notes.append(resolved.note)
        if not category:
            try:
                category = await bot.ai.guess_category(content, "", db.category_names())
            except AIError as e:
                notes.append(f"カテゴリを推定できませんでした（{e}）")
            if category:
                notes.append(f"カテゴリはAIの推定です: {category}")
            else:
                category = "その他"
        entry = {"date": d.isoformat(), "store": content, "total": amount_yen, "source": "manual",
                 "payment_method_id": pid, "points_used": 0}
        item = {"name": content, "quantity": 1, "list_price": amount_yen, "discount": 0, "paid": amount_yen,
                "tax_rate": 10, "category_id": db.category_id(category) or db.other_category_id()}
        entry_id = db.create_entry(entry, [item], [])
        msg = await interaction.followup.send(embed=entry_embed(bot, entry_id, notes),
                                              view=webhook_view(pending_view(db, entry_id)), wait=True)
        db.update_entry(entry_id, channel_id=msg.channel.id, message_id=msg.id)

    # ---- /list ----
    @tree.command(name="list", description="最近の登録一覧")
    @app_commands.rename(count="件数")
    async def list_cmd(interaction: discord.Interaction, count: app_commands.Range[int, 1, 50] = 10):
        rows = db.recent_entries(count)
        if not rows:
            await interaction.response.send_message("まだ登録がありません。", ephemeral=True)
            return
        em = discord.Embed(title=f"最近の登録（{len(rows)}件）",
                           description=diffing.clip_lines([entry_line(r) for r in rows], 4096))
        em.set_footer(text="📝=未確定 ✅=登録済み ↩️=返金 ／ 詳細は /show ID")
        await interaction.response.send_message(embed=em)

    # ---- /show ----
    @tree.command(name="show", description="登録の詳細（品目・値引き・元画像）")
    @app_commands.rename(entry_id="id")
    async def show(interaction: discord.Interaction, entry_id: int):
        e = db.entry(entry_id)
        if not e:
            await interaction.response.send_message(f"#{entry_id} は見つかりません。", ephemeral=True)
            return
        em = entry_embed(bot, entry_id)
        item_disc = [d for d in db.discounts(entry_id) if d["item_id"] is not None]
        if item_disc:
            em.add_field(name="品目の値引き",
                         value="\n".join(f"・{d['item_name']}: {d['name']} −¥{d['amount']:,}"
                                         for d in item_disc)[:1024], inline=False)
        files = []
        if e["image_path"] and Path(e["image_path"]).exists():
            p = Path(e["image_path"])
            files.append(discord.File(p, filename=f"receipt_{entry_id}{p.suffix}"))
            if p.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp", ".gif"):
                em.set_image(url=f"attachment://receipt_{entry_id}{p.suffix}")
        # 未確定は確認画面と同じボタン、確定済みは［修正］（/edit と同じ画面を自分にだけ出す）
        view = show_view(db, entry_id) or discord.utils.MISSING
        await interaction.response.send_message(embed=em, files=files, view=view)

    # ---- /delete ----
    @tree.command(name="delete", description="登録を削除する（確認あり）")
    @app_commands.rename(entry_id="id")
    async def delete(interaction: discord.Interaction, entry_id: int):
        e = db.entry(entry_id)
        if not e:
            await interaction.response.send_message(f"#{entry_id} は見つかりません。", ephemeral=True)
            return
        refunds = db.refunds_of(entry_id)
        if refunds:
            ids = "、".join(f"#{r['id']}" for r in refunds)
            await interaction.response.send_message(
                f"#{entry_id} には返金（{ids}）が付いているため削除できません。先に返金を削除してください。",
                ephemeral=True)
            return
        text = f"#{entry_id} を削除しますか？"
        if e["status"] == "confirmed":
            text += ("\n確定済みのため、削除前の内容を監査ログに残します（`/history ID`）。"
                     "請求された後にお金が戻ったのなら、削除ではなく `/refund` を使ってください。")
        await interaction.response.send_message(text,
                                                embed=entry_embed(bot, entry_id),
                                                view=DeleteConfirmView(bot, entry_id), ephemeral=True)

    # ---- /check ----
    @tree.command(name="check", description="データの品質チェック（読み取りのみ・自分にだけ表示）")
    @app_commands.rename(kind="種類")
    @app_commands.choices(kind=[app_commands.Choice(name=label, value=key)
                                for key, label, _ in quality.CHECKS])
    async def check_cmd(interaction: discord.Interaction,
                        kind: app_commands.Choice[str] | None = None):
        await interaction.response.defer(ephemeral=True, thinking=True)
        results = quality.run_checks(db, bot.today())
        if kind:
            results = [r for r in results if r.key == kind.value]
        icon = {quality.LEVEL_ACTION: "🔴", quality.LEVEL_REVIEW: "🟡", quality.LEVEL_INFO: "ℹ️"}
        em = discord.Embed(title="🔍 データ品質チェック", color=discord.Color.blurple())
        dismiss: list[tuple[str, str, str]] = []
        for r in results:
            if r.count == 0 and not kind:
                continue
            if r.key in ("duplicate", "subscription", "reference"):
                body = r.lines[:5] + ([f"…ほか {len(r.lines) - 5} 件"] if len(r.lines) > 5 else [])
            else:
                ids = " ".join(f"#{i}" for i in r.ids[:5])
                body = [ids + (f" ほか{len(r.ids) - 5}件" if len(r.ids) > 5 else "")] if r.ids else []
            if r.count == 0:
                body = ["該当なし ✅"]
            name = f"{icon[r.level]} {r.level}: {r.label}（{r.count}件）"
            em.add_field(name=name[:256], value=diffing.clip_lines(body, 1024), inline=False)
            if r.key in quality.DISMISSABLE:
                dismiss += r.dismiss
        if not em.fields:
            em.description = "問題は見つかりませんでした ✅"
        else:
            em.set_footer(text="詳細は /show ID、確定済みの修正は /edit ID。このチェックはデータを変更しません")
        view = CheckDismissView(bot, dismiss) if dismiss else None
        await interaction.followup.send(embed=em, view=webhook_view(view), ephemeral=True)

    # ---- /search ----
    source_choices = [app_commands.Choice(name=v, value=k) for k, v in
                      (("receipt", "レシート"), ("manual", "手入力"), ("online", "ネット"),
                       ("subscription", "サブスク"))]

    async def payment_search_ac(_: discord.Interaction, current: str):
        names = ["未設定"] + [r["name"] for r in db.payment_methods()]
        return [app_commands.Choice(name=n, value=n) for n in names if current.lower() in n.lower()][:25]

    @tree.command(name="search", description="登録を検索する（読み取りのみ・自分にだけ表示）")
    @app_commands.rename(keyword="キーワード", month="年月", start="開始", end="終了",
                         min_amount="最小金額", max_amount="最大金額", category="カテゴリ",
                         payment="支払方法", source="入力元", status="状態")
    @app_commands.describe(keyword="店名・品名の一部", month="2026-11 / 11 / 先月",
                           start="開始日 YYYY-MM-DD", end="終了日 YYYY-MM-DD",
                           min_amount="合計がこの金額以上", max_amount="合計がこの金額以下",
                           payment="「未設定」も指定可")
    @app_commands.choices(source=source_choices, status=[
        app_commands.Choice(name="未確定", value="pending"),
        app_commands.Choice(name="登録済み", value="confirmed")])
    @app_commands.autocomplete(category=category_ac, payment=payment_search_ac)
    async def search_cmd(interaction: discord.Interaction, keyword: str | None = None,
                         month: str | None = None, start: str | None = None, end: str | None = None,
                         min_amount: int | None = None, max_amount: int | None = None,
                         category: str | None = None, payment: str | None = None,
                         source: app_commands.Choice[str] | None = None,
                         status: app_commands.Choice[str] | None = None):
        today = bot.today()
        errors = []
        start_s = end_s = None
        if month and (start or end):
            errors.append("年月と開始・終了は同時に指定できません。")
        elif month:
            ym = parse_month(month, today)
            if not ym:
                errors.append("年月の形式が正しくありません（例: 2026-11）。")
            else:
                p = stats.month_period(*ym)
                start_s, end_s = p.args
        else:
            for label, value in (("開始", start), ("終了", end)):
                if value:
                    d = parse_date(value, today)
                    if not d:
                        errors.append(f"{label}日の形式が正しくありません。")
                    elif label == "開始":
                        start_s = d.isoformat()
                    else:
                        end_s = d.isoformat()
        cid = None
        if category:
            cid = db.category_id(category)
            if not cid:
                errors.append(f"カテゴリ「{category}」はありません。")
        pid, unset = None, False
        if payment:
            if payment.strip() in ("未設定", "なし"):
                unset = True
            else:
                pid = db.find_payment_method(payment)
                if not pid:
                    errors.append(f"支払方法「{payment}」は未登録です。")
        if errors:
            await interaction.response.send_message("\n".join(errors), ephemeral=True)
            return
        res = db.search_entries(
            keyword=keyword, start=start_s, end=end_s, min_total=min_amount, max_total=max_amount,
            category_id=cid, payment_method_id=pid, payment_unset=unset,
            source=source.value if source else None, status=status.value if status else None,
            limit=25)
        if not res["count"]:
            await interaction.response.send_message("条件に合う登録はありません。", ephemeral=True)
            return
        shown = len(res["rows"])
        title = f"🔎 検索結果 {res['count']}件" + (f"（新しい順に {shown}件を表示）" if shown < res["count"] else "")
        em = discord.Embed(title=title, color=discord.Color.blurple(),
                           description=diffing.clip_lines([entry_line(r) for r in res["rows"]], 4000))
        em.add_field(name="合計（登録の合計額）", value=f"¥{res['total']:,}（{res['count']}件、未確定・返金を含む）",
                     inline=False)
        if res["category_total"] is not None:
            em.add_field(name=f"うち「{category}」の品目の合計",
                         value=f"¥{res['category_total']:,}（品目単位。登録の合計とは別）", inline=False)
        em.set_footer(text="詳細は /show ID ／ 確定済みの修正は /edit ID")
        await interaction.response.send_message(embed=em, ephemeral=True)

    # ---- /edit ----
    @tree.command(name="edit", description="登録を修正する（確定済みは差分確認＋監査ログ）")
    @app_commands.rename(entry_id="id")
    async def edit_cmd(interaction: discord.Interaction, entry_id: int):
        content, em, view = edit_panel(bot, entry_id)
        kwargs = {}
        if em is not None:
            kwargs["embed"] = em
        if view is not None:
            kwargs["view"] = view
        await interaction.response.send_message(content, ephemeral=True, **kwargs)

    # ---- /history ----
    @tree.command(name="history", description="確定済みの登録の変更履歴（監査ログ）")
    @app_commands.rename(entry_id="id")
    async def history_cmd(interaction: discord.Interaction, entry_id: int):
        rows = db.audit_log(entry_id, 10)
        e = db.entry(entry_id)
        if not rows:
            text = f"#{entry_id} の変更履歴はありません。" if e else f"#{entry_id} は見つからず、変更履歴もありません。"
            await interaction.response.send_message(
                text + "（記録するのは、確定済みへの修正・再読み取り・削除・返金の登録です）", ephemeral=True)
            return
        state = "" if e else "（削除済み）"
        em = discord.Embed(title=f"🕘 #{entry_id} の変更履歴{state}", color=discord.Color.blurple(),
                           description=diffing.clip_lines(
                               [diffing.audit_summary(r) for r in rows], 4000))
        em.set_footer(text="新しい順に最大10件")
        await interaction.response.send_message(embed=em, ephemeral=True)

    # ---- /refund ----
    async def refund_item_ac(interaction: discord.Interaction, current: str):
        try:
            eid = int(getattr(interaction.namespace, "id", None))
        except (TypeError, ValueError):
            return []
        state = db.refund_state(eid)
        if not state or state["entry"]["kind"] != "expense":
            return []
        out = []
        for n, it in enumerate(state["items"], 1):
            label = f"{n}. {it['name']} ¥{it['paid']:,}（返金できる残り ¥{it['remaining']:,}）"
            if current and current.lower() not in label.lower():
                continue
            out.append(app_commands.Choice(name=label[:100], value=it["id"]))
        return out[:25]

    @tree.command(name="refund", description="返品・返金を登録する（返金日の月に差し引く）")
    @app_commands.rename(entry_id="id", item="品目", amount="金額", day="日付", memo="メモ")
    @app_commands.describe(entry_id="元の支出のID（確定済み）", item="省略すると全体に按分",
                           amount="省略すると残り全額", day="お金が戻った日（省略で今日）",
                           memo="返品理由など")
    @app_commands.autocomplete(item=refund_item_ac)
    async def refund_cmd(interaction: discord.Interaction, entry_id: int, item: int | None = None,
                         amount: app_commands.Range[int, 1, 100_000_000] | None = None,
                         day: str | None = None,
                         memo: app_commands.Range[str, 1, 100] | None = None):
        today = bot.today()
        d = parse_date(day, today)
        if not d:
            await interaction.response.send_message("日付の形式が正しくありません。", ephemeral=True)
            return
        try:
            rid = db.create_refund(entry_id, d, amount=amount, item_id=item, memo=memo, today=today)
        except RefundError as ex:
            await interaction.response.send_message(f"❌ {ex}", ephemeral=True)
            return
        await post_refund(interaction, bot, rid)

    # ---- /summary ----
    @tree.command(name="summary", description="月の集計とグラフ")
    @app_commands.rename(month="年月")
    @app_commands.describe(month="2026-11 / 11 / 先月（省略で今月）")
    async def summary(interaction: discord.Interaction, month: str | None = None):
        ym = parse_month(month, bot.today())
        if not ym:
            await interaction.response.send_message("年月の形式が正しくありません（例: 2026-11）。", ephemeral=True)
            return
        await interaction.response.defer(thinking=True)
        rep = await reports.monthly(db, bot.ai, *ym, with_ai=False, today=bot.today())
        em = discord.Embed(title=rep.title, description=rep.body[:4096], color=discord.Color.blurple())
        files = [discord.File(buf, filename=name) for name, buf in rep.images]
        if files:
            em.set_image(url=f"attachment://{rep.images[0][0]}")
        await interaction.followup.send(embed=em, files=files)

    # ---- /ask ----
    @tree.command(name="ask", description="家計簿について AI に質問する")
    @app_commands.rename(question="質問")
    async def ask(interaction: discord.Interaction, question: str):
        await interaction.response.defer(thinking=True)
        today = bot.today()
        cur = stats.month_period(today.year, today.month)
        py, pm = stats.prev_month(today.year, today.month)
        prev = stats.month_period(py, pm)
        weeks = []
        for k in range(8):
            p = stats.last_week(today - timedelta(days=7 * k))
            weeks.append({"週": f"{p.start}〜{p.end}", "合計": stats.total(db, p),
                          "カテゴリ別": dict(stats.by_category(db, p))})
        context = {
            "今日": today.isoformat(),
            "月別（直近12か月）": stats.monthly_series(db, today.year, today.month, 12),
            "週別（直近8週・新しい順）": weeks,
            "今月の店別": [{"店": n, "金額": s, "回数": c} for n, s, c in stats.top_stores(db, cur, 15)],
            "先月の店別": [{"店": n, "金額": s, "回数": c} for n, s, c in stats.top_stores(db, prev, 15)],
            "今月の支払方法別": dict(stats.by_payment(db, cur)),
            "今月の値引きが多い店": dict(stats.top_discount_stores(db, cur, 5)),
            "今月の予算": [{k: b[k] for k in ("category", "budget", "spent")}
                        for b in stats.budget_status(db, today.year, today.month)],
            "サブスク": [
                {"名前": r["name"], "金額": r["amount"], "周期か月": r["interval_months"],
                 "次回請求日": r["next_billing_date"], "状態": r["status"],
                 "カテゴリ": r["category_name"], "支払方法": r["payment_name"]}
                for r in db.subscriptions(include_cancelled=True)
            ],
            "サブスク月換算固定費": subs.monthly_equivalent(db.subscriptions(include_cancelled=True)),
            "未確定の件数": db.q1("SELECT COUNT(*) AS n FROM entries WHERE status='pending'")["n"],
        }
        try:
            answer = await bot.ai.ask(question, context)
        except AIError as e:
            await interaction.followup.send(f"❌ {e}")
            return
        text = f"**Q. {question[:200]}**\n{answer}"
        for k in range(0, len(text), 2000):
            await interaction.followup.send(text[k:k + 2000])

    # ---- /budget ----
    @tree.command(name="budget", description="カテゴリ別の月予算を設定（0で解除）")
    @app_commands.rename(category="カテゴリ", amount="金額")
    @app_commands.autocomplete(category=category_ac)
    async def budget(interaction: discord.Interaction, category: str,
                     amount: app_commands.Range[int, 0, 100_000_000]):
        cid = db.category_id(category)
        if not cid:
            await interaction.response.send_message(f"カテゴリ「{category}」はありません。", ephemeral=True)
            return
        db.set_budget(cid, amount)
        today = bot.today()
        lines = [f"✅ {category} の月予算を {'解除しました' if amount == 0 else f'¥{amount:,} にしました'}。", ""]
        status = stats.budget_status(db, today.year, today.month)
        lines += ["**今月の予算**"] + ([
            f"・{b['category']}: ¥{b['spent']:,} / ¥{b['budget']:,}（{b['rate'] * 100:.0f}%）"
            for b in status] or ["（予算なし）"])
        await interaction.response.send_message("\n".join(lines))

    # ---- /sub ----
    sub_group = app_commands.Group(name="sub", description="サブスクリプションの管理")
    cycle_choices = [
        app_commands.Choice(name="毎月", value=1),
        app_commands.Choice(name="2か月ごと", value=2),
        app_commands.Choice(name="3か月ごと", value=3),
        app_commands.Choice(name="6か月ごと", value=6),
        app_commands.Choice(name="毎年", value=12),
    ]
    sub_status_label = {"active": "有効", "paused": "一時停止中", "cancelled": "解約済み"}

    def sub_choices(current: str, statuses: set[str] | None = None):
        out = []
        for r in db.subscriptions(include_cancelled=True):
            if statuses and r["status"] not in statuses:
                continue
            label = f"#{r['id']} {r['name']}（{sub_status_label[r['status']]}）"
            if current and current.lower() not in label.lower():
                continue
            out.append(app_commands.Choice(name=label[:100], value=r["id"]))
            if len(out) >= 25:
                break
        return out

    async def sub_ac(_: discord.Interaction, current: str):
        return sub_choices(current)

    async def sub_active_ac(_: discord.Interaction, current: str):
        return sub_choices(current, {"active"})

    async def sub_resume_ac(_: discord.Interaction, current: str):
        return sub_choices(current, {"paused", "cancelled"})

    async def sub_cancel_ac(_: discord.Interaction, current: str):
        return sub_choices(current, {"active", "paused"})

    def sub_embed(r, today: date) -> discord.Embed:
        next_date = date.fromisoformat(r["next_billing_date"])
        days = (next_date - today).days
        when = "今日" if days == 0 else f"あと{days}日" if days > 0 else f"{-days}日前"
        color = {"active": discord.Color.blurple(), "paused": discord.Color.orange(),
                 "cancelled": discord.Color.greyple()}[r["status"]]
        em = discord.Embed(title=f"🔁 #{r['id']} {r['name']}"[:256], color=color)
        em.add_field(name="金額・周期",
                     value=f"¥{r['amount']:,}／{subs.cycle_label(r['interval_months'])}")
        em.add_field(name="次回請求日", value=f"{next_date:%Y-%m-%d}（{when}）")
        em.add_field(name="状態", value=sub_status_label[r["status"]])
        em.add_field(name="カテゴリ", value=r["category_name"] or "未分類")
        em.add_field(name="支払方法", value=r["payment_name"] or "未設定")
        if r["trial_end_date"]:
            em.add_field(name="無料期間終了", value=r["trial_end_date"])
        if r["cancel_url"]:
            em.add_field(name="解約・管理ページ", value=r["cancel_url"][:1024], inline=False)
        if r["memo"]:
            em.add_field(name="メモ", value=r["memo"][:1024], inline=False)
        return em

    def valid_sub_url(url: str | None) -> bool:
        return not url or url.startswith(("https://", "http://"))

    @sub_group.command(name="add", description="サブスクを登録する")
    @app_commands.rename(name="名前", amount="金額", next_billing_date="次回請求日",
                         interval_months="周期", category="カテゴリ", payment="支払方法",
                         trial_end_date="無料期間終了日", cancel_url="解約url", memo="メモ")
    @app_commands.describe(
        amount="1回あたりの税込金額（720 / $22 / 22USD / 22ドル）", next_billing_date="2027-01-12 / 1/12 / 12日",
        category="省略でその他", payment="登録済みの支払方法",
        trial_end_date="2027-01-12 / 1/12 / 12日", cancel_url="解約・管理ページのURL")
    @app_commands.choices(interval_months=cycle_choices)
    @app_commands.autocomplete(category=category_ac, payment=payment_ac)
    async def sub_add(interaction: discord.Interaction,
                      name: app_commands.Range[str, 1, 100],
                      amount: str,
                      next_billing_date: str,
                      interval_months: app_commands.Choice[int],
                      category: str | None = None, payment: str | None = None,
                      trial_end_date: str | None = None, cancel_url: str | None = None,
                      memo: str | None = None):
        await interaction.response.defer(thinking=True)
        today = bot.today()
        next_date = parse_future_date(next_billing_date, today)
        trial_date = parse_future_date(trial_end_date, today) if trial_end_date else None
        cid = db.category_id(category) if category else db.other_category_id()
        pid = db.find_payment_method(payment) if payment else None
        errors = []
        if not next_date:
            errors.append("次回請求日の形式が正しくありません（例: 2027-01-12 / 1/12 / 12日）。")
        if trial_end_date and not trial_date:
            errors.append("無料期間終了日の形式が正しくありません。")
        if category and not cid:
            errors.append(f"カテゴリ「{category}」はありません。")
        if payment and not pid:
            errors.append(f"支払方法「{payment}」は未登録です。`/payment add` で追加してください。")
        if not valid_sub_url(cancel_url):
            errors.append("解約URLは http:// または https:// で始めてください。")
        resolved = None
        try:
            resolved = await resolve_amount_input(amount)
        except (ValueError, ExchangeRateError) as e:
            errors.append(str(e))
        if errors:
            await interaction.followup.send("\n".join(errors), ephemeral=True)
            return
        assert resolved is not None
        sub_id = db.create_subscription({
            "name": name, "amount": resolved.yen, "interval_months": interval_months.value,
            "next_billing_date": next_date, "category_id": cid, "payment_method_id": pid,
            "trial_end_date": trial_date, "cancel_url": cancel_url,
            "memo": merge_conversion_memo(memo, resolved.note),
        })
        r = db.subscription(sub_id)
        notes = []
        if resolved.note:
            notes.append(resolved.note)
        if next_date <= today:
            notes.append("請求日を過ぎているため、次の定期処理で確認画面を出します。")
        await interaction.followup.send(
            "✅ サブスクを登録しました。" + ("\n" + "\n".join(notes) if notes else ""),
            embed=sub_embed(r, today))

    @sub_group.command(name="list", description="サブスク一覧と固定費の合計")
    @app_commands.rename(include_cancelled="解約済みも表示")
    async def sub_list(interaction: discord.Interaction, include_cancelled: bool = False):
        today = bot.today()
        all_rows = db.subscriptions(include_cancelled=True)
        rows = all_rows if include_cancelled else [r for r in all_rows if r["status"] != "cancelled"]
        if not rows:
            await interaction.response.send_message(
                "サブスクはまだ登録されていません。`/sub add` で登録できます。", ephemeral=True)
            return
        next_amount, next_count = subs.scheduled_next_days(all_rows, today, 30)
        lines = []
        for r in rows:
            next_date = date.fromisoformat(r["next_billing_date"])
            days = (next_date - today).days
            when = "今日" if days == 0 else f"あと{days}日" if days > 0 else f"{-days}日前"
            mark = {"active": "🔁", "paused": "⏸️", "cancelled": "🛑"}[r["status"]]
            trial = f"　無料期間〜{r['trial_end_date']}" if r["trial_end_date"] else ""
            lines.append(
                f"{mark} `#{r['id']}` **{r['name'][:40]}**　¥{r['amount']:,}／"
                f"{subs.cycle_label(r['interval_months'])}　次回 {next_date:%Y-%m-%d}（{when}）"
                f"　[{r['category_name'] or '未分類'}]{trial}")
        body = "\n".join(lines)
        if len(body) > 3500:
            body = body[:3500] + "\n…（多いため省略。`/sub show ID` で個別に確認できます）"
        em = discord.Embed(title="🔁 サブスク一覧", description=body, color=discord.Color.blurple())
        em.add_field(name="今後30日の請求予定", value=f"¥{next_amount:,}（{next_count}回）")
        em.add_field(name="月換算固定費", value=f"¥{subs.monthly_equivalent(all_rows):,}")
        em.add_field(name="年換算", value=f"¥{subs.annual_equivalent(all_rows):,}")
        em.set_footer(text="請求日変更は /sub edit ID 次回請求日:2027-02-15")
        await interaction.response.send_message(embed=em)

    @sub_group.command(name="show", description="サブスクの詳細と請求履歴")
    @app_commands.rename(subscription_id="id")
    @app_commands.autocomplete(subscription_id=sub_ac)
    async def sub_show(interaction: discord.Interaction, subscription_id: int):
        r = db.subscription(subscription_id)
        if not r:
            await interaction.response.send_message(f"#{subscription_id} は見つかりません。", ephemeral=True)
            return
        em = sub_embed(r, bot.today())
        charges = db.subscription_charges(subscription_id, 5)
        if charges:
            label = {"pending": "📝 確認待ち", "confirmed": "✅ 登録済み",
                     "skipped": "⏭️ 請求なし", "cancelled": "🛑 解約"}
            em.add_field(
                name="最近の請求",
                value="\n".join(
                    f"・{c['billing_date']}　¥{c['amount']:,}　{label[c['status']]}"
                    for c in charges),
                inline=False)
        await interaction.response.send_message(embed=em)

    @sub_group.command(name="edit", description="サブスクの請求日・金額などを変更する")
    @app_commands.rename(subscription_id="id", name="名前", amount="金額",
                         next_billing_date="次回請求日", interval_months="周期",
                         category="カテゴリ", payment="支払方法",
                         trial_end_date="無料期間終了日", cancel_url="解約url", memo="メモ")
    @app_commands.describe(
        amount="720 / $22 / 22USD / 22ドル",
        next_billing_date="2027-02-15 / 2/15 / 15日",
        payment="消すときは「なし」", trial_end_date="消すときは「なし」",
        cancel_url="消すときは「なし」", memo="消すときは「なし」")
    @app_commands.choices(interval_months=cycle_choices)
    @app_commands.autocomplete(subscription_id=sub_ac, category=category_ac, payment=payment_ac)
    async def sub_edit(interaction: discord.Interaction, subscription_id: int,
                       name: str | None = None,
                       amount: str | None = None,
                       next_billing_date: str | None = None,
                       interval_months: app_commands.Choice[int] | None = None,
                       category: str | None = None, payment: str | None = None,
                       trial_end_date: str | None = None, cancel_url: str | None = None,
                       memo: str | None = None):
        r = db.subscription(subscription_id)
        if not r:
            await interaction.response.send_message(f"#{subscription_id} は見つかりません。", ephemeral=True)
            return
        if all(v is None for v in (name, amount, next_billing_date, interval_months, category,
                                   payment, trial_end_date, cancel_url, memo)):
            await interaction.response.send_message("変更する項目を1つ以上指定してください。", ephemeral=True)
            return
        await interaction.response.defer(thinking=True)
        today = bot.today()
        fields: dict = {}
        errors = []
        if name is not None:
            if not 1 <= len(name.strip()) <= 100:
                errors.append("名前は1〜100文字で入力してください。")
            else:
                fields["name"] = name.strip()
        conversion_note = None
        if amount is not None:
            try:
                resolved = await resolve_amount_input(amount)
                fields["amount"] = resolved.yen
                conversion_note = resolved.note
            except (ValueError, ExchangeRateError) as e:
                errors.append(str(e))
        if interval_months is not None:
            fields["interval_months"] = interval_months.value
        if next_billing_date is not None:
            next_date = parse_future_date(next_billing_date, today)
            if not next_date:
                errors.append("次回請求日の形式が正しくありません（例: 2027-02-15 / 2/15 / 15日）。")
            else:
                fields["next_billing_date"] = next_date
                fields["anchor_day"] = next_date.day
        if category is not None:
            cid = db.category_id(category)
            if not cid:
                errors.append(f"カテゴリ「{category}」はありません。")
            else:
                fields["category_id"] = cid
        if payment is not None:
            if payment.strip() in ("なし", "-", "未設定"):
                fields["payment_method_id"] = None
            else:
                pid = db.find_payment_method(payment)
                if not pid:
                    errors.append(f"支払方法「{payment}」は未登録です。")
                else:
                    fields["payment_method_id"] = pid
        if trial_end_date is not None:
            if trial_end_date.strip() in ("なし", "-", "未設定"):
                fields["trial_end_date"] = None
            else:
                trial_date = parse_future_date(trial_end_date, today)
                if not trial_date:
                    errors.append("無料期間終了日の形式が正しくありません。")
                else:
                    fields["trial_end_date"] = trial_date
        if cancel_url is not None:
            if cancel_url.strip() in ("なし", "-", "未設定"):
                fields["cancel_url"] = None
            elif not valid_sub_url(cancel_url.strip()):
                errors.append("解約URLは http:// または https:// で始めてください。")
            else:
                fields["cancel_url"] = cancel_url.strip()
        if memo is not None:
            fields["memo"] = None if memo.strip() in ("なし", "-", "未設定") else memo.strip()
        if conversion_note:
            base_memo = fields.get("memo", r["memo"])
            fields["memo"] = merge_conversion_memo(base_memo, conversion_note)
        if errors:
            await interaction.followup.send("\n".join(errors), ephemeral=True)
            return
        db.update_subscription(subscription_id, **fields)
        updated = db.subscription(subscription_id)
        notes = []
        if conversion_note:
            notes.append(conversion_note)
        if next_billing_date is not None:
            notes.append("次回請求日を変更しました。以後の請求もこの日を基準にします。")
            if updated["status"] == "active" and date.fromisoformat(updated["next_billing_date"]) <= today:
                notes.append("請求日を過ぎているため、次の定期処理で確認画面を出します。")
            if updated["status"] != "active":
                notes.append(f"現在は{sub_status_label[updated['status']]}のため、再開するまで請求確認は出しません。")
        if any(c["status"] == "pending" for c in db.subscription_charges(subscription_id, 20)):
            notes.append("既に出ている確認待ちの請求は変更されません。")
        await interaction.followup.send(
            "✅ 変更しました。" + ("\n" + "\n".join(notes) if notes else ""),
            embed=sub_embed(updated, today))

    @sub_group.command(name="pause", description="サブスクを一時停止する")
    @app_commands.rename(subscription_id="id")
    @app_commands.autocomplete(subscription_id=sub_active_ac)
    async def sub_pause(interaction: discord.Interaction, subscription_id: int):
        r = db.subscription(subscription_id)
        if not r or r["status"] != "active":
            await interaction.response.send_message("有効なサブスクが見つかりません。", ephemeral=True)
            return
        db.update_subscription(subscription_id, status="paused")
        await interaction.response.send_message(
            "⏸️ 一時停止しました。既に出ている確認待ちはそのまま処理できます。",
            embed=sub_embed(db.subscription(subscription_id), bot.today()))

    @sub_group.command(name="resume", description="一時停止・解約済みのサブスクを再開する")
    @app_commands.rename(subscription_id="id", next_billing_date="次回請求日")
    @app_commands.describe(next_billing_date="省略時は、過ぎた分を飛ばして次に来る請求日")
    @app_commands.autocomplete(subscription_id=sub_resume_ac)
    async def sub_resume(interaction: discord.Interaction, subscription_id: int,
                         next_billing_date: str | None = None):
        r = db.subscription(subscription_id)
        if not r or r["status"] == "active":
            await interaction.response.send_message("再開できるサブスクが見つかりません。", ephemeral=True)
            return
        today = bot.today()
        if next_billing_date:
            next_date = parse_future_date(next_billing_date, today)
            if not next_date:
                await interaction.response.send_message("次回請求日の形式が正しくありません。", ephemeral=True)
                return
            anchor = next_date.day
        else:
            next_date = subs.advance_until(
                date.fromisoformat(r["next_billing_date"]), int(r["interval_months"]),
                int(r["anchor_day"]), today)
            anchor = int(r["anchor_day"])
        db.update_subscription(subscription_id, status="active", next_billing_date=next_date,
                               anchor_day=anchor, cancelled_at=None)
        await interaction.response.send_message(
            "✅ 再開しました。", embed=sub_embed(db.subscription(subscription_id), today))

    @sub_group.command(name="cancel", description="サブスクを解約済みにする")
    @app_commands.rename(subscription_id="id")
    @app_commands.autocomplete(subscription_id=sub_cancel_ac)
    async def sub_cancel(interaction: discord.Interaction, subscription_id: int):
        r = db.subscription(subscription_id)
        if not r or r["status"] == "cancelled":
            await interaction.response.send_message("解約できるサブスクが見つかりません。", ephemeral=True)
            return
        from .db import now_iso
        db.update_subscription(subscription_id, status="cancelled", cancelled_at=now_iso())
        await interaction.response.send_message(
            "🛑 解約済みにしました。今後の通知と請求確認は出しません。"
            "既に出ている確認待ちがあれば、最後の請求として処理できます。",
            embed=sub_embed(db.subscription(subscription_id), bot.today()))

    @sub_group.command(name="delete", description="サブスクの契約自体を削除する")
    @app_commands.rename(subscription_id="id", confirm="確認")
    @app_commands.describe(confirm="削除する場合は true")
    @app_commands.autocomplete(subscription_id=sub_ac)
    async def sub_delete(interaction: discord.Interaction, subscription_id: int, confirm: bool = False):
        r = db.subscription(subscription_id)
        if not r:
            await interaction.response.send_message(f"#{subscription_id} は見つかりません。", ephemeral=True)
            return
        if not confirm:
            await interaction.response.send_message(
                f"#{subscription_id}「{r['name']}」を削除します。確定済みの支出は家計簿に残りますが、"
                "契約と請求履歴、未処理の確認待ちは消えます。よければ `確認:true` を付けて実行してください。",
                ephemeral=True)
            return
        # 削除後は確認待ちの投稿先が分からなくなるので、先に取っておく
        messages = [(m["channel_id"], m["message_id"]) for m in db.pending_charge_messages(subscription_id)]
        db.delete_subscription(subscription_id)
        await interaction.response.send_message(f"🗑️ #{subscription_id}「{r['name']}」を削除しました。")
        # 残った確認待ちのボタンを外す（失敗しても削除は成功扱い。ログのみ）
        for channel_id, message_id in messages:
            await strip_message_view(
                bot, channel_id, message_id,
                f"🗑️ サブスク #{subscription_id}「{r['name']}」は削除されました（この確認待ちも削除済み）。")

    tree.add_command(sub_group)

    # ---- /category ----
    cat = app_commands.Group(name="category", description="カテゴリの追加・変更")

    @cat.command(name="list", description="カテゴリ一覧")
    async def cat_list(interaction: discord.Interaction):
        budgets = {b["name"]: b["monthly_amount"] for b in db.budgets()}
        lines = [f"{i}. {n}" + (f"（予算 ¥{budgets[n]:,}）" if n in budgets else "")
                 for i, n in enumerate(db.category_names(), 1)]
        await interaction.response.send_message("\n".join(lines))

    @cat.command(name="add", description="カテゴリを追加")
    @app_commands.rename(name="名前")
    async def cat_add(interaction: discord.Interaction, name: app_commands.Range[str, 1, 30]):
        if db.category_id(name):
            await interaction.response.send_message("同じ名前があります。", ephemeral=True)
            return
        db.add_category(name.strip())
        await interaction.response.send_message(f"✅ カテゴリ「{name}」を追加しました。")

    @cat.command(name="rename", description="カテゴリの名前を変更")
    @app_commands.rename(old="今の名前", new="新しい名前")
    @app_commands.autocomplete(old=category_ac)
    async def cat_rename(interaction: discord.Interaction, old: str, new: app_commands.Range[str, 1, 30]):
        if db.category_id(new):
            await interaction.response.send_message("同じ名前があります。", ephemeral=True)
            return
        ok = db.rename_category(old, new.strip())
        await interaction.response.send_message(
            f"✅ 「{old}」→「{new}」に変更しました。" if ok else f"「{old}」はありません。")

    @cat.command(name="move", description="カテゴリの並び順を変更")
    @app_commands.rename(name="名前", position="何番目")
    @app_commands.autocomplete(name=category_ac)
    async def cat_move(interaction: discord.Interaction, name: str, position: app_commands.Range[int, 1, 100]):
        ok = db.move_category(name, position)
        await interaction.response.send_message(
            ("✅ 並び順: " + " / ".join(db.category_names())) if ok else f"「{name}」はありません。")

    tree.add_command(cat)

    # ---- /payment ----
    pay = app_commands.Group(name="payment", description="支払方法の追加・変更")
    kind_choices = [app_commands.Choice(name=k, value=k) for k in PAYMENT_KINDS]

    @pay.command(name="list", description="支払方法一覧")
    async def pay_list(interaction: discord.Interaction):
        lines = [f"・{r['name']}（{r['kind']}）" for r in db.payment_methods()]
        await interaction.response.send_message("\n".join(lines) or "なし")

    @pay.command(name="add", description="支払方法を追加（例: 楽天カード / カード）")
    @app_commands.rename(name="名前", kind="種別")
    @app_commands.choices(kind=kind_choices)
    async def pay_add(interaction: discord.Interaction, name: app_commands.Range[str, 1, 40],
                      kind: app_commands.Choice[str]):
        if db.payment_method_id(name):
            await interaction.response.send_message("同じ名前があります。", ephemeral=True)
            return
        db.add_payment_method(name.strip(), kind.value)
        await interaction.response.send_message(f"✅ 支払方法「{name}」（{kind.value}）を追加しました。")

    @pay.command(name="edit", description="支払方法の名前・種別を変更")
    @app_commands.rename(old="今の名前", new="新しい名前", kind="種別")
    @app_commands.autocomplete(old=payment_ac)
    @app_commands.choices(kind=kind_choices)
    async def pay_edit(interaction: discord.Interaction, old: str, new: str | None = None,
                       kind: app_commands.Choice[str] | None = None):
        if new and db.payment_method_id(new) and new != old:
            await interaction.response.send_message("同じ名前があります。", ephemeral=True)
            return
        ok = db.update_payment_method(old, new.strip() if new else None, kind.value if kind else None)
        await interaction.response.send_message("✅ 変更しました。" if ok else f"「{old}」はありません。")

    tree.add_command(pay)

    # ---- /config ----
    conf = app_commands.Group(name="config", description="Botの設定")

    @conf.command(name="channel", description="用途ごとのチャンネルを設定")
    @app_commands.rename(kind="用途", channel="チャンネル")
    @app_commands.choices(kind=[app_commands.Choice(name="#receipt（登録）", value="receipt"),
                                app_commands.Choice(name="#report（週報・月報）", value="report"),
                                app_commands.Choice(name="#alert（通知）", value="alert")])
    async def conf_channel(interaction: discord.Interaction, kind: app_commands.Choice[str],
                           channel: discord.TextChannel):
        db.set_setting(f"{kind.value}_channel_id", str(channel.id))
        await interaction.response.send_message(f"✅ {kind.name} を {channel.mention} にしました。")

    @conf.command(name="report_hour", description="週報・月報を送る時刻（時）")
    @app_commands.rename(hour="時")
    async def conf_hour(interaction: discord.Interaction, hour: app_commands.Range[int, 0, 23]):
        db.set_setting("report_hour", str(hour))
        await interaction.response.send_message(f"✅ 週報・月報は {hour}:00 以降に送ります。")

    @conf.command(name="show", description="今の設定")
    async def conf_show(interaction: discord.Interaction):
        if bot.cfg.ai_provider == "gemini":
            ai_desc = f"Gemini（{bot.ai.model}、無料枠）"
        else:
            ai_desc = (f"Claude（読み取り {bot.cfg.model_extract} ／ 軽い処理 {bot.cfg.model_light} ／ "
                       f"分析 {bot.cfg.model_analysis}）")
        def ch(k):
            cid = bot.channel_id(k)
            return f"<#{cid}>" if cid else "未設定"
        await interaction.response.send_message(
            f"#receipt: {ch('receipt')}\n#report: {ch('report')}\n#alert: {ch('alert')}\n"
            f"レポート時刻: {bot.report_hour()}:00（{bot.cfg.timezone.key}）\n"
            f"AI: {ai_desc}\n画像の投稿だけで読み取り: {'ON' if bot.cfg.upload_by_message else 'OFF'}",
            ephemeral=True)

    @conf.command(name="report_now", description="週報・月報を今すぐ送る（テスト用）")
    @app_commands.rename(kind="種類")
    @app_commands.choices(kind=[app_commands.Choice(name="週報（先週）", value="weekly"),
                                app_commands.Choice(name="月報（先月）", value="monthly")])
    async def conf_report_now(interaction: discord.Interaction, kind: app_commands.Choice[str]):
        ch = await bot.get_text_channel("report")
        if not ch:
            await interaction.response.send_message("#report チャンネルが未設定です。", ephemeral=True)
            return
        await interaction.response.defer(thinking=True, ephemeral=True)
        today = bot.today()
        if kind.value == "weekly":
            rep = await reports.weekly(db, bot.ai, today)
        else:
            rep = await reports.monthly(db, bot.ai, *stats.prev_month(today.year, today.month), today=today)
        await send_report(ch, rep)
        await interaction.followup.send(f"✅ {ch.mention} に送りました。", ephemeral=True)

    tree.add_command(conf)
