"""CloudDock order and inventory storage."""

import json
import sqlite3
import tempfile

from cryptography.fernet import Fernet

SCHEMA = """
CREATE TABLE IF NOT EXISTS customers (
    id INTEGER PRIMARY KEY, name TEXT NOT NULL, username TEXT, seen_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS wallet_entries (
    id INTEGER PRIMARY KEY, customer INTEGER NOT NULL, currency TEXT NOT NULL,
    amount INTEGER NOT NULL, actor INTEGER NOT NULL, order_id INTEGER UNIQUE,
    created_at INTEGER NOT NULL DEFAULT (CAST(strftime('%s','now') AS INTEGER))
);
CREATE INDEX IF NOT EXISTS wallet_customer ON wallet_entries(customer, currency);
CREATE TABLE IF NOT EXISTS shop_settings (
    name TEXT PRIMARY KEY, value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS provider_credentials (
    provider TEXT PRIMARY KEY, secret BLOB NOT NULL
);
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
CREATE TABLE IF NOT EXISTS hourly_terms (
    order_id INTEGER PRIMARY KEY, expires_at INTEGER NOT NULL,
    notified INTEGER NOT NULL DEFAULT 0, retry_at INTEGER NOT NULL DEFAULT 0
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
        db.execute("INSERT OR IGNORE INTO customers SELECT DISTINCT customer, '', NULL, 0 FROM orders")
        db.execute("UPDATE orders SET status='review', notified=0 WHERE status='creating'")
    return db


def enabled(db, provider):
    row = db.execute("SELECT enabled FROM capacity WHERE provider=?", (provider,)).fetchone()
    return bool(row and row["enabled"])


def offers(db):
    return [json.loads(row[0]) for row in db.execute("SELECT data FROM offers WHERE enabled=1 ORDER BY sku")]


def save_offer(db, offer, *, enable_provider=False):
    save_offers(db, [offer], provider=offer["provider"] if enable_provider else None)


def save_offers(db, offers, *, provider=None):
    with db:
        db.executemany("""
            INSERT INTO offers VALUES (?, ?, 1)
            ON CONFLICT(sku) DO UPDATE SET data=excluded.data, enabled=1
        """, [(offer["sku"], json.dumps(offer, ensure_ascii=False)) for offer in offers])
        if provider:
            db.execute("INSERT OR REPLACE INTO capacity VALUES (?,1)", (provider,))


def order(db, order_id, customer=None):
    if customer is None:
        return db.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
    return db.execute("SELECT * FROM orders WHERE id=? AND customer=?", (order_id, customer)).fetchone()


def load_cipher(path, db, legacy_key=None):
    if legacy_key:
        Fernet(legacy_key.encode())
    key_path = path / "data.key"
    if not key_path.exists():
        if not legacy_key and db.execute("SELECT 1 FROM orders WHERE login IS NOT NULL UNION ALL SELECT 1 FROM provider_credentials LIMIT 1").fetchone():
            raise ValueError("Restore the existing CloudDock encryption key")
        with tempfile.NamedTemporaryFile(dir=path) as staged:
            staged.write(legacy_key.encode() if legacy_key else Fernet.generate_key())
            staged.flush()
            try:
                key_path.hardlink_to(staged.name)
            except FileExistsError:
                pass
    return Fernet(key_path.read_bytes())


def setting(db, name, default=""):
    row = db.execute("SELECT value FROM shop_settings WHERE name=?", (name,)).fetchone()
    return row[0] if row else default


def set_setting(db, name, value):
    with db:
        db.execute("INSERT OR REPLACE INTO shop_settings VALUES (?, ?)", (name, value))


def credential(db, provider):
    row = db.execute("SELECT secret FROM provider_credentials WHERE provider=?", (provider,)).fetchone()
    return row[0] if row else None


def save_credential(db, cipher, provider, value):
    with db:
        db.execute("INSERT OR REPLACE INTO provider_credentials VALUES (?, ?)",
                   (provider, cipher.encrypt(value.encode())))



def remember_customer(db, user, now):
    with db:
        db.execute("""
            INSERT INTO customers VALUES (?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET name=excluded.name, username=excluded.username, seen_at=excluded.seen_at
        """, (user.id, user.full_name, user.username, now))


def wallet_balance(db, customer, currency):
    return db.execute(
        "SELECT COALESCE(SUM(amount),0) FROM wallet_entries WHERE customer=? AND currency=?",
        (customer, currency),
    ).fetchone()[0]


def wallet_move(db, customer, currency, amount, actor, order_id=None):
    with db:
        db.execute("BEGIN IMMEDIATE")
        if order_id is not None:
            row = order(db, order_id, customer)
            if not row or row["status"] != "payment":
                return "closed"
        balance = wallet_balance(db, customer, currency)
        if not 0 <= balance + amount <= 100_000_000_000_000:
            return "balance"
        db.execute(
            "INSERT INTO wallet_entries(customer,currency,amount,actor,order_id) VALUES (?,?,?,?,?)",
            (customer, currency, amount, actor, order_id),
        )
        if order_id is not None:
            db.execute("UPDATE orders SET status='queued', next_at=0 WHERE id=?", (order_id,))
    return "ok"
