import hashlib
import hmac


def valid(key, body, signature):
    return hmac.new(key, body, hashlib.sha256).hexdigest() == signature
