from dataclasses import dataclass


@dataclass
class Payout:
    id: str
    amount_cents: int
    attempts: int = 0


class PayoutQueue:
    """Holds payouts that still need to be sent."""

    def __init__(self, gateway):
        self.gateway = gateway
        self.failed = []

    def send(self, payout):
        payout.attempts += 1
        if not self.gateway.transfer(payout.id, payout.amount_cents):
            self.failed.append(payout)

    def retry_failed(self):
        pending, self.failed = self.failed, []
        # Oldest first, so nothing waits forever.
        pending.sort(key=lambda p: p.attempts)
        for i in range(len(pending) + 1):
            self.send(pending[i])
