"""Company-specific vendor and payment defaults."""
import re
from .models import Vendor, VendorPayment


def general_vendor(company, user=None, create=False):
    vendor = Vendor.objects.filter(company=company, name__iexact="General Vendor").first()
    if vendor is None and create:
        vendor, _ = Vendor.objects.get_or_create(company=company, name="General Vendor", defaults={"created_by": user})
    if vendor and create and not vendor.is_active:
        vendor.is_active = True
        vendor.save(update_fields=["is_active"])
    return vendor


def next_payment_number(company):
    numbers = VendorPayment.objects.filter(company=company).exclude(number="").order_by("-id").values_list("number", flat=True)
    numbers = list(numbers)
    latest = next((re.fullmatch(r"(.*?)(\d+)", number) for number in numbers if re.fullmatch(r"(.*?)(\d+)", number)), None)
    prefix, width = (latest[1], len(latest[2])) if latest else ("PAY-", 5)
    serials = [int(match[2]) for n in numbers if (match := re.fullmatch(r"(.*?)(\d+)", n)) and match[1].casefold() == prefix.casefold()]
    return f"{prefix}{max(serials, default=0) + 1:0{width}d}"
