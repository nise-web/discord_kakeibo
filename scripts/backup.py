"""DBを毎日バックアップする（systemd timer から実行）。

- SQLite のオンラインバックアップAPIで、Bot起動中でも安全にコピーする
- 画像は新しいファイルだけコピーする
- DBのバックアップは KEEP_DAYS 日分残す
"""
import os
import shutil
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path

from dotenv import load_dotenv

KEEP_DAYS = 30


def main() -> int:
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    data = Path(os.getenv("DATA_DIR", "./data")).expanduser()
    dest = os.getenv("BACKUP_DIR", "").strip()
    if not dest:
        print("BACKUP_DIR が未設定です", file=sys.stderr)
        return 1
    dest = Path(dest).expanduser()
    (dest / "db").mkdir(parents=True, exist_ok=True)

    stamp = datetime.now().strftime("%Y%m%d")
    src = sqlite3.connect(data / "kakeibo.db")
    out = sqlite3.connect(dest / "db" / f"kakeibo-{stamp}.db")
    with out:
        src.backup(out)
    out.close()
    src.close()

    cutoff = datetime.now() - timedelta(days=KEEP_DAYS)
    for f in (dest / "db").glob("kakeibo-*.db"):
        try:
            if datetime.strptime(f.stem.split("-")[1], "%Y%m%d") < cutoff:
                f.unlink()
        except (IndexError, ValueError):
            pass

    n = 0
    img_src = data / "images"
    for f in img_src.rglob("*") if img_src.exists() else []:
        if f.is_file():
            t = dest / "images" / f.relative_to(img_src)
            if not t.exists():
                t.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, t)
                n += 1
    print(f"backup ok: kakeibo-{stamp}.db, images +{n}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
