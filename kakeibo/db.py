"""SQLite のスキーマと基本操作。"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import unicodedata
from collections import Counter
from datetime import date, datetime, timedelta
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Iterable

from . import subscriptions as subs
from .processing import allocate

INITIAL_CATEGORIES = [
    "食費", "外食", "日用品", "交通", "趣味・娯楽",
    "衣服・美容", "医療", "通信", "住居・光熱", "その他",
]
INITIAL_PAYMENT_METHODS = [("現金", "現金")]
PAYMENT_KINDS = ["現金", "カード", "QR", "電子マネー", "口座", "その他"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS categories (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    sort_order INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS payment_methods (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL DEFAULT 'その他'
);
CREATE TABLE IF NOT EXISTS entries (
    id INTEGER PRIMARY KEY,
    date TEXT NOT NULL,                 -- YYYY-MM-DD
    store TEXT NOT NULL DEFAULT '',
    total INTEGER NOT NULL DEFAULT 0,   -- 税込合計（ポイント利用前）
    source TEXT NOT NULL CHECK (source IN ('receipt','manual','online','subscription')),
    payment_method_id INTEGER REFERENCES payment_methods(id),
    points_used INTEGER NOT NULL DEFAULT 0,
    image_path TEXT,
    image_hash TEXT,
    ai_raw TEXT,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','confirmed')),
    created_at TEXT NOT NULL,
    confirmed_at TEXT,
    channel_id INTEGER,
    message_id INTEGER
);
CREATE INDEX IF NOT EXISTS idx_entries_date ON entries(date);
CREATE INDEX IF NOT EXISTS idx_entries_status ON entries(status);
CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY,
    entry_id INTEGER NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    position INTEGER NOT NULL DEFAULT 0,
    name TEXT NOT NULL,
    quantity INTEGER NOT NULL DEFAULT 1,
    list_price INTEGER NOT NULL,        -- 定価（税込）
    discount INTEGER NOT NULL DEFAULT 0,-- 値引き（品目値引き＋全体値引きの按分）
    paid INTEGER NOT NULL,              -- 支払額 = 定価 - 値引き
    tax_rate INTEGER NOT NULL DEFAULT 10,
    category_id INTEGER REFERENCES categories(id)
);
CREATE INDEX IF NOT EXISTS idx_items_entry ON items(entry_id);
CREATE TABLE IF NOT EXISTS discounts (
    id INTEGER PRIMARY KEY,
    entry_id INTEGER NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    amount INTEGER NOT NULL,
    item_id INTEGER REFERENCES items(id) ON DELETE CASCADE  -- NULL ならレシート全体
);
CREATE TABLE IF NOT EXISTS budgets (
    category_id INTEGER PRIMARY KEY REFERENCES categories(id) ON DELETE CASCADE,
    monthly_amount INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS notification_log (
    id INTEGER PRIMARY KEY,
    kind TEXT NOT NULL,
    target TEXT NOT NULL,
    sent_at TEXT NOT NULL,
    UNIQUE (kind, target)
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""

SUBSCRIPTION_SCHEMA = """
CREATE TABLE IF NOT EXISTS subscriptions (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    amount INTEGER NOT NULL CHECK (amount >= 0),
    interval_months INTEGER NOT NULL CHECK (interval_months BETWEEN 1 AND 60),
    next_billing_date TEXT NOT NULL,       -- YYYY-MM-DD
    anchor_day INTEGER NOT NULL CHECK (anchor_day BETWEEN 1 AND 31),
    category_id INTEGER REFERENCES categories(id),
    payment_method_id INTEGER REFERENCES payment_methods(id),
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','paused','cancelled')),
    trial_end_date TEXT,
    cancel_url TEXT,
    memo TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    cancelled_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_subscriptions_status_date
    ON subscriptions(status, next_billing_date);
CREATE TABLE IF NOT EXISTS subscription_charges (
    id INTEGER PRIMARY KEY,
    subscription_id INTEGER NOT NULL REFERENCES subscriptions(id) ON DELETE CASCADE,
    billing_date TEXT NOT NULL,
    amount INTEGER NOT NULL CHECK (amount >= 0),
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending','confirmed','skipped','cancelled')),
    entry_id INTEGER REFERENCES entries(id) ON DELETE SET NULL,
    channel_id INTEGER,
    message_id INTEGER,
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    UNIQUE (subscription_id, billing_date)
);
CREATE INDEX IF NOT EXISTS idx_subscription_charges_status
    ON subscription_charges(status, billing_date);
CREATE INDEX IF NOT EXISTS idx_subscription_charges_entry
    ON subscription_charges(entry_id);
"""

# 追加だけのテーブル（デプロイA/B）。既存テーブルの作り直しはしない。
AUDIT_SCHEMA = """
CREATE TABLE IF NOT EXISTS entry_audit (
    id INTEGER PRIMARY KEY,
    entry_id INTEGER NOT NULL,          -- 削除後も残すため外部キーにしない
    action TEXT NOT NULL,               -- edit / reread / delete / refund_create / refund_edit / refund_delete
    before_json TEXT,
    after_json TEXT,
    note TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_entry_audit_entry ON entry_audit(entry_id, id);
CREATE TABLE IF NOT EXISTS reread_proposals (
    id INTEGER PRIMARY KEY,
    entry_id INTEGER NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    raw_text TEXT,
    normalized_json TEXT NOT NULL,
    base_fingerprint TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','applied','discarded')),
    created_at TEXT NOT NULL,
    resolved_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_reread_proposals_entry ON reread_proposals(entry_id, status);
CREATE TABLE IF NOT EXISTS entry_id_sequence (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    next_id INTEGER NOT NULL
);
"""

# 再読み取りの提案の有効期限
REREAD_TTL = timedelta(hours=24)

ENTRY_FP_COLS = ("date", "store", "total", "payment_method_id", "points_used", "status",
                 "kind", "refund_of")
ITEM_FP_COLS = ("id", "position", "name", "quantity", "list_price", "discount", "paid",
                "tax_rate", "category_id", "refund_of_item")
DISCOUNT_FP_COLS = ("name", "amount", "item_id")
ENTRY_SNAPSHOT_COLS = ("id", "date", "store", "total", "source", "payment_method_id",
                       "points_used", "image_path", "image_hash", "status", "created_at",
                       "confirmed_at", "kind", "refund_of")


class EditError(Exception):
    """変更を受け付けない（理由はメッセージに日本語で入れる）。"""


class EditConflict(EditError):
    """開いた後に内容・状態が変わった、または削除された。"""


class RefundError(EditError):
    """返金の条件を満たさない。"""


class _Rollback(Exception):
    """プレビュー用：書き込みを取り消すための内部例外。"""


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def norm_text(text: str | None) -> str:
    """検索・照合用：NFKC＋小文字。"""
    return unicodedata.normalize("NFKC", text or "").lower()


def like_escape(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def snapshot_fingerprint(snap: dict | None) -> str | None:
    """スナップショットのうち編集可能な部分の SHA-256（楽観ロック用）。"""
    if snap is None:
        return None
    body = {
        "entry": {k: snap["entry"].get(k) for k in ENTRY_FP_COLS},
        "items": [[it.get(k) for k in ITEM_FP_COLS] for it in snap["items"]],
        "discounts": [[d.get(k) for k in DISCOUNT_FP_COLS] for d in snap["discounts"]],
    }
    raw = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def _dump(obj: Any) -> str | None:
    return None if obj is None else json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _parse_iso(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.astimezone()


class DB:
    def __init__(self, path: Path | str):
        self.path = Path(path) if str(path) != ":memory:" else None
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.create_function("kb_norm", 1, norm_text, deterministic=True)
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.executescript(SCHEMA)
        self._migrate_entries_source()
        self._migrate_image_hash()
        self._migrate_refund_columns()
        self.conn.executescript(SUBSCRIPTION_SCHEMA)
        self.conn.executescript(AUDIT_SCHEMA)
        self._init_entry_id_sequence()
        self._seed()

    def _init_entry_id_sequence(self) -> None:
        """削除済みIDを再利用しないよう、次に使うentry IDを保持する。"""
        row = self.q1("SELECT next_id FROM entry_id_sequence WHERE id=1")
        max_existing = self.q1(
            "SELECT COALESCE(MAX(id), 0) AS m FROM ("
            "SELECT id FROM entries UNION ALL SELECT entry_id AS id FROM entry_audit)"
        )["m"]
        if row is None:
            with self.conn:
                self.conn.execute(
                    "INSERT INTO entry_id_sequence(id, next_id) VALUES (1, ?)",
                    (int(max_existing) + 1,))
        elif int(row["next_id"]) <= int(max_existing):
            with self.conn:
                self.conn.execute(
                    "UPDATE entry_id_sequence SET next_id=? WHERE id=1",
                    (int(max_existing) + 1,))

    def _allocate_entry_id(self) -> int:
        row = self.q1("SELECT next_id FROM entry_id_sequence WHERE id=1")
        if row is None:  # 念のため（通常は初期化済み）
            self._init_entry_id_sequence()
            row = self.q1("SELECT next_id FROM entry_id_sequence WHERE id=1")
        entry_id = int(row["next_id"])
        self.conn.execute(
            "UPDATE entry_id_sequence SET next_id=? WHERE id=1", (entry_id + 1,))
        return entry_id

    def _migrate_refund_columns(self) -> None:
        """返金用の列を ADD COLUMN だけで足す（作り直しはしない。既存行は expense になる）。"""
        cols = {r["name"] for r in self.q("PRAGMA table_info(entries)")}
        if "kind" not in cols:
            self.conn.execute(
                "ALTER TABLE entries ADD COLUMN kind TEXT NOT NULL DEFAULT 'expense' "
                "CHECK (kind IN ('expense','refund'))")
        if "refund_of" not in cols:
            self.conn.execute("ALTER TABLE entries ADD COLUMN refund_of INTEGER REFERENCES entries(id)")
        item_cols = {r["name"] for r in self.q("PRAGMA table_info(items)")}
        if "refund_of_item" not in item_cols:
            self.conn.execute("ALTER TABLE items ADD COLUMN refund_of_item INTEGER REFERENCES items(id)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_entries_refund_of ON entries(refund_of)")
        self.conn.execute("CREATE INDEX IF NOT EXISTS idx_items_refund_of_item ON items(refund_of_item)")
        self.conn.commit()

    def _migrate_entries_source(self) -> None:
        """旧DBの entries.source に 'subscription' を追加する。

        SQLite は CHECK 制約だけを変更できないため、IDと既存データを保って
        テーブルを作り直す。items / discounts は名前で entries を参照するので、
        作り直し後は新しいテーブルを指す。
        """
        row = self.q1("SELECT sql FROM sqlite_master WHERE type='table' AND name='entries'")
        if not row or "'subscription'" in (row["sql"] or ""):
            return
        self.conn.commit()
        self.conn.execute("PRAGMA foreign_keys = OFF")
        try:
            self.conn.executescript(
                """
                BEGIN;
                CREATE TABLE entries_new (
                    id INTEGER PRIMARY KEY,
                    date TEXT NOT NULL,
                    store TEXT NOT NULL DEFAULT '',
                    total INTEGER NOT NULL DEFAULT 0,
                    source TEXT NOT NULL
                        CHECK (source IN ('receipt','manual','online','subscription')),
                    payment_method_id INTEGER REFERENCES payment_methods(id),
                    points_used INTEGER NOT NULL DEFAULT 0,
                    image_path TEXT,
                    ai_raw TEXT,
                    status TEXT NOT NULL DEFAULT 'pending'
                        CHECK (status IN ('pending','confirmed')),
                    created_at TEXT NOT NULL,
                    confirmed_at TEXT,
                    channel_id INTEGER,
                    message_id INTEGER
                );
                INSERT INTO entries_new(
                    id, date, store, total, source, payment_method_id, points_used,
                    image_path, ai_raw, status, created_at, confirmed_at, channel_id, message_id)
                SELECT id, date, store, total, source, payment_method_id, points_used,
                       image_path, ai_raw, status, created_at, confirmed_at, channel_id, message_id
                FROM entries;
                DROP TABLE entries;
                ALTER TABLE entries_new RENAME TO entries;
                CREATE INDEX IF NOT EXISTS idx_entries_date ON entries(date);
                CREATE INDEX IF NOT EXISTS idx_entries_status ON entries(status);
                """
            )
            bad = self.q("PRAGMA foreign_key_check")
            if bad:
                self.conn.rollback()
                raise RuntimeError(f"entries migration broke foreign keys: {bad!r}")
            self.conn.commit()
        except BaseException:
            if self.conn.in_transaction:
                self.conn.rollback()
            raise
        finally:
            self.conn.execute("PRAGMA foreign_keys = ON")

    def _migrate_image_hash(self) -> None:
        """entries.image_hash を追加し、保存済み元画像から既存分を埋める。"""
        cols = {r["name"] for r in self.q("PRAGMA table_info(entries)")}
        if "image_hash" not in cols:
            self.conn.execute("ALTER TABLE entries ADD COLUMN image_hash TEXT")
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_entries_image_hash ON entries(image_hash)")
        rows = self.q(
            "SELECT id, image_path FROM entries "
            "WHERE image_hash IS NULL AND image_path IS NOT NULL AND image_path != ''")
        updates = []
        for r in rows:
            path = Path(r["image_path"])
            if not path.exists() and self.path is not None and "images" in path.parts:
                # データ置き場を移した古い登録は、DB隣の images/ 配下を探し直す。
                images_at = len(path.parts) - 1 - path.parts[::-1].index("images")
                rel = Path(*path.parts[images_at + 1:])
                candidate = self.path.parent / "images" / rel
                if candidate.exists():
                    path = candidate
            try:
                digest = hashlib.sha256(path.read_bytes()).hexdigest()
            except OSError:
                continue
            updates.append((digest, str(path), r["id"]))
        if updates:
            with self.conn:
                self.conn.executemany(
                    "UPDATE entries SET image_hash=?, image_path=? WHERE id=?", updates)

    def _seed(self) -> None:
        with self.conn:
            if not self.conn.execute("SELECT 1 FROM categories LIMIT 1").fetchone():
                self.conn.executemany(
                    "INSERT INTO categories(name, sort_order) VALUES (?, ?)",
                    [(n, i) for i, n in enumerate(INITIAL_CATEGORIES)],
                )
            if not self.conn.execute("SELECT 1 FROM payment_methods LIMIT 1").fetchone():
                self.conn.executemany(
                    "INSERT INTO payment_methods(name, kind) VALUES (?, ?)",
                    INITIAL_PAYMENT_METHODS,
                )

    # ---- 汎用 ----
    def q(self, sql: str, params: Iterable[Any] = ()) -> list[sqlite3.Row]:
        return self.conn.execute(sql, tuple(params)).fetchall()

    def q1(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Row | None:
        return self.conn.execute(sql, tuple(params)).fetchone()

    # ---- settings ----
    def get_setting(self, key: str, default: str | None = None) -> str | None:
        r = self.q1("SELECT value FROM settings WHERE key=?", (key,))
        return r["value"] if r else default

    def set_setting(self, key: str, value: str | None) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO settings(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    # ---- categories ----
    def categories(self) -> list[sqlite3.Row]:
        return self.q("SELECT * FROM categories ORDER BY sort_order, id")

    def category_names(self) -> list[str]:
        return [r["name"] for r in self.categories()]

    def category_id(self, name: str | None) -> int | None:
        if not name:
            return None
        r = self.q1("SELECT id FROM categories WHERE name=?", (name.strip(),))
        return r["id"] if r else None

    def other_category_id(self) -> int | None:
        return self.category_id("その他") or (self.categories()[-1]["id"] if self.categories() else None)

    def add_category(self, name: str) -> None:
        with self.conn:
            mx = self.q1("SELECT COALESCE(MAX(sort_order), -1) AS m FROM categories")["m"]
            self.conn.execute("INSERT INTO categories(name, sort_order) VALUES (?, ?)", (name, mx + 1))

    def rename_category(self, old: str, new: str) -> bool:
        with self.conn:
            cur = self.conn.execute("UPDATE categories SET name=? WHERE name=?", (new, old))
        return cur.rowcount > 0

    def move_category(self, name: str, position: int) -> bool:
        cats = [r["name"] for r in self.categories()]
        if name not in cats:
            return False
        cats.remove(name)
        position = max(1, min(position, len(cats) + 1))
        cats.insert(position - 1, name)
        with self.conn:
            for i, n in enumerate(cats):
                self.conn.execute("UPDATE categories SET sort_order=? WHERE name=?", (i, n))
        return True

    # ---- payment methods ----
    def payment_methods(self) -> list[sqlite3.Row]:
        return self.q("SELECT * FROM payment_methods ORDER BY id")

    def payment_method_id(self, name: str | None) -> int | None:
        if not name:
            return None
        r = self.q1("SELECT id FROM payment_methods WHERE name=?", (name.strip(),))
        return r["id"] if r else None

    def find_payment_method(self, text: str | None) -> int | None:
        """完全一致→部分一致の順で支払方法を探す。"""
        if not text:
            return None
        text = text.strip()
        pid = self.payment_method_id(text)
        if pid:
            return pid
        low = text.lower()
        for r in self.payment_methods():
            n = r["name"].lower()
            if n in low or low in n:
                return r["id"]
        return None

    def add_payment_method(self, name: str, kind: str) -> None:
        with self.conn:
            self.conn.execute("INSERT INTO payment_methods(name, kind) VALUES (?, ?)", (name, kind))

    def update_payment_method(self, old: str, new: str | None, kind: str | None) -> bool:
        r = self.q1("SELECT * FROM payment_methods WHERE name=?", (old,))
        if not r:
            return False
        with self.conn:
            self.conn.execute(
                "UPDATE payment_methods SET name=?, kind=? WHERE id=?",
                (new or r["name"], kind or r["kind"], r["id"]),
            )
        return True

    # ---- budgets ----
    def set_budget(self, category_id: int, amount: int) -> None:
        with self.conn:
            if amount <= 0:
                self.conn.execute("DELETE FROM budgets WHERE category_id=?", (category_id,))
            else:
                self.conn.execute(
                    "INSERT INTO budgets(category_id, monthly_amount) VALUES (?, ?) "
                    "ON CONFLICT(category_id) DO UPDATE SET monthly_amount=excluded.monthly_amount",
                    (category_id, amount),
                )

    def budgets(self) -> list[sqlite3.Row]:
        return self.q(
            "SELECT b.category_id, b.monthly_amount, c.name FROM budgets b "
            "JOIN categories c ON c.id=b.category_id ORDER BY c.sort_order"
        )

    # ---- entries ----
    def create_entry(self, entry: dict, items: list[dict], discounts: list[dict]) -> int:
        """entry / items / discounts を保存して entry_id を返す。

        discounts の item_index は items のインデックス（None ならレシート全体）。
        """
        with self.conn:
            entry_id = self._insert_entry(entry)
            self._insert_items(entry_id, items, discounts)
        return entry_id

    def _insert_entry(self, entry: dict) -> int:
        """未確定の entry を1行挿入する（コミットしない）。"""
        entry_id = self._allocate_entry_id()
        self.conn.execute(
            "INSERT INTO entries(id, date, store, total, source, payment_method_id, points_used, "
            "image_path, image_hash, ai_raw, status, created_at, kind, refund_of) "
            "VALUES (?,?,?,?,?,?,?,?,?,?, 'pending', ?,?,?)",
            (
                entry_id, entry["date"], entry.get("store") or "", int(entry["total"]),
                entry["source"], entry.get("payment_method_id"),
                int(entry.get("points_used") or 0), entry.get("image_path"),
                entry.get("image_hash"), entry.get("ai_raw"), now_iso(),
                entry.get("kind") or "expense", entry.get("refund_of"),
            ),
        )
        return entry_id

    def _insert_items(self, entry_id: int, items: list[dict], discounts: list[dict]) -> list[int]:
        """items / discounts を挿入する（コミットしない。呼び出し側のトランザクション内で使う）。"""
        item_ids = []
        for pos, it in enumerate(items):
            c = self.conn.execute(
                "INSERT INTO items(entry_id, position, name, quantity, list_price, discount, paid, "
                "tax_rate, category_id, refund_of_item) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    entry_id, pos, it["name"], int(it.get("quantity") or 1), int(it["list_price"]),
                    int(it.get("discount") or 0), int(it["paid"]), int(it.get("tax_rate") or 10),
                    it.get("category_id"), it.get("refund_of_item"),
                ),
            )
            item_ids.append(c.lastrowid)
        for d in discounts:
            idx = d.get("item_index")
            self.conn.execute(
                "INSERT INTO discounts(entry_id, name, amount, item_id) VALUES (?,?,?,?)",
                (entry_id, d["name"], int(d["amount"]), item_ids[idx] if idx is not None else None),
            )
        return item_ids

    def entry(self, entry_id: int) -> sqlite3.Row | None:
        return self.q1(
            "SELECT e.*, p.name AS payment_name FROM entries e "
            "LEFT JOIN payment_methods p ON p.id=e.payment_method_id WHERE e.id=?",
            (entry_id,),
        )

    def items(self, entry_id: int) -> list[sqlite3.Row]:
        return self.q(
            "SELECT i.*, c.name AS category FROM items i LEFT JOIN categories c ON c.id=i.category_id "
            "WHERE i.entry_id=? ORDER BY i.position, i.id",
            (entry_id,),
        )

    def discounts(self, entry_id: int) -> list[sqlite3.Row]:
        return self.q(
            "SELECT d.*, i.name AS item_name FROM discounts d LEFT JOIN items i ON i.id=d.item_id "
            "WHERE d.entry_id=? ORDER BY d.id",
            (entry_id,),
        )

    def update_entry(self, entry_id: int, **fields: Any) -> None:
        allowed = {"date", "store", "total", "payment_method_id", "points_used", "status",
                   "confirmed_at", "channel_id", "message_id", "image_path", "image_hash"}
        keys = [k for k in fields if k in allowed]
        if not keys:
            return
        with self.conn:
            self.conn.execute(
                f"UPDATE entries SET {', '.join(k + '=?' for k in keys)} WHERE id=?",
                [fields[k] for k in keys] + [entry_id],
            )

    def update_item(self, item_id: int, name: str, quantity: int, list_price: int,
                    discount: int, category_id: int | None) -> None:
        with self.conn:
            self._set_item(item_id, name, quantity, list_price, discount, category_id)

    def _set_item(self, item_id: int, name: str, quantity: int, list_price: int,
                  discount: int, category_id: int | None) -> None:
        """品目を書き換える（コミットしない）。"""
        old = self.q1("SELECT discount FROM items WHERE id=?", (item_id,))
        self.conn.execute(
            "UPDATE items SET name=?, quantity=?, list_price=?, discount=?, paid=?, category_id=? WHERE id=?",
            (name, quantity, list_price, discount, list_price - discount, category_id, item_id),
        )
        if old and old["discount"] != discount:
            # 品目に付いた値引き行を修正後の値引きに置き換える（全体値引きの記録はそのまま）
            rows = self.q("SELECT name FROM discounts WHERE item_id=? ORDER BY id", (item_id,))
            label = rows[0]["name"] if rows else "値引き（修正）"
            self.conn.execute("DELETE FROM discounts WHERE item_id=?", (item_id,))
            if discount > 0:
                entry_id = self.q1("SELECT entry_id FROM items WHERE id=?", (item_id,))["entry_id"]
                self.conn.execute(
                    "INSERT INTO discounts(entry_id, name, amount, item_id) VALUES (?,?,?,?)",
                    (entry_id, label, discount, item_id),
                )

    def add_item(self, entry_id: int, name: str, quantity: int, list_price: int,
                 discount: int, category_id: int | None, tax_rate: int = 10) -> int:
        with self.conn:
            return self._add_item(entry_id, name, quantity, list_price, discount, category_id, tax_rate)

    def _add_item(self, entry_id: int, name: str, quantity: int, list_price: int,
                  discount: int, category_id: int | None, tax_rate: int = 10) -> int:
        pos = self.q1("SELECT COALESCE(MAX(position), -1)+1 AS p FROM items WHERE entry_id=?", (entry_id,))["p"]
        cur = self.conn.execute(
            "INSERT INTO items(entry_id, position, name, quantity, list_price, discount, paid, tax_rate, "
            "category_id) VALUES (?,?,?,?,?,?,?,?,?)",
            (entry_id, pos, name, quantity, list_price, discount, list_price - discount, tax_rate, category_id),
        )
        if discount > 0:
            self.conn.execute(
                "INSERT INTO discounts(entry_id, name, amount, item_id) VALUES (?,?,?,?)",
                (entry_id, "値引き（手入力）", discount, cur.lastrowid),
            )
        return cur.lastrowid

    def delete_item(self, item_id: int) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM items WHERE id=?", (item_id,))

    def delete_entry(self, entry_id: int, note: str | None = None) -> None:
        """登録を消す。確定済みなら削除前の内容を監査ログに残す。

        返金が付いている元の支出は消せない（先に返金を消す）。
        """
        with self.conn:
            e = self.entry(entry_id)
            if e is None:
                return
            refunds = self.refunds_of(entry_id)
            if refunds:
                ids = "、".join(f"#{r['id']}" for r in refunds)
                raise RefundError(
                    f"#{entry_id} には返金（{ids}）が付いているため削除できません。先に返金を削除してください。")
            if e["status"] == "confirmed":
                snap = self.snapshot_entry(entry_id)
                self._audit(entry_id, "delete", snap, None, note)
                if e["kind"] == "refund" and e["refund_of"]:
                    # 元の支出の /history にも残す（登録時の refund_create と対にする）
                    self._audit(e["refund_of"], "refund_delete", snap, None,
                                f"返金 #{entry_id} ¥{-int(e['total']):,} を削除")
            # サブスクの確認待ちを手で消した場合は、その回の請求なしとして閉じる。
            # 確定済みの請求履歴は、支出だけ消えても履歴として残す。
            self.conn.execute(
                "UPDATE subscription_charges SET entry_id=NULL, "
                "status=CASE WHEN status='pending' THEN 'skipped' ELSE status END, "
                "resolved_at=CASE WHEN status='pending' THEN ? ELSE resolved_at END "
                "WHERE entry_id=?",
                (now_iso(), entry_id),
            )
            self.conn.execute("DELETE FROM entries WHERE id=?", (entry_id,))

    def confirm_entry(self, entry_id: int) -> bool:
        """未確定の通常の支出を確定する。二重押しや返金では False。"""
        with self.conn:
            cur = self.conn.execute(
                "UPDATE entries SET status='confirmed', confirmed_at=? "
                "WHERE id=? AND status='pending' AND kind='expense'",
                (now_iso(), entry_id),
            )
        return cur.rowcount > 0

    def recent_entries(self, limit: int) -> list[sqlite3.Row]:
        return self.q(
            "SELECT e.*, p.name AS payment_name, "
            "(SELECT COUNT(*) FROM items i WHERE i.entry_id=e.id) AS n_items, "
            "(SELECT COALESCE(-SUM(r.total),0) FROM entries r "
            " WHERE r.refund_of=e.id AND r.status='confirmed') AS refunded "
            "FROM entries e LEFT JOIN payment_methods p ON p.id=e.payment_method_id "
            "ORDER BY e.date DESC, e.id DESC LIMIT ?",
            (limit,),
        )

    def stale_pending(self, older_than_iso: str) -> list[sqlite3.Row]:
        return self.q(
            "SELECT * FROM entries WHERE status='pending' AND created_at <= ? ORDER BY id",
            (older_than_iso,),
        )

    def entry_by_image_hash(self, image_hash: str | None) -> sqlite3.Row | None:
        if not image_hash:
            return None
        return self.q1(
            "SELECT e.*, p.name AS payment_name FROM entries e "
            "LEFT JOIN payment_methods p ON p.id=e.payment_method_id "
            "WHERE e.image_hash=? ORDER BY e.id LIMIT 1",
            (image_hash,),
        )

    @staticmethod
    def _normalize_for_duplicate(text: str | None) -> str:
        s = unicodedata.normalize("NFKC", text or "").lower()
        s = re.sub(r"(株式会社|有限会社|合同会社|\(株\)|（株）)", "", s)
        return re.sub(r"[\s\-ー・,.、。/\\()（）\[\]【】「」『』:：;；'\"`~!！?？]+", "", s)

    @classmethod
    def _store_similar(cls, a: str | None, b: str | None) -> bool:
        na, nb = cls._normalize_for_duplicate(a), cls._normalize_for_duplicate(b)
        if not na or not nb:
            return False
        if na == nb:
            return True
        if min(len(na), len(nb)) >= 3 and (na in nb or nb in na):
            return True
        return SequenceMatcher(None, na, nb).ratio() >= 0.85

    def _item_signature(self, entry_id: int) -> Counter:
        return Counter(
            (
                self._normalize_for_duplicate(r["name"]),
                int(r["quantity"]),
                int(r["list_price"]),
                int(r["discount"]),
                int(r["paid"]),
                int(r["tax_rate"]),
            )
            for r in self.items(entry_id)
        )

    def duplicate_candidates(self, entry_id: int, limit: int = 5,
                             allow_subscription: bool = False) -> list[dict]:
        """同じレシートを二重に読み込んだ可能性のある過去登録を返す。

        同じ画像、日付・店名・合計の一致、品目構成の一致を組み合わせて判定する。
        日付が1日ずれている場合は、店名と2品目以上の品目構成が一致したときだけ候補にする
        （毎日の同じ1品購入を止めないため）。手入力同士も対象外で、レシート等との
        突き合わせは残す。サブスク請求自体は判定しないが、領収画面を貼った場合の
        相手候補には含める。allow_subscription=True のときはサブスク請求自体も判定し
        （請求の確定前チェック用）、相手からサブスク同士は除く。
        """
        entry = self.entry(entry_id)
        # 返金は重複判定の対象にも相手にもしない
        if not entry or entry["kind"] == "refund":
            return []
        if entry["source"] == "subscription" and not allow_subscription:
            return []
        try:
            entry_date = date.fromisoformat(entry["date"])
        except ValueError:
            return []
        rows = self.q(
            "SELECT e.*, p.name AS payment_name FROM entries e "
            "LEFT JOIN payment_methods p ON p.id=e.payment_method_id "
            "WHERE e.id != ? AND e.total=? "
            "AND e.date BETWEEN ? AND ? ORDER BY e.date DESC, e.id DESC",
            (
                entry_id,
                int(entry["total"]),
                (entry_date - timedelta(days=1)).isoformat(),
                (entry_date + timedelta(days=1)).isoformat(),
            ),
        )
        # 同じ画像でも日付・合計の読み取りが変わることはないが、念のため別に拾う。
        if entry["image_hash"]:
            same_image = self.q(
                "SELECT e.*, p.name AS payment_name FROM entries e "
                "LEFT JOIN payment_methods p ON p.id=e.payment_method_id "
                "WHERE e.id != ? AND e.image_hash=? "
                "ORDER BY e.id",
                (entry_id, entry["image_hash"]),
            )
            seen = {r["id"] for r in rows}
            rows.extend(r for r in same_image if r["id"] not in seen)

        own_items = self._item_signature(entry_id)
        candidates: list[dict] = []
        for r in rows:
            if r["kind"] == "refund":
                continue
            same_image = bool(entry["image_hash"] and r["image_hash"] == entry["image_hash"])
            same_date = r["date"] == entry["date"]
            same_total = int(r["total"]) == int(entry["total"])
            store_similar = self._store_similar(entry["store"], r["store"])
            other_items = self._item_signature(r["id"])
            same_items = bool(own_items) and own_items == other_items

            if entry["source"] == "manual" and r["source"] == "manual":
                continue
            if entry["source"] == "subscription" and r["source"] == "subscription":
                continue
            if not same_image:
                if same_date and same_total:
                    if not (store_similar or same_items):
                        continue
                elif (same_total and store_similar and same_items
                      and sum(own_items.values()) >= 2):
                    pass
                else:
                    continue

            reasons = []
            score = 0
            if same_image:
                reasons.append("同じ画像ファイル")
                score += 100
            if same_date:
                reasons.append("日付一致")
                score += 20
            else:
                reasons.append("日付が1日違い")
                score += 5
            if store_similar:
                reasons.append("店名一致")
                score += 25
            if same_total:
                reasons.append("合計一致")
                score += 20
            if same_items:
                reasons.append("品目構成一致")
                score += 35
            if entry["points_used"] and entry["points_used"] == r["points_used"]:
                reasons.append("ポイント利用額一致")
                score += 5
            if entry["payment_method_id"] and entry["payment_method_id"] == r["payment_method_id"]:
                score += 3
            candidates.append({"entry": r, "reasons": reasons, "score": score})

        candidates.sort(
            key=lambda c: (c["score"], c["entry"]["date"], c["entry"]["id"]),
            reverse=True,
        )
        return candidates[:limit]

    # ---- subscriptions ----
    @staticmethod
    def _date_text(value: date | str | None) -> str | None:
        if value is None:
            return None
        return value.isoformat() if isinstance(value, date) else str(value)

    def create_subscription(self, data: dict) -> int:
        next_date = self._date_text(data["next_billing_date"])
        assert next_date is not None
        anchor = int(data.get("anchor_day") or date.fromisoformat(next_date).day)
        now = now_iso()
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO subscriptions(name, amount, interval_months, next_billing_date, "
                "anchor_day, category_id, payment_method_id, status, trial_end_date, cancel_url, "
                "memo, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    data["name"].strip(), int(data["amount"]), int(data["interval_months"]),
                    next_date, anchor, data.get("category_id"), data.get("payment_method_id"),
                    data.get("status") or "active", self._date_text(data.get("trial_end_date")),
                    data.get("cancel_url") or None, data.get("memo") or None, now, now,
                ),
            )
        return int(cur.lastrowid)

    def subscription(self, subscription_id: int) -> sqlite3.Row | None:
        return self.q1(
            "SELECT s.*, c.name AS category_name, p.name AS payment_name "
            "FROM subscriptions s "
            "LEFT JOIN categories c ON c.id=s.category_id "
            "LEFT JOIN payment_methods p ON p.id=s.payment_method_id "
            "WHERE s.id=?",
            (subscription_id,),
        )

    def subscriptions(self, include_cancelled: bool = False) -> list[sqlite3.Row]:
        where = "" if include_cancelled else "WHERE s.status != 'cancelled'"
        return self.q(
            "SELECT s.*, c.name AS category_name, p.name AS payment_name "
            "FROM subscriptions s "
            "LEFT JOIN categories c ON c.id=s.category_id "
            "LEFT JOIN payment_methods p ON p.id=s.payment_method_id "
            f"{where} "
            "ORDER BY CASE s.status WHEN 'active' THEN 0 WHEN 'paused' THEN 1 ELSE 2 END, "
            "s.next_billing_date, s.id"
        )

    def update_subscription(self, subscription_id: int, **fields: Any) -> bool:
        allowed = {"name", "amount", "interval_months", "next_billing_date", "anchor_day",
                   "category_id", "payment_method_id", "status", "trial_end_date",
                   "cancel_url", "memo", "cancelled_at"}
        keys = [k for k in fields if k in allowed]
        if not keys:
            return self.subscription(subscription_id) is not None
        values = []
        for k in keys:
            v = fields[k]
            if k in ("next_billing_date", "trial_end_date", "cancelled_at"):
                v = self._date_text(v)
            values.append(v)
        with self.conn:
            cur = self.conn.execute(
                f"UPDATE subscriptions SET {', '.join(k + '=?' for k in keys)}, updated_at=? WHERE id=?",
                [*values, now_iso(), subscription_id],
            )
        return cur.rowcount > 0

    def delete_subscription(self, subscription_id: int) -> bool:
        """契約と請求履歴を消す。確定済みの支出 entries は家計簿に残す。"""
        with self.conn:
            pending_entries = [r["entry_id"] for r in self.q(
                "SELECT entry_id FROM subscription_charges "
                "WHERE subscription_id=? AND status='pending' AND entry_id IS NOT NULL",
                (subscription_id,),
            )]
            for entry_id in pending_entries:
                self.conn.execute("DELETE FROM entries WHERE id=?", (entry_id,))
            cur = self.conn.execute("DELETE FROM subscriptions WHERE id=?", (subscription_id,))
        return cur.rowcount > 0

    def subscription_charge(self, charge_id: int) -> sqlite3.Row | None:
        return self.q1(
            "SELECT ch.*, s.name AS subscription_name, s.status AS subscription_status, "
            "s.next_billing_date, s.interval_months, s.anchor_day, s.cancel_url, s.memo, "
            "c.name AS category_name, p.name AS payment_name "
            "FROM subscription_charges ch "
            "JOIN subscriptions s ON s.id=ch.subscription_id "
            "LEFT JOIN categories c ON c.id=s.category_id "
            "LEFT JOIN payment_methods p ON p.id=s.payment_method_id "
            "WHERE ch.id=?",
            (charge_id,),
        )

    def pending_charge_messages(self, subscription_id: int) -> list[sqlite3.Row]:
        """未処理の確認待ちの投稿先（削除時にボタンを外すため、削除前に取る）。"""
        return self.q(
            "SELECT id, channel_id, message_id FROM subscription_charges "
            "WHERE subscription_id=? AND status='pending' "
            "AND channel_id IS NOT NULL AND message_id IS NOT NULL ORDER BY id",
            (subscription_id,),
        )

    def subscription_charge_checked(self, charge_id: int, subscription_id: int | None = None,
                                    entry_id: int | None = None) -> sqlite3.Row | None:
        """ボタンに埋めたIDと照合して請求を返す。合わなければ None（削除後のID再利用対策）。

        請求IDも契約IDも AUTOINCREMENT ではないため、削除→再登録で同じIDが使われうる。
        entry ID は再利用しないので、請求に entry が付いている間はそれも照合する。
        subscription_id / entry_id が None（旧形式のボタン）なら照合しない。
        """
        charge = self.subscription_charge(charge_id)
        if charge is None:
            return None
        if subscription_id is not None and charge["subscription_id"] != subscription_id:
            return None
        if entry_id is not None and charge["entry_id"] is not None and charge["entry_id"] != entry_id:
            return None
        return charge

    @staticmethod
    def charge_date_range(charge: sqlite3.Row | dict) -> tuple[date, date]:
        """「金額を修正して登録」で受け付ける請求日の範囲（両端含む）。

        予定日の7日前（週末・祝日の前倒し）から、次回予定日の前日まで。
        次回予定日以降にすると、その日の確認待ちが作られなくなる（同じ請求日は1回だけ）。
        """
        scheduled = date.fromisoformat(charge["billing_date"])
        following = subs.next_billing_date(
            scheduled, int(charge["interval_months"]), int(charge["anchor_day"]))
        return scheduled - timedelta(days=7), following - timedelta(days=1)

    @classmethod
    def check_charge_date(cls, charge: sqlite3.Row | dict, billing_date: date | str) -> None:
        """請求日が charge_date_range の範囲外なら ValueError（理由は日本語）。"""
        try:
            d = date.fromisoformat(cls._date_text(billing_date) or "")
        except ValueError:
            raise ValueError("請求日の形式が正しくありません。") from None
        lo, hi = cls.charge_date_range(charge)
        if not lo <= d <= hi:
            raise ValueError(
                f"請求日は {lo.isoformat()}〜{hi.isoformat()} の範囲で入力してください"
                f"（予定日 {charge['billing_date']} の7日前から、次回予定日の前日まで）。")

    def subscription_duplicate_candidates(self, charge_id: int, amount: int | None = None,
                                          billing_date: date | str | None = None,
                                          limit: int = 5) -> list[dict]:
        """確定しようとしている請求と重複しそうな登録（レシート等）を返す。DBは変えない。

        金額・請求日を変えて登録する場合は、その値で判定する。「重複ではない」と記録済みの
        ペア（dup_ok）は除く。
        """
        charge = self.subscription_charge(charge_id)
        if not charge or not charge["entry_id"]:
            return []
        eid = charge["entry_id"]
        out: dict[str, list[dict]] = {}
        try:
            with self.conn:
                if amount is not None:
                    self.conn.execute("UPDATE entries SET total=? WHERE id=?", (int(amount), eid))
                    self.conn.execute(
                        "UPDATE items SET list_price=?, discount=0, paid=? WHERE entry_id=?",
                        (int(amount), int(amount), eid))
                if billing_date is not None:
                    self.conn.execute("UPDATE entries SET date=? WHERE id=?",
                                      (self._date_text(billing_date), eid))
                out["v"] = self.duplicate_candidates(eid, limit=limit + 20, allow_subscription=True)
                raise _Rollback
        except _Rollback:
            pass
        cands = [c for c in out.get("v", [])
                 if not self.was_notified("dup_ok", self.pair_key(eid, c["entry"]["id"]))]
        return cands[:limit]

    def subscription_charge_by_entry(self, entry_id: int) -> sqlite3.Row | None:
        row = self.q1("SELECT id FROM subscription_charges WHERE entry_id=?", (entry_id,))
        return self.subscription_charge(row["id"]) if row else None

    def subscription_charges(self, subscription_id: int, limit: int = 5) -> list[sqlite3.Row]:
        return self.q(
            "SELECT * FROM subscription_charges WHERE subscription_id=? "
            "ORDER BY billing_date DESC, id DESC LIMIT ?",
            (subscription_id, limit),
        )

    def pending_subscription_charges(self) -> list[sqlite3.Row]:
        rows = self.q(
            "SELECT id FROM subscription_charges WHERE status='pending' ORDER BY billing_date, id"
        )
        return [r for r in (self.subscription_charge(row["id"]) for row in rows) if r is not None]

    def create_subscription_charge(self, subscription_id: int, billing_date: date | str) -> tuple[sqlite3.Row, bool]:
        """請求日の確認待ちを1回だけ作る。既にあればそれを返し、支出は増やさない。"""
        billing = self._date_text(billing_date)
        assert billing is not None
        existing = self.q1(
            "SELECT id FROM subscription_charges WHERE subscription_id=? AND billing_date=?",
            (subscription_id, billing),
        )
        if existing:
            charge = self.subscription_charge(existing["id"])
            assert charge is not None
            return charge, False
        sub = self.subscription(subscription_id)
        if not sub:
            raise KeyError(f"subscription {subscription_id} not found")
        amount = int(sub["amount"])
        with self.conn:
            entry_id = self._allocate_entry_id()
            self.conn.execute(
                "INSERT INTO entries(id, date, store, total, source, payment_method_id, points_used, "
                "status, created_at) VALUES (?,?,?,?,?,?,0,'pending',?)",
                (entry_id, billing, sub["name"], amount, "subscription",
                 sub["payment_method_id"], now_iso()),
            )
            self.conn.execute(
                "INSERT INTO items(entry_id, position, name, quantity, list_price, discount, paid, "
                "tax_rate, category_id) VALUES (?,0,?,1,?,0,?,10,?)",
                (entry_id, sub["name"], amount, amount, sub["category_id"]),
            )
            cur = self.conn.execute(
                "INSERT INTO subscription_charges(subscription_id, billing_date, amount, entry_id, created_at) "
                "VALUES (?,?,?,?,?)",
                (subscription_id, billing, amount, entry_id, now_iso()),
            )
            charge_id = int(cur.lastrowid)
        charge = self.subscription_charge(charge_id)
        assert charge is not None
        return charge, True

    def update_subscription_charge_message(self, charge_id: int, channel_id: int, message_id: int) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE subscription_charges SET channel_id=?, message_id=? WHERE id=?",
                (channel_id, message_id, charge_id),
            )

    def confirm_subscription_charge(self, charge_id: int, amount: int | None = None,
                                    billing_date: date | str | None = None,
                                    apply_future_amount: bool = False,
                                    subscription_id: int | None = None,
                                    entry_id: int | None = None) -> bool:
        """確認待ちを確定する。二重押し・ID不一致では False を返して何も変えない。

        請求日を変える場合、charge_date_range の範囲外なら ValueError（理由は日本語）。
        """
        charge = self.subscription_charge_checked(charge_id, subscription_id, entry_id)
        if not charge or charge["status"] != "pending" or not charge["entry_id"]:
            return False
        new_amount = int(charge["amount"] if amount is None else amount)
        new_date = self._date_text(billing_date) or charge["billing_date"]
        if new_date != charge["billing_date"]:
            self.check_charge_date(charge, new_date)
        now = now_iso()
        with self.conn:
            cur = self.conn.execute(
                "UPDATE subscription_charges SET status='confirmed', amount=?, billing_date=?, "
                "resolved_at=? WHERE id=? AND status='pending'",
                (new_amount, new_date, now, charge_id),
            )
            if cur.rowcount == 0:
                return False
            self.conn.execute(
                "UPDATE entries SET date=?, total=?, status='confirmed', confirmed_at=? WHERE id=?",
                (new_date, new_amount, now, charge["entry_id"]),
            )
            self.conn.execute(
                "UPDATE items SET list_price=?, discount=0, paid=? WHERE entry_id=?",
                (new_amount, new_amount, charge["entry_id"]),
            )
            if apply_future_amount:
                self.conn.execute(
                    "UPDATE subscriptions SET amount=?, updated_at=? WHERE id=?",
                    (new_amount, now, charge["subscription_id"]),
                )
        return True

    def skip_subscription_charge(self, charge_id: int, cancel_subscription: bool = False,
                                 subscription_id: int | None = None,
                                 entry_id: int | None = None) -> bool:
        """その回は請求なしとして閉じる。未確定の支出は残さない。ID不一致なら False。"""
        charge = self.subscription_charge_checked(charge_id, subscription_id, entry_id)
        if not charge or charge["status"] != "pending":
            return False
        now = now_iso()
        status = "cancelled" if cancel_subscription else "skipped"
        with self.conn:
            cur = self.conn.execute(
                "UPDATE subscription_charges SET status=?, entry_id=NULL, resolved_at=? "
                "WHERE id=? AND status='pending'",
                (status, now, charge_id),
            )
            if cur.rowcount == 0:
                return False
            if charge["entry_id"]:
                self.conn.execute("DELETE FROM entries WHERE id=?", (charge["entry_id"],))
            if cancel_subscription:
                self.conn.execute(
                    "UPDATE subscriptions SET status='cancelled', cancelled_at=?, updated_at=? WHERE id=?",
                    (now, now, charge["subscription_id"]),
                )
        return True

    # ---- notification_log ----
    def was_notified(self, kind: str, target: str) -> bool:
        return self.q1("SELECT 1 FROM notification_log WHERE kind=? AND target=?", (kind, target)) is not None

    def log_notification(self, kind: str, target: str) -> bool:
        """記録できたら True（初回）。既に記録済みなら False。"""
        with self.conn:
            cur = self.conn.execute(
                "INSERT OR IGNORE INTO notification_log(kind, target, sent_at) VALUES (?,?,?)",
                (kind, target, now_iso()),
            )
        return cur.rowcount > 0

    def notified_targets(self, kind: str) -> set[str]:
        return {r["target"] for r in self.q("SELECT target FROM notification_log WHERE kind=?", (kind,))}

    @staticmethod
    def pair_key(a: int, b: int) -> str:
        return f"{min(a, b)}:{max(a, b)}"

    def mark_not_duplicate(self, entry_id: int, other_ids: Iterable[int]) -> int:
        """「重複ではない」と判断したペアを記録する（/check で再表示しない）。"""
        n = 0
        for other in other_ids:
            if other != entry_id and self.log_notification("dup_ok", self.pair_key(entry_id, other)):
                n += 1
        return n

    # ---- AI の呼び出し回数（太平洋時間の日付ごと） ----
    def ai_call_count(self, day: str) -> int:
        v = self.get_setting(f"ai_calls:{day}")
        try:
            return int(v) if v else 0
        except ValueError:
            return 0

    def record_ai_call(self, day: str) -> int:
        with self.conn:
            self.conn.execute(
                "INSERT INTO settings(key, value) VALUES (?, '1') "
                "ON CONFLICT(key) DO UPDATE SET value=CAST(COALESCE(value,'0') AS INTEGER)+1",
                (f"ai_calls:{day}",),
            )
        return self.ai_call_count(day)

    # ---- AI の回数制限中フラグ（再起動後も引き継ぐ） ----
    AI_QUOTA_KEY = "ai_quota_blocked_until"

    def ai_quota_until(self, now: datetime) -> datetime | None:
        """保存済みの回数制限の解除時刻。過ぎていれば None。"""
        until = _parse_iso(self.get_setting(self.AI_QUOTA_KEY))
        if until is None or now >= until:
            return None
        return until

    def set_ai_quota_until(self, until: datetime | None) -> None:
        self.set_setting(self.AI_QUOTA_KEY, until.isoformat() if until is not None else None)

    # ---- スナップショット・監査ログ ----
    def snapshot_entry(self, entry_id: int) -> dict | None:
        """entry＋items＋discounts の写し（監査ログ・楽観ロック用）。ai_raw は大きいので含めない。"""
        e = self.entry(entry_id)
        if e is None:
            return None
        keys = e.keys()
        entry = {k: e[k] for k in ENTRY_SNAPSHOT_COLS if k in keys}
        entry["payment_name"] = e["payment_name"]
        items = []
        for r in self.items(entry_id):
            rk = r.keys()
            d = {k: r[k] for k in ITEM_FP_COLS if k in rk}
            d["category"] = r["category"]
            items.append(d)
        discounts = [{"id": d["id"], "name": d["name"], "amount": d["amount"], "item_id": d["item_id"]}
                     for d in self.discounts(entry_id)]
        return {"entry": entry, "items": items, "discounts": discounts}

    def entry_fingerprint(self, entry_id: int) -> str | None:
        return snapshot_fingerprint(self.snapshot_entry(entry_id))

    def check_pending_unchanged(self, entry_id: int, fingerprint: str | None) -> sqlite3.Row:
        """未確定用の Modal の送信時に、開いたときから変わっていないか確かめる（F5 対策）。

        削除・確定済み・内容の変化（再読み取りの適用など）なら EditConflict。
        fingerprint が None なら内容の比較はしない。
        """
        e = self.entry(entry_id)
        if e is None:
            raise EditConflict(f"#{entry_id} は削除されています。書き込みませんでした。")
        if e["status"] != "pending":
            raise EditConflict(f"#{entry_id} は開いている間に確定されたため、書き込みませんでした。"
                               f"確定済みの修正は `/edit {entry_id}` から行ってください。")
        if fingerprint is not None and self.entry_fingerprint(entry_id) != fingerprint:
            raise EditConflict(f"#{entry_id} は開いている間に内容が変わったため（再読み取りの適用など）、"
                               "書き込みませんでした。もう一度開き直してください。")
        return e

    def _audit(self, entry_id: int, action: str, before: dict | None, after: dict | None,
               note: str | None = None) -> None:
        """監査ログを1行書く（コミットしない。変更と同じトランザクションで呼ぶ）。"""
        self.conn.execute(
            "INSERT INTO entry_audit(entry_id, action, before_json, after_json, note, created_at) "
            "VALUES (?,?,?,?,?,?)",
            (entry_id, action, _dump(before), _dump(after), note, now_iso()),
        )

    def audit_log(self, entry_id: int, limit: int = 10) -> list[sqlite3.Row]:
        return self.q(
            "SELECT * FROM entry_audit WHERE entry_id=? ORDER BY id DESC LIMIT ?", (entry_id, limit))

    # ---- 確定済みの修正（差分確認＋監査ログ） ----
    SUBSCRIPTION_EDIT_MSG = (
        "サブスク由来の登録は、店名・支払方法・カテゴリだけ直せます（金額・日付は請求履歴との整合のため変更不可）。"
        "直す場合は /delete で消して /add で入れ直してください。")

    @staticmethod
    def _check_item_values(name: str, quantity: int, list_price: int, discount: int) -> None:
        if not (name or "").strip():
            raise EditError("品名を入力してください。")
        if list_price < 0:
            raise EditError("定価は0以上にしてください。")
        if quantity < 1:
            raise EditError("数量は1以上にしてください。")
        if discount < 0 or discount > list_price:
            raise EditError("値引きは0以上、定価以下にしてください。")

    def _apply_op(self, e: sqlite3.Row, op: dict) -> None:
        """変更を1つ適用する（コミットしない）。受け付けられなければ EditError。"""
        kind = op.get("op")
        eid = e["id"]
        if e["kind"] == "refund":
            if kind != "refund_update":
                raise EditError("返金の登録は「返金を修正」からだけ直せます（符号の取り違えを防ぐため）。")
            self._apply_refund_update(e, op)
            return
        if kind == "refund_update":
            raise EditError("返金ではない登録です。")
        sub = e["source"] == "subscription"
        items = self.items(eid)
        state = self.refund_state(eid)
        assert state is not None
        refunded_items = {i["id"]: i["refunded"] for i in state["items"]}
        refunds = state["refunds"]

        if kind == "basic":
            store = (op.get("store") or "").strip()
            d = str(op["date"])
            total = int(op["total"])
            points = int(op.get("points_used") or 0)
            try:
                date.fromisoformat(d)
            except ValueError:
                raise EditError("日付の形式が正しくありません。") from None
            if sub and (d != e["date"] or total != int(e["total"]) or points != int(e["points_used"])):
                raise EditError(self.SUBSCRIPTION_EDIT_MSG)
            if total < 0:
                raise EditError("合計は0以上にしてください。")
            if points < 0:
                raise EditError("ポイント利用額は0以上にしてください。")
            if refunds:
                if total < state["refunded_total"]:
                    raise EditError(f"返金済み（¥{state['refunded_total']:,}）より小さい合計にはできません。")
                first = min(r["date"] for r in refunds)
                if d > first:
                    raise EditError(f"返金日（{first}）より後の日付にはできません。")
            self.conn.execute(
                "UPDATE entries SET store=?, date=?, total=?, points_used=?, payment_method_id=? WHERE id=?",
                (store, d, total, points, op.get("payment_method_id"), eid),
            )
        elif kind == "item_update":
            it = next((i for i in items if i["id"] == op["item_id"]), None)
            if it is None:
                raise EditConflict("この品目は削除されています。開き直してください。")
            name = (op.get("name") or "").strip()
            qty, price, disc = int(op["quantity"]), int(op["list_price"]), int(op["discount"])
            cid = op.get("category_id")
            self._check_item_values(name, qty, price, disc)
            if sub and (name != it["name"] or qty != it["quantity"] or price != it["list_price"]
                        or disc != it["discount"]):
                raise EditError(self.SUBSCRIPTION_EDIT_MSG)
            refunded = refunded_items.get(it["id"], 0)
            if refunded and price - disc < refunded:
                raise EditError(
                    f"「{it['name']}」は ¥{refunded:,} 返金済みなので、支払額をそれより小さくできません。")
            self._set_item(it["id"], name, qty, price, disc, cid)
            if refunded and cid != it["category_id"]:
                # 返金の品目も元の品目のカテゴリに合わせる（カテゴリ別の相殺を保つ）
                self.conn.execute("UPDATE items SET category_id=? WHERE refund_of_item=?", (cid, it["id"]))
        elif kind == "item_add":
            if sub:
                raise EditError(self.SUBSCRIPTION_EDIT_MSG)
            name = (op.get("name") or "").strip()
            qty, price, disc = int(op["quantity"]), int(op["list_price"]), int(op["discount"])
            self._check_item_values(name, qty, price, disc)
            self._add_item(eid, name, qty, price, disc, op.get("category_id"))
        elif kind == "item_delete":
            if sub:
                raise EditError(self.SUBSCRIPTION_EDIT_MSG)
            it = next((i for i in items if i["id"] == op["item_id"]), None)
            if it is None:
                raise EditConflict("この品目は既に削除されています。")
            if len(items) <= 1:
                raise EditError("最後の品目は削除できません（品目0件は禁止）。登録ごと消すときは /delete を使ってください。")
            if refunded_items.get(it["id"]):
                raise EditError("返金が付いている品目は削除できません。")
            self.conn.execute("DELETE FROM items WHERE id=?", (it["id"],))
        else:
            raise EditError("不明な変更です。")

    def _apply_refund_update(self, e: sqlite3.Row, op: dict) -> None:
        d = str(op["date"])
        amount = int(op["amount"])
        today = op.get("today")
        state = self.refund_state(e["refund_of"], exclude_refund_id=e["id"]) if e["refund_of"] else None
        if state is None:
            raise EditError("元の支出が見つかりません。")
        o = state["entry"]
        self._check_refund_date(d, o["date"], today)
        ritems = self.items(e["id"])
        per = {i["id"]: i for i in state["items"]}
        caps = [per[r["refund_of_item"]]["remaining"] if r["refund_of_item"] in per else 0 for r in ritems]
        cap_total = min(max(0, int(o["total"]) - state["refunded_total"]), sum(caps))
        if amount < 1:
            raise EditError("返金額は1円以上にしてください。")
        if amount > cap_total:
            raise EditError(f"返金額が返金できる残り（¥{cap_total:,}）を超えています。")
        for r, share in zip(ritems, allocate(amount, caps)):
            if share > 0:
                self.conn.execute(
                    "UPDATE items SET list_price=?, discount=0, paid=? WHERE id=?", (-share, -share, r["id"]))
            else:
                self.conn.execute("DELETE FROM items WHERE id=?", (r["id"],))
        self.conn.execute("UPDATE entries SET date=?, total=? WHERE id=?", (d, -amount, e["id"]))

    def _edit_core(self, entry_id: int, op: dict, expected_fp: str | None):
        e = self.entry(entry_id)
        if e is None:
            raise EditConflict(f"#{entry_id} は削除されています。")
        if e["status"] != "confirmed":
            raise EditConflict(f"#{entry_id} は確定済みではありません。未確定の修正は確認画面のボタンから行ってください。")
        before = self.snapshot_entry(entry_id)
        if expected_fp is not None and snapshot_fingerprint(before) != expected_fp:
            raise EditConflict("開いた後に内容が変わりました。もう一度 /edit から開き直してください。")
        rel_before = {r["id"]: self.snapshot_entry(r["id"]) for r in self.refunds_of(entry_id)}
        self._apply_op(e, op)
        after = self.snapshot_entry(entry_id)
        if snapshot_fingerprint(after) == snapshot_fingerprint(before):
            raise EditError("変更点がありません。")
        changes = []
        for rid, b in rel_before.items():
            a = self.snapshot_entry(rid)
            if snapshot_fingerprint(a) != snapshot_fingerprint(b):
                changes.append((rid, b, a))
        return before, after, changes

    def preview_edit(self, entry_id: int, op: dict, expected_fp: str | None) -> tuple[dict, dict]:
        """確定済みへの変更を試しに当てて (変更前, 変更後) を返す。DBは変えない。"""
        out: dict[str, tuple[dict, dict]] = {}
        try:
            with self.conn:
                before, after, _ = self._edit_core(entry_id, op, expected_fp)
                out["v"] = (before, after)
                raise _Rollback
        except _Rollback:
            pass
        return out["v"]

    def edit_confirmed_entry(self, entry_id: int, op: dict, expected_fp: str | None,
                             note: str | None = None) -> tuple[dict, dict]:
        """確定のまま修正する。状態・指紋の再確認、適用、監査ログを1トランザクションで行う。"""
        with self.conn:
            before, after, changes = self._edit_core(entry_id, op, expected_fp)
            self._audit(entry_id, "edit", before, after, note)
            for rid, b, a in changes:
                self._audit(rid, "edit", b, a, f"元の #{entry_id} の修正に追従")
            orig_id = before["entry"].get("refund_of")
            if before["entry"].get("kind") == "refund" and orig_id:
                # 返金の修正は元の支出の /history にも残す
                self._audit(orig_id, "refund_edit", before, after, f"返金 #{entry_id} の修正")
        return before, after

    # ---- 返金 ----
    def refunds_of(self, entry_id: int) -> list[sqlite3.Row]:
        return self.q("SELECT * FROM entries WHERE refund_of=? ORDER BY date, id", (entry_id,))

    @staticmethod
    def refund_memo(row: sqlite3.Row | dict | None) -> str | None:
        """返金のメモ（返金 entry の ai_raw に JSON で入れている）。"""
        if row is None or row["kind"] != "refund" or not row["ai_raw"]:
            return None
        try:
            return json.loads(row["ai_raw"]).get("refund_memo") or None
        except (ValueError, AttributeError):
            return None

    def refund_state(self, entry_id: int, exclude_refund_id: int | None = None) -> dict | None:
        """元の支出の返金状況。返金は未確定も含めて数える（二重返金の防止）。"""
        e = self.entry(entry_id)
        if e is None:
            return None
        refunds = [r for r in self.refunds_of(entry_id) if r["id"] != exclude_refund_id]
        refunded_total = -sum(int(r["total"]) for r in refunds)
        confirmed_refunded = -sum(int(r["total"]) for r in refunds if r["status"] == "confirmed")
        per_item: dict[int, int] = {}
        if refunds:
            marks = ",".join("?" * len(refunds))
            for r in self.q(f"SELECT refund_of_item, paid FROM items WHERE entry_id IN ({marks})",
                            [r["id"] for r in refunds]):
                if r["refund_of_item"] is not None:
                    per_item[r["refund_of_item"]] = per_item.get(r["refund_of_item"], 0) - int(r["paid"])
        items = []
        for it in self.items(entry_id):
            refunded = per_item.get(it["id"], 0)
            items.append({"id": it["id"], "name": it["name"], "paid": int(it["paid"]),
                          "category_id": it["category_id"], "tax_rate": it["tax_rate"],
                          "refunded": refunded, "remaining": max(0, int(it["paid"]) - refunded)})
        remaining = max(0, min(int(e["total"]) - refunded_total, sum(i["remaining"] for i in items)))
        return {"entry": e, "refunds": refunds, "refunded_total": refunded_total,
                "confirmed_refunded": confirmed_refunded, "items": items, "remaining": remaining}

    @staticmethod
    def _check_refund_date(d: str, original_date: str, today: date | None) -> None:
        try:
            dd = date.fromisoformat(d)
        except ValueError:
            raise RefundError("返金日の形式が正しくありません。") from None
        if d < original_date:
            raise RefundError(f"返金日は元の日付（{original_date}）より前にできません。")
        if today is not None and dd > today:
            raise RefundError("返金日が未来になっています。")

    def plan_refund(self, original_id: int, refund_date: date | str, amount: int | None = None,
                    item_id: int | None = None, today: date | None = None,
                    exclude_refund_id: int | None = None) -> dict:
        """返金額と品目ごとの配分を決める（書き込まない）。条件を満たさなければ RefundError。"""
        state = self.refund_state(original_id, exclude_refund_id)
        if state is None:
            raise RefundError(f"#{original_id} は見つかりません。")
        e = state["entry"]
        if e["kind"] != "expense":
            raise RefundError("返金の返金はできません。元の支出のIDを指定してください。")
        if e["status"] != "confirmed":
            raise RefundError("元の支出が未確定です。請求されていないなら確認画面の「破棄」で消してください。")
        d = self._date_text(refund_date) or ""
        self._check_refund_date(d, e["date"], today)
        entry_left = max(0, int(e["total"]) - state["refunded_total"])
        if item_id is not None:
            target = next((i for i in state["items"] if i["id"] == item_id), None)
            if target is None:
                raise RefundError("指定した品目はこの支出にありません。")
            cap = min(target["remaining"], entry_left)
            if cap <= 0:
                raise RefundError(f"「{target['name']}」はすでに全額返金済みです。")
        else:
            target = None
            cap = state["remaining"]
            if cap <= 0:
                raise RefundError("すでに全額返金済みです（未確定の返金も含む）。")
        amt = cap if amount is None else int(amount)
        if amt < 1:
            raise RefundError("返金額は1円以上にしてください。")
        if amt > cap:
            raise RefundError(f"返金額が返金できる残り（¥{cap:,}）を超えています。")
        if target is not None:
            shares = [(target, amt)]
        else:
            # 品目ごとの残り返金可能額に比例して配分する（合計は必ず amt）
            shares = list(zip(state["items"], allocate(amt, [i["remaining"] for i in state["items"]])))
        return {"entry": e, "date": d, "amount": amt,
                "shares": [(it, s) for it, s in shares if s > 0]}

    def create_refund(self, original_id: int, refund_date: date | str, amount: int | None = None,
                      item_id: int | None = None, memo: str | None = None,
                      today: date | None = None) -> int:
        """未確定の返金 entry（合計・品目とも負）を作る。登録するまで集計には入らない。"""
        with self.conn:
            plan = self.plan_refund(original_id, refund_date, amount, item_id, today)
            e = plan["entry"]
            memo = (memo or "").strip() or None
            rid = self._insert_entry({
                "date": plan["date"], "store": e["store"], "total": -plan["amount"],
                "source": "manual", "payment_method_id": e["payment_method_id"], "points_used": 0,
                "kind": "refund", "refund_of": original_id,
                "ai_raw": json.dumps({"refund_memo": memo}, ensure_ascii=False) if memo else None,
            })
            self._insert_items(rid, [
                {"name": it["name"], "quantity": 1, "list_price": -share, "discount": 0,
                 "paid": -share, "tax_rate": it["tax_rate"], "category_id": it["category_id"],
                 "refund_of_item": it["id"]}
                for it, share in plan["shares"]
            ], [])
        return rid

    def confirm_refund(self, refund_id: int) -> bool:
        """返金を登録する。元の残りを再確認し、元の支出の監査ログに残す。二重押しは False。"""
        with self.conn:
            r = self.entry(refund_id)
            if r is None or r["kind"] != "refund" or r["status"] != "pending":
                return False
            orig_id = r["refund_of"]
            state = self.refund_state(orig_id, exclude_refund_id=refund_id) if orig_id else None
            if state is None:
                raise RefundError("元の支出が見つかりません。")
            e = state["entry"]
            if e["status"] != "confirmed" or e["kind"] != "expense":
                raise RefundError("元の支出が確定済みの支出ではありません。")
            amount = -int(r["total"])
            entry_left = max(0, int(e["total"]) - state["refunded_total"])
            if amount < 1 or amount > entry_left:
                raise RefundError(f"返金額が元の支出の残り（¥{entry_left:,}）を超えています。")
            per = {i["id"]: i for i in state["items"]}
            for it in self.items(refund_id):
                t = per.get(it["refund_of_item"])
                if t is None or -int(it["paid"]) > t["remaining"]:
                    raise RefundError("品目ごとの返金額が元の品目の残りを超えています。")
            cur = self.conn.execute(
                "UPDATE entries SET status='confirmed', confirmed_at=? WHERE id=? AND status='pending'",
                (now_iso(), refund_id))
            if cur.rowcount == 0:
                return False
            memo = self.refund_memo(r)
            note = f"返金 #{refund_id} ¥{amount:,}" + (f"（{memo}）" if memo else "")
            self._audit(orig_id, "refund_create", None, self.snapshot_entry(refund_id), note)
        return True

    # ---- 再読み取りの提案 ----
    def create_reread_proposal(self, entry_id: int, raw_text: str | None, payload: dict,
                               base_fingerprint: str) -> int:
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO reread_proposals(entry_id, raw_text, normalized_json, base_fingerprint, "
                "status, created_at) VALUES (?,?,?,?, 'pending', ?)",
                (entry_id, raw_text, json.dumps(payload, ensure_ascii=False), base_fingerprint, now_iso()),
            )
        return int(cur.lastrowid)

    def reread_proposal(self, proposal_id: int) -> sqlite3.Row | None:
        return self.q1("SELECT * FROM reread_proposals WHERE id=?", (proposal_id,))

    def reread_proposal_checked(self, proposal_id: int, entry_id: int | None) -> sqlite3.Row | None:
        """ボタンに埋めた entry ID と照合して提案を返す。合わなければ None（提案IDの再利用対策）。

        entry_id が None（旧形式のボタン）なら照合しない。
        """
        p = self.reread_proposal(proposal_id)
        if p is None or (entry_id is not None and p["entry_id"] != entry_id):
            return None
        return p

    def discard_reread(self, proposal_id: int, entry_id: int | None = None) -> bool:
        if self.reread_proposal_checked(proposal_id, entry_id) is None:
            return False
        with self.conn:
            cur = self.conn.execute(
                "UPDATE reread_proposals SET status='discarded', resolved_at=? WHERE id=? AND status='pending'",
                (now_iso(), proposal_id))
        return cur.rowcount > 0

    def expire_reread_proposals(self, now: datetime | None = None) -> int:
        """24時間を過ぎた未処理の提案を破棄扱いにする（定期処理から呼ぶ）。"""
        now = now or datetime.now().astimezone()
        expired = []
        for r in self.q("SELECT id, created_at FROM reread_proposals WHERE status='pending'"):
            created = _parse_iso(r["created_at"])
            if created is None or now - created > REREAD_TTL:
                expired.append((now_iso(), r["id"]))
        if expired:
            with self.conn:
                self.conn.executemany(
                    "UPDATE reread_proposals SET status='discarded', resolved_at=? WHERE id=? AND status='pending'",
                    expired)
        return len(expired)

    def _reread_carryover(self, e: sqlite3.Row, payload: dict) -> tuple[int | None, list[dict]]:
        """置き換え時の引き継ぎ：(支払方法ID, カテゴリを引き継いだ品目)。

        支払方法は今の値があれば残し、NULL のときだけ読み取り値で埋める。
        正規化した品名が今の品目と一致すれば、今のカテゴリを引き継ぐ（手で直したカテゴリを守る）。
        """
        cats: dict[str, int] = {}
        for it in self.items(e["id"]):
            if it["category_id"] is not None:
                cats.setdefault(self._normalize_for_duplicate(it["name"]), it["category_id"])
        new_items = []
        for it in payload["items"]:
            key = self._normalize_for_duplicate(it["name"])
            new_items.append({**it, "category_id": cats.get(key, it.get("category_id"))})
        pid = e["payment_method_id"] if e["payment_method_id"] is not None \
            else payload["entry"].get("payment_method_id")
        return pid, new_items

    def reread_preview(self, proposal_id: int) -> tuple[dict, dict, dict] | None:
        """(今のスナップショット, 置き換え後の見込み, 提案の中身) を返す。DBは変えない。"""
        p = self.reread_proposal(proposal_id)
        if p is None:
            return None
        e = self.entry(p["entry_id"])
        if e is None:
            return None
        payload = json.loads(p["normalized_json"])
        before = self.snapshot_entry(e["id"])
        pid, new_items = self._reread_carryover(e, payload)
        cat_names = {r["id"]: r["name"] for r in self.categories()}
        pay = self.q1("SELECT name FROM payment_methods WHERE id=?", (pid,)) if pid else None
        ne = payload["entry"]
        after = {
            "entry": {**before["entry"], "date": ne["date"], "store": ne.get("store") or "",
                      "total": int(ne["total"]), "points_used": int(ne.get("points_used") or 0),
                      "payment_method_id": pid, "payment_name": pay["name"] if pay else None},
            "items": [{**it, "category": cat_names.get(it.get("category_id"))} for it in new_items],
            "discounts": payload.get("discounts") or [],
        }
        return before, after, payload

    def apply_reread(self, proposal_id: int, now: datetime | None = None,
                     entry_id: int | None = None) -> dict:
        """提案どおりに品目・値引き・基本情報を置き換える。

        指紋が提案作成時と違う・状態が変わった・処理済み・期限切れなら EditConflict。
        支払方法は今の値があれば残し、正規化した品名が一致する品目は今のカテゴリを引き継ぐ。
        確定済みなら監査ログに前後を残す。entry_id と画像は変わらない。
        entry_id を渡すと提案の対象と照合し、違えば EditConflict（提案IDの再利用対策）。
        """
        now = now or datetime.now().astimezone()
        p = self.reread_proposal_checked(proposal_id, entry_id)
        if p is None:
            raise EditConflict("この読み直し結果は見つかりません。")
        if p["status"] != "pending":
            raise EditConflict("この読み直し結果は処理済みです（二重押し）。")
        created = _parse_iso(p["created_at"])
        if created is None or now - created > REREAD_TTL:
            self.discard_reread(proposal_id)
            raise EditConflict("読み直し結果の有効期限（24時間）が切れました。もう一度読み直してください。")
        with self.conn:
            p = self.reread_proposal(proposal_id)
            if p is None or p["status"] != "pending":
                raise EditConflict("この読み直し結果は処理済みです（二重押し）。")
            eid = p["entry_id"]
            e = self.entry(eid)
            if e is None:
                raise EditConflict("この登録は削除されています。")
            if e["kind"] != "expense":
                raise EditConflict("返金の登録は再読み取りできません。")
            if self.refunds_of(eid):
                raise EditConflict("返金が付いている支出は再読み取りで置き換えられません。")
            before = self.snapshot_entry(eid)
            if snapshot_fingerprint(before) != p["base_fingerprint"]:
                raise EditConflict("読み直した後に内容・状態が変わりました。もう一度読み直してください。")
            payload = json.loads(p["normalized_json"])
            new_entry = payload["entry"]
            pid, new_items = self._reread_carryover(e, payload)
            self.conn.execute("DELETE FROM discounts WHERE entry_id=?", (eid,))
            self.conn.execute("DELETE FROM items WHERE entry_id=?", (eid,))
            self._insert_items(eid, new_items, payload.get("discounts") or [])
            self.conn.execute(
                "UPDATE entries SET date=?, store=?, total=?, points_used=?, payment_method_id=?, ai_raw=? "
                "WHERE id=?",
                (new_entry["date"], new_entry.get("store") or "", int(new_entry["total"]),
                 int(new_entry.get("points_used") or 0), pid, p["raw_text"], eid),
            )
            ts = now_iso()
            self.conn.execute(
                "UPDATE reread_proposals SET status='applied', resolved_at=? WHERE id=?", (ts, proposal_id))
            self.conn.execute(
                "UPDATE reread_proposals SET status='discarded', resolved_at=? "
                "WHERE entry_id=? AND status='pending' AND id != ?", (ts, eid, proposal_id))
            after = self.snapshot_entry(eid)
            if e["status"] == "confirmed":
                self._audit(eid, "reread", before, after, f"再読み取り #{proposal_id} を適用")
        return {"entry_id": eid, "status": e["status"], "before": before, "after": after}

    # ---- 検索 ----
    def search_entries(self, *, keyword: str | None = None, start: str | None = None,
                       end: str | None = None, min_total: int | None = None,
                       max_total: int | None = None, category_id: int | None = None,
                       payment_method_id: int | None = None, payment_unset: bool = False,
                       source: str | None = None, status: str | None = None,
                       limit: int = 25) -> dict:
        """条件に合う登録を新しい順に返す。件数・合計は limit で切る前の全件で数える。"""
        where: list[str] = []
        params: list[Any] = []
        if start:
            where.append("e.date >= ?")
            params.append(start)
        if end:
            where.append("e.date <= ?")
            params.append(end)
        if min_total is not None:
            where.append("e.total >= ?")
            params.append(int(min_total))
        if max_total is not None:
            where.append("e.total <= ?")
            params.append(int(max_total))
        if payment_unset:
            where.append("e.payment_method_id IS NULL")
        elif payment_method_id is not None:
            where.append("e.payment_method_id = ?")
            params.append(payment_method_id)
        if source:
            where.append("e.source = ?")
            params.append(source)
        if status:
            where.append("e.status = ?")
            params.append(status)
        if category_id is not None:
            where.append("EXISTS (SELECT 1 FROM items ci WHERE ci.entry_id=e.id AND ci.category_id=?)")
            params.append(category_id)
        kw = norm_text(keyword).strip() if keyword else ""
        if kw:
            pat = f"%{like_escape(kw)}%"
            where.append(
                "(kb_norm(e.store) LIKE ? ESCAPE '\\' OR EXISTS (SELECT 1 FROM items ki "
                "WHERE ki.entry_id=e.id AND kb_norm(ki.name) LIKE ? ESCAPE '\\'))")
            params += [pat, pat]
        sql = (
            "SELECT e.*, p.name AS payment_name, "
            "(SELECT COALESCE(-SUM(r.total),0) FROM entries r "
            " WHERE r.refund_of=e.id AND r.status='confirmed') AS refunded "
            "FROM entries e LEFT JOIN payment_methods p ON p.id=e.payment_method_id "
            + ("WHERE " + " AND ".join(where) + " " if where else "")
            + "ORDER BY e.date DESC, e.id DESC"
        )
        rows = self.q(sql, params)
        if kw:
            # LIKE の結果を Python 側でも同じ正規化で確かめる
            names = self._item_names([r["id"] for r in rows])
            rows = [r for r in rows
                    if kw in norm_text(r["store"]) or any(kw in norm_text(n) for n in names.get(r["id"], []))]
        category_total = None
        if category_id is not None:
            category_total = 0
            ids = [r["id"] for r in rows]
            for k in range(0, len(ids), 500):
                chunk = ids[k:k + 500]
                category_total += self.q1(
                    f"SELECT COALESCE(SUM(paid),0) AS s FROM items WHERE category_id=? "
                    f"AND entry_id IN ({','.join('?' * len(chunk))})", [category_id, *chunk])["s"]
        return {"rows": rows[:limit], "count": len(rows),
                "total": sum(int(r["total"]) for r in rows), "category_total": category_total}

    def _item_names(self, entry_ids: list[int]) -> dict[int, list[str]]:
        out: dict[int, list[str]] = {}
        for k in range(0, len(entry_ids), 500):
            chunk = entry_ids[k:k + 500]
            for r in self.q(f"SELECT entry_id, name FROM items WHERE entry_id IN ({','.join('?' * len(chunk))})",
                            chunk):
                out.setdefault(r["entry_id"], []).append(r["name"])
        return out
