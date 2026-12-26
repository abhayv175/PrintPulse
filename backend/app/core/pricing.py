import math
from decimal import Decimal, InvalidOperation, Overflow, ROUND_HALF_UP
from typing import Optional
from urllib.parse import quote
from pydantic import BaseModel

RATE_BW_PER_PAGE: float = 2.00
RATE_COLOR_PER_PAGE: float = 10.00
MAX_COPIES: int = 100
MAX_PAGES: int = 100_000
MAX_RATE_PER_PAGE: float = 1000.0
MAX_ORDER_AMOUNT: Decimal = Decimal("10000000.00")


class PricingCalculation(BaseModel):
    pages: int
    copies: int
    is_color: bool
    rate_per_page: float
    total_amount: float


def _validated_rate(raw_rate: Optional[float], default: float) -> Decimal:
    if raw_rate is None:
        return Decimal(str(default))
    val = float(raw_rate)
    if not math.isfinite(val) or val <= 0 or val > MAX_RATE_PER_PAGE:
        raise ValueError("Print rate must be a finite positive number.")
    return Decimal(str(val))


def compute_order_amount(
    pages: int,
    copies: int,
    is_color: bool,
    bw_rate: Optional[float] = None,
    color_rate: Optional[float] = None,
) -> PricingCalculation:
    if pages < 1 or pages > MAX_PAGES:
        raise ValueError(f"Document pages must be between 1 and {MAX_PAGES}.")
    if copies < 1 or copies > MAX_COPIES:
        raise ValueError(f"Copies must be between 1 and {MAX_COPIES}.")

    bw = _validated_rate(bw_rate, RATE_BW_PER_PAGE)
    col = _validated_rate(color_rate, RATE_COLOR_PER_PAGE)

    rate = col if is_color else bw
    try:
        total = (Decimal(pages) * Decimal(copies) * rate).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
    except (InvalidOperation, Overflow, OverflowError) as exc:
        raise ValueError("Order amount exceeds supported range.") from exc
    if not total.is_finite() or total > MAX_ORDER_AMOUNT:
        raise ValueError("Order amount exceeds supported range.")

    return PricingCalculation(
        pages=pages,
        copies=copies,
        is_color=is_color,
        rate_per_page=float(rate),
        total_amount=float(total),
    )


def build_upi_uri(
    vendor_vpa: str,
    vendor_name: str,
    total_amount: float,
    order_id: str,
    transaction_ref: str,
) -> str:
    """
    Formats an NPCI-compliant dynamic UPI intent deep-link string.
    Example: upi://pay?pa=shop@okaxis&pn=PrintPulse%20Kiosk&am=14.00&cu=INR&tn=PrintPulse_Order_ord_123&tr=TXN_ord_123
    """
    amt = float(total_amount)
    if not math.isfinite(amt) or amt < 0:
        raise ValueError("Order amount must be a finite non-negative number.")
    try:
        quantized = Decimal(str(amt)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, Overflow, OverflowError) as exc:
        raise ValueError("Order amount exceeds supported range.") from exc
    if not quantized.is_finite() or quantized > MAX_ORDER_AMOUNT:
        raise ValueError("Order amount exceeds supported range.")
    pa = quote(vendor_vpa.strip(), safe="@._-")
    pn = quote(vendor_name.strip() or "PrintPulse Kiosk", safe="")
    am = f"{quantized}"
    tn = quote(f"PrintPulse_Order_{order_id}", safe="_-")
    tr = quote(transaction_ref.strip(), safe="_-")
    return f"upi://pay?pa={pa}&pn={pn}&am={am}&cu=INR&tn={tn}&tr={tr}"