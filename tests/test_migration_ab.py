import sqlite3
from datetime import date

from kakeibo import processing, stats
from kakeibo.bot import help_embeds
from kakeibo.db import DB, SCHEMA, SUBSCRIPTION_SCHEMA


def make_current_schema_db(path):
    """デプロイA/B より前のスキーマ（現行の本番相当）を作る。"""
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    conn.executescript(SUBSCRIPTION_SCHEMA)
    conn.executescript("""
        INSERT INTO categories(name, sort_order) VALUES ('食費', 0), ('その他', 1);
        INSERT INTO payment_methods(name, kind) VALUES ('現金', '現金');
        INSERT INTO entries(id, date, store, total, source, status, created_at)
        VALUES (7, '2026-11-02', '旧', 1200, 'receipt', 'confirmed', '2026-11-02T00:00:00+09:00');
        INSERT INTO items(entry_id, name, list_price, paid, category_id) VALUES (7, '旧品目', 1200, 1200, 1);
    """)
    conn.commit()
    conn.close()


def test_migration_adds_columns_tables_and_keeps_totals(tmp_path):
    path = tmp_path / "kakeibo.db"
    make_current_schema_db(path)
    db = DB(path)
    cols = {r["name"] for r in db.q("PRAGMA table_info(entries)")}
    assert {"kind", "refund_of"} <= cols
    assert "refund_of_item" in {r["name"] for r in db.q("PRAGMA table_info(items)")}
    tables = {r["name"] for r in db.q("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"entry_audit", "reread_proposals"} <= tables
    assert db.entry(7)["kind"] == "expense" and db.entry(7)["refund_of"] is None
    p = stats.month_period(2026, 11)
    assert stats.total(db, p) == 1200 and stats.entry_count(db, p) == 1
    assert db.q("PRAGMA foreign_key_check") == []
    db.conn.close()

    again = DB(path)  # 2回開いても冪等
    assert again.entry(7)["kind"] == "expense"
    assert stats.total(again, p) == 1200
    assert len([r for r in again.q("PRAGMA table_info(entries)") if r["name"] == "kind"]) == 1


def test_help_embeds_fit_discord_limits_and_mention_unimplemented():
    embeds = help_embeds("all")
    assert len(embeds) <= 10
    assert sum(len(e) for e in embeds) <= 6000
    for e in embeds:
        assert len(e.fields) <= 25
        for f in e.fields:
            assert len(f.name) <= 256 and len(f.value) <= 1024
    text = "\n".join(f.value for e in embeds for f in e.fields)
    for cmd in ("/check", "/search", "/edit", "/history", "/refund", "再読み取り"):
        assert cmd in text
    assert "カード明細CSV" in text and "予定支出" in text
    assert help_embeds("edit")[0].title.startswith("✏️")


def test_refund_like_receipt_gets_warning():
    raw = {"document_type": "receipt", "store": "スーパー", "date": "2026-11-08",
           "payment_method": None, "payment_text": None, "points_used": 0,
           "tax_mode": "inclusive", "total": 300,
           "lines": [{"kind": "item", "name": "返品 牛乳", "amount": -300, "quantity": 1,
                      "tax_rate": 8, "category": "食費"}], "notes": None}
    n = processing.normalize(raw, date(2026, 11, 9), ["食費", "その他"])
    assert processing.REFUND_WARNING in n.warnings
    assert n.items[0]["paid"] == 300  # 金額の扱いは変えない（警告だけ）
