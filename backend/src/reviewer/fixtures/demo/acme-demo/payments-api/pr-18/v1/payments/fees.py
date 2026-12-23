from decimal import ROUND_HALF_UP, Decimal


def fee_cents(amount_cents: int, rate: Decimal) -> int:
    fee = Decimal(amount_cents) * rate
    return int(fee.quantize(Decimal(1), rounding=ROUND_HALF_UP))
