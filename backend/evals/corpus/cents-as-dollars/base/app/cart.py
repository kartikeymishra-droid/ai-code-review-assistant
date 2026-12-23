from app.price import price_cents


def total_dollars(items):
    return sum(price_cents(i) for i in items) / 100
