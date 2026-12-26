"""Small deterministic text helpers shared by signals, validators and the mock models."""
from __future__ import annotations

import re

AMT = r"(?:₹|Rs\.?\s?|INR\s?)\s?([0-9][0-9,]*(?:\.[0-9]{1,2})?)"
AMT_RE = re.compile(AMT, re.IGNORECASE)
UNIT_PRICE_RE = re.compile(
    r"(\d+)\s*(?:items?|units?|pieces?)\s*(?:at|@|for)\s*(?:₹|Rs\.?\s?)?\s?(\d[\d,]*)\s*each", re.IGNORECASE
)
ORDER_ID_RE = re.compile(r"\b(?:order\s*#?\s*|#)([A-Z]{1,4}-?\d{3,8})\b", re.IGNORECASE)


def to_number(s: str) -> float:
    return float(s.replace(",", ""))


def find_amounts(text: str) -> list[tuple[float, int, int]]:
    """Currency-marked amounts as (value, start, end)."""
    return [(to_number(m.group(1)), m.start(), m.end()) for m in AMT_RE.finditer(text)]


def grounded_numbers(text: str) -> set[float]:
    """Every number a model is allowed to cite: marked amounts, unit prices and qty*price products."""
    nums = {v for v, _, _ in find_amounts(text)}
    for m in UNIT_PRICE_RE.finditer(text):
        qty, price = int(m.group(1)), to_number(m.group(2))
        nums.update({price, qty * price})
    return nums


def normalize_ws(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip().lower()


def quote_in_source(quote: str, source: str) -> bool:
    return bool(quote.strip()) and normalize_ws(quote) in normalize_ws(source)


def find_order_id(text: str) -> str | None:
    m = ORDER_ID_RE.search(text)
    return m.group(1).upper() if m else None
