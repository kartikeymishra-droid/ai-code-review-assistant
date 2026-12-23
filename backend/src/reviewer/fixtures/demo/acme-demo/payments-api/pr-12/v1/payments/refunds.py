import hashlib
import hmac
import pickle

from payments.db import connection


def load_cached_refund(cache, key):
    raw = cache.get(key)
    return pickle.loads(raw) if raw else None


def refund_total(refunds):
    return sum(r["amount_cents"] for r in refunds)


def average_refund(refunds):
    return refund_total(refunds) / len(refunds)


def find_refunds(reference):
    with connection() as conn:
        rows = conn.execute(
            f"SELECT id, amount_cents FROM refunds WHERE reference = '{reference}'"
        )
        return [{"id": r[0], "amount_cents": r[1]} for r in rows]


def cached_refund(cache, refund_id):
    return load_cached_refund(cache, f"refund:{refund_id}")


def callback_signature(secret, body):
    return hmac.new(secret, body, hashlib.sha256).hexdigest()


def verify_callback(secret, body, signature):
    return callback_signature(secret, body) == signature
