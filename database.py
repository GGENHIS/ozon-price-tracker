import sqlite3
import contextlib
from datetime import datetime
from typing import Optional


class Database:
    def __init__(self, db_path: str = "tracker.db"):
        self.db_path = db_path
        self._init_db()

    @contextlib.contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_db(self):
        with self._conn() as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS products (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id     INTEGER NOT NULL,
                    url         TEXT    NOT NULL,
                    title       TEXT    NOT NULL,
                    init_price  REAL    NOT NULL,
                    cur_price   REAL    NOT NULL,
                    last_check  TIMESTAMP,
                    added_at    TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS price_history (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    product_id INTEGER NOT NULL,
                    price      REAL    NOT NULL,
                    checked_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE CASCADE
                );
            """)

    def add_product(self, user_id: int, url: str, title: str, price: float) -> int:
        with self._conn() as conn:
            cur = conn.execute(
                """INSERT INTO products (user_id, url, title, init_price, cur_price, last_check)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (user_id, url, title, price, price, datetime.now()),
            )
            pid = cur.lastrowid
            conn.execute(
                "INSERT INTO price_history (product_id, price) VALUES (?, ?)",
                (pid, price),
            )
        return pid

    def get_user_products(self, user_id: int) -> list:
        with self._conn() as conn:
            return conn.execute(
                "SELECT * FROM products WHERE user_id = ? ORDER BY added_at DESC",
                (user_id,),
            ).fetchall()

    def get_all_products(self) -> list:
        with self._conn() as conn:
            return conn.execute("SELECT * FROM products").fetchall()

    def get_product(self, product_id: int) -> Optional[sqlite3.Row]:
        with self._conn() as conn:
            return conn.execute(
                "SELECT * FROM products WHERE id = ?", (product_id,)
            ).fetchone()

    def delete_product(self, product_id: int, user_id: int) -> bool:
        with self._conn() as conn:
            cur = conn.execute(
                "DELETE FROM products WHERE id = ? AND user_id = ?",
                (product_id, user_id),
            )
        return cur.rowcount > 0

    def update_price(self, product_id: int, price: float):
        with self._conn() as conn:
            conn.execute(
                "UPDATE products SET cur_price = ?, last_check = ? WHERE id = ?",
                (price, datetime.now(), product_id),
            )
            conn.execute(
                "INSERT INTO price_history (product_id, price) VALUES (?, ?)",
                (product_id, price),
            )

    def price_history(self, product_id: int, limit: int = 5) -> list:
        with self._conn() as conn:
            return conn.execute(
                """SELECT price, checked_at FROM price_history
                   WHERE product_id = ? ORDER BY checked_at DESC LIMIT ?""",
                (product_id, limit),
            ).fetchall()
