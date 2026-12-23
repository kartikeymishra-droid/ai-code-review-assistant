from decimal import Decimal


def fee_cents(amount_cents: int, rate: Decimal) -> int:
    return int(Decimal(amount_cents) * rate)
