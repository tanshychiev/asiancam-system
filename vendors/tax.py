"""Vendor tax calculations shared by forms, imports and journals."""
from decimal import Decimal, ROUND_HALF_UP

VAT10_EXCLUSIVE = "VAT10"  # Keep the existing database/Excel code.
VAT10_INCLUSIVE = "VAT10_INCL"
VAT_RATE = Decimal("0.10")
CENT = Decimal("0.01")


def split_vat(entered, code):
    """Return (net subtotal, VAT, gross total), rounded once per line.

    For inclusive input, the customer-entered gross total stays exact even when
    dividing by 1.10 produces a repeating decimal (including one-cent amounts).
    """
    amount = Decimal(entered or 0).quantize(CENT, rounding=ROUND_HALF_UP)
    if code == VAT10_INCLUSIVE:
        net = (amount / (1 + VAT_RATE)).quantize(CENT, rounding=ROUND_HALF_UP)
        return net, amount - net, amount
    tax = (amount * VAT_RATE).quantize(CENT, rounding=ROUND_HALF_UP) if code == VAT10_EXCLUSIVE else Decimal("0.00")
    return amount, tax, amount + tax
