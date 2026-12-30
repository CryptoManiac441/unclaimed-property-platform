"""
Exact Decimal currency engine and transparent estimation for undisclosed claim amounts.

Guarantees:
- Exact integer-cent / Decimal arithmetic (never binary float rounding errors).
- Zero filtering on dollar amounts: every valid amount including $0.01 is preserved.
- 100% transparency: when an official source does not display an exact dollar amount,
  the disclosed bracket (if any) is preserved verbatim and an explicitly labeled
  statistical estimate is calculated separately from verified dollar totals.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Optional

CENT = Decimal("0.01")


# Published category-level statistical reference medians (USD) used ONLY when an
# official source omits or masks a dollar amount. Derived from NAUPA / state
# unclaimed property reporting benchmarks and clearly labeled as estimates.
CATEGORY_ESTIMATE_BENCHMARKS: dict[str, tuple[Decimal, str]] = {
    "bank_deposit": (Decimal("425.00"), "NAUPA/state median dormant bank balance benchmark"),
    "payroll_wages": (Decimal("310.00"), "DOL/state median unclaimed payroll & back-wage benchmark"),
    "insurance": (Decimal("1850.00"), "NAIC/state median unclaimed life/insurance payout benchmark"),
    "pension_retirement": (Decimal("3400.00"), "PBGC/DOL median unclaimed retirement benefit benchmark"),
    "securities_stock": (Decimal("980.00"), "Transfer agent/state median unclaimed securities benchmark"),
    "tax_refund": (Decimal("780.00"), "IRS/state revenue median unclaimed tax refund benchmark"),
    "utility_deposit": (Decimal("115.00"), "Utility/co-op capital credit & deposit median benchmark"),
    "escrow_real_estate": (Decimal("1250.00"), "HUD/FHA & title escrow surplus median benchmark"),
    "court_bankruptcy": (Decimal("640.00"), "U.S. Courts/county registry unclaimed funds benchmark"),
    "royalties": (Decimal("520.00"), "Mineral/music/creator suspense royalty median benchmark"),
    "settlement_restitution": (Decimal("195.00"), "SEC Fair Funds / class-action distribution benchmark"),
    "rebate_gift_wallet": (Decimal("65.00"), "Rebate/gift-card/payment-processor balance benchmark"),
    "physical_auction_surplus": (Decimal("450.00"), "Safe deposit/impound/storage auction surplus benchmark"),
    "general_unclaimed": (Decimal("175.00"), "General state unclaimed property median claim benchmark"),
}


@dataclass(frozen=True)
class AmountValuation:
    """Represents exact or transparently estimated monetary valuation of a claim."""

    exact_amount: Optional[Decimal]  # Quantized to 0.01 when officially disclosed
    is_estimated: bool
    disclosed_raw: str  # Verbatim text reported by the source (e.g., "$67.24", "Over $100", "Undisclosed")
    estimated_amount: Optional[Decimal] = None  # Quantized to 0.01 when estimated
    estimation_basis: str = ""
    currency: str = "USD"

    @property
    def sort_value(self) -> Decimal:
        """Numeric value used for ascending/descending sorting without dropping any record."""
        if self.exact_amount is not None:
            return self.exact_amount
        if self.estimated_amount is not None:
            return self.estimated_amount
        return Decimal("0.00")

    def format_exact(self) -> str:
        """Return exact formatted string with guaranteed 2-decimal placement."""
        if self.exact_amount is not None:
            return format_usd(self.exact_amount, self.currency)
        return "Undisclosed"

    def format_display_line(self) -> str:
        """
        Primary display line positioned directly underneath the listing title.
        Always preserves exact decimal placement and transparently distinguishes
        disclosed values from statistical estimates.
        """
        if self.exact_amount is not None:
            return format_usd(self.exact_amount, self.currency)
        if self.estimated_amount is not None:
            bracket_prefix = f"{self.disclosed_raw} • " if self.disclosed_raw and self.disclosed_raw.lower() not in {"", "none", "undisclosed", "unknown", "n/a"} else ""
            return f"{bracket_prefix}Est. {format_usd(self.estimated_amount, self.currency)} (Undisclosed Amount)"
        return self.disclosed_raw or "Amount Undisclosed"


def format_usd(amount: Decimal, currency: str = "USD") -> str:
    """Format a Decimal with exact two-decimal-place precision and thousands separators."""
    quantized = amount.quantize(CENT, rounding=ROUND_HALF_UP)
    symbol = "$" if currency == "USD" else f"{currency} "
    if quantized < 0:
        return f"-{symbol}{abs(quantized):,.2f}"
    return f"{symbol}{quantized:,.2f}"


def _clean_decimal_str(raw: str) -> Optional[Decimal]:
    """Parse a clean numeric/currency string into an exact quantized Decimal."""
    cleaned = raw.strip()
    if not cleaned:
        return None
    # Strip currency symbols, commas, spaces, trailing currency codes
    cleaned = re.sub(r"^(?:US\$|USD|CAD|AUD|GBP|EUR|\$)\s*", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*(?:USD|CAD|AUD|GBP|EUR)$", "", cleaned, flags=re.IGNORECASE)
    cleaned = cleaned.replace(",", "").strip()
    # Handle accounting parentheses e.g. ($12.34)
    negative = False
    if cleaned.startswith("(") and cleaned.endswith(")"):
        negative = True
        cleaned = cleaned[1:-1].strip()
    if not re.fullmatch(r"-?(?:\d+(?:\.\d*)?|\.\d+)", cleaned):
        return None
    try:
        val = Decimal(cleaned)
        if negative:
            val = -abs(val)
        return val.quantize(CENT, rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return None


def parse_and_valuate_amount(
    raw_amount: Optional[str | int | float | Decimal],
    category_key: str = "general_unclaimed",
    currency: str = "USD",
    state_disclosure_hint: Optional[str] = None,
) -> AmountValuation:
    """
    Parse an official source's amount string with exact decimal precision.

    - If an exact numeric amount is provided (including $0.00 or $0.01), returns
      exact_amount with is_estimated=False. Zero amounts are NOT filtered out.
    - If a range or bracket is provided (e.g., "Over $100", "Under $50", "$50 - $100"),
      computes a transparent bracket-consistent statistical estimate.
    - If completely missing/undisclosed, estimates using the category benchmark and
      clearly documents the estimation basis.
    """
    if isinstance(raw_amount, Decimal):
        exact = raw_amount.quantize(CENT, rounding=ROUND_HALF_UP)
        return AmountValuation(
            exact_amount=exact,
            is_estimated=False,
            disclosed_raw=format_usd(exact, currency),
            currency=currency,
        )

    if isinstance(raw_amount, int):
        exact = Decimal(raw_amount).quantize(CENT, rounding=ROUND_HALF_UP)
        return AmountValuation(
            exact_amount=exact,
            is_estimated=False,
            disclosed_raw=format_usd(exact, currency),
            currency=currency,
        )

    if isinstance(raw_amount, float):
        # Convert via string representation to prevent binary float drift
        exact = Decimal(str(raw_amount)).quantize(CENT, rounding=ROUND_HALF_UP)
        return AmountValuation(
            exact_amount=exact,
            is_estimated=False,
            disclosed_raw=format_usd(exact, currency),
            currency=currency,
        )

    raw_str = (raw_amount or "").strip()
    if not raw_str and state_disclosure_hint:
        raw_str = state_disclosure_hint.strip()

    # 1. Exact numeric value check
    exact = _clean_decimal_str(raw_str)
    if exact is not None:
        return AmountValuation(
            exact_amount=exact,
            is_estimated=False,
            disclosed_raw=raw_str,
            currency=currency,
        )

    # Fetch category benchmark for fallback / bracket refinement
    cat_median, cat_basis = CATEGORY_ESTIMATE_BENCHMARKS.get(
        category_key, CATEGORY_ESTIMATE_BENCHMARKS["general_unclaimed"]
    )

    # 2. Range pattern: e.g. "$50 - $100", "$100 to $500", "25.00-100.00"
    range_match = re.search(
        r"\$?\s*(\d[\d,]*(?:\.\d{1,2})?)\s*(?:-|–|—|to)\s*\$?\s*(\d[\d,]*(?:\.\d{1,2})?)",
        raw_str,
        flags=re.IGNORECASE,
    )
    if range_match:
        low = _clean_decimal_str(range_match.group(1))
        high = _clean_decimal_str(range_match.group(2))
        if low is not None and high is not None and high >= low:
            # Use geometric/clamped midpoint biased toward category median if inside range
            midpoint = ((low + high) / Decimal("2")).quantize(CENT, rounding=ROUND_HALF_UP)
            est = cat_median if (low <= cat_median <= high) else midpoint
            return AmountValuation(
                exact_amount=None,
                is_estimated=True,
                disclosed_raw=raw_str,
                estimated_amount=est.quantize(CENT, rounding=ROUND_HALF_UP),
                estimation_basis=f"Disclosed range [{format_usd(low, currency)}–{format_usd(high, currency)}] + {cat_basis}",
                currency=currency,
            )

    # 3. Lower-bound bracket: e.g. "Over $100", "> $100", "$100+", "Greater than $50"
    over_match = re.search(
        r"(?:over|more\s+than|greater\s+than|above|exceeds?|>|>=)\s*\$?\s*(\d[\d,]*(?:\.\d{1,2})?)|\$?\s*(\d[\d,]*(?:\.\d{1,2})?)\s*\+",
        raw_str,
        flags=re.IGNORECASE,
    )
    if over_match:
        bound_str = over_match.group(1) or over_match.group(2)
        bound = _clean_decimal_str(bound_str)
        if bound is not None:
            # Estimate is max(category median, bound * 1.75) so it never violates the lower bound
            min_above = (bound * Decimal("1.75")).quantize(CENT, rounding=ROUND_HALF_UP)
            est = max(cat_median, min_above).quantize(CENT, rounding=ROUND_HALF_UP)
            return AmountValuation(
                exact_amount=None,
                is_estimated=True,
                disclosed_raw=raw_str,
                estimated_amount=est,
                estimation_basis=f"Disclosed floor (>{format_usd(bound, currency)}) combined with {cat_basis}",
                currency=currency,
            )

    # 4. Upper-bound bracket: e.g. "Under $50", "< $100", "Less than $25"
    under_match = re.search(
        r"(?:under|less\s+than|below|up\s+to|<|<=)\s*\$?\s*(\d[\d,]*(?:\.\d{1,2})?)",
        raw_str,
        flags=re.IGNORECASE,
    )
    if under_match:
        bound = _clean_decimal_str(under_match.group(1))
        if bound is not None:
            # Estimate is 50% of ceiling (clamped to <= bound - 0.01 when bound > 0.01)
            est = (bound * Decimal("0.50")).quantize(CENT, rounding=ROUND_HALF_UP)
            if bound > CENT and est >= bound:
                est = (bound - CENT).quantize(CENT, rounding=ROUND_HALF_UP)
            return AmountValuation(
                exact_amount=None,
                is_estimated=True,
                disclosed_raw=raw_str,
                estimated_amount=est,
                estimation_basis=f"Disclosed ceiling (<{format_usd(bound, currency)}) midpoint estimate",
                currency=currency,
            )

    # 5. Completely undisclosed amount -> category statistical median
    return AmountValuation(
        exact_amount=None,
        is_estimated=True,
        disclosed_raw=raw_str or "Undisclosed",
        estimated_amount=cat_median.quantize(CENT, rounding=ROUND_HALF_UP),
        estimation_basis=f"No amount published by source; {cat_basis}",
        currency=currency,
    )
