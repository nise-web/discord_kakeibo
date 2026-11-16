"""画像の保存と、AIに送る前の縮小。"""
from __future__ import annotations

import io
import uuid
from datetime import date
from pathlib import Path

from PIL import Image, ImageOps

SUPPORTED_IMAGE = {"image/jpeg", "image/png", "image/webp", "image/gif"}
PDF = "application/pdf"


def guess_media_type(filename: str, content_type: str | None) -> str | None:
    ct = (content_type or "").split(";")[0].strip().lower()
    if ct in SUPPORTED_IMAGE or ct == PDF:
        return ct
    ext = Path(filename).suffix.lower()
    return {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
            ".webp": "image/webp", ".gif": "image/gif", ".pdf": PDF}.get(ext)


def save_original(image_dir: Path, data: bytes, filename: str, today: date) -> Path:
    """Discord の添付URLは期限切れになるので、元ファイルを自分で保存する。"""
    d = image_dir / f"{today:%Y}" / f"{today:%m}"
    d.mkdir(parents=True, exist_ok=True)
    ext = Path(filename).suffix.lower() or ".bin"
    path = d / f"{today:%Y%m%d}_{uuid.uuid4().hex[:8]}{ext}"
    path.write_bytes(data)
    return path


def shrink_for_ai(data: bytes, max_px: int) -> tuple[bytes, str]:
    """長辺 max_px 以下の JPEG にして API 料金を抑える。"""
    with Image.open(io.BytesIO(data)) as im:
        im = ImageOps.exif_transpose(im)
        if im.mode not in ("RGB", "L"):
            im = im.convert("RGB")
        im.thumbnail((max_px, max_px), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        im.save(out, format="JPEG", quality=85, optimize=True)
        return out.getvalue(), "image/jpeg"
