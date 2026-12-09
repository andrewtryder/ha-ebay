"""Normalizers and classifiers for modern eBay GraphQL and REST payloads."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from .xml import _to_float, _to_int, format_seconds, parse_ebay_time, seconds_until

_LISTING_FORMAT_TO_TRADING = {
    "FIXED_PRICE": "FixedPriceItem",
    "AUCTION": "Chinese",
    "CLASSIFIED_AD": "AdType",
}

_ACTIVE_OFFER_STATUSES = frozenset({"PENDING", "COUNTERED"})
_TERMINAL_OFFER_STATUSES = frozenset(
    {
        "ACCEPTED",
        "ADMIN_ENDED",
        "AUTO_ACCEPTED",
        "AUTO_DECLINED",
        "CANCELED",
        "DECLINED",
        "EXPIRED",
        "PAYMENT_PENDING",
        "RETRACTED",
        "SELLER_ACCEPTED",
    }
)

_PAID_ORDER_STATES = frozenset({"OrderConfirmed", "OrderPlaced"})
_CANCELLED_ORDER_STATES = frozenset({"OrderCancelled", "OrderAbandoned"})
_ACTIVE_COMMITMENT_STATES = frozenset(
    {"ItemCommitmentActive", "ItemCommitmentCompleted", "ItemCommitmentLocked"}
)
_CANCELLED_COMMITMENT_STATES = frozenset(
    {"ItemCommitmentCancelled", "ItemCommitmentAbandoned"}
)
_SOLD_END_REASONS = frozenset({"END_AUCTION_AND_SELL", "SOLD_VEHICLE"})


def extract_listing_id(item_id: Any, rest_ref: Any = None) -> str | None:
    """Extract a canonical decimal eBay listing ID from GraphQL ID or REST reference.

    Supports plain numeric listing IDs (``"1234567890"``) and REST v1 item
    references (``"v1|1234567890|0"`` or ``"v1|1234567890|9876"``).
    """
    for candidate in (rest_ref, item_id):
        if not isinstance(candidate, str):
            continue
        text = candidate.strip()
        if not text:
            continue
        if text.startswith("v1|"):
            parts = text.split("|")
            if len(parts) >= 2 and parts[1].isdecimal():
                return parts[1]
        if text.isdecimal():
            return text
    return None


def rest_item_id_for_listing(
    listing_id: str, rest_ref: str | None = None
) -> str | None:
    """Return a REST Browse item_id (`v1|<listingId>|<variationId>`)."""
    if isinstance(rest_ref, str) and rest_ref.strip().startswith("v1|"):
        return rest_ref.strip()
    if isinstance(listing_id, str) and listing_id.isdecimal():
        return f"v1|{listing_id}|0"
    return None


def extract_money(converted_amount: Any) -> tuple[float | None, str | None]:
    """Extract ``(value, currency)`` from a GraphQL ConvertedAmount dict."""
    if not isinstance(converted_amount, dict):
        return None, None
    for branch_key in ("original", "converted"):
        branch = converted_amount.get(branch_key)
        if not isinstance(branch, dict):
            continue
        value = _to_float(branch.get("value"))
        raw_currency = branch.get("currency")
        currency = (
            str(raw_currency).strip().upper()
            if isinstance(raw_currency, str) and raw_currency.strip()
            else None
        )
        if value is not None:
            return value, currency
    return None, None


def _listing_url(listing_id: str | None) -> str | None:
    if not listing_id:
        return None
    return f"https://www.ebay.com/itm/{listing_id}"


def _listing_image(seller_product: dict[str, Any] | None) -> str | None:
    if not isinstance(seller_product, dict):
        return None
    images = seller_product.get("images")
    if not isinstance(images, list) or not images:
        return None
    ordered = sorted(
        (img for img in images if isinstance(img, dict)),
        key=lambda img: (
            _to_int(img.get("order")) if _to_int(img.get("order")) is not None else 999
        ),
    )
    for img in ordered:
        for key in ("ebayImageUrl", "externalImageUrl"):
            url = img.get(key)
            if isinstance(url, str) and url.strip():
                return url.strip()
    return None


def _map_listing_format(raw_format: Any) -> str | None:
    if not isinstance(raw_format, str):
        return None
    text = raw_format.strip().upper()
    if not text:
        return None
    return _LISTING_FORMAT_TO_TRADING.get(text, raw_format.strip())


def _seconds_left(end_time: datetime | None, now: datetime | None) -> int | None:
    if end_time is None:
        return None
    if now is None:
        return seconds_until(end_time)
    ref = (
        now.astimezone(timezone.utc) if now.tzinfo else now.replace(tzinfo=timezone.utc)
    )
    return max(0, int((end_time - ref).total_seconds()))


def _item_price_from_graphql(item: dict[str, Any]) -> tuple[float | None, str | None]:
    """Extract current price and currency from a GraphQL Item node."""
    auction = item.get("auctionDataSummary")
    if isinstance(auction, dict):
        leading = auction.get("leadingBid")
        if isinstance(leading, dict):
            price, currency = extract_money(leading.get("bidAmount"))
            if price is not None:
                return price, currency

    terms = item.get("itemTerms")
    pricing = terms.get("pricingTerms") if isinstance(terms, dict) else None
    if isinstance(pricing, dict):
        price, currency = extract_money(pricing.get("fixedPrice"))
        if price is not None:
            return price, currency
        auction_price = pricing.get("auctionPrice")
        if isinstance(auction_price, dict):
            price, currency = extract_money(auction_price.get("startingBidPrice"))
            if price is not None:
                return price, currency
    return None, None


def _item_bid_count(item: dict[str, Any]) -> int | None:
    auction = item.get("auctionDataSummary")
    if not isinstance(auction, dict):
        return None
    stats = auction.get("bidStatistics")
    if not isinstance(stats, dict):
        return None
    return _to_int(stats.get("userSubmittedBidCount"))


def _browse_price(
    browse_detail: dict[str, Any] | None,
) -> tuple[float | None, str | None]:
    if not isinstance(browse_detail, dict):
        return None, None
    for key in ("currentBidPrice", "price"):
        node = browse_detail.get(key)
        if isinstance(node, dict):
            val = _to_float(node.get("value"))
            curr = node.get("currency")
            if val is not None:
                return (
                    val,
                    str(curr).strip().upper()
                    if isinstance(curr, str) and curr.strip()
                    else None,
                )
    return None, None


def _browse_listing_type(browse_detail: dict[str, Any] | None) -> str | None:
    if not isinstance(browse_detail, dict):
        return None
    opts = browse_detail.get("buyingOptions")
    if not isinstance(opts, list):
        return None
    upper = {str(o).upper() for o in opts if isinstance(o, str)}
    if "AUCTION" in upper:
        return "Chinese"
    if "FIXED_PRICE" in upper:
        return "FixedPriceItem"
    if "CLASSIFIED_AD" in upper:
        return "AdType"
    return None


def _browse_image(browse_detail: dict[str, Any] | None) -> str | None:
    if not isinstance(browse_detail, dict):
        return None
    img = browse_detail.get("image")
    if isinstance(img, dict):
        url = img.get("imageUrl")
        if isinstance(url, str) and url.strip():
            return url.strip()
    return None


def normalize_modern_selling_listing(
    listing: dict[str, Any],
    *,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Normalize a GraphQL ``ListingV2`` payload to the coordinator selling schema."""
    if not isinstance(listing, dict):
        return None
    listing_id = extract_listing_id(listing.get("listingId"))
    if not listing_id:
        return None

    seller_product = listing.get("sellerProduct")
    raw_title = None
    if isinstance(seller_product, dict):
        raw_title = seller_product.get("title") or seller_product.get(
            "ebayGeneratedTitle"
        )
    title = (
        str(raw_title).strip()
        if isinstance(raw_title, str) and raw_title.strip()
        else None
    )

    terms = listing.get("listingTerms")
    if not isinstance(terms, dict):
        terms = {}
    lifecycle = terms.get("lifecycleTerms")
    if not isinstance(lifecycle, dict):
        lifecycle = {}

    end_time = parse_ebay_time(
        lifecycle.get("actualEndAt") or lifecycle.get("scheduledEndAt")
    )
    seconds_left = _seconds_left(end_time, now)

    raw_items = listing.get("items")
    items = (
        [it for it in raw_items if isinstance(it, dict)]
        if isinstance(raw_items, list)
        else []
    )

    price: float | None = None
    currency: str | None = None
    bid_count: int | None = None
    qty_avail_parts: list[int] = []
    qty_sold_parts: list[int] = []

    for item in items:
        if price is None:
            price, currency = _item_price_from_graphql(item)
        item_bids = _item_bid_count(item)
        if item_bids is not None:
            bid_count = (bid_count or 0) + item_bids
        item_terms = item.get("itemTerms")
        avail = item_terms.get("availability") if isinstance(item_terms, dict) else None
        if isinstance(avail, dict):
            qa = _to_int(avail.get("quantityAvailable"))
            qs = _to_int(avail.get("quantitySold"))
            if qa is not None:
                qty_avail_parts.append(qa)
            if qs is not None:
                qty_sold_parts.append(qs)
        if end_time is None:
            auction = item.get("auctionDataSummary")
            if isinstance(auction, dict):
                end_time = parse_ebay_time(
                    auction.get("biddingEndedAt") or auction.get("endAtOrAfter")
                )
                seconds_left = _seconds_left(end_time, now)

    quantity_available = (
        sum(qty_avail_parts)
        if qty_avail_parts
        else _to_int(terms.get("totalQuantityAvailable"))
    )
    quantity_sold = sum(qty_sold_parts) if qty_sold_parts else None
    if quantity_available is not None and quantity_sold is not None:
        quantity: int | None = quantity_available + quantity_sold
    else:
        quantity = quantity_available

    unanswered = listing.get("unansweredQuestions")
    questions = (
        _to_int(unanswered.get("count")) if isinstance(unanswered, dict) else None
    )

    return {
        "kind": "selling",
        "item_id": listing_id,
        "title": title,
        "listing_type": _map_listing_format(terms.get("listingFormat")),
        "end_time": end_time,
        "seconds_left": seconds_left,
        "time_left": format_seconds(seconds_left),
        "current_price": price,
        "currency": currency,
        "bid_count": bid_count,
        # ListingV2 schema does not expose watchCount or lifetime hitCount;
        # represent unavailable telemetry honestly as None (never 0).
        "watchers": None,
        "views": None,
        "analytics_views_30d": None,
        "offers": None,
        "questions": questions,
        "quantity": quantity,
        "quantity_available": quantity_available,
        "quantity_sold": quantity_sold,
        "max_bid": None,
        "winning": None,
        "url": _listing_url(listing_id),
        "image": _listing_image(seller_product),
    }


def normalize_modern_watched_item(
    entry: dict[str, Any],
    *,
    browse_detail: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Normalize a GraphQL ``WatchedItem`` (+ optional Browse detail) to ``watched``."""
    if not isinstance(entry, dict):
        return None
    item = entry.get("item")
    if not isinstance(item, dict):
        return None
    item_id = extract_listing_id(item.get("itemId"), item.get("itemIdRestReference"))
    if not item_id:
        return None

    price, currency = _item_price_from_graphql(item)
    if price is None:
        price, currency = _browse_price(browse_detail)
    if price is None:
        price, currency = extract_money(entry.get("startedWatchingPrice"))

    auction = item.get("auctionDataSummary")
    end_time = (
        parse_ebay_time(auction.get("biddingEndedAt") or auction.get("endAtOrAfter"))
        if isinstance(auction, dict)
        else None
    )
    if end_time is None and isinstance(browse_detail, dict):
        end_time = parse_ebay_time(browse_detail.get("itemEndDate"))
    seconds_left = _seconds_left(end_time, now)

    bid_count = _item_bid_count(item)
    if bid_count is None and isinstance(browse_detail, dict):
        bid_count = _to_int(browse_detail.get("bidCount"))

    listing_type = _browse_listing_type(browse_detail)
    if listing_type is None:
        if isinstance(auction, dict):
            listing_type = "Chinese"
        elif isinstance(item.get("itemTerms"), dict):
            pricing = item["itemTerms"].get("pricingTerms")
            if isinstance(pricing, dict) and pricing.get("fixedPrice") is not None:
                listing_type = "FixedPriceItem"

    raw_title = browse_detail.get("title") if isinstance(browse_detail, dict) else None
    title = (
        str(raw_title).strip()
        if isinstance(raw_title, str) and raw_title.strip()
        else None
    )
    raw_url = (
        browse_detail.get("itemWebUrl") if isinstance(browse_detail, dict) else None
    )
    url = (
        str(raw_url).strip()
        if isinstance(raw_url, str) and raw_url.strip()
        else _listing_url(item_id)
    )

    return {
        "kind": "watched",
        "item_id": item_id,
        "title": title,
        "listing_type": listing_type,
        "end_time": end_time,
        "seconds_left": seconds_left,
        "time_left": format_seconds(seconds_left),
        "current_price": price,
        "currency": currency,
        "bid_count": bid_count,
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
        "url": url,
        "image": _browse_image(browse_detail),
    }


def normalize_modern_bidding_item(
    item: dict[str, Any],
    *,
    browse_detail: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """Normalize a GraphQL ``Item`` from ``userBiddingActivity`` to ``bidding``.

    Only active auctions (where ``biddingEndedAt`` is absent and ``endAtOrAfter``
    has not elapsed) are returned; historical/ended items are excluded so sensor
    counts and automations match ``GetMyeBayBuying.BidList``.
    """
    if not isinstance(item, dict):
        return None
    item_id = extract_listing_id(item.get("itemId"), item.get("itemIdRestReference"))
    if not item_id:
        return None

    auction = item.get("auctionDataSummary")
    if not isinstance(auction, dict):
        return None

    if auction.get("biddingEndedAt") is not None:
        bidding_ended = parse_ebay_time(auction.get("biddingEndedAt"))
        ref = (
            now.astimezone(timezone.utc)
            if now and now.tzinfo
            else (
                now.replace(tzinfo=timezone.utc) if now else datetime.now(timezone.utc)
            )
        )
        if bidding_ended is not None and bidding_ended <= ref:
            return None

    end_time = parse_ebay_time(auction.get("endAtOrAfter"))
    if end_time is None and isinstance(browse_detail, dict):
        end_time = parse_ebay_time(browse_detail.get("itemEndDate"))
    seconds_left = _seconds_left(end_time, now)
    if end_time is not None and seconds_left == 0:
        return None

    price, currency = _item_price_from_graphql(item)
    if price is None:
        price, currency = _browse_price(browse_detail)

    details = auction.get("bidderAuctionDetails")
    max_bid: float | None = None
    winning: bool | None = None
    if isinstance(details, dict):
        max_bid, max_curr = extract_money(details.get("maxBid"))
        if currency is None:
            currency = max_curr
        raw_status = details.get("userBiddingStatus")
        if isinstance(raw_status, str):
            status_upper = raw_status.strip().upper()
            if status_upper == "WINNING":
                winning = True
            elif status_upper == "OUTBID":
                winning = False

    bid_count = _item_bid_count(item)
    if bid_count is None and isinstance(browse_detail, dict):
        bid_count = _to_int(browse_detail.get("bidCount"))

    raw_title = browse_detail.get("title") if isinstance(browse_detail, dict) else None
    title = (
        str(raw_title).strip()
        if isinstance(raw_title, str) and raw_title.strip()
        else None
    )
    raw_url = (
        browse_detail.get("itemWebUrl") if isinstance(browse_detail, dict) else None
    )
    url = (
        str(raw_url).strip()
        if isinstance(raw_url, str) and raw_url.strip()
        else _listing_url(item_id)
    )

    return {
        "kind": "bidding",
        "item_id": item_id,
        "title": title,
        "listing_type": _browse_listing_type(browse_detail) or "Chinese",
        "end_time": end_time,
        "seconds_left": seconds_left,
        "time_left": format_seconds(seconds_left),
        "current_price": price,
        "currency": currency,
        "bid_count": bid_count,
        "watchers": None,
        "views": None,
        "analytics_views_30d": None,
        "offers": None,
        "questions": None,
        "quantity": None,
        "quantity_available": None,
        "quantity_sold": None,
        "max_bid": max_bid,
        "winning": winning,
        "url": url,
        "image": _browse_image(browse_detail),
    }


def parse_seller_negotiation_active_offers(
    item_negotiations: list[dict[str, Any]],
    *,
    seen_negotiation_ids: set[str] | None = None,
    now: datetime | None = None,
) -> dict[str, int]:
    """Count active buyer-initiated offers per listing ID from ``sellerNegotiationHistory``.

    Deduplicates negotiation threads by ``negotiationId`` across pages and excludes
    expired, accepted, declined, retracted, or canceled negotiations.
    """
    ref_now = (
        now.astimezone(timezone.utc)
        if now and now.tzinfo
        else (now.replace(tzinfo=timezone.utc) if now else datetime.now(timezone.utc))
    )
    seen = seen_negotiation_ids if seen_negotiation_ids is not None else set()
    counts: dict[str, int] = {}
    for entry in item_negotiations:
        if not isinstance(entry, dict):
            continue
        item = entry.get("item")
        if not isinstance(item, dict):
            continue
        listing_id = extract_listing_id(
            item.get("itemId"), item.get("itemIdRestReference")
        )
        if not listing_id:
            continue
        negotiations = entry.get("negotiations")
        if not isinstance(negotiations, list):
            continue
        active_for_entry = 0
        for neg in negotiations:
            if not isinstance(neg, dict):
                continue
            neg_id = neg.get("negotiationId")
            if isinstance(neg_id, str) and neg_id.strip():
                if neg_id.strip() in seen:
                    continue
                seen.add(neg_id.strip())
            latest = neg.get("latestOffer")
            if not isinstance(latest, dict):
                continue
            status = str(latest.get("status") or "").strip().upper()
            if (
                status in _TERMINAL_OFFER_STATUSES
                or status not in _ACTIVE_OFFER_STATUSES
            ):
                continue
            expires_at = parse_ebay_time(latest.get("expiresAt"))
            if expires_at is not None and expires_at <= ref_now:
                continue
            active_for_entry += 1
        if active_for_entry:
            counts[listing_id] = counts.get(listing_id, 0) + active_for_entry
    return counts


def classify_modern_sold_unsold(
    ended_listings: dict[str, dict[str, Any]],
    *,
    graphql_orders: list[dict[str, Any]] | None = None,
    rest_orders: dict[str, dict[str, Any]] | None = None,
    commitments: list[dict[str, Any]] | None = None,
) -> tuple[dict[str, str], int, int]:
    """Classify ended listings into ``sold`` vs ``unsold`` using explicit order/commitment evidence.

    Never infers a sale from disappearance alone. Cancelled orders and cancelled
    commitments are excluded from sold evidence.
    """
    sold_evidence: set[str] = set()
    cancelled_only: set[str] = set()

    # 1. Paid orders from GraphQL Order API
    for order in graphql_orders or ():
        if not isinstance(order, dict):
            continue
        state_obj = order.get("orderState")
        state_name = (
            state_obj.get("__typename")
            if isinstance(state_obj, dict)
            else str(state_obj or "")
        )
        line_items = order.get("orderLineItems") or []
        for li in line_items:
            if not isinstance(li, dict):
                continue
            source = li.get("lineItem")
            if not isinstance(source, dict):
                continue
            item = source.get("item")
            listing_id = (
                extract_listing_id(item.get("itemId"), item.get("itemIdRestReference"))
                if isinstance(item, dict)
                else None
            )
            if not listing_id:
                continue
            if state_name in _CANCELLED_ORDER_STATES:
                cancelled_only.add(listing_id)
            elif state_name in _PAID_ORDER_STATES or not state_name:
                sold_evidence.add(listing_id)

    # 2. Paid/open orders from REST Fulfillment API
    for order in (rest_orders or {}).values():
        if not isinstance(order, dict):
            continue
        cancel_status = str(order.get("cancel_status") or "").upper()
        for lid in order.get("listing_ids") or ():
            listing_id = extract_listing_id(str(lid))
            if not listing_id:
                continue
            if cancel_status in {"CANCELED", "CANCELLED"}:
                cancelled_only.add(listing_id)
            else:
                sold_evidence.add(listing_id)

    # 3. Unpaid commitments from GraphQL Item Commitment API
    for comm in commitments or ():
        if not isinstance(comm, dict):
            continue
        state_obj = comm.get("state")
        state_name = (
            state_obj.get("__typename")
            if isinstance(state_obj, dict)
            else str(state_obj or "")
        )
        line_item = comm.get("lineItem")
        item = line_item.get("item") if isinstance(line_item, dict) else None
        listing_id = (
            extract_listing_id(item.get("itemId"), item.get("itemIdRestReference"))
            if isinstance(item, dict)
            else None
        )
        if not listing_id:
            continue
        if state_name in _CANCELLED_COMMITMENT_STATES:
            cancelled_only.add(listing_id)
        elif state_name in _ACTIVE_COMMITMENT_STATES:
            sold_evidence.add(listing_id)

    classified: dict[str, str] = {}
    for listing_id, info in ended_listings.items():
        qty_sold = _to_int(info.get("quantity_sold")) or 0
        end_reason = str(info.get("end_listing_reason") or "").strip().upper()
        if listing_id in sold_evidence:
            classified[listing_id] = "sold"
        elif qty_sold > 0 or end_reason in _SOLD_END_REASONS:
            classified[listing_id] = "sold"
        else:
            classified[listing_id] = "unsold"

    # Also include recently sold IDs from orders/commitments even if listing aged out
    # of ended_listings search window (mirrors GetMyeBaySelling SoldList).
    for listing_id in sold_evidence:
        classified.setdefault(listing_id, "sold")
    for listing_id in cancelled_only:
        if listing_id not in sold_evidence and listing_id in ended_listings:
            classified.setdefault(listing_id, "unsold")

    sold_count = sum(1 for status in classified.values() if status == "sold")
    unsold_count = sum(1 for status in classified.values() if status == "unsold")
    return classified, sold_count, unsold_count
