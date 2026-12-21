"""Static shop facts the agent may quote. Kept in one place so answers never invent policy."""

DELIVERY_ZONES = {
    "city": {"label": "City centre", "days": "1-2 working days", "fee": 4.99, "free_over": 50.0},
    "suburbs": {"label": "Suburbs", "days": "2-3 working days", "fee": 6.99, "free_over": 80.0},
    "regional": {"label": "Regional towns", "days": "3-5 working days", "fee": 9.99, "free_over": None},
}

OPENING_HOURS = "Monday to Saturday, 9:00 to 18:00. Closed on Sundays and public holidays."
PAYMENT_METHODS = "card (Visa, Mastercard), bank transfer, and cash on delivery for orders under 200"
RETURN_POLICY = (
    "Unused items can be returned within 30 days of delivery. "
    "Refunds go back to the original payment method within 5 working days after staff approval."
)
ADDRESS_CHANGE_RULE = "Delivery addresses can be changed until the order is out for delivery."
