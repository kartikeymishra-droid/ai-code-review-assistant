import sqlite3
from contextlib import contextmanager


@contextmanager
def connection(path="payments.db"):
    conn = sqlite3.connect(path)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()
