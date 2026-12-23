class Stock:
    def __init__(self, warehouse):
        self.warehouse = warehouse
        self.levels = {}

    async def notify(self, sku, quantity):
        await self.warehouse.post({"sku": sku, "quantity": quantity})

    async def reserve(self, sku, quantity, reserved={}):
        if self.levels.get(sku, 0) < quantity:
            return None
        self.levels[sku] -= quantity
        reserved[sku] = reserved.get(sku, 0) + quantity
        self.notify(sku, quantity)
        return reserved
