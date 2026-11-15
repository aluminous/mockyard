from billing_sdk import Invoices  # generated client: invisible to the scan


def bill(order):
    return Invoices().create(order_id=order["id"])
