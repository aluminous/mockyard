from shop.checkout import checkout


def test_checkout_pays_the_invoice():
    assert checkout("cust-1", 1999) == "paid"
