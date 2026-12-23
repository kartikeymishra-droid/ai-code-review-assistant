class Stock:
    def __init__(self, warehouse):
        self.warehouse = warehouse
        self.levels = {}

    async def notify(self, sku, quantity):
        await self.warehouse.post({"sku": sku, "quantity": quantity})
