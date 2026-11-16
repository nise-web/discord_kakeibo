"""SQLite のスキーマと基本操作。"""
from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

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
    source TEXT NOT NULL CHECK (source IN ('receipt','manual','online')),
    payment_method_id INTEGER REFERENCES payment_methods(id),
    points_used INTEGER NOT NULL DEFAULT 0,
    image_path TEXT,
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


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


class DB:
    def __init__(self, path: Path | str):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.executescript(SCHEMA)
        self._seed()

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
            cur = self.conn.execute(
                "INSERT INTO entries(date, store, total, source, payment_method_id, points_used, "
                "image_path, ai_raw, status, created_at) VALUES (?,?,?,?,?,?,?,?, 'pending', ?)",
                (
                    entry["date"], entry.get("store") or "", int(entry["total"]), entry["source"],
                    entry.get("payment_method_id"), int(entry.get("points_used") or 0),
                    entry.get("image_path"), entry.get("ai_raw"), now_iso(),
                ),
            )
            entry_id = cur.lastrowid
            item_ids = []
            for pos, it in enumerate(items):
                c = self.conn.execute(
                    "INSERT INTO items(entry_id, position, name, quantity, list_price, discount, paid, "
                    "tax_rate, category_id) VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        entry_id, pos, it["name"], int(it.get("quantity") or 1), int(it["list_price"]),
                        int(it.get("discount") or 0), int(it["paid"]), int(it.get("tax_rate") or 10),
                        it.get("category_id"),
                    ),
                )
                item_ids.append(c.lastrowid)
            for d in discounts:
                idx = d.get("item_index")
                self.conn.execute(
                    "INSERT INTO discounts(entry_id, name, amount, item_id) VALUES (?,?,?,?)",
                    (entry_id, d["name"], int(d["amount"]), item_ids[idx] if idx is not None else None),
                )
        return entry_id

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
                   "confirmed_at", "channel_id", "message_id", "image_path"}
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

    def delete_entry(self, entry_id: int) -> None:
        with self.conn:
            self.conn.execute("DELETE FROM entries WHERE id=?", (entry_id,))

    def recent_entries(self, limit: int) -> list[sqlite3.Row]:
        return self.q(
            "SELECT e.*, p.name AS payment_name, "
            "(SELECT COUNT(*) FROM items i WHERE i.entry_id=e.id) AS n_items "
            "FROM entries e LEFT JOIN payment_methods p ON p.id=e.payment_method_id "
            "ORDER BY e.date DESC, e.id DESC LIMIT ?",
            (limit,),
        )

    def stale_pending(self, older_than_iso: str) -> list[sqlite3.Row]:
        return self.q(
            "SELECT * FROM entries WHERE status='pending' AND created_at <= ? ORDER BY id",
            (older_than_iso,),
        )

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
