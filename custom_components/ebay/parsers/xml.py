"""Scalar/XML helpers shared by Trading parsers and clients."""

from __future__ import annotations

import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, UTC
from typing import Any

from ..const import NS

MAX_PAGES = 20
ANALYTICS_BATCH_SIZE = 100
_WARNING_MESSAGE_MAX_LEN = 240


def _text(parent: ET.Element | None, path: str) -> str | None:
    if parent is None:
        return None
    value = parent.findtext(path, namespaces=NS)
    return value.strip() if value else None


def _first_text(parent: ET.Element | None, paths: list[str]) -> str | None:
    for path in paths:
        value = _text(parent, path)
        if value:
            return value
    return None


def _to_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except TypeError, ValueError:
        return None


def _to_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except TypeError, ValueError:
        return None


def rest_money_amount(value: Any) -> tuple[float | None, str | None]:
    """Extract ``(amount, currency)`` from a REST Amount object or scalar."""
    if isinstance(value, dict):
        currency = value.get("currency")
        return _to_float(value.get("value")), (str(currency) if currency else None)
    return _to_float(value), None


def _to_bool(value: Any) -> bool | None:
    if value is None:
        return None
    lowered = str(value).strip().lower()
    if lowered in {"true", "1", "yes"}:
        return True
    if lowered in {"false", "0", "no"}:
        return False
    return None


def _reported_total_pages(root: ET.Element, container_name: str | None = None) -> int:
    """Parse PaginationResult.TotalNumberOfPages without applying local caps."""
    parent = root.find(f"e:{container_name}", namespaces=NS) if container_name else root
    total = _to_int(_text(parent, "e:PaginationResult/e:TotalNumberOfPages"))
    if total is None or total < 1:
        return 1
    return total


def _auth_like_error(root: ET.Element) -> bool:
    """Return whether a Trading API XML failure looks token-related."""
    for error in root.findall("e:Errors", namespaces=NS):
        code = _text(error, "e:ErrorCode")
        fields = [
            code,
            _text(error, "e:ShortMessage"),
            _text(error, "e:LongMessage"),
            _text(error, "e:SeverityCode"),
        ]
        haystack = " ".join(value for value in fields if value).lower()
        if code in {"931", "932", "16110", "17470"}:
            return True
        if any(
            marker in haystack
            for marker in (
                "auth",
                "token",
                "oauth",
                "credential",
                "access denied",
                "not authorized",
            )
        ):
            return True
    return False


def _rate_limit_error(root: ET.Element) -> bool:
    """Return whether a Trading API XML failure looks like quota / rate-limiting."""
    for error in root.findall("e:Errors", namespaces=NS):
        code = _text(error, "e:ErrorCode")
        if code in {"518", "17", "21916984"}:
            return True
        fields = [
            code,
            _text(error, "e:ShortMessage"),
            _text(error, "e:LongMessage"),
        ]
        haystack = " ".join(value for value in fields if value).lower()
        if (
            "limit exceeded" in haystack
            or "usage limit" in haystack
            or "too many requests" in haystack
            or "rate limit" in haystack
        ):
            return True
    return False


_CONFIRMED_DECOMMISSIONED_MARKERS = (
    "decommissioned",
    "retired",
    "discontinued",
    "no longer supported",
    "no longer available",
    "end of life",
    "permanently removed",
    "has been sunset",
)

_MALFORMED_XML_MARKERS = (
    "xml parse error",
    "xml error text",
    "malformed xml",
    "invalid xml",
)

_UNSUPPORTED_OPERATION_MARKERS = (
    "unsupported api call",
    "unsupported verb",
    "call is not supported",
    "operation is not supported",
)

_TRANSIENT_XML_ERROR_CODES = frozenset({"10007"})

_TRANSIENT_XML_MARKERS = (
    "internal error",
    "temporarily unavailable",
    "service unavailable",
    "try again later",
)


def classify_trading_xml_error(root: ET.Element) -> str:
    """Classify a Trading API XML failure into an explicit failure category.

    Distinguishes rate limits, auth failures, malformed XML requests (ErrorCode 5),
    confirmed API retirement/decommissioning, ambiguous unsupported-call errors
    (ErrorCode 2 without retirement markers), transient server errors, and generic
    API errors so malformed requests or transient glitches never permanently disable
    working capabilities.
    """
    if _rate_limit_error(root):
        return "rate_limit"
    if _auth_like_error(root):
        return "auth"

    errors = root.findall("e:Errors", namespaces=NS)
    # 1. Malformed XML / parse error (ErrorCode 5) must never trigger decommission.
    for error in errors:
        code = _text(error, "e:ErrorCode")
        haystack = " ".join(
            value
            for value in (_text(error, "e:ShortMessage"), _text(error, "e:LongMessage"))
            if value
        ).lower()
        if code == "5" or any(marker in haystack for marker in _MALFORMED_XML_MARKERS):
            return "malformed_request"

    # 2. Confirmed operation retirement / decommissioning.
    for error in errors:
        haystack = " ".join(
            value
            for value in (_text(error, "e:ShortMessage"), _text(error, "e:LongMessage"))
            if value
        ).lower()
        if any(marker in haystack for marker in _CONFIRMED_DECOMMISSIONED_MARKERS):
            return "decommissioned"

    # 3. Unsupported API call (ErrorCode 2) may be invalid header/request or retired verb.
    for error in errors:
        code = _text(error, "e:ErrorCode")
        haystack = " ".join(
            value
            for value in (_text(error, "e:ShortMessage"), _text(error, "e:LongMessage"))
            if value
        ).lower()
        if code == "2" or any(
            marker in haystack for marker in _UNSUPPORTED_OPERATION_MARKERS
        ):
            return "unsupported_operation"

    # 4. Transient server-side XML failures.
    for error in errors:
        code = _text(error, "e:ErrorCode")
        haystack = " ".join(
            value
            for value in (_text(error, "e:ShortMessage"), _text(error, "e:LongMessage"))
            if value
        ).lower()
        if code in _TRANSIENT_XML_ERROR_CODES or any(
            marker in haystack for marker in _TRANSIENT_XML_MARKERS
        ):
            return "transient"

    return "api_error"


def _decommissioned_error(root: ET.Element) -> bool:
    """Return whether a Trading API XML failure indicates confirmed decommissioning."""
    return classify_trading_xml_error(root) == "decommissioned"


def _sanitize_warning_text(value: str | None) -> str | None:
    """Suppress arbitrary remote text; it may contain personal data or secrets."""
    return "[redacted]" if value else None


def extract_trading_warnings(root: ET.Element) -> list[dict[str, str | None]]:
    """Return sanitized Trading API warning entries from an Ack=Warning response."""
    warnings: list[dict[str, str | None]] = []
    for error in root.findall("e:Errors", namespaces=NS):
        severity = (_text(error, "e:SeverityCode") or "").lower()
        if severity and severity != "warning":
            continue
        code = _text(error, "e:ErrorCode")
        warnings.append(
            {
                "code": code if code and code.isascii() and code.isdecimal() else None,
                "severity": "Warning",
                "short_message": _sanitize_warning_text(_text(error, "e:ShortMessage")),
                "long_message": _sanitize_warning_text(_text(error, "e:LongMessage")),
            }
        )
    return warnings


def dedupe_trading_warnings(
    warnings: list[dict[str, str | None]],
) -> list[dict[str, str | None]]:
    """Deduplicate Trading API warnings by code and message text."""
    deduped: list[dict[str, str | None]] = []
    seen: set[tuple[str | None, str | None, str | None]] = set()
    for warning in warnings:
        key = (
            warning.get("code"),
            warning.get("short_message"),
            warning.get("long_message"),
        )
        if key in seen:
            continue
        seen.add(key)
        deduped.append(warning)
    return deduped


def chunk_item_ids(
    item_ids: list[str], batch_size: int = ANALYTICS_BATCH_SIZE
) -> list[list[str]]:
    """Split item IDs into bounded Analytics request batches."""
    if batch_size < 1:
        raise ValueError("batch_size must be >= 1")
    return [
        item_ids[index : index + batch_size]
        for index in range(0, len(item_ids), batch_size)
    ]


def _duration_ms(start: float) -> float:
    """Return elapsed monotonic time in milliseconds."""
    return (time.monotonic() - start) * 1000


def _safe_exception_context(exc: BaseException) -> str:
    """Return exception type without potentially sensitive exception text."""
    return type(exc).__name__


def _page_number_from_xml(xml_body: str) -> int | None:
    """Extract a Trading API page number from generated XML without logging XML."""
    try:
        root = ET.fromstring(xml_body)
    except ET.ParseError:
        return None
    return _to_int(_text(root, ".//e:PageNumber"))


def _money(item: ET.Element, path: str) -> tuple[float | None, str | None]:
    node = item.find(path, namespaces=NS)
    if node is None or node.text is None:
        return None, None
    return _to_float(node.text), node.attrib.get("currencyID")


def ebay_time(value: datetime) -> str:
    """Format a datetime for eBay Trading API XML."""
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def parse_ebay_time(value: Any) -> datetime | None:
    """Parse an eBay timestamp or datetime into a UTC-aware datetime."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    normalized = (
        text[:-1] + "+00:00" if text.endswith("Z") else text.replace("Z", "+00:00")
    )
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


_ISO_DURATION_RE = re.compile(
    r"P(?:(\d+)D)?(?:T(?=\d)(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?"
)


def parse_ebay_duration(value: Any) -> timedelta | None:
    """Parse an eBay ISO-8601 TimeLeft duration (e.g. 'P11DT18H1M22S') into timedelta."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    match = _ISO_DURATION_RE.fullmatch(text)
    if match is None or not any(match.groups()):
        return None
    days, hours, minutes, seconds = (int(group or 0) for group in match.groups())
    return timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)


def seconds_until(value: datetime | str | None) -> int | None:
    """Return seconds until a datetime, never below zero."""
    end_time = parse_ebay_time(value) if isinstance(value, str) else value
    if not end_time:
        return None
    return max(0, int((end_time - datetime.now(UTC)).total_seconds()))


def format_seconds(seconds: int | None) -> str | None:
    """Return a human readable duration."""
    if seconds is None:
        return None
    if seconds <= 0:
        return "ended"
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, _ = divmod(rem, 60)
    if days:
        return f"{days}d {hours}h {minutes}m"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"
