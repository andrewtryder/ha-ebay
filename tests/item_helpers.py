"""Shared normalized item builders for integration regression tests."""

from datetime import datetime, timedelta, UTC
from typing import Any


def sample_item(
    kind: str, item_id: str, hours: int = 4, price: float = 25.0, **overrides: Any
) -> dict[str, Any]:
    end_time = datetime.now(UTC) + timedelta(hours=hours)
    base: dict[str, Any] = {
        "kind": kind,
        "item_id": item_id,
        "title": f"Item {item_id}",
        "listing_type": "FixedPriceItem",
        "end_time": end_time,
        "seconds_left": hours * 3600,
        "time_left": f"{hours}h 0m",
        "current_price": price,
        "currency": "USD",
        "bid_count": 0,
        "watchers": None,
        "views": None,
        "analytics_views_30d": None,
        "offers": None,
        "questions": None,
        "quantity": 1,
        "quantity_available": 1,
        "quantity_sold": 0,
        "max_bid": None,
        "winning": None,
        "url": f"https://www.ebay.com/itm/{item_id}",
        "image": None,
    }
    base.update(overrides)
    return base
