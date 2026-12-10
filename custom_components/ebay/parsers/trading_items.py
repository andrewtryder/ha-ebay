"""Parse Trading API item containers and views maps."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import xml.etree.ElementTree as ET
from typing import Any

from ..const import NS
from .xml import (
    _first_text,
    _money,
    _text,
    _to_bool,
    _to_int,
    format_seconds,
    parse_ebay_duration,
    parse_ebay_time,
    seconds_until,
)


def _base_item(
    item: ET.Element,
    kind: str,
    *,
    reference_time: datetime | None = None,
) -> dict[str, Any]:
    end_time_text = _first_text(item, ["e:ListingDetails/e:EndTime", "e:EndTime"])
    end_time = parse_ebay_time(end_time_text)
    end_time_estimated = False
    if end_time is not None:
        seconds_left = seconds_until(end_time)
    else:
        delta = parse_ebay_duration(_text(item, "e:TimeLeft"))
        if delta is not None:
            if delta == timedelta(0):
                end_time = None
                seconds_left = 0
            else:
                base = (
                    parse_ebay_time(reference_time)
                    if reference_time is not None
                    else None
                ) or datetime.now(UTC)
                base = (base + timedelta(microseconds=500_000)).replace(microsecond=0)
                end_time = base + delta
                seconds_left = int(delta.total_seconds())
                end_time_estimated = True
        else:
            seconds_left = None
    price, currency = _money(item, "e:SellingStatus/e:CurrentPrice")
    if price is None:
        price, currency = _money(item, "e:StartPrice")

    return {
        "kind": kind,
        "item_id": _text(item, "e:ItemID"),
        "title": _text(item, "e:Title"),
        "listing_type": _text(item, "e:ListingType"),
        "end_time": end_time,
        "end_time_estimated": end_time_estimated,
        "seconds_left": seconds_left,
        "time_left": format_seconds(seconds_left),
        "current_price": price,
        "currency": currency,
        "bid_count": _to_int(_text(item, "e:SellingStatus/e:BidCount")),
        "watchers": None,
        "views": None,
        "analytics_views_30d": None,
        "offers": None,
        "questions": None,
        "quantity": None,
        "quantity_available": None,
        "quantity_sold": None,
        "max_bid": None,
        "winning": None,
        "url": _first_text(
            item,
            [
                "e:ListingDetails/e:ViewItemURL",
                "e:ListingDetails/e:ViewItemURLForNaturalSearch",
                "e:ViewItemURL",
            ],
        ),
        "image": _first_text(item, ["e:PictureDetails/e:GalleryURL", "e:GalleryURL"]),
    }


def parse_buying_item(
    item: ET.Element,
    kind: str,
    *,
    reference_time: datetime | None = None,
) -> dict[str, Any]:
    """Parse a WatchList or BidList item."""
    data = _base_item(item, kind, reference_time=reference_time)
    if kind == "bidding":
        max_bid, _ = _money(item, "e:BiddingDetails/e:MaxBid")
        data["max_bid"] = max_bid
        data["winning"] = _to_bool(_text(item, "e:BiddingDetails/e:Winning"))
    return data


def parse_selling_item(
    item: ET.Element,
    *,
    reference_time: datetime | None = None,
) -> dict[str, Any]:
    """Parse an active selling item."""
    data = _base_item(item, "selling", reference_time=reference_time)
    quantity = _to_int(_text(item, "e:Quantity"))
    quantity_available = _to_int(_text(item, "e:QuantityAvailable"))
    quantity_sold = _to_int(_text(item, "e:SellingStatus/e:QuantitySold"))
    if (
        quantity_sold is None
        and quantity is not None
        and quantity_available is not None
        and quantity >= quantity_available >= 0
    ):
        quantity_sold = quantity - quantity_available
    data.update(
        {
            "quantity": quantity,
            "quantity_available": quantity_available,
            "quantity_sold": quantity_sold,
            "views": _to_int(_text(item, "e:HitCount")),
            "watchers": _to_int(_text(item, "e:WatchCount")),
            "questions": _to_int(_text(item, "e:QuestionCount")),
            "offers": _to_int(_text(item, "e:BestOfferDetails/e:BestOfferCount")),
        }
    )
    return data


def parse_container(
    root: ET.Element,
    container_name: str,
    kind: str,
    *,
    reference_time: datetime | None = None,
) -> list[dict[str, Any]]:
    """Parse a buying response container."""
    container = root.find(f"e:{container_name}", namespaces=NS)
    if container is None:
        return []
    ref = (
        reference_time
        if reference_time is not None
        else parse_ebay_time(_text(root, "e:Timestamp"))
    )
    return [
        parse_buying_item(item, kind, reference_time=ref)
        for item in container.findall("e:ItemArray/e:Item", namespaces=NS)
        if _text(item, "e:ItemID")
    ]


def parse_selling_container(
    root: ET.Element,
    *,
    reference_time: datetime | None = None,
) -> list[dict[str, Any]]:
    """Parse the active selling response container."""
    container = root.find("e:ActiveList", namespaces=NS)
    if container is None:
        return []
    ref = (
        reference_time
        if reference_time is not None
        else parse_ebay_time(_text(root, "e:Timestamp"))
    )
    return [
        parse_selling_item(item, reference_time=ref)
        for item in container.findall("e:ItemArray/e:Item", namespaces=NS)
        if _text(item, "e:ItemID")
    ]


def stabilize_estimated_end_times(
    current_items: dict[str, dict[str, Any]],
    previous_items: dict[str, dict[str, Any]] | None,
    *,
    tolerance_seconds: float = 5.0,
) -> None:
    """Preserve prior TimeLeft-derived end_time across minor poll-to-poll clock jitter."""
    if not previous_items:
        return
    for item_id, item in current_items.items():
        if not item.get("end_time_estimated"):
            continue
        end_time = item.get("end_time")
        if not isinstance(end_time, datetime):
            continue
        prev_item = previous_items.get(item_id)
        if not isinstance(prev_item, dict):
            continue
        prev_end_time = prev_item.get("end_time")
        if not isinstance(prev_end_time, datetime):
            continue
        end_utc = (
            end_time.astimezone(UTC)
            if end_time.tzinfo
            else end_time.replace(tzinfo=UTC)
        )
        prev_utc = (
            prev_end_time.astimezone(UTC)
            if prev_end_time.tzinfo
            else prev_end_time.replace(tzinfo=UTC)
        )
        if abs((end_utc - prev_utc).total_seconds()) <= tolerance_seconds:
            item["end_time"] = prev_end_time


def seller_list_views_by_item_id(root: ET.Element) -> dict[str, int]:
    """Parse GetSellerList hit counts."""
    views: dict[str, int] = {}
    for item in root.findall("e:ItemArray/e:Item", namespaces=NS):
        item_id = _text(item, "e:ItemID")
        hit_count = _to_int(_text(item, "e:HitCount"))
        if item_id and hit_count is not None:
            views[item_id] = hit_count
    return views


def analytics_views_by_item_id(payload: dict[str, Any]) -> dict[str, int]:
    """Parse Sell Analytics traffic report views."""
    views: dict[str, int] = {}
    for record in payload.get("records", []):
        dimension_values = record.get("dimensionValues") or []
        metric_values = record.get("metricValues") or []
        if not dimension_values or not metric_values:
            continue
        item_id = str(dimension_values[0].get("value") or "")
        value = _to_int(metric_values[0].get("value"))
        applicable = metric_values[0].get("applicable", True)
        if item_id and applicable and value is not None:
            views[item_id] = value
    return views


def active_offers_by_item_id(root: ET.Element) -> dict[str, int]:
    """Parse active best offers by item id."""
    offers: dict[str, int] = {}
    for item_offers in root.findall(
        "e:ItemBestOffersArray/e:ItemBestOffers", namespaces=NS
    ):
        role = _text(item_offers, "e:Role")
        if role and role != "Seller":
            continue
        item_id = _text(item_offers, "e:Item/e:ItemID")
        if not item_id:
            continue
        count = 0
        for offer in item_offers.findall("e:BestOfferArray/e:BestOffer", namespaces=NS):
            status = _text(offer, "e:Status")
            if status in {None, "Active", "Countered", "Pending"}:
                count += 1
        offers[item_id] = offers.get(item_id, 0) + count
    return offers


def pagination_total_pages(root: ET.Element) -> int:
    """Parse Trading API PaginationResult total pages."""
    total_pages = _to_int(_text(root, "e:PaginationResult/e:TotalNumberOfPages"))
    return max(1, total_pages or 1)
