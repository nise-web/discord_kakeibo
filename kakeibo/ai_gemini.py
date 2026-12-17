"""Gemini API 版（無料枠用）。kakeibo.ai.AI と同じメソッドを持つ。

注意: 無料枠では、送った内容（レシート画像を含む）が Google の製品改善に使われ、人が見ることもある。
"""
from __future__ import annotations

import json
import logging
from typing import Any

from google import genai
from google.genai import errors, types

from .ai import (ASK_SYSTEM, CATEGORY_SYSTEM, EXTRACT_SCHEMA, EXTRACT_SYSTEM, MONTHLY_SYSTEM,
                 WEEKLY_SYSTEM, AIError, QuotaError, RateLimitError, TransientAIError, ask_prompt,
                 category_schema, extract_prompt)

log = logging.getLogger(__name__)

DEFAULT_MODEL = "gemini-flash-latest"


def to_gemini_schema(s: Any) -> Any:
    """JSON Schema を Gemini の response_schema（OpenAPI のサブセット）に変換する。

    - "type": ["string", "null"] → "type": "string", "nullable": true
    - additionalProperties は使えないので外す
    - 数値の enum は使えないので外す（説明文で伝える）
    """
    if isinstance(s, list):
        return [to_gemini_schema(x) for x in s]
    if not isinstance(s, dict):
        return s
    out: dict[str, Any] = {}
    for k, v in s.items():
        if k == "additionalProperties":
            continue
        if k == "type" and isinstance(v, list):
            rest = [t for t in v if t != "null"]
            out["type"] = rest[0] if rest else "string"
            if "null" in v:
                out["nullable"] = True
        elif k == "enum" and s.get("type") in ("integer", "number"):
            out["description"] = (s.get("description", "") + f" 値は {v} のどれか").strip()
        elif k in ("properties",):
            out[k] = {pk: to_gemini_schema(pv) for pk, pv in v.items()}
        elif k == "items":
            out[k] = to_gemini_schema(v)
        elif k == "description" and "description" in out:
            continue
        else:
            out[k] = v
    if "properties" in out:
        out["propertyOrdering"] = list(out["properties"])
    return out


class GeminiAI:
    def __init__(self, api_key: str, model: str, *, timeout_s: int = 180, attempts: int = 2):
        self.model = model or DEFAULT_MODEL
        # API を呼ぶ直前に毎回呼ぶ関数（Bot が回数の記録に使う）。失敗した呼び出しも数える。
        # 例外は握りつぶす。SDK 内の自動リトライ（attempts）は外から見えないため1回と数える
        # （実際の消費は表示より多いことがある）。
        self.on_call = None
        # ライブラリ既定の自動リトライ（429で最大5回）だと回数制限のとき長く固まるので、回数と時間を絞る
        self.client = genai.Client(api_key=api_key, http_options=types.HttpOptions(
            timeout=timeout_s * 1000,
            retry_options=types.HttpRetryOptions(attempts=attempts)))

    async def _generate(self, *, system: str, contents: list, max_tokens: int,
                        schema: dict | None = None) -> str:
        cfg: dict[str, Any] = {"system_instruction": system, "max_output_tokens": max_tokens}
        if schema is not None:
            cfg["response_mime_type"] = "application/json"
            cfg["response_schema"] = to_gemini_schema(schema)
        # 成功・失敗にかかわらず、呼び出しを試みた時点で数える（429 などでも枠を消費しうるため）
        if self.on_call is not None:
            try:
                self.on_call()
            except Exception:
                log.exception("AI呼び出し回数の記録に失敗")
        try:
            resp = await self.client.aio.models.generate_content(
                model=self.model, contents=contents, config=types.GenerateContentConfig(**cfg))
        except errors.APIError as e:
            if e.code == 429:
                # 分あたりの制限（…PerMinute…）なら短時間で回復、それ以外は日次の回数制限とみなす
                detail = " ".join(str(x) for x in (e, getattr(e, "details", None), getattr(e, "message", None))
                                  if x is not None)
                cls = RateLimitError if "PerMinute" in detail else QuotaError
                raise cls("Gemini の無料枠の回数制限に達しました。少し（または翌日まで）待ってください。") from e
            if e.code in (400, 403) and "API key" in str(e):
                raise AIError("Gemini の APIキーが正しくありません（.env の GEMINI_API_KEY を確認）。") from e
            if e.code == 404:
                raise AIError(f"Gemini のモデル {self.model} が見つかりません（.env の GEMINI_MODEL を確認）。") from e
            if e.code in (500, 502, 503, 504):
                raise TransientAIError(f"Gemini APIエラー（{e.code}）: {e.message}") from e
            raise AIError(f"Gemini APIエラー（{e.code}）: {e.message}") from e
        except TimeoutError as e:
            raise TransientAIError("Gemini の応答が時間内に返ってきませんでした。") from e
        except Exception as e:  # 通信エラーなど
            raise TransientAIError(f"Gemini APIに接続できませんでした: {e}") from e
        text = resp.text
        if not text:
            reason = resp.candidates[0].finish_reason if resp.candidates else "不明"
            raise AIError(f"Gemini から応答がありませんでした（{reason}）。")
        return text

    async def extract_receipt(self, data: bytes, media_type: str, categories: list[str],
                              payment_methods: list[str], today: str) -> tuple[dict, str]:
        text = await self._generate(
            system=EXTRACT_SYSTEM, schema=EXTRACT_SCHEMA, max_tokens=16000,
            contents=[types.Part.from_bytes(data=data, mime_type=media_type),
                      extract_prompt(categories, payment_methods, today)])
        try:
            return json.loads(text), text
        except json.JSONDecodeError as e:
            raise AIError("AIの出力をJSONとして読めませんでした。") from e

    async def guess_category(self, description: str, store: str, categories: list[str]) -> str | None:
        try:
            text = await self._generate(system=CATEGORY_SYSTEM, schema=category_schema(categories),
                                        max_tokens=2000,
                                        contents=[f"内容: {description}\n店: {store or '不明'}"])
            cat = json.loads(text)["category"]
        except (AIError, json.JSONDecodeError, KeyError):
            return None
        return cat if cat in categories else None

    async def comment(self, kind: str, stats: dict) -> str:
        text = await self._generate(system=WEEKLY_SYSTEM if kind == "weekly" else MONTHLY_SYSTEM,
                                    max_tokens=8000,
                                    contents=[json.dumps(stats, ensure_ascii=False, indent=1)])
        return text.strip()

    async def ask(self, question: str, context: dict) -> str:
        text = await self._generate(system=ASK_SYSTEM, max_tokens=8000,
                                    contents=[ask_prompt(question, context)])
        return text.strip()


def pick_flash_model(api_key: str) -> list[str]:
    """APIキーで使えるモデルから、テキスト生成できる Flash 系を新しそうな順に返す（setup_env 用）。"""
    client = genai.Client(api_key=api_key)
    names = []
    for m in client.models.list():
        name = (m.name or "").removeprefix("models/")
        acts = m.supported_actions or []
        if "generateContent" not in acts or "flash" not in name:
            continue
        if any(x in name for x in ("tts", "audio", "image", "live", "embedding", "robotics", "lite")):
            continue
        names.append(name)

    def key(n: str):
        nums = [int(x) for x in "".join(c if c.isdigit() else " " for c in n).split()]
        return ("preview" not in n and "exp" not in n, "latest" in n, nums)
    return sorted(set(names), key=key, reverse=True)
