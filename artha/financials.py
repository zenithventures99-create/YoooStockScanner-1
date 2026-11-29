"""Exact financial primitives for Project Artha.
Integer-paise arithmetic. No binary float in qualification decisions.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Optional, Tuple

PAISE_PER_RUPEE: int = 100
MCAP_THRESHOLD_PAISE: int = 1_000_000_000_000  # Rs 1,000 Cr
PAT_FLOOR_PAISE: int = 5_000_000_000  # Rs 5 Cr
GROWTH_THRESHOLD_PCT: int = 100
BIG_ORDERS_TIER_BOUNDARIES: Tuple[int, int, int] = (20, 50, 100)

TIER_NO_TIER: str = "NO_TIER"
TIER_MATERIAL: str = "MATERIAL"
TIER_HIGH_IMPACT: str = "HIGH_IMPACT"
TIER_KAI_GUNA: str = "KAI_GUNA"

CURRENCY_INR: str = "INR"
CURRENCY_USD: str = "USD"
CURRENCY_UNKNOWN: str = "UNKNOWN"
CONF_EXPLICIT: str = "EXPLICIT"
CONF_IMPLIED: str = "IMPLIED"
CONF_NONE: str = "NONE"

UNIT_PAISE_MULTIPLIER = {
    "": 100,
    "thousand": 100_000,
    "lakh": 10_000_000,
    "crore": 1_000_000_000,
    "million": 100_000_000,
    "billion": 100_000_000_000,
}

_UNIT_ALIASES = {
    "": "", "rupee": "", "rupees": "", "rs": "", "inr": "",
    "k": "thousand", "thousand": "thousand", "thousands": "thousand",
    "lakh": "lakh", "lakhs": "lakh", "lac": "lakh", "lacs": "lakh",
    "crore": "crore", "crores": "crore", "cr": "crore",
    "million": "million", "millions": "million", "mn": "million",
    "billion": "billion", "billions": "billion", "bn": "billion",
}

INR_IMPLYING_UNITS = frozenset({"crore", "lakh"})

CUR_PATTERN = r"\u20b9|rs\.?|inr|us\$|\$|\u20ac|\u00a3|usd|eur|gbp"
NUM_PATTERN = r"[0-9][0-9,]*(?:\.[0-9]+)?"
UNIT_PATTERN = r"crores?|cr|lakhs?|lacs?|millions?|mn|billions?|bn|thousands?|k"

AMOUNT_RE = re.compile(
    r"(?<![0-9A-Za-z.,])"
    r"(?P<cur>" + CUR_PATTERN + r")?\s*"
    r"(?P<num>" + NUM_PATTERN + r")"
    r"(?:\s*(?P<unit>" + UNIT_PATTERN + r"))?",
    re.IGNORECASE,
)

_SINGLE_AMOUNT_RE = re.compile(
    r"^\s*(?:\u20b9|rs\.?|inr)?\s*"
    r"(?P<sign>[+-]?)\s*"
    r"(?P<num>[0-9][0-9,]*(?:\.[0-9]+)?)"
    r"\s*(?P<unit>[A-Za-z]+)?\s*$",
    re.IGNORECASE,
)


class MoneyError(ValueError):
    pass

MoneyParseError = MoneyError

class GroupingError(MoneyError):
    pass

class SubPaiseError(MoneyError):
    pass

class InvalidIntegerError(MoneyError):
    pass


@dataclass(frozen=True)
class MoneyAmount:
    paise: Optional[int]
    currency: str
    confidence: str
    unit: Optional[str]
    raw: str
    issue: Optional[str] = None

    @property
    def usable_for_inr(self) -> bool:
        return (
            self.paise is not None
            and self.currency == CURRENCY_INR
            and self.confidence == CONF_EXPLICIT
        )

    def to_dict(self) -> dict:
        return {
            "paise": self.paise,
            "currency": self.currency,
            "confidence": self.confidence,
            "unit": self.unit,
            "raw": self.raw,
            "issue": self.issue,
        }


def require_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidIntegerError(
            "{} must be an int (bool not accepted), got {}".format(name, type(value).__name__)
        )
    return value


def _ascii_digits(text: str) -> bool:
    return bool(text) and text.isascii() and text.isdigit()


def validate_grouping(int_part: str) -> str:
    if not int_part:
        raise GroupingError("empty integer part")
    if "," not in int_part:
        if not _ascii_digits(int_part):
            raise GroupingError("non-ASCII-digit integer part: " + repr(int_part))
        if len(int_part) > 1 and int_part.startswith("0"):
            raise GroupingError("leading zero: " + repr(int_part))
        return int_part
    parts = int_part.split(",")
    if any(part == "" for part in parts):
        raise GroupingError("empty comma group: " + repr(int_part))
    if not all(_ascii_digits(part) for part in parts):
        raise GroupingError("non-ASCII-digit group: " + repr(int_part))
    if len(parts) == 1:
        if len(int_part) > 1 and int_part.startswith("0"):
            raise GroupingError("leading zero: " + repr(int_part))
        return int_part
    first, middle, last = parts[0], parts[1:-1], parts[-1]
    if len(last) != 3:
        raise GroupingError("right-most group must have exactly 3 digits: " + repr(int_part))
    if not 1 <= len(first) <= 3:
        raise GroupingError("first group must have 1-3 digits: " + repr(int_part))
    if first.startswith("0"):
        raise GroupingError("leading zero in first group: " + repr(int_part))
    if middle:
        widths = {len(segment) for segment in middle}
        if widths not in ({2}, {3}):
            raise GroupingError(
                "mixed or invalid group widths {} in {}; expected uniform 2-digit (Indian) or 3-digit (Western)".format(
                    sorted(widths), int_part
                )
            )
    return "".join(parts)


def detect_currency(token: Optional[str]) -> Tuple[str, str]:
    if token is None:
        return CURRENCY_UNKNOWN, CONF_NONE
    lowered = token.lower().strip().rstrip(".")
    if lowered in ("\u20b9", "rs", "inr"):
        return CURRENCY_INR, CONF_EXPLICIT
    if lowered in ("usd", "$"):
        return CURRENCY_USD, CONF_EXPLICIT
    if lowered in ("\u20ac", "eur"):
        return "EUR", CONF_EXPLICIT
    if lowered in ("\u00a3", "gbp"):
        return "GBP", CONF_EXPLICIT
    return CURRENCY_UNKNOWN, CONF_NONE


def normalise_unit(token: Optional[str]) -> Optional[str]:
    if token is None:
        return None
    key = token.lower().strip().rstrip(".")
    if key == "":
        return None
    if key not in _UNIT_ALIASES:
        raise MoneyError("unsupported unit: " + repr(token))
    canonical = _UNIT_ALIASES[key]
    return canonical if canonical else None


def to_paise(amount: Decimal, unit: str = "") -> int:
    if isinstance(amount, bool) or not isinstance(amount, Decimal):
        raise MoneyError("amount must be Decimal, got {}".format(type(amount).__name__))
    if not amount.is_finite():
        raise MoneyError("non-finite amount: {}".format(amount))
    canonical_unit = normalise_unit(unit) or ""
    multiplier = UNIT_PAISE_MULTIPLIER[canonical_unit]
    sign, digits, exponent = amount.as_tuple()
    if not isinstance(exponent, int):
        raise MoneyError("non-integer exponent: {!r}".format(exponent))
    coefficient = 0
    for digit in digits:
        coefficient = coefficient * 10 + digit
    if sign:
        coefficient = -coefficient
    scaled = coefficient * multiplier
    if exponent >= 0:
        return scaled * (10 ** exponent)
    divisor = 10 ** (-exponent)
    if scaled % divisor != 0:
        raise SubPaiseError(
            "amount {} in unit {!r} has sub-paise precision; refusing to round".format(amount, canonical_unit)
        )
    return scaled // divisor


def build_amount(num_raw: str, cur_token: Optional[str], unit_token: Optional[str], raw: str) -> MoneyAmount:
    cleaned = num_raw.rstrip(",")
    if not cleaned:
        raise MoneyError("empty numeric token: " + repr(raw))
    if "." in cleaned:
        int_part, frac_part = cleaned.split(".", 1)
        if frac_part == "":
            raise MoneyError("trailing decimal point: " + repr(raw))
        if not _ascii_digits(frac_part):
            raise MoneyError("non-ASCII-digit fraction: " + repr(raw))
    else:
        int_part, frac_part = cleaned, ""
    digits = validate_grouping(int_part)
    canonical_number = digits if not frac_part else digits + "." + frac_part
    try:
        dec = Decimal(canonical_number)
    except InvalidOperation as exc:
        raise MoneyError("invalid decimal: " + repr(canonical_number)) from exc
    canonical_unit = normalise_unit(unit_token)
    paise = to_paise(dec, canonical_unit or "")
    currency, confidence = detect_currency(cur_token)
    if currency == CURRENCY_UNKNOWN and canonical_unit in INR_IMPLYING_UNITS:
        currency, confidence = CURRENCY_INR, CONF_IMPLIED
    issue = None
    if currency != CURRENCY_INR:
        issue = "non-INR or unknown currency; excluded from INR ratio"
    elif confidence != CONF_EXPLICIT:
        issue = "INR implied by unit only; explicit marker required to qualify"
    return MoneyAmount(paise, currency, confidence, canonical_unit, raw.strip(), issue)


def parse_amount(text: str) -> MoneyAmount:
    if not isinstance(text, str) or not text.strip():
        raise MoneyError("empty amount text")
    match = AMOUNT_RE.search(text)
    if match is None:
        raise MoneyError("no amount found in " + repr(text))
    return build_amount(match.group("num"), match.group("cur"), match.group("unit"), match.group(0))


def parse_paise(text: str) -> int:
    if not isinstance(text, str):
        raise MoneyError("expected str, got {}".format(type(text).__name__))
    stripped = text.strip()
    if not stripped:
        raise MoneyError("empty monetary input")
    match = _SINGLE_AMOUNT_RE.match(stripped)
    if match is None:
        raise MoneyError("cannot parse monetary value: " + repr(text))
    sign = match.group("sign")
    num_raw = match.group("num")
    unit_token = match.group("unit") or ""
    cleaned = num_raw.rstrip(",")
    if "." in cleaned:
        int_part, frac_part = cleaned.split(".", 1)
        if frac_part == "":
            raise MoneyError("trailing decimal point: " + repr(text))
        if not _ascii_digits(frac_part):
            raise MoneyError("non-ASCII-digit fraction: " + repr(text))
    else:
        int_part, frac_part = cleaned, ""
    digits = validate_grouping(int_part)
    canonical_number = digits if not frac_part else digits + "." + frac_part
    if sign == "-":
        canonical_number = "-" + canonical_number
    try:
        dec = Decimal(canonical_number)
    except InvalidOperation as exc:
        raise MoneyError("invalid decimal: " + repr(canonical_number)) from exc
    return to_paise(dec, unit_token)


def growth_exceeds_percent(current: Optional[int], prior: Optional[int], percent: int = GROWTH_THRESHOLD_PCT) -> Optional[bool]:
    if current is None or prior is None:
        return None
    require_int(current, "current")
    require_int(prior, "prior")
    require_int(percent, "percent")
    if prior <= 0:
        return None
    return (current - prior) * 100 > prior * percent


def mcap_meets_threshold(mcap_paise: Optional[int]) -> Optional[bool]:
    if mcap_paise is None:
        return None
    require_int(mcap_paise, "mcap_paise")
    return mcap_paise >= MCAP_THRESHOLD_PAISE


def pat_floor_met(pat_paise: Optional[int], inclusive: bool) -> Optional[bool]:
    if not isinstance(inclusive, bool):
        raise MoneyError("inclusive must be a bool supplied by OD-2")
    if pat_paise is None:
        return None
    require_int(pat_paise, "pat_paise")
    if inclusive:
        return pat_paise >= PAT_FLOOR_PAISE
    return pat_paise > PAT_FLOOR_PAISE


def classify_order_tier(order_paise: Optional[int], revenue_paise: Optional[int]) -> Optional[str]:
    if order_paise is None or revenue_paise is None:
        return None
    require_int(order_paise, "order_paise")
    require_int(revenue_paise, "revenue_paise")
    if order_paise <= 0 or revenue_paise <= 0:
        return None
    lhs = order_paise * 100
    if lhs > revenue_paise * BIG_ORDERS_TIER_BOUNDARIES[2]:
        return TIER_KAI_GUNA
    if lhs > revenue_paise * BIG_ORDERS_TIER_BOUNDARIES[1]:
        return TIER_HIGH_IMPACT
    if lhs > revenue_paise * BIG_ORDERS_TIER_BOUNDARIES[0]:
        return TIER_MATERIAL
    return TIER_NO_TIER


def _div_trunc(numerator: int, denominator: int) -> int:
    if denominator == 0:
        raise MoneyError("division by zero")
    quotient = abs(numerator) // abs(denominator)
    return quotient if (numerator >= 0) == (denominator >= 0) else -quotient


def ratio_x100(order_paise: Optional[int], revenue_paise: Optional[int]) -> Optional[int]:
    if order_paise is None or revenue_paise is None:
        return None
    require_int(order_paise, "order_paise")
    require_int(revenue_paise, "revenue_paise")
    if revenue_paise <= 0:
        return None
    return _div_trunc(order_paise * 10000, revenue_paise)


def format_percent_x100(px100: Optional[int]) -> str:
    if px100 is None:
        return "N/A"
    require_int(px100, "px100")
    sign = "-" if px100 < 0 else ""
    magnitude = abs(px100)
    return "{}{}.{:02d}%".format(sign, magnitude // 100, magnitude % 100)


def format_percent(numerator: int, denominator: int) -> str:
    require_int(numerator, "numerator")
    require_int(denominator, "denominator")
    if denominator <= 0:
        raise MoneyError("denominator must be positive, got {}".format(denominator))
    return format_percent_x100(_div_trunc(numerator * 10000, denominator))


def growth_display_x100(current: Optional[int], prior: Optional[int]) -> str:
    if current is None or prior is None or prior <= 0:
        return "NOT EVALUABLE"
    require_int(current, "current")
    require_int(prior, "prior")
    return format_percent_x100(_div_trunc((current - prior) * 10000, prior))


def format_inr(paise: Optional[int]) -> str:
    if paise is None:
        return "NOT AVAILABLE"
    require_int(paise, "paise")
    sign = "-" if paise < 0 else ""
    magnitude = abs(paise)
    crore = UNIT_PAISE_MULTIPLIER["crore"]
    lakh = UNIT_PAISE_MULTIPLIER["lakh"]
    if magnitude >= crore:
        whole = magnitude // crore
        frac = (magnitude % crore) * 100 // crore
        return "{}Rs {}.{:02d} Cr".format(sign, whole, frac)
    if magnitude >= lakh:
        whole = magnitude // lakh
        frac = (magnitude % lakh) * 100 // lakh
        return "{}Rs {}.{:02d} L".format(sign, whole, frac)
    return "{}Rs {}.{:02d}".format(sign, magnitude // PAISE_PER_RUPEE, magnitude % PAISE_PER_RUPEE)


__all__ = [
    "PAISE_PER_RUPEE", "MCAP_THRESHOLD_PAISE", "PAT_FLOOR_PAISE",
    "GROWTH_THRESHOLD_PCT", "BIG_ORDERS_TIER_BOUNDARIES",
    "TIER_NO_TIER", "TIER_MATERIAL", "TIER_HIGH_IMPACT", "TIER_KAI_GUNA",
    "CURRENCY_INR", "CURRENCY_USD", "CURRENCY_UNKNOWN",
    "CONF_EXPLICIT", "CONF_IMPLIED", "CONF_NONE",
    "MoneyError", "MoneyParseError", "GroupingError", "SubPaiseError", "InvalidIntegerError",
    "MoneyAmount", "require_int", "validate_grouping", "detect_currency",
    "normalise_unit", "to_paise", "build_amount", "parse_amount", "parse_paise",
    "growth_exceeds_percent", "mcap_meets_threshold", "pat_floor_met",
    "classify_order_tier", "ratio_x100", "format_percent_x100", "format_percent",
    "growth_display_x100", "format_inr",
]