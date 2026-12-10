"""Parsers and aggregates for read-only seller-ops APIs."""

from __future__ import annotations

from datetime import datetime, timedelta, UTC
from typing import Any
from urllib.parse import quote

from .marketplace import (
    SITE_ID_TO_MARKETPLACE as SITE_ID_TO_MARKETPLACE,  # noqa: PLC0414
)
from .marketplace import (
    is_known_site_id as is_known_site_id,  # noqa: PLC0414
)
from .marketplace import (
    marketplace_id_for_site as marketplace_id_for_site,  # noqa: PLC0414
)
from .parsers.xml import parse_ebay_time as _parse_ebay_datetime
from .parsers.xml import rest_money_amount as _parse_money_amount

SHIPMENT_DUE_SOON_HOURS = 24
ORDERS_LOOKBACK_DAYS = 30
ORDERS_PAGE_LIMIT = 50
ORDERS_MAX_PAGES = 10
DISPUTES_PAGE_LIMIT = 50
DISPUTES_MAX_PAGES = 5
CONVERSATIONS_PAGE_LIMIT = 25
CONVERSATIONS_MAX_PAGES = 5
FEEDBACK_ITEMS_PAGE_LIMIT = 50
FEEDBACK_ITEMS_MAX_PAGES = 4
FEEDBACK_RECENT_IDS_MAX = 200


def empty_seller_ops() -> dict[str, Any]:
    """Return an empty seller-ops payload section.

    Count fields use None until a successful fetch so disabled/unfetched
    features are not confused with genuine zeros.
    """
    return {
        "orders": {
            "awaiting_shipment": None,
            "shipping_today": None,
            "overdue": None,
            "shipped": None,
            "partially_fulfilled": None,
            "by_id": {},
        },
        "disputes": {"open_count": None, "by_id": {}},
        "standards": {
            "seller_level": None,
            "program": None,
            "transaction_defect_rate": None,
            "late_shipment_rate": None,
            "cases_closed_without_seller_resolution": None,
            "item_not_received_rating": None,
            "item_not_as_described_rating": None,
            "item_not_received_above_benchmark": None,
            "item_not_as_described_above_benchmark": None,
            "next_evaluation_date": None,
            "at_risk": None,
        },
        "feedback": {
            "score": None,
            "positive_percent": None,
            "recent_positive": None,
            "recent_neutral": None,
            "recent_negative": None,
            "awaiting_count": None,
            "recent_feedback_ids": None,
            "recent_negative_feedback_ids": None,
            "items_truncated": False,
        },
        "messages": {
            "unread_count": None,
            "buyer_question_count": None,
            "oldest_unanswered_hours": None,
            "by_id": {},
        },
        "account_privileges": {
            "seller_registration_completed": None,
            "amount_remaining": None,
            "amount_used": None,
            "amount_currency": None,
            "quantity_remaining": None,
            "quantity_used": None,
            "near_limit": None,
        },
        "finances": {
            "available_funds": None,
            "pending_funds": None,
            "held_funds": None,
            "total_funds": None,
            "funds_currency": None,
            "last_payout_amount": None,
            "last_payout_status": None,
            "last_payout_date": None,
            "failed_payout_count": None,
            "returned_payout_count": None,
            "last_failed_payout_date": None,
            "recent_fees": None,
            "recent_refunds": None,
            "recent_net": None,
            "daily_fees": None,
            "daily_refunds": None,
            "daily_net": None,
            "daily_payout_total": None,
            "monthly_fees": None,
            "monthly_refunds": None,
            "monthly_net": None,
            "monthly_payout_total": None,
        },
    }


def _date_only_utc(value: datetime) -> datetime:
    return value.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)


def encode_fulfillment_status_filter(statuses: list[str]) -> str:
    """Build a percent-encoded orderfulfillmentstatus filter value."""
    joined = "|".join(statuses)
    return f"orderfulfillmentstatus:{quote('{' + joined + '}', safe='')}"


def encode_creation_date_filter(start: datetime, end: datetime) -> str:
    """Build a creationdate range filter."""
    start_text = start.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    end_text = end.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    return f"creationdate:[{start_text}..{end_text}]"


_ORDER_RECORD_KEYS = frozenset(
    {
        "orderId",
        "legacyOrderId",
        "orderPaymentStatus",
        "orderFulfillmentStatus",
        "lineItems",
        "creationDate",
        "cancelStatus",
        "shippingFulfillments",
        "fulfillmentStartInstructions",
    }
)
_LINE_ITEM_RECORD_KEYS = frozenset(
    {
        "legacyItemId",
        "listingId",
        "lineItemId",
        "sku",
        "title",
        "lineItemFulfillmentInstructions",
        "shipmentTrackingNumber",
    }
)
_FULFILLMENT_RECORD_KEYS = frozenset(
    {
        "shipmentTrackingNumber",
        "shippingCarrierCode",
        "fulfillmentId",
        "shippedDate",
        "shippingStep",
        "lineItems",
    }
)


def _has_record_keys(record: dict[str, Any], keys: frozenset[str]) -> bool:
    return any(key in record for key in keys)


def _unwrap_records(value: Any, keys: frozenset[str]) -> list[dict[str, Any]]:
    """Return dict records from a list, one object, or a single nested wrapper."""
    if isinstance(value, list):
        records: list[dict[str, Any]] = []
        for item in value:
            if isinstance(item, dict):
                if _has_record_keys(item, keys):
                    records.append(item)
                else:
                    records.extend(_unwrap_records(item, keys))
        return records
    if isinstance(value, dict):
        if _has_record_keys(value, keys):
            return [value]
        nested: list[dict[str, Any]] = []
        for child in value.values():
            if isinstance(child, dict | list):
                nested.extend(_unwrap_records(child, keys))
        return nested
    return []


def _collection_records(
    value: Any, keys: frozenset[str]
) -> tuple[list[dict[str, Any]], bool]:
    """Return records and whether a present collection could not be read."""
    if value is None or value in ("", {}, []):
        return [], False
    if isinstance(value, dict | list):
        records = _unwrap_records(value, keys)
        if not records:
            return [], True
        return records, False
    return [], True


def order_page_records(payload: Any) -> tuple[list[dict[str, Any]], bool]:
    """Return order dicts from one Fulfillment page.

    The second value is True when the page is incomplete or malformed. Callers
    must keep the last good order summary instead of publishing an empty one.
    """
    if not isinstance(payload, dict) or "orders" not in payload:
        return [], True
    orders = payload.get("orders")
    if orders is None:
        if payload.get("total") in (0, "0"):
            return [], False
        return [], True
    if isinstance(orders, list):
        if not orders:
            return [], False
        records: list[dict[str, Any]] = []
        for item in orders:
            if not isinstance(item, dict):
                return [], True
            found = _unwrap_records(item, _ORDER_RECORD_KEYS)
            if not found:
                return [], True
            records.extend(found)
        return records, False
    records, unreadable = _collection_records(orders, _ORDER_RECORD_KEYS)
    if unreadable:
        return [], True
    return records, False


def _listing_id_from_line(line: dict[str, Any]) -> str:
    return str(line.get("legacyItemId") or line.get("listingId") or "").strip()


def _append_listing_id(
    listing_ids: list[str], seen: set[str], line: dict[str, Any]
) -> None:
    lid = _listing_id_from_line(line)
    if lid and lid not in seen:
        seen.add(lid)
        listing_ids.append(lid)


def _tracking_on_fulfillment(fulfillment: dict[str, Any]) -> bool:
    if fulfillment.get("shipmentTrackingNumber"):
        return True
    step = fulfillment.get("shippingStep")
    if isinstance(step, dict) and step.get("shipmentTrackingNumber"):
        return True
    nested, _unreadable = _collection_records(
        fulfillment.get("lineItems"), _LINE_ITEM_RECORD_KEYS
    )
    return any(line.get("shipmentTrackingNumber") for line in nested)


def normalize_order(
    raw: dict[str, Any], *, now: datetime | None = None
) -> dict[str, Any]:
    """Normalize one Fulfillment API order into a safe summary record."""
    now = now or datetime.now(UTC)
    if not isinstance(raw, dict):
        blank = _empty_normalized_order()
        blank["_line_items_unreadable"] = True
        return blank
    order_id = str(raw.get("orderId") or "")
    payment_status = str(raw.get("orderPaymentStatus") or "")
    fulfillment_status = str(raw.get("orderFulfillmentStatus") or "")
    raw_cancel = raw.get("cancelStatus")
    cancel_state = (
        str(raw_cancel.get("cancelState") or "").strip().upper()
        if isinstance(raw_cancel, dict)
        else ""
    )
    cancel_status = cancel_state or None
    primary_lines, primary_unreadable = _collection_records(
        raw.get("lineItems"), _LINE_ITEM_RECORD_KEYS
    )
    fulfillments, fulfillment_unreadable = _collection_records(
        raw.get("shippingFulfillments"), _FULFILLMENT_RECORD_KEYS
    )
    start_instructions, start_unreadable = _collection_records(
        raw.get("fulfillmentStartInstructions"), _FULFILLMENT_RECORD_KEYS
    )
    extra_lines: list[dict[str, Any]] = []
    extra_unreadable = False
    for fulfillment in (*fulfillments, *start_instructions):
        nested, nested_unreadable = _collection_records(
            fulfillment.get("lineItems"), _LINE_ITEM_RECORD_KEYS
        )
        extra_lines.extend(nested)
        extra_unreadable = extra_unreadable or nested_unreadable
    line_items = primary_lines or extra_lines
    first_item = line_items[0] if line_items else {}
    listing_ids: list[str] = []
    seen_listing_ids: set[str] = set()
    for line in (*primary_lines, *extra_lines):
        _append_listing_id(listing_ids, seen_listing_ids, line)
    listing_id = str(
        first_item.get("legacyItemId")
        or first_item.get("listingId")
        or first_item.get("sku")
        or ""
    )
    title = first_item.get("title")
    if isinstance(title, str) and len(title) > 120:
        title = title[:119] + "…"

    ship_by: datetime | None = None
    for line in line_items:
        instructions = line.get("lineItemFulfillmentInstructions") or {}
        if not isinstance(instructions, dict):
            continue
        candidate = _parse_ebay_datetime(instructions.get("shipByDate"))
        if candidate and (ship_by is None or candidate < ship_by):
            ship_by = candidate

    has_tracking = any(
        _tracking_on_fulfillment(fulfillment)
        for fulfillment in (*fulfillments, *start_instructions)
    )
    line_items_unreadable = not listing_ids and (
        primary_unreadable
        or fulfillment_unreadable
        or start_unreadable
        or extra_unreadable
    )

    shipped = fulfillment_status == "FULFILLED"
    partial = fulfillment_status == "IN_PROGRESS"
    awaiting = payment_status == "PAID" and fulfillment_status in {
        "NOT_STARTED",
        "IN_PROGRESS",
    }
    overdue = False
    shipping_today = False
    due_soon = False
    if ship_by and not shipped:
        ship_day = _date_only_utc(ship_by)
        today = _date_only_utc(now)
        shipping_today = ship_day == today
        overdue = ship_day < today
        due_soon = not overdue and timedelta(0) <= (ship_by - now) <= timedelta(
            hours=SHIPMENT_DUE_SOON_HOURS
        )

    return {
        "order_id": order_id,
        "item_id": listing_id or None,
        "listing_id": listing_id or None,
        "listing_ids": listing_ids,
        "title": title,
        "payment_status": payment_status,
        "fulfillment_status": fulfillment_status,
        "cancel_status": cancel_status,
        "creation_date": _parse_ebay_datetime(raw.get("creationDate")),
        "ship_by": ship_by,
        "has_tracking": has_tracking,
        "awaiting_shipment": awaiting,
        "shipping_today": shipping_today,
        "overdue": overdue,
        "due_soon": due_soon,
        "partially_fulfilled": partial,
        "shipped": shipped,
        "paid": payment_status == "PAID",
        "_line_items_unreadable": line_items_unreadable,
    }


def _empty_normalized_order() -> dict[str, Any]:
    """Return an order record that callers drop because it has no id."""
    return {
        "order_id": "",
        "item_id": None,
        "listing_id": None,
        "listing_ids": [],
        "title": None,
        "payment_status": "",
        "fulfillment_status": "",
        "cancel_status": None,
        "creation_date": None,
        "ship_by": None,
        "has_tracking": False,
        "awaiting_shipment": False,
        "shipping_today": False,
        "overdue": False,
        "due_soon": False,
        "partially_fulfilled": False,
        "shipped": False,
        "paid": False,
        "_line_items_unreadable": False,
    }


def summarize_orders(orders: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate normalized orders into counts and an id map."""
    cleaned: list[dict[str, Any]] = []
    for order in orders:
        item = dict(order)
        item.pop("_line_items_unreadable", None)
        cleaned.append(item)
    by_id = {order["order_id"]: order for order in cleaned if order.get("order_id")}
    return {
        "awaiting_shipment": sum(
            1 for o in by_id.values() if o.get("awaiting_shipment")
        ),
        "shipping_today": sum(1 for o in by_id.values() if o.get("shipping_today")),
        "overdue": sum(1 for o in by_id.values() if o.get("overdue")),
        "shipped": sum(1 for o in by_id.values() if o.get("shipped")),
        "partially_fulfilled": sum(
            1 for o in by_id.values() if o.get("partially_fulfilled")
        ),
        "by_id": by_id,
    }


def normalize_dispute(raw: dict[str, Any]) -> dict[str, Any]:
    """Normalize a payment dispute summary without buyer username."""
    return {
        "dispute_id": str(raw.get("paymentDisputeId") or ""),
        "order_id": str(raw.get("orderId") or "") or None,
        "status": str(raw.get("paymentDisputeStatus") or ""),
        "reason": str(raw.get("reason") or "") or None,
        "open_date": _parse_ebay_datetime(raw.get("openDate")),
        "respond_by": _parse_ebay_datetime(
            (raw.get("amount") or {}).get("respondByDate")
            if isinstance(raw.get("amount"), dict)
            else raw.get("respondByDate")
        ),
    }


def summarize_disputes(disputes: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate payment disputes."""
    by_id = {
        dispute["dispute_id"]: dispute
        for dispute in disputes
        if dispute.get("dispute_id")
    }
    return {"open_count": len(by_id), "by_id": by_id}


def _metric_value(metrics: list[dict[str, Any]], key: str) -> float | None:
    for metric in metrics:
        if metric.get("metricKey") != key:
            continue
        value = metric.get("value")
        if isinstance(value, dict):
            raw = value.get("value")
        else:
            raw = value
        if raw is None:
            return None
        try:
            return float(raw)
        except TypeError, ValueError:
            return None
    return None


def _metric_level(metrics: list[dict[str, Any]], key: str) -> str | None:
    for metric in metrics:
        if metric.get("metricKey") == key:
            level = metric.get("level") or metric.get("metricLevel")
            return str(level) if level else None
    return None


def parse_seller_standards_profiles(payload: dict[str, Any]) -> dict[str, Any]:
    """Pick the CURRENT default/program profile and extract key rates."""
    profiles = payload.get("standardsProfiles") or []
    if not profiles:
        return {}
    preferred = None
    for profile in profiles:
        cycle = profile.get("cycle") or {}
        if cycle.get("cycleType") == "CURRENT" and profile.get("defaultProgram"):
            preferred = profile
            break
    if preferred is None:
        for profile in profiles:
            cycle = profile.get("cycle") or {}
            if cycle.get("cycleType") == "CURRENT":
                preferred = profile
                break
    if preferred is None:
        preferred = profiles[0]

    metrics = preferred.get("metrics") or []
    level = preferred.get("standardsLevel") or preferred.get("standardslevel")
    cycle = preferred.get("cycle") or {}
    next_eval = _parse_ebay_datetime(cycle.get("evaluationDate"))
    defect = _metric_value(metrics, "TRANSACTION_DEFECT_RATE")
    late = _metric_value(metrics, "SHIPPING_MISS_RATE")
    if late is None:
        late = _metric_value(metrics, "LATE_SHIPMENT_RATE")
    cases = _metric_value(metrics, "CASES_CLOSED_WITHOUT_SELLER_RESOLUTION")
    levels = [
        _metric_level(metrics, "TRANSACTION_DEFECT_RATE"),
        _metric_level(metrics, "SHIPPING_MISS_RATE"),
        _metric_level(metrics, "LATE_SHIPMENT_RATE"),
        _metric_level(metrics, "CASES_CLOSED_WITHOUT_SELLER_RESOLUTION"),
        str(level) if level else None,
    ]
    at_risk = any(value == "BELOW_STANDARD" for value in levels if value)
    return {
        "seller_level": str(level) if level else None,
        "program": preferred.get("program"),
        "transaction_defect_rate": defect,
        "late_shipment_rate": late,
        "cases_closed_without_seller_resolution": cases,
        "next_evaluation_date": next_eval.isoformat() if next_eval else None,
        "at_risk": at_risk,
    }


_CS_RATING_ENUMS = frozenset(
    {
        "VERY_HIGH",
        "HIGH",
        "AVERAGE",
        "LOW",
        "VERY_LOW",
        "ABOVE_STANDARD",
        "BELOW_STANDARD",
    }
)


def parse_customer_service_metric(payload: dict[str, Any]) -> dict[str, Any]:
    """Extract rating and peer-benchmark flag from a CS metric response."""
    dimension_metrics = payload.get("dimensionMetrics") or []
    rating = None
    above_benchmark = False
    if dimension_metrics:
        metric = dimension_metrics[0]
        metrics = metric.get("metrics") or []
        if metrics:
            entry = metrics[0]
            raw_score = entry.get("avgRatingOrScore") or entry.get("rating")
            if raw_score is None:
                raw_score = (
                    (entry.get("value") or {}).get("value")
                    if isinstance(entry.get("value"), dict)
                    else entry.get("value")
                )
            benchmark = entry.get("benchmark") or {}
            rating_enum = benchmark.get("rating") or entry.get("metricRating")
            # Prefer a declared enum over a numeric score for sensor state.
            if isinstance(rating_enum, str) and rating_enum in _CS_RATING_ENUMS:
                rating = rating_enum
            elif (
                isinstance(raw_score, str)
                and raw_score in _CS_RATING_ENUMS
                or raw_score is not None
            ):
                rating = raw_score
            if rating_enum in {"LOW", "VERY_LOW", "BELOW_STANDARD"}:
                above_benchmark = True
            # "Above peer benchmark" means worse than peers for defect-style metrics.
            comparison = benchmark.get("adjustment") or benchmark.get("rating")
            if comparison in {"ABOVE", "HIGH", "VERY_HIGH"}:
                above_benchmark = True
    evaluation = payload.get("evaluationCycle") or {}
    return {
        "rating": str(rating) if rating is not None else None,
        "above_peer_benchmark": above_benchmark,
        "evaluation_date": evaluation.get("evaluationDate"),
    }


def _as_list(value: Any) -> list[Any]:
    """Coerce a single object or list into a list."""
    if value is None:
        return []
    if isinstance(value, list):
        return value
    return [value]


def _feedback_metric_value(metrics: Any, *names: str) -> Any:
    """Return the first matching feedbackMetrics value by metric name/key."""
    if not isinstance(metrics, list):
        return None
    wanted = {name.upper() for name in names}
    for metric in metrics:
        if not isinstance(metric, dict):
            continue
        key = str(
            metric.get("metricName")
            or metric.get("metricKey")
            or metric.get("name")
            or ""
        ).upper()
        if key in wanted:
            return metric.get("value")
    return None


def _coerce_int(value: Any) -> int | None:
    try:
        if value is None or value == "":
            return None
        return int(float(value))
    except TypeError, ValueError:
        return None


def _coerce_float(value: Any) -> float | None:
    try:
        if value is None or value == "":
            return None
        return float(value)
    except TypeError, ValueError:
        return None


def _period_days(period: Any) -> int | str | None:
    """Extract lookback days from a period object or scalar."""
    if isinstance(period, dict):
        days = period.get("value")
        unit = str(period.get("unit") or period.get("periodUnit") or "DAY").upper()
        if days is not None and unit in {"DAY", "DAYS", ""}:
            return days
        return (
            period.get("periodInDays")
            or period.get("lookbackPeriodInDays")
            or period.get("value")
        )
    return period


def parse_feedback_summary(payload: dict[str, Any]) -> dict[str, Any]:
    """Parse Commerce feedback rating summary without usernames or comments."""
    score = None
    positive_percent = None
    recent_positive = 0
    recent_neutral = 0
    recent_negative = 0

    # Documented shape:
    # feedbackRatingSummary -> ratingSummaryByRatingType ->
    #   feedbackMetrics / feedbackRatingValueDistribution
    documented_summaries = _as_list(
        payload.get("feedbackRatingSummary")
        or payload.get("feedbackRatingSummaries")
        or payload.get("summary")
    )
    for summary in documented_summaries:
        if not isinstance(summary, dict):
            continue
        by_type = _as_list(
            summary.get("ratingSummaryByRatingType")
            or summary.get("overallExperience")
            or summary.get("ratingSummary")
            or summary
        )
        for rating_summary in by_type:
            if not isinstance(rating_summary, dict):
                continue
            rating_type = str(
                rating_summary.get("ratingType")
                or rating_summary.get("rating_type")
                or "OVERALL_EXPERIENCE"
            ).upper()
            if rating_type not in {"OVERALL_EXPERIENCE", ""}:
                continue

            metrics = rating_summary.get("feedbackMetrics") or []
            if score is None:
                score = _coerce_int(
                    _feedback_metric_value(metrics, "FEEDBACK_SCORE", "SCORE")
                    or rating_summary.get("feedbackScore")
                )
            if positive_percent is None:
                positive_percent = _coerce_float(
                    _feedback_metric_value(
                        metrics,
                        "POSITIVE_FEEDBACK_PERCENTAGE",
                        "POSITIVE_FEEDBACK_PERCENT",
                        "POSITIVE_PERCENTAGE",
                    )
                    or rating_summary.get("positiveFeedbackPercent")
                )

            distribution = (
                rating_summary.get("feedbackRatingValueDistribution")
                or rating_summary.get("ratingValueDistribution")
                or []
            )
            period_days = _period_days(
                rating_summary.get("period")
                or rating_summary.get("lookbackPeriod")
                or rating_summary.get("periodInDays")
            )
            if period_days not in {30, "30", None} and (
                recent_positive or recent_neutral or recent_negative
            ):
                continue
            if isinstance(distribution, list) and distribution:
                pos = neu = neg = 0
                for entry in distribution:
                    if not isinstance(entry, dict):
                        continue
                    label = str(
                        entry.get("ratingValue")
                        or entry.get("value")
                        or entry.get("feedbackRating")
                        or ""
                    ).upper()
                    count = (
                        _coerce_int(entry.get("count") or entry.get("valueCount")) or 0
                    )
                    if label in {"POSITIVE", "FEEDBACK_POSITIVE"}:
                        pos += count
                    elif label in {"NEUTRAL", "FEEDBACK_NEUTRAL"}:
                        neu += count
                    elif label in {"NEGATIVE", "FEEDBACK_NEGATIVE"}:
                        neg += count
                if pos or neu or neg:
                    recent_positive = pos
                    recent_neutral = neu
                    recent_negative = neg
                    continue

            # Legacy periodSummaries / feedbackPeriods containers.
            periods = (
                rating_summary.get("periodSummaries")
                or rating_summary.get("feedbackPeriods")
                or summary.get("periodSummaries")
                or summary.get("feedbackPeriods")
                or []
            )
            for period in periods:
                if not isinstance(period, dict):
                    continue
                period_days = period.get("periodInDays") or period.get(
                    "lookbackPeriodInDays"
                )
                if period_days not in {30, "30", None} and (
                    recent_positive or recent_neutral or recent_negative
                ):
                    continue
                counts = period.get("counts") or period
                try:
                    recent_positive = int(
                        counts.get("positive")
                        or counts.get("positiveFeedbackCount")
                        or recent_positive
                        or 0
                    )
                    recent_neutral = int(
                        counts.get("neutral")
                        or counts.get("neutralFeedbackCount")
                        or recent_neutral
                        or 0
                    )
                    recent_negative = int(
                        counts.get("negative")
                        or counts.get("negativeFeedbackCount")
                        or recent_negative
                        or 0
                    )
                except TypeError, ValueError:
                    continue

    seller_metrics = payload.get("sellerMetrics") or {}
    if score is None and seller_metrics.get("feedbackScore") is not None:
        score = _coerce_int(seller_metrics["feedbackScore"])
    if (
        positive_percent is None
        and seller_metrics.get("positiveFeedbackPercent") is not None
    ):
        positive_percent = _coerce_float(seller_metrics["positiveFeedbackPercent"])

    return {
        "score": score,
        "positive_percent": positive_percent,
        "recent_positive": recent_positive,
        "recent_neutral": recent_neutral,
        "recent_negative": recent_negative,
    }


def _feedback_item_id(item: dict[str, Any]) -> str | None:
    """Return a stable feedback entry id when present."""
    raw = (
        item.get("feedbackId")
        or item.get("feedbackEntryId")
        or item.get("feedback_id")
        or item.get("id")
    )
    if raw is None:
        return None
    text = str(raw).strip()
    return text or None


def parse_feedback_items(payload: dict[str, Any]) -> dict[str, Any]:
    """Parse feedback ids and comment-type counts without retaining PII."""
    items = (
        payload.get("feedbackEntries")
        or payload.get("feedbackItems")
        or payload.get("feedback")
        or []
    )
    counts = {"recent_positive": 0, "recent_neutral": 0, "recent_negative": 0}
    ids: list[str] = []
    negative_ids: list[str] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        comment_type = str(
            item.get("commentType")
            or item.get("feedbackType")
            or item.get("rating")
            or ""
        ).upper()
        feedback_id = _feedback_item_id(item)
        if feedback_id:
            ids.append(feedback_id)
        if comment_type in {"POSITIVE", "FEEDBACK_POSITIVE"}:
            counts["recent_positive"] += 1
        elif comment_type in {"NEUTRAL", "FEEDBACK_NEUTRAL"}:
            counts["recent_neutral"] += 1
        elif comment_type in {"NEGATIVE", "FEEDBACK_NEGATIVE"}:
            counts["recent_negative"] += 1
            if feedback_id:
                negative_ids.append(feedback_id)
    return {
        **counts,
        "ids": ids,
        "negative_ids": negative_ids,
    }


def parse_awaiting_feedback_count(payload: dict[str, Any]) -> int:
    """Return count of line items awaiting feedback."""
    items = (
        payload.get("itemsAwaitingFeedback")
        or payload.get("awaitingFeedbackItems")
        or payload.get("lineItems")
        or payload.get("items")
        or []
    )
    total = payload.get("total")
    if total is not None:
        try:
            return int(total)
        except TypeError, ValueError:
            pass
    return len(items)


def normalize_conversation(raw: dict[str, Any]) -> dict[str, Any]:
    """Normalize a conversation for diffs without message bodies or usernames."""
    conversation_id = str(raw.get("conversationId") or "")
    latest = raw.get("latestMessage") or {}
    subject = (
        raw.get("conversationTitle")
        or raw.get("subject")
        or latest.get("subject")
        or None
    )
    if isinstance(subject, str) and len(subject) > 120:
        subject = subject[:119] + "…"
    reference = raw.get("reference") or {}
    listing_id = (
        str(
            reference.get("referenceId")
            or raw.get("listingId")
            or raw.get("itemId")
            or ""
        )
        or None
    )
    status = str(raw.get("conversationStatus") or raw.get("status") or "").upper()
    unread = status == "UNREAD" or bool(raw.get("unreadMessageCount"))
    message_type = str(
        latest.get("messageType")
        or raw.get("conversationType")
        or raw.get("messageType")
        or ""
    ).upper()
    is_buyer_question = "QUESTION" in message_type or bool(raw.get("isBuyerQuestion"))
    timestamp = _parse_ebay_datetime(
        latest.get("creationDate")
        or raw.get("lastModifiedDate")
        or raw.get("creationDate")
    )
    waiting_on_seller = unread or bool(raw.get("awaitingSellerResponse"))
    return {
        "conversation_id": conversation_id,
        "item_id": listing_id,
        "listing_id": listing_id,
        "title": subject,
        "subject": subject,
        "unread": unread,
        "is_buyer_question": is_buyer_question,
        "waiting_on_seller": waiting_on_seller,
        "timestamp": timestamp,
    }


def summarize_messages(
    conversations: list[dict[str, Any]], *, now: datetime | None = None
) -> dict[str, Any]:
    """Aggregate conversation metadata into counts."""
    now = now or datetime.now(UTC)
    by_id = {
        convo["conversation_id"]: convo
        for convo in conversations
        if convo.get("conversation_id")
    }
    unread = sum(1 for c in by_id.values() if c.get("unread"))
    questions = sum(
        1
        for c in by_id.values()
        if c.get("is_buyer_question") and c.get("waiting_on_seller")
    )
    oldest_hours = None
    for convo in by_id.values():
        if not convo.get("waiting_on_seller"):
            continue
        stamp = convo.get("timestamp")
        if not isinstance(stamp, datetime):
            continue
        hours = max(0.0, (now - stamp).total_seconds() / 3600.0)
        if oldest_hours is None or hours > oldest_hours:
            oldest_hours = round(hours, 1)
    return {
        "unread_count": unread,
        "buyer_question_count": questions,
        "oldest_unanswered_hours": oldest_hours,
        "by_id": by_id,
    }


# Near-limit when remaining capacity is low, or when used/(used+remaining) ≥ 90%.
NEAR_LIMIT_QUANTITY_REMAINING = 10
NEAR_LIMIT_AMOUNT_REMAINING = 100.0
NEAR_LIMIT_USED_RATIO = 0.9


def _used_ratio_near_limit(used: float | None, remaining: float | None) -> bool:
    """Return True when used/(used+remaining) is at least NEAR_LIMIT_USED_RATIO."""
    if used is None or remaining is None:
        return False
    total = float(used) + float(remaining)
    if total <= 0:
        return False
    return (float(used) / total) >= NEAR_LIMIT_USED_RATIO


def parse_account_privileges(payload: dict[str, Any]) -> dict[str, Any]:
    """Parse Sell Account getPrivileges into a defensive summary.

    Documented shape uses ``sellingLimit`` with remaining ``amount`` /
    ``quantity``. Some responses may nest ``sellingLimits`` or include used
    counters; accept both without requiring a perfect field map.
    """
    selling_limit = payload.get("sellingLimit") or payload.get("sellingLimits") or {}
    if isinstance(selling_limit, list):
        selling_limit = selling_limit[0] if selling_limit else {}
    if not isinstance(selling_limit, dict):
        selling_limit = {}

    amount_remaining, amount_currency = _parse_money_amount(
        selling_limit.get("amount")
        or selling_limit.get("amountRemaining")
        or selling_limit.get("remainingAmount")
    )
    amount_used, used_currency = _parse_money_amount(
        selling_limit.get("amountUsed") or selling_limit.get("usedAmount")
    )
    if amount_currency is None:
        amount_currency = used_currency

    quantity_remaining = _coerce_int(
        selling_limit.get("quantity")
        or selling_limit.get("quantityRemaining")
        or selling_limit.get("remainingQuantity")
    )
    quantity_used = _coerce_int(
        selling_limit.get("quantityUsed") or selling_limit.get("usedQuantity")
    )

    registered = payload.get("sellerRegistrationCompleted")
    if registered is None:
        registered = payload.get("seller_registration_completed")
    if registered is not None:
        registered = bool(registered)

    has_capacity = (
        quantity_remaining is not None
        or amount_remaining is not None
        or quantity_used is not None
        or amount_used is not None
    )
    near_limit = None
    if has_capacity:
        near_limit = False
        if (
            quantity_remaining is not None
            and quantity_remaining <= NEAR_LIMIT_QUANTITY_REMAINING
        ):
            near_limit = True
        if (
            amount_remaining is not None
            and amount_remaining <= NEAR_LIMIT_AMOUNT_REMAINING
        ):
            near_limit = True
        if _used_ratio_near_limit(quantity_used, quantity_remaining):
            near_limit = True
        if _used_ratio_near_limit(amount_used, amount_remaining):
            near_limit = True

    return {
        "seller_registration_completed": registered,
        "amount_remaining": amount_remaining,
        "amount_used": amount_used,
        "amount_currency": amount_currency,
        "quantity_remaining": quantity_remaining,
        "quantity_used": quantity_used,
        "near_limit": near_limit,
    }


def parse_seller_funds_summary(payload: dict[str, Any]) -> dict[str, Any]:
    """Parse Sell Finances seller_funds_summary into available/pending/held totals."""
    available, currency = _parse_money_amount(
        payload.get("availableFunds") or payload.get("available_funds")
    )
    pending, pending_currency = _parse_money_amount(
        payload.get("processingFunds")
        or payload.get("pendingFunds")
        or payload.get("processing_funds")
    )
    held, held_currency = _parse_money_amount(
        payload.get("fundsOnHold") or payload.get("funds_on_hold")
    )
    total, total_currency = _parse_money_amount(
        payload.get("totalFunds") or payload.get("total_funds")
    )
    funds_currency = currency or pending_currency or held_currency or total_currency
    return {
        "available_funds": available,
        "pending_funds": pending,
        "held_funds": held,
        "total_funds": total,
        "funds_currency": funds_currency,
    }


def parse_last_payout(payload: dict[str, Any]) -> dict[str, Any]:
    """Parse the newest payout from a Sell Finances payout list response."""
    payouts = payload.get("payouts") or payload.get("payout") or []
    if isinstance(payouts, dict):
        payouts = [payouts]
    if not isinstance(payouts, list) or not payouts:
        return {
            "last_payout_amount": None,
            "last_payout_status": None,
            "last_payout_date": None,
        }
    raw = payouts[0] if isinstance(payouts[0], dict) else {}
    amount, _currency = _parse_money_amount(
        raw.get("amount") or raw.get("payoutAmount")
    )
    status = raw.get("payoutStatus") or raw.get("status")
    stamp = _parse_ebay_datetime(
        raw.get("payoutDate")
        or raw.get("lastAttemptedPayoutDate")
        or raw.get("creationDate")
    )
    return {
        "last_payout_amount": amount,
        "last_payout_status": str(status) if status else None,
        "last_payout_date": stamp.isoformat() if stamp else None,
    }


def parse_payout_status_page(
    payload: dict[str, Any], *, status_kind: str
) -> dict[str, Any]:
    """Parse a payout list filtered to one failure/returned status.

    ``status_kind`` is ``failed`` or ``returned``. Uses ``total`` when present,
    otherwise the page length.
    """
    payouts = payload.get("payouts") or payload.get("payout") or []
    if isinstance(payouts, dict):
        payouts = [payouts]
    if not isinstance(payouts, list):
        payouts = []

    total = _coerce_int(payload.get("total"))
    count = (
        total
        if total is not None
        else len([item for item in payouts if isinstance(item, dict)])
    )

    last_failed: datetime | None = None
    for raw in payouts:
        if not isinstance(raw, dict):
            continue
        stamp = _parse_ebay_datetime(
            raw.get("lastAttemptedPayoutDate")
            or raw.get("payoutDate")
            or raw.get("creationDate")
        )
        if stamp is not None and (last_failed is None or stamp > last_failed):
            last_failed = stamp

    if status_kind == "returned":
        return {
            "failed_payout_count": 0,
            "returned_payout_count": count,
            "last_failed_payout_date": last_failed.isoformat() if last_failed else None,
        }
    return {
        "failed_payout_count": count,
        "returned_payout_count": 0,
        "last_failed_payout_date": last_failed.isoformat() if last_failed else None,
    }


def merge_failed_payout_stats(*parts: dict[str, Any]) -> dict[str, Any]:
    """Merge per-status failed/returned payout parses into one summary."""
    failed = 0
    returned = 0
    last_failed: datetime | None = None
    saw_any = False
    for part in parts:
        if not part:
            continue
        saw_any = True
        failed += int(part.get("failed_payout_count") or 0)
        returned += int(part.get("returned_payout_count") or 0)
        stamp = _parse_ebay_datetime(part.get("last_failed_payout_date"))
        if stamp is not None and (last_failed is None or stamp > last_failed):
            last_failed = stamp
    if not saw_any:
        return {
            "failed_payout_count": None,
            "returned_payout_count": None,
            "last_failed_payout_date": None,
        }
    return {
        "failed_payout_count": failed,
        "returned_payout_count": returned,
        "last_failed_payout_date": last_failed.isoformat() if last_failed else None,
    }


def parse_transaction_summary(payload: dict[str, Any]) -> dict[str, Any]:
    """Map Finances transaction_summary into fees / refunds / net amounts."""
    fees, fee_currency = _parse_money_amount(
        payload.get("nonSaleChargeAmount") or payload.get("non_sale_charge_amount")
    )
    refunds, refund_currency = _parse_money_amount(
        payload.get("refundAmount") or payload.get("refund_amount")
    )
    credits, credit_currency = _parse_money_amount(
        payload.get("creditAmount") or payload.get("credit_amount")
    )
    currency = fee_currency or refund_currency or credit_currency
    net: float | None = None
    if credits is not None or refunds is not None or fees is not None:
        net = (credits or 0.0) - (refunds or 0.0) - (fees or 0.0)
    return {
        "fees": fees,
        "refunds": refunds,
        "net": net,
        "currency": currency,
    }


def parse_payout_summary(payload: dict[str, Any]) -> dict[str, Any]:
    """Map Finances payout_summary into a total payout amount."""
    amount, currency = _parse_money_amount(payload.get("amount"))
    return {
        "payout_total": amount,
        "payout_count": _coerce_int(
            payload.get("payoutCount") or payload.get("payout_count")
        ),
        "currency": currency,
    }


def finances_date_range_filter(field: str, start: datetime, end: datetime) -> str:
    """Build a Finances OpenAPI date-range filter value."""
    start_s = start.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    end_s = end.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    return f"{field}:[{start_s}..{end_s}]"


def utc_day_bounds(now: datetime | None = None) -> tuple[datetime, datetime]:
    """Return UTC start/end for the calendar day containing ``now``."""
    stamp = (now or datetime.now(UTC)).astimezone(UTC)
    start = stamp.replace(hour=0, minute=0, second=0, microsecond=0)
    end = start + timedelta(days=1) - timedelta(milliseconds=1)
    return start, end


def utc_month_bounds(now: datetime | None = None) -> tuple[datetime, datetime]:
    """Return UTC start/end for the calendar month containing ``now``."""
    stamp = (now or datetime.now(UTC)).astimezone(UTC)
    start = stamp.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if start.month == 12:
        next_month = start.replace(year=start.year + 1, month=1)
    else:
        next_month = start.replace(month=start.month + 1)
    end = next_month - timedelta(milliseconds=1)
    return start, end


def utc_rolling_days_bounds(
    days: int, now: datetime | None = None
) -> tuple[datetime, datetime]:
    """Return UTC start/end for a rolling window ending at ``now``."""
    end = (now or datetime.now(UTC)).astimezone(UTC)
    start = end - timedelta(days=days)
    return start, end
