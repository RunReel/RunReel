class LineItem:
    def __init__(self, sku, price, qty):
        self.sku = sku
        self.price = price
        self.qty = qty

    def reprice(self, percent):
        self.price = self.price * (100 - percent) // 100


def apply_discount(items, percent):
    for item in items:
        if item.qty > 2:
            item.reprice(percent)


def subtotal(item):
    return item.price * item.qty


def handle(seed, n):
    items = [LineItem(f"sku{i}", (seed * i) % 97 + 1, i % 5 + 1) for i in range(n)]
    apply_discount(items, 10)
    total = 0
    for item in items:
        total += subtotal(item)
    return total
