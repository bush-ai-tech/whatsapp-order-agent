"""Demo data: customers, products and orders in every status, so the agent can be tried
without a real shop database. Run with `python -m app.seed`."""
from datetime import date, timedelta
from decimal import Decimal

from app.db import (
    Customer,
    Order,
    OrderItem,
    OrderStatus,
    Product,
    create_schema,
    drop_schema,
    session_scope,
)

PRODUCTS = [
    ("KET-01", "Electric kettle 1.7L", "kettle,electric kettle", "29.90", 14),
    ("TOA-02", "Two-slice toaster", "toaster", "34.50", 8),
    ("BLN-03", "Countertop blender", "blender,smoothie maker", "59.00", 5),
    ("FRY-04", "Air fryer 4L", "air fryer,airfryer,fryer", "89.99", 0),
    ("PAN-05", "Non-stick frying pan 28cm", "frying pan,pan,skillet", "24.00", 20),
    ("KNF-06", "Chef knife 20cm", "knife,chef knife", "39.00", 12),
    ("MUG-07", "Ceramic mug set (4)", "mugs,mug set,mug", "18.00", 30),
    ("VAC-08", "Cordless vacuum cleaner", "vacuum,hoover,vacuum cleaner", "149.00", 3),
    ("IRN-09", "Steam iron", "iron,steam iron", "32.00", 9),
    ("LMP-10", "LED desk lamp", "lamp,desk lamp", "27.50", 0),
    ("TWL-11", "Bath towel set", "towels,towel set,towel", "22.00", 25),
    ("COF-12", "Coffee machine (espresso)", "coffee machine,espresso machine,coffee maker", "199.00", 2),
]

CUSTOMERS = [
    ("Maria Lopez", "15550001001"),
    ("James Okafor", "15550001002"),
    ("Aisha Khan", "15550001003"),
    ("Tom Becker", "15550001004"),
    ("Sofia Rossi", "15550001005"),
    ("Daniel Kim", "15550001006"),
]

# ref, customer index, status, zone, address, est. delivery offset (days), tracking, items [(sku, qty)]
ORDERS = [
    ("ORD-1001", 0, "shipped", "city", "12 Harbour St, Apt 3", 1, "TRK-88213", [("KET-01", 1), ("MUG-07", 1)]),
    ("ORD-1002", 0, "delivered", "city", "12 Harbour St, Apt 3", -6, "TRK-87002", [("PAN-05", 2)]),
    ("ORD-1003", 1, "processing", "suburbs", "48 Willow Rd", 3, None, [("BLN-03", 1)]),
    ("ORD-1004", 1, "pending", "regional", "7 Mill Lane, Ashford", 5, None, [("VAC-08", 1)]),
    ("ORD-1005", 2, "out_for_delivery", "city", "90 King Ave", 0, "TRK-88990", [("TOA-02", 1), ("KNF-06", 1)]),
    ("ORD-1006", 2, "delivered", "suburbs", "90 King Ave", -12, "TRK-86120", [("COF-12", 1)]),
    ("ORD-1007", 3, "cancelled", "city", "3 Station Sq", None, None, [("IRN-09", 1)]),
    ("ORD-1008", 3, "shipped", "regional", "3 Station Sq", 2, "TRK-88555", [("TWL-11", 2), ("MUG-07", 1)]),
    ("ORD-1009", 4, "processing", "city", "21 Park Row", 2, None, [("FRY-04", 1)]),
    ("ORD-1010", 4, "refunded", "city", "21 Park Row", -20, "TRK-85001", [("LMP-10", 1)]),
    ("ORD-1011", 5, "delivered", "regional", "5 Hill Rd, Brookfield", -3, "TRK-87777", [("VAC-08", 1), ("TWL-11", 1)]),
]


def seed(reset: bool = True) -> None:
    if reset:
        drop_schema()
    create_schema()
    today = date.today()
    with session_scope() as s:
        products = {}
        for sku, name, aliases, price, stock in PRODUCTS:
            p = Product(sku=sku, name=name, aliases=aliases, price=Decimal(price), stock=stock)
            s.add(p)
            products[sku] = p
        customers = []
        for name, phone in CUSTOMERS:
            c = Customer(name=name, phone=phone)
            s.add(c)
            customers.append(c)
        s.flush()
        for ref, ci, status, zone, addr, eta, trk, items in ORDERS:
            o = Order(
                ref=ref,
                customer=customers[ci],
                status=OrderStatus(status),
                delivery_zone=zone,
                delivery_address=addr,
                estimated_delivery=(today + timedelta(days=eta)) if eta is not None else None,
                tracking_number=trk,
                total=Decimal("0"),
            )
            total = Decimal("0")
            for sku, qty in items:
                p = products[sku]
                o.items.append(OrderItem(product=p, quantity=qty, unit_price=p.price))
                total += p.price * qty
            o.total = total
            s.add(o)
        s.commit()


if __name__ == "__main__":
    seed()
    print(f"Seeded {len(PRODUCTS)} products, {len(CUSTOMERS)} customers, {len(ORDERS)} orders.")
