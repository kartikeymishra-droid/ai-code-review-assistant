import hashlib
import hmac
import pickle

from payments.db import connection


def load_cached_refund(cache, key):
    raw = cache.get(key)
    return pickle.loads(raw) if raw else None


def refund_total(refunds):
    return sum(r["amount_cents"] for r in refunds)


def callback_signature(secret, body):
    return hmac.new(secret, body, hashlib.sha256).hexdigest()
