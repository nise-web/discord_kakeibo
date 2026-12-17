"""Claude API の呼び出し。AIには「読む」「分類する」「コメントする」だけをさせる。"""
from __future__ import annotations

import base64
import json
import logging
from typing import Any

import anthropic

log = logging.getLogger(__name__)

# サーバー側フォールバック：安全分類器が断ったとき、推奨モデルで自動的にやり直す
FALLBACK_BETA = "server-side-fallback-2026-07-01"


class AIError(Exception):
    pass


class QuotaError(AIError):
    """日次の回数制限（翌日リセットまで回復しない）。"""


class RateLimitError(AIError):
    """短時間のレート制限（数十秒〜数分で回復）。"""


class TransientAIError(AIError):
    """一時的な障害（5xx・接続エラー・タイムアウト）。"""


def _nullable(t: str, **kw) -> dict:
    return {"type": [t, "null"], **kw}


EXTRACT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["document_type", "store", "date", "payment_method", "payment_text",
                 "points_used", "tax_mode", "total", "lines", "notes"],
    "properties": {
        "document_type": {"type": "string", "enum": ["receipt", "online", "not_receipt"]},
        "store": _nullable("string"),
        "date": _nullable("string", description="YYYY-MM-DD。ネット注文は注文日"),
        "payment_method": _nullable("string", description="登録済み支払方法の名前のどれか。判断できなければ null"),
        "payment_text": _nullable("string", description="レシートに印字された支払方法の表記そのまま"),
        "points_used": {"type": "integer", "description": "ポイントで支払った額。なければ0"},
        "tax_mode": {"type": "string", "enum": ["inclusive", "exclusive"]},
        "total": _nullable("integer", description="税込の合計（ポイント利用前）。印字のまま"),
        "lines": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["kind", "name", "amount", "quantity", "tax_rate", "category"],
                "properties": {
                    "kind": {"type": "string", "enum": ["item", "item_discount", "total_discount", "fee"]},
                    "name": {"type": "string"},
                    "amount": {"type": "integer", "description": "印字の金額そのまま（値引きは正の数）"},
                    "quantity": {"type": "integer"},
                    "tax_rate": {"type": "integer", "enum": [0, 8, 10]},
                    "category": _nullable("string"),
                },
            },
        },
        "notes": _nullable("string", description="読みにくかった箇所など"),
    },
}

EXTRACT_SYSTEM = """あなたはレシート・領収書・ネット注文画面の読み取り係です。
書いてある文字と数字をそのまま書き写してください。計算・合算・税込換算は一切しないでください（後でプログラムが計算します）。

ルール:
- lines には印字の上から順に行を入れる。
  - kind="item": 商品。amount はその行に印字された金額（数量込みの行金額）。quantity は印字された個数（なければ1）。
  - kind="item_discount": 直前の商品に対する値引き・割引行（「値引」「割引」「半額」など）。amount は正の数で。
  - kind="total_discount": レシート全体へのクーポン・割引。amount は正の数で。
  - kind="fee": 送料・手数料など（ネット注文）。
  - 小計・合計・税額・預り金・お釣り・ポイント残高の行は lines に入れない。
- tax_rate: 軽減税率マーク（※・*・軽 など）や「8%対象」の表示がある商品は 8、それ以外は 10。非課税なら 0。
- tax_mode: 商品の金額が税抜で、最後に消費税が加算されている（外税）なら "exclusive"、税込表示（内税）なら "inclusive"。
- total: 支払うべき税込の合計（ポイント利用で差し引く前）。読めなければ null。
- points_used: 「ポイント利用」「ポイント値引」などポイントで支払った額。
- payment_method: 支払方法の表記（VISA, PayPay, Suica など）から、登録済みの支払方法リストのどれに当たるか推定して名前を入れる。当てはまるものがなければ null。
- payment_text: 支払方法の表記をそのまま。
- category: 各商品のカテゴリをカテゴリ一覧から1つ選ぶ。送料・手数料は商品の主なカテゴリか「その他」。
- document_type: 注文確認メール・注文履歴・ネットの領収書なら "online"（date は注文日）、紙のレシートなら "receipt"、レシートでなければ "not_receipt"。
"""


CATEGORY_SYSTEM = "家計簿の支出の内容から、最も当てはまるカテゴリを一覧から1つ選んでください。"
WEEKLY_SYSTEM = ("家計簿の週次集計です。この週の支出を、日本語で3行（各行40字程度）にまとめてください。"
                 "数字は集計値をそのまま使い、自分で計算し直さないでください。前置きや見出しは不要です。")
MONTHLY_SYSTEM = ("家計簿の月次集計です。日本語で、(1)この月の支出の分析（前月比・前年同月比・カテゴリの偏り・値引き）と、"
                  "(2)来月に向けた具体的な改善の提案を、合わせて600字以内で書いてください。"
                  "数字は集計値をそのまま使い、自分で計算し直さないでください。Discordに投稿するので見出しは**太字**程度に。")
ASK_SYSTEM = ("あなたは家計簿のアシスタントです。渡された集計データ（SQLで集計済み、金額は税込の円）だけを根拠に、"
              "日本語で簡潔に答えてください。データにないことは推測せず「データからは分かりません」と言ってください。"
              "回答は1500字以内、Discordのマークダウンで。")


def extract_prompt(categories: list[str], payment_methods: list[str], today: str) -> str:
    return (
        f"今日の日付: {today}\n"
        f"カテゴリ一覧: {json.dumps(categories, ensure_ascii=False)}\n"
        f"登録済みの支払方法: {json.dumps(payment_methods, ensure_ascii=False)}\n"
        "このレシートを読み取ってください。"
    )


def category_schema(categories: list[str]) -> dict:
    return {
        "type": "object", "additionalProperties": False, "required": ["category"],
        "properties": {"category": {"type": "string", "enum": categories}},
    }


def ask_prompt(question: str, context: dict) -> str:
    return f"集計データ:\n{json.dumps(context, ensure_ascii=False, indent=1)}\n\n質問: {question}"


def _text_of(resp) -> str:
    if resp.stop_reason == "refusal":
        raise AIError("AIが読み取りを断りました。")
    if resp.stop_reason == "max_tokens":
        raise AIError("AIの出力が長すぎて途中で切れました。")
    parts = [b.text for b in resp.content if getattr(b, "type", None) == "text"]
    if not parts:
        raise AIError("AIから応答がありませんでした。")
    return "".join(parts)


def _supports_fallback(model: str) -> bool:
    # Haiku にはサーバー側フォールバックがない
    return "haiku" not in model


class AI:
    def __init__(self, extract_model: str, light_model: str, analysis_model: str):
        self.extract_model = extract_model    # レシート読み取り
        self.light_model = light_model        # カテゴリ推定・週報
        self.analysis_model = analysis_model  # 月報・/ask
        self.client = anthropic.AsyncAnthropic()
        # API を呼ぶ直前に毎回呼ぶ関数（Bot が回数の記録に使う）。失敗した呼び出しも数える。
        # SDK 内の自動リトライは外から見えないため1回と数える。
        self.on_call = None

    async def _create(self, *, model: str, effort: str, max_tokens: int, system: str,
                      messages: list, schema: dict | None = None):
        output_config: dict[str, Any] = {"effort": effort}
        if schema is not None:
            output_config["format"] = {"type": "json_schema", "schema": schema}
        extra: dict[str, Any] = {}
        if _supports_fallback(model):
            extra = {"betas": [FALLBACK_BETA], "fallbacks": "default"}
        if self.on_call is not None:
            try:
                self.on_call()
            except Exception:
                log.exception("AI呼び出し回数の記録に失敗")
        try:
            resp = await self.client.beta.messages.create(
                model=model,
                max_tokens=max_tokens,
                system=system,
                messages=messages,
                output_config=output_config,
                **extra,
            )
            return resp
        except anthropic.RateLimitError as e:
            raise RateLimitError("APIのレート制限に達しました。少し待ってからやり直してください。") from e
        except anthropic.AuthenticationError as e:
            raise AIError("APIキーが正しくありません（.env の ANTHROPIC_API_KEY を確認）。") from e
        except anthropic.APIStatusError as e:
            if e.status_code >= 500:
                raise TransientAIError(f"APIエラー（{e.status_code}）: {e.message}") from e
            raise AIError(f"APIエラー（{e.status_code}）: {e.message}") from e
        except anthropic.APIConnectionError as e:
            raise TransientAIError("APIに接続できませんでした。") from e

    async def extract_receipt(self, data: bytes, media_type: str, categories: list[str],
                              payment_methods: list[str], today: str) -> tuple[dict, str]:
        """画像/PDF を読んで (dict, 生JSON文字列) を返す。"""
        if media_type == "application/pdf":
            block = {"type": "document",
                     "source": {"type": "base64", "media_type": media_type,
                                "data": base64.standard_b64encode(data).decode()}}
        else:
            block = {"type": "image",
                     "source": {"type": "base64", "media_type": media_type,
                                "data": base64.standard_b64encode(data).decode()}}
        prompt = extract_prompt(categories, payment_methods, today)
        resp = await self._create(
            model=self.extract_model,
            effort="medium", max_tokens=16000, system=EXTRACT_SYSTEM, schema=EXTRACT_SCHEMA,
            messages=[{"role": "user", "content": [block, {"type": "text", "text": prompt}]}],
        )
        text = _text_of(resp)
        try:
            return json.loads(text), text
        except json.JSONDecodeError as e:
            raise AIError("AIの出力をJSONとして読めませんでした。") from e

    async def guess_category(self, description: str, store: str, categories: list[str]) -> str | None:
        resp = await self._create(
            model=self.light_model, effort="low", max_tokens=2000,
            system=CATEGORY_SYSTEM, schema=category_schema(categories),
            messages=[{"role": "user", "content": f"内容: {description}\n店: {store or '不明'}"}],
        )
        try:
            cat = json.loads(_text_of(resp))["category"]
        except (AIError, json.JSONDecodeError, KeyError):
            return None
        return cat if cat in categories else None

    async def comment(self, kind: str, stats: dict) -> str:
        """週報・月報のコメント。stats は SQL で集計済みの数字。"""
        instr = WEEKLY_SYSTEM if kind == "weekly" else MONTHLY_SYSTEM
        resp = await self._create(
            model=self.light_model if kind == "weekly" else self.analysis_model,
            effort="low" if kind == "weekly" else "medium", max_tokens=8000, system=instr,
            messages=[{"role": "user", "content": json.dumps(stats, ensure_ascii=False, indent=1)}],
        )
        return _text_of(resp).strip()

    async def ask(self, question: str, context: dict) -> str:
        resp = await self._create(
            model=self.analysis_model, effort="medium", max_tokens=8000, system=ASK_SYSTEM,
            messages=[{"role": "user", "content": ask_prompt(question, context)}],
        )
        return _text_of(resp).strip()
