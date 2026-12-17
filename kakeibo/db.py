"""SQLite のスキーマと基本操作。"""
from __future__ import annotations

import hashlib
import re
import sqlite3
import unicodedata
from collections import Counter
from datetime import date, datetime, timedelta
from difflib import SequenceMatcher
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


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


class DB:
    def __init__(self, path: Path | str):
        self.path = Path(path) if str(path) != ":memory:" else None
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.execute("PRAGMA journal_mode = WAL")
        self.conn.executescript(SCHEMA)
        self._migrate_entries_source()
        self._migrate_image_hash()
        self.conn.executescript(SUBSCRIPTION_SCHEMA)
        self._seed()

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
            cur = self.conn.execute(
                "INSERT INTO entries(date, store, total, source, payment_method_id, points_used, "
                "image_path, image_hash, ai_raw, status, created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?, 'pending', ?)",
                (
                    entry["date"], entry.get("store") or "", int(entry["total"]), entry["source"],
                    entry.get("payment_method_id"), int(entry.get("points_used") or 0),
                    entry.get("image_path"), entry.get("image_hash"), entry.get("ai_raw"), now_iso(),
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

    def duplicate_candidates(self, entry_id: int, limit: int = 5) -> list[dict]:
        """同じレシートを二重に読み込んだ可能性のある過去登録を返す。

        同じ画像、日付・店名・合計の一致、品目構成の一致を組み合わせて判定する。
        日付が1日ずれている場合は、店名と2品目以上の品目構成が一致したときだけ候補にする
        （毎日の同じ1品購入を止めないため）。手入力同士も対象外で、レシート等との
        突き合わせは残す。サブスク請求自体は判定しないが、領収画面を貼った場合の
        相手候補には含める。
        """
        entry = self.entry(entry_id)
        if not entry or entry["source"] == "subscription":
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
            same_image = bool(entry["image_hash"] and r["image_hash"] == entry["image_hash"])
            same_date = r["date"] == entry["date"]
            same_total = int(r["total"]) == int(entry["total"])
            store_similar = self._store_similar(entry["store"], r["store"])
            other_items = self._item_signature(r["id"])
            same_items = bool(own_items) and own_items == other_items

            if entry["source"] == "manual" and r["source"] == "manual":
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
            cur = self.conn.execute(
                "INSERT INTO entries(date, store, total, source, payment_method_id, points_used, "
                "status, created_at) VALUES (?,?,?,?,?,0,'pending',?)",
                (billing, sub["name"], amount, "subscription", sub["payment_method_id"], now_iso()),
            )
            entry_id = int(cur.lastrowid)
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
                                    apply_future_amount: bool = False) -> bool:
        """確認待ちを確定する。二重押しでは False を返して何も変えない。"""
        charge = self.subscription_charge(charge_id)
        if not charge or charge["status"] != "pending" or not charge["entry_id"]:
            return False
        new_amount = int(charge["amount"] if amount is None else amount)
        new_date = self._date_text(billing_date) or charge["billing_date"]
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

    def skip_subscription_charge(self, charge_id: int, cancel_subscription: bool = False) -> bool:
        """その回は請求なしとして閉じる。未確定の支出は残さない。"""
        charge = self.subscription_charge(charge_id)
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
