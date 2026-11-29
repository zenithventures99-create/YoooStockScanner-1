"""Canonical Telegram report rendering for Project Artha.
Produces complete, field-preserving Telegram messages.
"""
from __future__ import annotations

from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional

from . import financials as fin

IST = timezone(timedelta(hours=5, minutes=30))

_SEPARATOR = "\u2501" * 24
_DISCLAIMER = "Screening information only.\nNot investment advice."
_POST_EVENT_NOTE = (
    "Note: Post-event performance is supplied in a separate\n"
    "follow-up update after the first complete post-event\n"
    "trading session, when verified data becomes available."
)
_CLASSIFICATION_RULES = (
    "Classification Rules:\n\n"
    "NO_TIER: \u226420%\n"
    "MATERIAL: >20% to \u226450%\n"
    "HIGH_IMPACT: >50% to \u2264100%\n"
    "KAI_GUNA: >100%"
)

NOT_AVAILABLE = "NOT AVAILABLE"
NOT_DISCLOSED = "NOT DISCLOSED"
NOT_EVALUABLE = "NOT EVALUABLE"
NOT_CALCULABLE = "NOT CALCULABLE"
NOT_VERIFIED = "NOT VERIFIED"
NOT_CONFIGURED = "NOT CONFIGURED"
UNKNOWN = "UNKNOWN"
PENDING = "PENDING"


def _format_ist_long(dt_value: Optional[datetime]) -> str:
    if dt_value is None or not isinstance(dt_value, datetime):
        return NOT_AVAILABLE
    if dt_value.tzinfo is None:
        dt_value = dt_value.replace(tzinfo=timezone.utc)
    return dt_value.astimezone(IST).strftime("%d %b %Y, %H:%M:%S IST")


def _format_ist_short(dt_value: Optional[datetime]) -> str:
    if dt_value is None or not isinstance(dt_value, datetime):
        return NOT_AVAILABLE
    if dt_value.tzinfo is None:
        dt_value = dt_value.replace(tzinfo=timezone.utc)
    return dt_value.astimezone(IST).strftime("%d %b %Y, %H:%M IST")


def _format_detection_lag(announcement_dt: Optional[datetime], detection_dt: Optional[datetime]) -> str:
    if announcement_dt is None or detection_dt is None:
        return "Not calculable"
    if not isinstance(announcement_dt, datetime) or not isinstance(detection_dt, datetime):
        return "Not calculable"
    try:
        if announcement_dt.tzinfo is None:
            announcement_dt = announcement_dt.replace(tzinfo=timezone.utc)
        if detection_dt.tzinfo is None:
            detection_dt = detection_dt.replace(tzinfo=timezone.utc)
        minutes = int((detection_dt - announcement_dt).total_seconds() / 60)
        if minutes < 0:
            return "Not calculable"
        return "{} minutes".format(minutes)
    except (TypeError, ValueError, OverflowError):
        return "Not calculable"


def _format_percent_change(current: Optional[int], prior: Optional[int]) -> str:
    return fin.growth_display_x100(current, prior)


def _format_bps_change(current: Optional[float], prior: Optional[float]) -> str:
    if current is None or prior is None:
        return NOT_EVALUABLE
    try:
        diff_bps = int(round((float(current) - float(prior)) * 100))
        sign = "+" if diff_bps >= 0 else ""
        return "{}{} bps".format(sign, diff_bps)
    except (TypeError, ValueError):
        return NOT_EVALUABLE


def _format_abs_change_cr(current: Optional[int], prior: Optional[int]) -> str:
    if current is None or prior is None:
        return NOT_EVALUABLE
    try:
        return fin.format_inr(int(current) - int(prior))
    except (TypeError, ValueError):
        return NOT_EVALUABLE


def _format_eps(current: Optional[float]) -> str:
    if current is None:
        return NOT_AVAILABLE
    try:
        return "Rs {:.2f}".format(float(current))
    except (TypeError, ValueError):
        return NOT_AVAILABLE


def _format_margin(current: Optional[float]) -> str:
    if current is None:
        return NOT_AVAILABLE
    try:
        return "{:.2f}%".format(float(current))
    except (TypeError, ValueError):
        return NOT_AVAILABLE


def _format_volume_ratio(ratio: Optional[float]) -> str:
    if ratio is None:
        return NOT_AVAILABLE
    try:
        return "{:.2f}x".format(float(ratio))
    except (TypeError, ValueError):
        return NOT_AVAILABLE


def _format_percent_with_sign(pct: Optional[float]) -> str:
    if pct is None:
        return NOT_AVAILABLE
    try:
        value = float(pct)
        sign = "+" if value >= 0 else ""
        return "{}{:.2f}%".format(sign, value)
    except (TypeError, ValueError):
        return NOT_AVAILABLE


def _format_sha256_prefix(hash_value: Optional[str]) -> str:
    if not hash_value or not isinstance(hash_value, str) or len(hash_value) < 16:
        return NOT_AVAILABLE
    return hash_value[:16]


def _format_limitations(limitations: Optional[List[str]]) -> str:
    if not limitations:
        return "NONE"
    return "\n".join("- {}".format(lim) for lim in limitations)


def _format_unresolved_ods(ods: Optional[List[str]]) -> str:
    if not ods:
        return "NONE"
    return ", ".join(ods)


def _trigger_status(value: Optional[bool]) -> str:
    if value is True:
        return "PASS"
    if value is False:
        return "FAIL"
    return NOT_EVALUABLE


def _trigger_metric(sales_ok: Optional[bool], pat_ok: Optional[bool]) -> str:
    if sales_ok is True and pat_ok is True:
        return "Both"
    if sales_ok is True:
        return "Revenue"
    if pat_ok is True:
        return "PAT"
    return "None"


def _safe_str(value: Any, default: str = NOT_AVAILABLE) -> str:
    if value is None:
        return default
    if isinstance(value, str):
        return value if value else default
    return str(value)


def _safe_enum(value: Any, allowed: tuple, default: str = UNKNOWN) -> str:
    if isinstance(value, str) and value in allowed:
        return value
    return default


def utf16_length(text: str) -> int:
    if not isinstance(text, str):
        raise ValueError("utf16_length requires str")
    return len(text.encode("utf-16-le", errors="strict")) // 2


def split_message(text: str, alert_id: str, budget: int = 3900) -> List[str]:
    if not isinstance(text, str) or not text:
        raise ValueError("text must be a non-empty string")
    if not isinstance(budget, int) or budget < 64:
        raise ValueError("budget must be an int >= 64")
    if utf16_length(text) <= budget:
        return [text]
    header_template = "PART 999/999 | Alert ID: {}\n".format(alert_id)
    reserve = utf16_length(header_template)
    body_budget = budget - reserve
    if body_budget < 32:
        raise ValueError("alert ID leaves no usable message budget")
    bodies: List[str] = []
    current = ""
    for ch in text:
        if utf16_length(current + ch) > body_budget:
            bodies.append(current)
            current = ch
        else:
            current += ch
    if current:
        bodies.append(current)
    total = len(bodies)
    if total > 999:
        raise ValueError("message would require {} parts (max 999)".format(total))
    parts: List[str] = []
    for i, body in enumerate(bodies):
        header = "PART {}/{} | Alert ID: {}\n".format(i + 1, total, alert_id)
        parts.append(header + body)
    return parts


def build_results_surge_report(
    event: Dict[str, Any],
    detail: Dict[str, Any],
    policy_fingerprint: str,
    unresolved_ods: List[str],
) -> str:
    event = event or {}
    detail = detail or {}
    now_ist = datetime.now(IST)
    announcement_dt = event.get("announcement_dt")
    detection_dt = event.get("detection_dt")
    company_name = _safe_str(event.get("company_name"))
    nse_symbol = _safe_str(event.get("nse_symbol"))
    bse_code = _safe_str(event.get("bse_code"))
    exchange_symbol = "NSE: {} / BSE: {}".format(nse_symbol, bse_code)
    sector = _safe_str(event.get("sector"), default=UNKNOWN)
    mcap_str = fin.format_inr(event.get("mcap_paise"))
    mcap_as_of = _format_ist_short(event.get("mcap_as_of_dt"))
    period = event.get("period") or {}
    quarter = period.get("quarter", "?")
    fy_start = period.get("fy_start", "??")
    fy_end = period.get("fy_end", "??")
    fy_end_short = str(fy_end)[-2:] if isinstance(fy_end, (int, str)) else "??"
    reporting_period = "Q{} FY{}-{}".format(quarter, fy_start, fy_end_short)
    accounting_basis = _safe_str(event.get("accounting_basis"), default=UNKNOWN)
    comparison_period = _safe_str(event.get("comparison_period"), default="Same quarter of previous FY")
    sales_current = event.get("sales_current_paise")
    sales_prior = event.get("sales_prior_paise")
    pat_current = event.get("pat_current_paise")
    pat_prior = event.get("pat_prior_paise")
    eps_current = event.get("eps_current")
    eps_prior = event.get("eps_prior")
    ebitda_current = event.get("ebitda_margin_current")
    ebitda_prior = event.get("ebitda_margin_prior")
    ocf_current = event.get("ocf_current_paise")
    ocf_prior = event.get("ocf_prior_paise")
    sales_ok = detail.get("sales_trigger")
    pat_ok = detail.get("pat_trigger")
    trigger_metric = _trigger_metric(sales_ok, pat_ok)
    revenue_growth = _format_percent_change(sales_current, sales_prior)
    pat_growth = _format_percent_change(pat_current, pat_prior)
    revenue_trigger = _trigger_status(sales_ok)
    pat_trigger = _trigger_status(pat_ok)
    pat_floor_status = _safe_str(detail.get("pat_floor_status"), default=NOT_CONFIGURED)
    mcap_status = _safe_str(detail.get("mcap_status"), default=NOT_VERIFIED)
    pre_5d = _format_percent_with_sign(event.get("pre_event_5d_pct"))
    post_1d_raw = event.get("post_event_1d_pct")
    post_1d = PENDING if post_1d_raw is None else _format_percent_with_sign(post_1d_raw)
    volume_ratio = _format_volume_ratio(event.get("volume_vs_20d_avg"))
    market_data_source = _safe_str(event.get("market_data_source"))
    market_data_as_of = _format_ist_short(event.get("market_data_as_of_dt"))
    filing_url = _safe_str(event.get("source_url"))
    additional_url = _safe_str(event.get("additional_source_url"))
    financial_data_source = _safe_str(event.get("financial_data_source"))
    retrieved_at = _format_ist_long(event.get("retrieved_dt"))
    evidence_hash = _format_sha256_prefix(event.get("artefact_sha256"))
    cross_source = _safe_str(detail.get("cross_source_verification"), default=NOT_VERIFIED)
    restatement = _safe_str(detail.get("restatement_status"), default=UNKNOWN)
    completeness = _safe_str(detail.get("data_completeness"), default="PARTIAL")
    status = _safe_str(detail.get("status"), default=NOT_EVALUABLE)
    limitations = _format_limitations(detail.get("limitations"))
    if eps_current is not None and eps_prior is not None:
        try:
            eps_change = _format_percent_with_sign(
                ((float(eps_current) - float(eps_prior)) / float(eps_prior) * 100)
                if float(eps_prior) != 0 else None
            )
        except (TypeError, ValueError, ZeroDivisionError):
            eps_change = NOT_EVALUABLE
    else:
        eps_change = NOT_EVALUABLE
    lines = [
        _SEPARATOR, "PROJECT ARTHA", "RESULTS SURGE ALERT", _SEPARATOR, "",
        "Alert ID: {}".format(_safe_str(detail.get("alert_id"))),
        "Generated: {}".format(_format_ist_long(now_ist)), "",
        company_name, "{} | {}".format(exchange_symbol, sector), "",
        "Market Capitalisation: {}".format(mcap_str),
        "Market Cap As Of: {}".format(mcap_as_of), "",
        _SEPARATOR, "QUARTERLY RESULTS", _SEPARATOR, "",
        "Reporting Period: {}".format(reporting_period),
        "Accounting Basis: {}".format(accounting_basis),
        "Announcement Date: {}".format(_format_ist_long(announcement_dt)),
        "Detection Time: {}".format(_format_ist_long(detection_dt)),
        "Detection Lag: {}".format(_format_detection_lag(announcement_dt, detection_dt)), "",
        _SEPARATOR, "FINANCIAL COMPARISON \u2014 YoY", _SEPARATOR, "",
        "Metric Current Previous Change", "",
        "Revenue {:<13} {:<13} {}".format(
            fin.format_inr(sales_current), fin.format_inr(sales_prior),
            _format_percent_change(sales_current, sales_prior),
        ),
        "PAT {:<13} {:<13} {}".format(
            fin.format_inr(pat_current), fin.format_inr(pat_prior),
            _format_percent_change(pat_current, pat_prior),
        ),
        "EPS {:<13} {:<13} {}".format(
            _format_eps(eps_current), _format_eps(eps_prior), eps_change,
        ),
        "EBITDA Margin {:<13} {:<13} {}".format(
            _format_margin(ebitda_current), _format_margin(ebitda_prior),
            _format_bps_change(ebitda_current, ebitda_prior),
        ),
        "Operating Cash",
        "Flow {:<13} {:<13} {}".format(
            fin.format_inr(ocf_current), fin.format_inr(ocf_prior),
            _format_abs_change_cr(ocf_current, ocf_prior),
        ),
        "", "Comparison Period: {}".format(comparison_period), "",
        _SEPARATOR, "TRIGGER ANALYSIS", _SEPARATOR, "",
        "Trigger Metric: {}".format(trigger_metric),
        "Revenue Growth: {}".format(revenue_growth),
        "PAT Growth: {}".format(pat_growth), "",
        "Configured Growth Threshold: >100%", "",
        "Revenue Trigger: {}".format(revenue_trigger),
        "PAT Trigger: {}".format(pat_trigger), "",
        "Prior-Period PAT Floor: Rs 5 Cr",
        "PAT Floor Status: {}".format(pat_floor_status), "",
        "Market Capitalisation Threshold: Rs 1,000 Cr",
        "Market Cap Status: {}".format(mcap_status), "",
        "Policy Version: {}".format(_safe_str(policy_fingerprint)),
        "Unresolved Owner Decisions: {}".format(_format_unresolved_ods(unresolved_ods)), "",
        _SEPARATOR, "MARKET CONTEXT", _SEPARATOR, "",
        "5 Trading Days Pre-Event: {}".format(pre_5d),
        "1 Trading Day Post-Event: {}".format(post_1d),
        "Volume vs 20-Day Average: {}".format(volume_ratio), "",
        "Market Data Source: {}".format(market_data_source),
        "Market Data As Of: {}".format(market_data_as_of), "",
        _POST_EVENT_NOTE, "",
        _SEPARATOR, "EVIDENCE & VERIFICATION", _SEPARATOR, "",
        "Official Exchange Filing:", filing_url, "",
        "Additional Official Source:", additional_url, "",
        "Financial Data Source: {}".format(financial_data_source),
        "Retrieved At: {}".format(retrieved_at), "",
        "Evidence SHA-256:", evidence_hash, "",
        "Cross-Source Verification:", cross_source, "",
        "Restatement Status:", restatement, "",
        "Data Completeness:", completeness, "",
        _SEPARATOR, "FINAL STATUS", _SEPARATOR, "",
        "STATUS: {}".format(status), "",
        "Limitations:", limitations, "",
        _DISCLAIMER, _SEPARATOR,
    ]
    return "\n".join(lines)


def build_big_orders_report(
    event: Dict[str, Any],
    detail: Dict[str, Any],
    policy_fingerprint: str,
    unresolved_ods: List[str],
) -> str:
    event = event or {}
    detail = detail or {}
    now_ist = datetime.now(IST)
    announcement_dt = event.get("announcement_dt")
    detection_dt = event.get("detection_dt")
    company_name = _safe_str(event.get("company_name"))
    nse_symbol = _safe_str(event.get("nse_symbol"))
    bse_code = _safe_str(event.get("bse_code"))
    exchange_symbol = "NSE: {} / BSE: {}".format(nse_symbol, bse_code)
    sector = _safe_str(event.get("sector"), default=UNKNOWN)
    mcap_str = fin.format_inr(event.get("mcap_paise"))
    mcap_as_of = _format_ist_short(event.get("mcap_as_of_dt"))
    order_description = _safe_str(event.get("order_description"))
    customer = _safe_str(event.get("customer"), default=NOT_DISCLOSED)
    customer_type = _safe_enum(event.get("customer_type"),
        ("GOVERNMENT", "PRIVATE", "EXPORT", "OTHER", UNKNOWN))
    order_value_str = fin.format_inr(detail.get("numerator_paise"))
    currency = _safe_str(event.get("currency"), default=UNKNOWN)
    tax_basis = _safe_enum(detail.get("tax_basis"),
        ("INCLUSIVE", "EXCLUSIVE", "AS DISCLOSED", UNKNOWN))
    duration_months = detail.get("duration_months")
    duration_str = "{} months".format(duration_months) if duration_months is not None else NOT_DISCLOSED
    attribution = _safe_str(detail.get("attribution"))
    annualised_str = fin.format_inr(detail.get("annualised_paise"))
    revenue_str = fin.format_inr(detail.get("denominator_paise"))
    revenue_basis = _safe_str(detail.get("revenue_basis"))
    revenue_period = _safe_str(detail.get("revenue_period"))
    ratio_pct = _safe_str(detail.get("ratio_pct"))
    annualised_ratio_pct = _safe_str(detail.get("annualised_ratio_pct"), default=NOT_CALCULABLE)
    tier = _safe_enum(detail.get("tier"),
        ("NO_TIER", "MATERIAL", "HIGH_IMPACT", "KAI_GUNA"))
    pre_5d = _format_percent_with_sign(event.get("pre_event_5d_pct"))
    post_1d_raw = event.get("post_event_1d_pct")
    post_1d = PENDING if post_1d_raw is None else _format_percent_with_sign(post_1d_raw)
    sector_1d = _format_percent_with_sign(event.get("sector_1d_pct"))
    market_data_source = _safe_str(event.get("market_data_source"))
    market_data_as_of = _format_ist_short(event.get("market_data_as_of_dt"))
    filing_url = _safe_str(event.get("source_url"))
    additional_url = _safe_str(event.get("additional_source_url"))
    financial_data_source = _safe_str(event.get("financial_data_source"))
    retrieved_at = _format_ist_long(event.get("retrieved_dt"))
    evidence_hash = _format_sha256_prefix(event.get("artefact_sha256"))
    order_eligibility = _safe_str(detail.get("order_eligibility"), default=NOT_CONFIGURED)
    cross_source = _safe_str(detail.get("cross_source_verification"), default=NOT_VERIFIED)
    completeness = _safe_str(detail.get("data_completeness"), default="PARTIAL")
    status = _safe_str(detail.get("status"), default=NOT_EVALUABLE)
    limitations = _format_limitations(detail.get("limitations"))
    lines = [
        _SEPARATOR, "PROJECT ARTHA", "BIG ORDERS ALERT", _SEPARATOR, "",
        "Alert ID: {}".format(_safe_str(detail.get("alert_id"))),
        "Generated: {}".format(_format_ist_long(now_ist)), "",
        company_name, "{} | {}".format(exchange_symbol, sector), "",
        "Market Capitalisation: {}".format(mcap_str),
        "Market Cap As Of: {}".format(mcap_as_of), "",
        _SEPARATOR, "ORDER DETAILS", _SEPARATOR, "",
        "Announcement Date: {}".format(_format_ist_long(announcement_dt)),
        "Detection Time: {}".format(_format_ist_long(detection_dt)),
        "Detection Lag: {}".format(_format_detection_lag(announcement_dt, detection_dt)), "",
        "Order Description:", order_description, "",
        "Customer / Awarding Authority:", customer, "",
        "Customer Type:", customer_type, "",
        "Total Order Value: {}".format(order_value_str),
        "Currency: {}".format(currency),
        "Tax Basis: {}".format(tax_basis), "",
        "Order Duration: {}".format(duration_str), "",
        "Order Attribution:", attribution, "",
        "Annualised Order Value:", annualised_str, "",
        _SEPARATOR, "MATERIALITY ANALYSIS", _SEPARATOR, "",
        "Annual Revenue: {}".format(revenue_str),
        "Revenue Basis: {}".format(revenue_basis),
        "Revenue Period: {}".format(revenue_period), "",
        "Total Order-to-Revenue Ratio: {}".format(ratio_pct), "",
        "Annualised Order-to-Revenue Ratio:", annualised_ratio_pct, "",
        "Classification:", tier, "",
        _CLASSIFICATION_RULES, "",
        "Policy Version: {}".format(_safe_str(policy_fingerprint)),
        "Unresolved Owner Decisions: {}".format(_format_unresolved_ods(unresolved_ods)), "",
        _SEPARATOR, "MARKET CONTEXT", _SEPARATOR, "",
        "5 Trading Days Pre-Event: {}".format(pre_5d),
        "1 Trading Day Post-Event: {}".format(post_1d),
        "Sector 1-Day Performance: {}".format(sector_1d), "",
        "Market Data Source: {}".format(market_data_source),
        "Market Data As Of: {}".format(market_data_as_of), "",
        _POST_EVENT_NOTE, "",
        _SEPARATOR, "EVIDENCE & VERIFICATION", _SEPARATOR, "",
        "Official Exchange Filing:", filing_url, "",
        "Additional Official Source:", additional_url, "",
        "Financial Data Source: {}".format(financial_data_source),
        "Retrieved At: {}".format(retrieved_at), "",
        "Evidence SHA-256:", evidence_hash, "",
        "Order Eligibility:", order_eligibility, "",
        "Cross-Source Verification:", cross_source, "",
        "Data Completeness:", completeness, "",
        _SEPARATOR, "FINAL STATUS", _SEPARATOR, "",
        "STATUS: {}".format(status), "",
        "Limitations:", limitations, "",
        _DISCLAIMER, _SEPARATOR,
    ]
    return "\n".join(lines)


__all__ = [
    "IST", "NOT_AVAILABLE", "NOT_DISCLOSED", "NOT_EVALUABLE", "NOT_CALCULABLE",
    "NOT_VERIFIED", "NOT_CONFIGURED", "UNKNOWN", "PENDING",
    "utf16_length", "split_message",
    "build_results_surge_report", "build_big_orders_report",
]