from payments.refunds import refund_total


def test_refund_total():
    assert refund_total([{"amount_cents": 200}, {"amount_cents": 50}]) == 250
