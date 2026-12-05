"""CloudDock order and inventory storage."""

import json
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS capacity (
    provider TEXT PRIMARY KEY, enabled INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS offers (
    sku TEXT PRIMARY KEY, data TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT, customer INTEGER NOT NULL,
    offer TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'payment',
    reference TEXT UNIQUE, remote_id TEXT, server_id TEXT, address TEXT,
    login BLOB, next_at INTEGER NOT NULL DEFAULT 0, deadline INTEGER NOT NULL DEFAULT 0,
    notified INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS customer_orders ON orders(customer, id);
CREATE INDEX IF NOT EXISTS order_work ON orders(status, next_at);
CREATE TABLE IF NOT EXISTS update_message (
    id INTEGER PRIMARY KEY CHECK(id = 1), chat_id INTEGER, message_id INTEGER, revision TEXT
);
"""


def open_db(path):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode = WAL")
    db.executescript(SCHEMA)
    # A previous process may have issued a purchase before recording its result.
    with db:
        db.execute("UPDATE orders SET status='review', notified=0 WHERE status='creating'")
    return db


def enabled(db, provider):
    row = db.execute("SELECT enabled FROM capacity WHERE provider=?", (provider,)).fetchone()
    return bool(row and row["enabled"])


def offers(db):
    return [json.loads(row[0]) for row in db.execute("SELECT data FROM offers WHERE enabled=1 ORDER BY sku")]


def save_offer(db, offer):
    with db:
        db.execute("""
            INSERT INTO offers VALUES (?, ?, 1)
            ON CONFLICT(sku) DO UPDATE SET data=excluded.data, enabled=1
        """, (offer["sku"], json.dumps(offer, ensure_ascii=False)))


def order(db, order_id, customer=None):
    if customer is None:
        return db.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
    return db.execute("SELECT * FROM orders WHERE id=? AND customer=?", (order_id, customer)).fetchone()
