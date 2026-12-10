"""Domain REST API client mixin (Analytics, Fulfillment, Standards, Feedback, Messages, Account, Finances)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, UTC
import logging
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import aiohttp

from ..marketplace import capability_supported
from ..models import ApiFailure
from ..parsers.trading_builders import GET_USER_CALL_NAME, build_get_user_xml
from ..parsers.trading_items import analytics_views_by_item_id
from ..parsers.xml import (
    _safe_exception_context,
    _text,
    chunk_item_ids,
)
from ..seller_ops import (
    CONVERSATIONS_MAX_PAGES,
    CONVERSATIONS_PAGE_LIMIT,
    DISPUTES_MAX_PAGES,
    DISPUTES_PAGE_LIMIT,
    FEEDBACK_ITEMS_MAX_PAGES,
    FEEDBACK_ITEMS_PAGE_LIMIT,
    FEEDBACK_RECENT_IDS_MAX,
    ORDERS_LOOKBACK_DAYS,
    ORDERS_MAX_PAGES,
    ORDERS_PAGE_LIMIT,
    empty_seller_ops,
    encode_creation_date_filter,
    encode_fulfillment_status_filter,
    finances_date_range_filter,
    marketplace_id_for_site,
    merge_failed_payout_stats,
    normalize_conversation,
    normalize_dispute,
    normalize_order,
    order_page_records,
    parse_account_privileges,
    parse_awaiting_feedback_count,
    parse_customer_service_metric,
    parse_feedback_items,
    parse_feedback_summary,
    parse_last_payout,
    parse_payout_status_page,
    parse_payout_summary,
    parse_seller_funds_summary,
    parse_seller_standards_profiles,
    parse_transaction_summary,
    summarize_disputes,
    summarize_messages,
    summarize_orders,
    utc_day_bounds,
    utc_month_bounds,
    utc_rolling_days_bounds,
)
from .errors import EbayAuthError, EbayError, EbayParseError, EbayPartialFailure
from .scopes import CORE_SCOPE, SCOPE_IDENTITY_READONLY, has_legacy_xml_authorization

_LOGGER = logging.getLogger(__name__)

_ANALYTICS_TZ = ZoneInfo("America/Los_Angeles")

_FAILED_PAYOUT_STATUS_FILTERS = (
    ("RETRYABLE_FAILED", "failed"),
    ("TERMINAL_FAILED", "failed"),
    ("REVERSED", "returned"),
)


def _offset_past_total(
    offset: int, payload: dict[str, Any], *, total_key: str = "total"
) -> bool:
    """Return True when offset has reached the API-reported total item count."""
    total = payload.get(total_key)
    if total is None:
        return False
    try:
        return offset >= int(total)
    except TypeError, ValueError:
        return False


def analytics_date_range_filter(*, now: datetime | None = None, days: int = 30) -> str:
    """Build a Pacific calendar date_range filter for traffic_report."""
    end = (now or datetime.now(_ANALYTICS_TZ)).astimezone(_ANALYTICS_TZ)
    start = end - timedelta(days=days)
    return f"date_range:[{start:%Y%m%d}..{end:%Y%m%d}]"


class RestApisClientMixin:
    """Domain REST API fetchers for Analytics, Fulfillment, Standards, Feedback, Messages, Account, and Finances."""

    _session: aiohttp.ClientSession
    _endpoints: Any
    site_id: str
    _feedback_user_id: str | None

    # ------------------------------------------------------------------
    # Sell Analytics
    # ------------------------------------------------------------------

    async def async_get_traffic_report(self, item_ids: list[str]) -> dict[str, Any]:
        """Fetch optional Sell Analytics traffic report for one ID batch."""
        if not item_ids:
            return {}
        listing_ids = "{" + "|".join(item_ids) + "}"
        return await self._async_rest_get(
            self._endpoints.analytics,
            params={
                "dimension": "LISTING",
                "filter": f"listing_ids:{listing_ids},{analytics_date_range_filter()}",
                "metric": "LISTING_VIEWS_TOTAL",
                "sort": "LISTING_VIEWS_TOTAL",
            },
            partial_category="analytics_views",
            operation="analytics.traffic_report",
        )

    async def async_fetch_analytics_views(
        self, item_ids: list[str]
    ) -> tuple[dict[str, int], bool]:
        """Fetch 30-day Analytics views in batches; merge successes on partial failure."""
        if not item_ids:
            return {}, False
        merged: dict[str, int] = {}
        partial_failure = False
        batches = chunk_item_ids(item_ids)
        for batch_number, batch in enumerate(batches, start=1):
            _LOGGER.debug(
                "Fetching Sell Analytics batch batch=%s item_count=%s",
                batch_number,
                len(batch),
            )
            try:
                payload = await self.async_get_traffic_report(batch)
            except EbayAuthError:
                raise
            except (EbayError, aiohttp.ClientError, TimeoutError) as exc:
                _LOGGER.debug(
                    "Sell Analytics batch failed batch=%s item_count=%s error=%s",
                    batch_number,
                    len(batch),
                    _safe_exception_context(exc),
                )
                partial_failure = True
                continue
            batch_views = analytics_views_by_item_id(payload)
            merged.update(batch_views)
            _LOGGER.debug(
                "Sell Analytics batch completed batch=%s item_count=%s view_count=%s",
                batch_number,
                len(batch),
                len(batch_views),
            )
        return merged, partial_failure

    # ------------------------------------------------------------------
    # Sell Fulfillment (Orders & Payment Disputes)
    # ------------------------------------------------------------------

    async def async_fetch_orders(
        self,
        *,
        lookback_days: int = ORDERS_LOOKBACK_DAYS,
    ) -> tuple[dict[str, Any], bool]:
        """Fetch open and recent orders; return summary and truncation flag."""
        now = datetime.now(UTC)
        start = now - timedelta(days=lookback_days)
        filters = [
            encode_fulfillment_status_filter(["NOT_STARTED", "IN_PROGRESS"]),
            encode_creation_date_filter(start, now),
        ]
        merged: dict[str, dict[str, Any]] = {}
        truncated = False
        evidence_incomplete = False
        for filter_value in filters:
            offset = 0
            page = 0
            while page < ORDERS_MAX_PAGES:
                page += 1
                payload = await self._async_rest_get(
                    f"{self._endpoints.fulfillment}/order",
                    params={
                        "filter": filter_value,
                        "limit": str(ORDERS_PAGE_LIMIT),
                        "offset": str(offset),
                    },
                    partial_category="orders",
                )
                records, incomplete = order_page_records(payload)
                if incomplete:
                    raise EbayParseError("eBay order response was incomplete")
                parsed_ids = 0
                for raw in records:
                    normalized = normalize_order(raw, now=now)
                    if normalized.pop("_line_items_unreadable", False):
                        evidence_incomplete = True
                    order_id = normalized.get("order_id")
                    if order_id:
                        merged[str(order_id)] = normalized
                        parsed_ids += 1
                if records and parsed_ids == 0:
                    raise EbayParseError("eBay order response was incomplete")
                orders_field = payload.get("orders")
                page_len = (
                    len(orders_field)
                    if isinstance(orders_field, list)
                    else len(records)
                )
                offset += ORDERS_PAGE_LIMIT
                if page_len == 0:
                    break
                if _offset_past_total(offset, payload):
                    break
                if payload.get("total") is None and page_len < ORDERS_PAGE_LIMIT:
                    break
            else:
                truncated = True
        return summarize_orders(list(merged.values())), truncated or evidence_incomplete

    async def async_fetch_payment_disputes(self) -> tuple[dict[str, Any], bool]:
        """Fetch open payment dispute summaries."""
        merged: dict[str, dict[str, Any]] = {}
        truncated = False
        offset = 0
        for page in range(DISPUTES_MAX_PAGES):
            payload = await self._async_rest_get(
                f"{self._endpoints.payment_disputes}/payment_dispute_summary",
                params=[
                    ("limit", str(DISPUTES_PAGE_LIMIT)),
                    ("offset", str(offset)),
                    ("payment_dispute_status", "OPEN"),
                    ("payment_dispute_status", "ACTION_NEEDED"),
                ],
                partial_category="payment_disputes",
            )
            summaries = payload.get("paymentDisputeSummaries") or []
            for raw in summaries:
                normalized = normalize_dispute(raw)
                if normalized.get("dispute_id"):
                    status = str(normalized.get("status") or "").upper()
                    if status in {"OPEN", "ACTION_NEEDED", "WAITING_SELLER"}:
                        merged[normalized["dispute_id"]] = normalized
            offset += DISPUTES_PAGE_LIMIT
            if not summaries:
                break
            if _offset_past_total(offset, payload):
                break
            if payload.get("total") is None and len(summaries) < DISPUTES_PAGE_LIMIT:
                break
            if page == DISPUTES_MAX_PAGES - 1:
                truncated = True
        return summarize_disputes(list(merged.values())), truncated

    # ------------------------------------------------------------------
    # Seller Standards & Customer Service Metrics
    # ------------------------------------------------------------------

    async def async_fetch_seller_standards(self) -> dict[str, Any]:
        """Fetch seller standards profile plus INR/INAD customer-service metrics."""
        standards = empty_seller_ops()["standards"]
        profiles = await self._async_rest_get(
            f"{self._endpoints.analytics_base}/seller_standards_profile",
            partial_category="seller_standards",
            operation="seller_standards.profile",
            allow_404=True,
        )
        parsed = parse_seller_standards_profiles(profiles)
        standards.update(parsed)

        marketplace = marketplace_id_for_site(self.site_id)
        if marketplace is None or not capability_supported(
            self.site_id, "customer_service_metrics"
        ):
            _LOGGER.debug(
                "Skipping seller standards marketplace metrics for site_id=%s",
                self.site_id,
            )
            return standards
        for metric_type, rating_key, flag_key in (
            (
                "ITEM_NOT_RECEIVED",
                "item_not_received_rating",
                "item_not_received_above_benchmark",
            ),
            (
                "ITEM_NOT_AS_DESCRIBED",
                "item_not_as_described_rating",
                "item_not_as_described_above_benchmark",
            ),
        ):
            try:
                metric_payload = await self._async_rest_get(
                    (
                        f"{self._endpoints.analytics_base}/customer_service_metric/"
                        f"{metric_type}/CURRENT"
                    ),
                    params={"evaluation_marketplace_id": marketplace},
                    partial_category="seller_standards",
                    operation="seller_standards.metric",
                    allow_404=True,
                )
            except EbayPartialFailure:
                continue
            metric = parse_customer_service_metric(metric_payload)
            standards[rating_key] = metric.get("rating")
            standards[flag_key] = bool(metric.get("above_peer_benchmark"))
            if metric.get("above_peer_benchmark"):
                standards["at_risk"] = True
        return standards

    # ------------------------------------------------------------------
    # Commerce Feedback
    # ------------------------------------------------------------------

    async def async_get_feedback_user_id(self) -> str:
        """Return the authenticated account username for Feedback API user_id."""
        if self._feedback_user_id:
            return self._feedback_user_id
        granted = getattr(self, "_granted_scopes", set()) or set()
        allow_trading_xml = getattr(self, "_allow_trading_xml", None)
        if allow_trading_xml is False:
            has_legacy_xml = False
        else:
            has_legacy_xml = getattr(self, "_has_legacy_xml", None)
            if has_legacy_xml is None:
                has_legacy_xml = (
                    True
                    if not getattr(self, "_granted_scopes_explicit", False)
                    else has_legacy_xml_authorization(granted)
                )
        prefer_modern_identity = SCOPE_IDENTITY_READONLY in granted
        if prefer_modern_identity:
            payload = await self._async_rest_get(
                self._endpoints.identity,
                partial_category="feedback_user_lookup",
                operation="identity.get_user",
            )
            username = payload.get("username")
            if isinstance(username, str) and username.strip():
                self._feedback_user_id = username.strip()
                return self._feedback_user_id
            failure = ApiFailure(
                operation="identity.get_user",
                endpoint_key="/commerce/identity/v1/user/",
                http_status=None,
                ebay_error_id=None,
                ebay_domain=None,
                ebay_category=None,
                message="missing_username",
                classification="malformed_request",
                mapped_category="feedback_user_lookup",
            )
            self._raise_partial_failure("feedback_user_lookup", failure=failure)
        if not has_legacy_xml:
            failure = ApiFailure(
                operation="identity.get_user",
                endpoint_key="/commerce/identity/v1/user/",
                http_status=403,
                ebay_error_id=None,
                ebay_domain=None,
                ebay_category=None,
                message=(
                    "trading_xml_disabled_by_policy"
                    if allow_trading_xml is False and CORE_SCOPE in granted
                    else "missing_identity_and_legacy_scope"
                ),
                classification="permission",
                mapped_category="feedback_user_lookup",
            )
            self._raise_partial_failure("feedback_user_lookup", failure=failure)
        try:
            root = await self.async_call_trading_api(
                GET_USER_CALL_NAME, build_get_user_xml()
            )
        except EbayAuthError:
            raise
        except (EbayError, aiohttp.ClientError, TimeoutError) as exc:
            failure = ApiFailure(
                operation="trading.get_user",
                endpoint_key=GET_USER_CALL_NAME,
                http_status=None,
                ebay_error_id=None,
                ebay_domain=None,
                ebay_category=None,
                message=type(exc).__name__,
                classification=(
                    "transient"
                    if isinstance(exc, (aiohttp.ClientError, TimeoutError))
                    else "unknown"
                ),
                mapped_category="feedback_user_lookup",
            )
            self._raise_partial_failure("feedback_user_lookup", failure=failure)
        # Feedback requires the public eBay username; Trading UserID is that value.
        user_id = _text(root, "e:User/e:UserID")
        if not user_id:
            failure = ApiFailure(
                operation="trading.get_user",
                endpoint_key=GET_USER_CALL_NAME,
                http_status=None,
                ebay_error_id=None,
                ebay_domain=None,
                ebay_category=None,
                message="missing_user_id",
                classification="malformed_request",
                mapped_category="feedback_user_lookup",
            )
            self._raise_partial_failure("feedback_user_lookup", failure=failure)
        self._feedback_user_id = user_id
        return self._feedback_user_id

    async def async_fetch_feedback(self) -> dict[str, Any]:
        """Fetch feedback summary, recent ids for events, and awaiting count.

        Rating-summary distribution remains authoritative for recent_* counts.
        Item pages are paginated only to collect bounded feedback ids for
        event detection; item page counts never overwrite summary totals.
        """
        feedback = empty_seller_ops()["feedback"]
        ebay_user_id = await self.async_get_feedback_user_id()
        summary_payload = await self._async_rest_get(
            f"{self._endpoints.feedback}/feedback_rating_summary",
            params={
                "user_id": ebay_user_id,
                "filter": "ratingType:OVERALL_EXPERIENCE,lookbackPeriodInDays:30",
            },
            partial_category="feedback",
            allow_404=True,
        )
        feedback.update(parse_feedback_summary(summary_payload))

        try:
            recent_ids: list[str] = []
            negative_ids: list[str] = []
            items_truncated = False
            offset = 0
            for page in range(FEEDBACK_ITEMS_MAX_PAGES):
                items_payload = await self._async_rest_get(
                    f"{self._endpoints.feedback}/feedback",
                    params={
                        "user_id": ebay_user_id,
                        "feedback_type": "FEEDBACK_RECEIVED",
                        "filter": "period:30,role:SELLER",
                        "limit": str(FEEDBACK_ITEMS_PAGE_LIMIT),
                        "offset": str(offset),
                    },
                    partial_category="feedback",
                    allow_404=True,
                )
                parsed = parse_feedback_items(items_payload)
                recent_ids.extend(parsed["ids"])
                negative_ids.extend(parsed["negative_ids"])
                items = (
                    items_payload.get("feedbackEntries")
                    or items_payload.get("feedbackItems")
                    or items_payload.get("feedback")
                    or []
                )
                offset += FEEDBACK_ITEMS_PAGE_LIMIT
                if not items:
                    break
                if _offset_past_total(offset, items_payload):
                    break
                if (
                    items_payload.get("total") is None
                    and len(items) < FEEDBACK_ITEMS_PAGE_LIMIT
                ):
                    break
                if page == FEEDBACK_ITEMS_MAX_PAGES - 1:
                    items_truncated = True
            if len(recent_ids) > FEEDBACK_RECENT_IDS_MAX:
                items_truncated = True
            bounded_ids = recent_ids[:FEEDBACK_RECENT_IDS_MAX]
            bounded_id_set = set(bounded_ids)
            feedback["recent_feedback_ids"] = bounded_ids
            feedback["recent_negative_feedback_ids"] = [
                feedback_id
                for feedback_id in negative_ids
                if feedback_id in bounded_id_set
            ][:FEEDBACK_RECENT_IDS_MAX]
            feedback["items_truncated"] = items_truncated
        except EbayPartialFailure:
            pass

        try:
            # Awaiting feedback is scoped to the OAuth user; no user_id param.
            awaiting_payload = await self._async_rest_get(
                f"{self._endpoints.feedback}/awaiting_feedback",
                params={"limit": "50", "offset": "0"},
                partial_category="feedback",
                allow_404=True,
            )
            feedback["awaiting_count"] = parse_awaiting_feedback_count(awaiting_payload)
        except EbayPartialFailure:
            pass
        return feedback

    # ------------------------------------------------------------------
    # Commerce Messages
    # ------------------------------------------------------------------

    async def async_fetch_messages(self) -> tuple[dict[str, Any], bool]:
        """Fetch member conversation metadata aggregates."""
        merged: dict[str, dict[str, Any]] = {}
        truncated = False
        now = datetime.now(UTC)
        offset = 0
        for page in range(CONVERSATIONS_MAX_PAGES):
            payload = await self._async_rest_get(
                f"{self._endpoints.messages}/conversation",
                params={
                    "conversation_type": "FROM_MEMBERS",
                    "limit": str(CONVERSATIONS_PAGE_LIMIT),
                    "offset": str(offset),
                },
                partial_category="messages",
            )
            conversations = payload.get("conversations") or []
            for raw in conversations:
                normalized = normalize_conversation(raw)
                if normalized.get("conversation_id"):
                    merged[normalized["conversation_id"]] = normalized
            offset += CONVERSATIONS_PAGE_LIMIT
            if not conversations:
                break
            if _offset_past_total(offset, payload):
                break
            if (
                payload.get("total") is None
                and len(conversations) < CONVERSATIONS_PAGE_LIMIT
            ):
                break
            if page == CONVERSATIONS_MAX_PAGES - 1:
                truncated = True
        return summarize_messages(list(merged.values()), now=now), truncated

    # ------------------------------------------------------------------
    # Sell Account Privileges
    # ------------------------------------------------------------------

    async def async_fetch_account_privileges(self) -> dict[str, Any]:
        """Fetch Sell Account privileges (selling limits / registration)."""
        privileges = empty_seller_ops()["account_privileges"]
        payload = await self._async_rest_get(
            f"{self._endpoints.account}/privilege",
            partial_category="account_privileges",
            allow_404=True,
        )
        privileges.update(parse_account_privileges(payload))
        return privileges

    # ------------------------------------------------------------------
    # Sell Finances
    # ------------------------------------------------------------------

    async def async_fetch_finances(self) -> dict[str, Any]:
        """Fetch seller funds, payout health, and period summaries.

        Some marketplaces require digital request signing for Finances; those
        are capability-gated before this method is called. Subcalls soft-fail
        so funds summary remains useful when payout/transaction endpoints fail.
        """
        finances = empty_seller_ops()["finances"]
        funds_payload = await self._async_rest_get(
            f"{self._endpoints.finances}/seller_funds_summary",
            partial_category="finances",
            allow_404=True,
        )
        finances.update(parse_seller_funds_summary(funds_payload))

        try:
            payout_payload = await self._async_rest_get(
                f"{self._endpoints.finances}/payout",
                params={"limit": "1"},
                partial_category="finances",
                allow_404=True,
            )
            finances.update(parse_last_payout(payout_payload))
        except EbayPartialFailure:
            pass

        await self._async_fetch_failed_payouts(finances)
        await self._async_fetch_period_summaries(finances)
        return finances

    async def _async_fetch_failed_payouts(self, finances: dict[str, Any]) -> None:
        """Soft-fetch failed/returned payout counts and newest failure date."""
        parts: list[dict[str, Any]] = []
        for status, kind in _FAILED_PAYOUT_STATUS_FILTERS:
            try:
                payload = await self._async_rest_get(
                    f"{self._endpoints.finances}/payout",
                    params={
                        "limit": "20",
                        "filter": f"payoutStatus:{{{status}}}",
                    },
                    partial_category="finances",
                    allow_404=True,
                )
                parts.append(parse_payout_status_page(payload, status_kind=kind))
            except EbayPartialFailure:
                continue
        if parts:
            finances.update(merge_failed_payout_stats(*parts))

    async def _async_fetch_period_summaries(self, finances: dict[str, Any]) -> None:
        """Soft-fetch rolling/day/month transaction and payout summaries."""
        now = datetime.now(UTC)
        windows = (
            ("recent", *utc_rolling_days_bounds(30, now)),
            ("daily", *utc_day_bounds(now)),
            ("monthly", *utc_month_bounds(now)),
        )
        for prefix, start, end in windows:
            tx_filter = "transactionStatus:{PAYOUT}," + finances_date_range_filter(
                "transactionDate", start, end
            )
            try:
                payload = await self._async_rest_get(
                    f"{self._endpoints.finances}/transaction_summary",
                    params={"filter": tx_filter},
                    partial_category="finances",
                    allow_404=True,
                )
                parsed = parse_transaction_summary(payload)
                finances[f"{prefix}_fees"] = parsed.get("fees")
                finances[f"{prefix}_refunds"] = parsed.get("refunds")
                finances[f"{prefix}_net"] = parsed.get("net")
                if finances.get("funds_currency") is None and parsed.get("currency"):
                    finances["funds_currency"] = parsed["currency"]
            except EbayPartialFailure:
                pass

            if prefix == "recent":
                continue
            payout_filter = finances_date_range_filter("payoutDate", start, end)
            try:
                payload = await self._async_rest_get(
                    f"{self._endpoints.finances}/payout_summary",
                    params={"filter": payout_filter},
                    partial_category="finances",
                    allow_404=True,
                )
                parsed = parse_payout_summary(payload)
                finances[f"{prefix}_payout_total"] = parsed.get("payout_total")
                if finances.get("funds_currency") is None and parsed.get("currency"):
                    finances["funds_currency"] = parsed["currency"]
            except EbayPartialFailure:
                pass

    # ------------------------------------------------------------------
    # Buy Browse Enrichment (Read-Only Item Metadata)
    # ------------------------------------------------------------------

    async def async_fetch_browse_item_summary(
        self, rest_item_id: str
    ) -> dict[str, Any] | None:
        """Fetch read-only item metadata via Browse ``getItem`` when authorized."""
        if not isinstance(rest_item_id, str) or not rest_item_id.strip():
            return None
        marketplace = marketplace_id_for_site(self.site_id)
        if marketplace is None:
            return None
        encoded_id = quote(rest_item_id.strip(), safe="")
        return await self._async_rest_get(
            f"{self._endpoints.browse}/item/{encoded_id}",
            partial_category="browse_item",
            allow_404=True,
            operation="browse.get_item",
            extra_headers={"X-EBAY-C-MARKETPLACE-ID": marketplace},
        )

    async def async_enrich_items_via_browse(
        self,
        items: list[tuple[str, str | None]],
        *,
        max_calls: int = 30,
        concurrency: int = 4,
    ) -> dict[str, dict[str, Any]]:
        """Bounded, cached Browse enrichment for GraphQL buyer items.

        Permanently suppresses further Browse attempts on HTTP 403 entitlement
        denials and soft-fails cleanly on transient item errors.
        """
        cache = getattr(self, "capability_cache", None)
        if cache is not None and cache.is_denied(
            "browse.get_item", environment=self.environment, site_id=self.site_id
        ):
            return {}
        results: dict[str, dict[str, Any]] = {}
        to_fetch: list[tuple[str, str]] = []
        get_cached = getattr(self, "_get_cached_metadata", None)
        set_cached = getattr(self, "_set_cached_metadata", None)
        consume_budget = getattr(self, "_consume_modern_request_budget", None)
        budget = getattr(self, "_modern_refresh_budget", None)
        attempted_in_refresh = (
            budget.get("browse_attempted") if isinstance(budget, dict) else None
        )
        seen_lids: set[str] = set()
        for lid, rest_id in items:
            if not lid or not rest_id or lid in seen_lids:
                continue
            seen_lids.add(lid)
            cached = (
                get_cached(f"browse:{self.environment}:{lid}") if get_cached else None
            )
            if cached is not None:
                results[lid] = cached
                continue
            if isinstance(attempted_in_refresh, set) and lid in attempted_in_refresh:
                continue
            if len(to_fetch) < max_calls:
                if consume_budget is not None and not consume_budget(browse=True):
                    break
                if isinstance(attempted_in_refresh, set):
                    attempted_in_refresh.add(lid)
                to_fetch.append((lid, rest_id))
        if not to_fetch:
            return results

        semaphore = asyncio.Semaphore(max(1, concurrency))

        async def _fetch_one(
            lid: str, rest_id: str
        ) -> tuple[str, dict[str, Any] | None]:
            async with semaphore:
                if cache is not None and cache.is_denied(
                    "browse.get_item",
                    environment=self.environment,
                    site_id=self.site_id,
                ):
                    return lid, None
                try:
                    payload = await self.async_fetch_browse_item_summary(rest_id)
                    if isinstance(payload, dict) and payload:
                        if set_cached:
                            set_cached(f"browse:{self.environment}:{lid}", payload)
                        return lid, payload
                    return lid, None
                except EbayAuthError:
                    raise
                except EbayPartialFailure as exc:
                    status = exc.failure.http_status if exc.failure else None
                    if status == 403 and cache is not None:
                        cache.mark_denied(
                            "browse.get_item",
                            "http_403",
                            environment=self.environment,
                            site_id=self.site_id,
                        )
                    return lid, None
                except aiohttp.ClientError, TimeoutError:
                    return lid, None

        for lid, payload in await asyncio.gather(
            *(_fetch_one(lid, rest_id) for lid, rest_id in to_fetch)
        ):
            if payload is not None:
                results[lid] = payload
        return results
