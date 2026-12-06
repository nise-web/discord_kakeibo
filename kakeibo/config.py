"""環境変数（.env）から設定を読み込む。"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv()


def _int(name: str, default: int | None = None) -> int | None:
    v = os.getenv(name, "").strip()
    return int(v) if v else default


def _bool(name: str, default: bool) -> bool:
    v = os.getenv(name, "").strip().lower()
    if not v:
        return default
    return v in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Config:
    discord_token: str
    guild_id: int | None
    owner_id: int | None
    receipt_channel_id: int | None
    report_channel_id: int | None
    alert_channel_id: int | None
    data_dir: Path
    ai_provider: str     # claude / gemini
    gemini_api_key: str
    gemini_model: str
    model_extract: str   # レシート読み取り
    model_light: str     # カテゴリ推定・週報
    model_analysis: str  # 月報・/ask
    timezone: ZoneInfo
    report_hour: int
    upload_by_message: bool
    max_image_px: int
    queue_dir: Path

    @property
    def db_path(self) -> Path:
        return self.data_dir / "kakeibo.db"

    @property
    def image_dir(self) -> Path:
        return self.data_dir / "images"


def load() -> Config:
    token = os.getenv("DISCORD_TOKEN", "").strip()
    if not token:
        raise SystemExit("DISCORD_TOKEN が .env に設定されていません")
    return Config(
        discord_token=token,
        guild_id=_int("GUILD_ID"),
        owner_id=_int("OWNER_ID"),
        receipt_channel_id=_int("RECEIPT_CHANNEL_ID"),
        report_channel_id=_int("REPORT_CHANNEL_ID"),
        alert_channel_id=_int("ALERT_CHANNEL_ID"),
        data_dir=Path(os.getenv("DATA_DIR", "./data")).expanduser().resolve(),
        ai_provider=os.getenv("AI_PROVIDER", "claude").strip().lower(),
        gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip(),
        gemini_model=os.getenv("GEMINI_MODEL", "").strip(),
        model_extract=os.getenv("MODEL_EXTRACT", "claude-sonnet-5-5").strip(),
        model_light=os.getenv("MODEL_LIGHT", "claude-haiku-5-5").strip(),
        model_analysis=os.getenv("MODEL_ANALYSIS", "claude-sonnet-5-5").strip(),
        timezone=ZoneInfo(os.getenv("TZ_NAME", "Asia/Tokyo")),
        report_hour=_int("REPORT_HOUR", 6) or 0,
        upload_by_message=_bool("UPLOAD_BY_MESSAGE", True),
        max_image_px=_int("MAX_IMAGE_PX", 1568) or 1568,
        queue_dir=Path(os.getenv("QUEUE_DIR", "~/kakeibo-queue")).expanduser().resolve(),
    )
