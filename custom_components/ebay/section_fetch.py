"""Section fetch orchestration for EbayApiClient.

Moves the coordinator payload assembly loop out of ``api.py`` while keeping
per-API HTTP on client mixins under ``clients/``.
"""

from __future__ import annotations

import logging
import time
from datetime import datetime, UTC
from typing import Any

import aiohttp

from .clients.errors import (
    EbayAuthError,
    EbayError,
    EbayGraphQLPermissionError,
    EbayPartialFailure,
    EbayTradingOperationUnavailableError,
    merge_partial_failure_details,
)
from .clients.graphql import ListingQuery
from .clients.scopes import (
    SCOPE_BUY_AUCTION_READ,
    SCOPE_BUY_WATCHLIST_READ,
    SCOPE_FULFILLMENT_READONLY,
    SCOPE_SELL_COMMITMENT_READ,
    SCOPE_SELL_LISTING_READ,
    SCOPE_SELL_OFFER_READ,
    SCOPE_SELL_ORDER_READ,
    missing_scopes_for_options,
    normalize_modern_capabilities,
    parse_scope_set,
    resolve_provider_policy,
)
from .const import (
    CONF_ACCOUNT_PRIVILEGES_ENABLED,
    CONF_ANALYTICS_ENABLED,
    CONF_AUTH_MODE,
    CONF_BROWSE_ENRICHMENT_ENABLED,
    CONF_BUYING_ENABLED,
    CONF_FEEDBACK_ENABLED,
    CONF_FINANCES_ENABLED,
    CONF_FULFILLMENT_ENABLED,
    CONF_MESSAGES_ENABLED,
    CONF_MODERN_API_ENABLED,
    CONF_MODERN_CAPABILITIES,
    CONF_SELLER_STANDARDS_ENABLED,
    CONF_SELLING_ENABLED,
    MODERN_CAPABILITY_BIDDING,
    MODERN_CAPABILITY_COMMITMENTS,
    MODERN_CAPABILITY_LISTINGS,
    MODERN_CAPABILITY_OFFERS,
    MODERN_CAPABILITY_ORDERS,
    MODERN_CAPABILITY_WATCHLIST,
    SECTION_ACCOUNT_PRIVILEGES,
    SECTION_ANALYTICS,
    SECTION_BUYING,
    SECTION_FEEDBACK,
    SECTION_FINANCES,
    SECTION_FULFILLMENT,
    SECTION_MESSAGES,
    SECTION_SELLER_STANDARDS,
    SECTION_SELLING,
)
from .marketplace import capability_supported
from .parsers.payload import summarize_payload
from .parsers.xml import _duration_ms
from .parsers.trading_builders import (
    BEST_OFFERS_CALL_NAME,
    BEST_OFFERS_MAX_PAGES,
    READ_ONLY_CALL_NAME,
    SELLER_LIST_CALL_NAME,
    SELLING_CALL_NAME,
    SOLD_UNSOLD_DURATION_DAYS,
    _parse_optional_datetime,
    _should_fetch_sold_unsold,
    build_get_best_offers_xml,
)
from .parsers.trading_items import (
    active_offers_by_item_id,
    pagination_total_pages,
    stabilize_estimated_end_times,
)
from .parsers.xml import _safe_exception_context, dedupe_trading_warnings
from .sections import (
    EMPTY_TRUNCATED_COLLECTIONS as _EMPTY_TRUNCATED_COLLECTIONS,
)
from .sections import (
    PARTIAL_FAILURE_CATEGORIES_BY_SECTION,
    SECTION_SPECS,
    TRUNCATED_KEYS_BY_SECTION,
)
from .seller_ops import empty_seller_ops

_LOGGER = logging.getLogger(__name__)


def _copy_seller_ops(seller_ops: dict[str, Any]) -> dict[str, Any]:
    """Shallow-copy seller-ops sections so merges do not mutate the previous payload."""
    empty = empty_seller_ops()
    copied: dict[str, Any] = {}
    for key, default in empty.items():
        value = seller_ops.get(key)
        if not isinstance(value, dict):
            copied[key] = dict(default)
            continue
        section = dict(value)
        if "by_id" in default:
            section["by_id"] = dict(value.get("by_id") or {})
        copied[key] = section
    return copied


def _stamp_section_attempt(
    section: str,
    *,
    success: bool,
    section_last_attempt: dict[str, datetime],
    section_last_success: dict[str, datetime],
    section_last_fetched: dict[str, datetime],
    when: datetime | None = None,
) -> None:
    """Record a section attempt; stamp success/fetched only when successful."""
    stamp = when or datetime.now(UTC)
    section_last_attempt[section] = stamp
    if success:
        section_last_success[section] = stamp
        section_last_fetched[section] = stamp


def _parse_section_dt_map(raw: dict[str, Any] | None) -> dict[str, datetime]:
    """Parse a section→datetime map from previous payloads."""
    result: dict[str, datetime] = {}
    for key, value in (raw or {}).items():
        if isinstance(value, datetime):
            result[key] = value
        elif isinstance(value, str):
            try:
                result[key] = datetime.fromisoformat(value)
            except ValueError:
                continue
    return result


def _payload_shell(previous: dict[str, Any] | None) -> dict[str, Any]:
    """Return a mutable payload shell seeded from a previous coordinator payload."""
    if not previous:
        return {
            "watched": {},
            "bidding": {},
            "selling": {},
            "seller_ops": empty_seller_ops(),
            "selling_classification": {},
            "sold_item_ids": [],
            "unsold_item_ids": [],
            "summary": {},
            "partial_failures": [],
            "truncated_collections": dict(_EMPTY_TRUNCATED_COLLECTIONS),
            "api_warnings": [],
            "partial_failure_details": [],
            "last_api_failure": None,
            "missing_scopes": {},
            "missing_scope_features": [],
            "section_last_fetched": {},
            "section_last_attempt": {},
            "section_last_success": {},
            "sold_unsold_last_fetched": None,
            "section_providers": {},
        }
    section_last_fetched = _parse_section_dt_map(previous.get("section_last_fetched"))
    section_last_attempt = _parse_section_dt_map(previous.get("section_last_attempt"))
    section_last_success = _parse_section_dt_map(previous.get("section_last_success"))
    if not section_last_success and section_last_fetched:
        section_last_success = dict(section_last_fetched)
    if not section_last_attempt and section_last_fetched:
        section_last_attempt = dict(section_last_fetched)
    truncated = dict(_EMPTY_TRUNCATED_COLLECTIONS)
    truncated.update(previous.get("truncated_collections") or {})
    return {
        "watched": previous.get("watched") or {},
        "bidding": previous.get("bidding") or {},
        "selling": previous.get("selling") or {},
        "seller_ops": previous.get("seller_ops") or empty_seller_ops(),
        "selling_classification": previous.get("selling_classification") or {},
        "sold_item_ids": previous.get("sold_item_ids") or [],
        "unsold_item_ids": previous.get("unsold_item_ids") or [],
        "summary": previous.get("summary") or {},
        "partial_failures": list(previous.get("partial_failures") or []),
        "truncated_collections": truncated,
        "api_warnings": list(previous.get("api_warnings") or []),
        "partial_failure_details": list(previous.get("partial_failure_details") or []),
        "last_api_failure": previous.get("last_api_failure"),
        "missing_scopes": previous.get("missing_scopes") or {},
        "missing_scope_features": list(previous.get("missing_scope_features") or []),
        "section_last_fetched": section_last_fetched,
        "section_last_attempt": section_last_attempt,
        "section_last_success": section_last_success,
        "sold_unsold_last_fetched": previous.get("sold_unsold_last_fetched")
        or (previous.get("summary") or {}).get("sold_unsold_last_fetched"),
        "section_providers": dict(previous.get("section_providers") or {}),
    }


def _seller_ops_summary_keys(seller_ops: dict[str, Any]) -> dict[str, Any]:
    """Flatten seller-ops aggregates into summary sensor keys."""
    orders = seller_ops.get("orders") or {}
    disputes = seller_ops.get("disputes") or {}
    standards = seller_ops.get("standards") or {}
    feedback = seller_ops.get("feedback") or {}
    messages = seller_ops.get("messages") or {}
    privileges = seller_ops.get("account_privileges") or {}
    finances = seller_ops.get("finances") or {}
    return {
        "orders_awaiting_shipment": orders.get("awaiting_shipment"),
        "orders_shipping_today": orders.get("shipping_today"),
        "orders_overdue": orders.get("overdue"),
        "orders_shipped": orders.get("shipped"),
        "orders_partially_fulfilled": orders.get("partially_fulfilled"),
        "open_payment_disputes": disputes.get("open_count"),
        "seller_level": standards.get("seller_level"),
        "transaction_defect_rate": standards.get("transaction_defect_rate"),
        "late_shipment_rate": standards.get("late_shipment_rate"),
        "cases_closed_without_seller_resolution": standards.get(
            "cases_closed_without_seller_resolution"
        ),
        "item_not_received_metric": standards.get("item_not_received_rating"),
        "item_not_as_described_metric": standards.get("item_not_as_described_rating"),
        "seller_next_evaluation_date": standards.get("next_evaluation_date"),
        "seller_standard_at_risk": standards.get("at_risk"),
        "feedback_score": feedback.get("score"),
        "positive_feedback_percent": feedback.get("positive_percent"),
        "recent_positive_feedback": feedback.get("recent_positive"),
        "recent_neutral_feedback": feedback.get("recent_neutral"),
        "recent_negative_feedback": feedback.get("recent_negative"),
        "items_awaiting_feedback": feedback.get("awaiting_count"),
        "unread_conversations": messages.get("unread_count"),
        "buyer_question_conversations": messages.get("buyer_question_count"),
        "oldest_unanswered_message_hours": messages.get("oldest_unanswered_hours"),
        "selling_registered": privileges.get("seller_registration_completed"),
        "listing_amount_remaining": privileges.get("amount_remaining"),
        "listing_amount_used": privileges.get("amount_used"),
        "listing_amount_currency": privileges.get("amount_currency"),
        "listing_quantity_remaining": privileges.get("quantity_remaining"),
        "listing_quantity_used": privileges.get("quantity_used"),
        "selling_near_limit": privileges.get("near_limit"),
        "available_funds": finances.get("available_funds"),
        "pending_funds": finances.get("pending_funds"),
        "held_funds": finances.get("held_funds"),
        "funds_currency": finances.get("funds_currency"),
        "last_payout_amount": finances.get("last_payout_amount"),
        "last_payout_status": finances.get("last_payout_status"),
        "last_payout_date": finances.get("last_payout_date"),
        "failed_payout_count": finances.get("failed_payout_count"),
        "returned_payout_count": finances.get("returned_payout_count"),
        "last_failed_payout_date": finances.get("last_failed_payout_date"),
        "payout_failure": bool(
            (finances.get("failed_payout_count") or 0) > 0
            or (finances.get("returned_payout_count") or 0) > 0
        )
        if finances.get("failed_payout_count") is not None
        or finances.get("returned_payout_count") is not None
        else None,
        "recent_fees": finances.get("recent_fees"),
        "recent_refunds": finances.get("recent_refunds"),
        "recent_net": finances.get("recent_net"),
        "daily_fees": finances.get("daily_fees"),
        "daily_refunds": finances.get("daily_refunds"),
        "daily_net": finances.get("daily_net"),
        "daily_payout_total": finances.get("daily_payout_total"),
        "monthly_fees": finances.get("monthly_fees"),
        "monthly_refunds": finances.get("monthly_refunds"),
        "monthly_net": finances.get("monthly_net"),
        "monthly_payout_total": finances.get("monthly_payout_total"),
    }


class SectionFetchMixin:
    """Assemble coordinator payloads by fetching due sections."""

    async def async_fetch_sections(
        self,
        sections: set[str],
        *,
        previous: dict[str, Any] | None = None,
        buying_enabled: bool,
        selling_enabled: bool,
        analytics_enabled: bool,
        fulfillment_enabled: bool = False,
        seller_standards_enabled: bool = False,
        feedback_enabled: bool = False,
        messages_enabled: bool = False,
        account_privileges_enabled: bool = False,
        finances_enabled: bool = False,
        modern_api_enabled: bool = False,
        modern_capabilities: list[str] | tuple[str, ...] | set[str] | None = None,
        auth_mode: str | None = None,
        allow_trading_xml: bool | None = None,
        browse_enrichment_enabled: bool | None = None,
        ending_soon_threshold_seconds: int,
        granted_scopes: str | None = None,
    ) -> dict[str, Any]:
        """Fetch due sections and merge into a central coordinator payload."""
        refresh_start = time.monotonic()
        _LOGGER.debug(
            "eBay API section refresh started sections=%s buying_enabled=%s selling_enabled=%s analytics_enabled=%s fulfillment_enabled=%s seller_standards_enabled=%s feedback_enabled=%s messages_enabled=%s account_privileges_enabled=%s finances_enabled=%s",
            sorted(sections),
            buying_enabled,
            selling_enabled,
            analytics_enabled,
            fulfillment_enabled,
            seller_standards_enabled,
            feedback_enabled,
            messages_enabled,
            account_privileges_enabled,
            finances_enabled,
        )
        self._last_retry_count = 0
        base = _payload_shell(previous)
        watched: dict[str, dict[str, Any]] = dict(base["watched"])
        bidding: dict[str, dict[str, Any]] = dict(base["bidding"])
        selling: dict[str, dict[str, Any]] = {
            item_id: dict(item) for item_id, item in base["selling"].items()
        }
        selling_classification: dict[str, str] = dict(base["selling_classification"])
        seller_ops = _copy_seller_ops(base["seller_ops"])
        section_last_fetched: dict[str, datetime] = dict(
            base.get("section_last_fetched") or {}
        )
        section_last_attempt: dict[str, datetime] = dict(
            base.get("section_last_attempt") or {}
        )
        section_last_success: dict[str, datetime] = dict(
            base.get("section_last_success") or section_last_fetched
        )
        partial_failures = [
            category
            for category in base.get("partial_failures") or []
            if not any(
                category in PARTIAL_FAILURE_CATEGORIES_BY_SECTION.get(section, ())
                for section in sections
            )
            and not (
                category == "trading_warning"
                and (SECTION_BUYING in sections or SECTION_SELLING in sections)
            )
        ]
        truncated_collections = dict(base.get("truncated_collections") or {})
        for section in sections:
            for key in TRUNCATED_KEYS_BY_SECTION.get(section, ()):
                truncated_collections[key] = False

        enabled_capabilities = normalize_modern_capabilities(modern_capabilities)
        feature_options: dict[str, Any] = {
            CONF_BUYING_ENABLED: buying_enabled,
            CONF_SELLING_ENABLED: selling_enabled,
            CONF_ANALYTICS_ENABLED: analytics_enabled,
            CONF_FULFILLMENT_ENABLED: fulfillment_enabled,
            CONF_SELLER_STANDARDS_ENABLED: seller_standards_enabled,
            CONF_FEEDBACK_ENABLED: feedback_enabled,
            CONF_MESSAGES_ENABLED: messages_enabled,
            CONF_ACCOUNT_PRIVILEGES_ENABLED: account_privileges_enabled,
            CONF_FINANCES_ENABLED: finances_enabled,
        }
        if modern_api_enabled:
            feature_options[CONF_MODERN_API_ENABLED] = True
        if enabled_capabilities is not None:
            feature_options[CONF_MODERN_CAPABILITIES] = enabled_capabilities
        if auth_mode is not None:
            feature_options[CONF_AUTH_MODE] = auth_mode
        if browse_enrichment_enabled is not None:
            feature_options[CONF_BROWSE_ENRICHMENT_ENABLED] = browse_enrichment_enabled

        if granted_scopes is not None:
            granted_set = parse_scope_set(granted_scopes)
            self._granted_scopes = set(granted_set)
            self._granted_scopes_explicit = True
            grant_for_classification: str | set[str] | None = granted_set
        else:
            granted_set = set(getattr(self, "_granted_scopes", set()) or set())
            self._granted_scopes_explicit = False
            grant_for_classification = None

        effective_allow_xml = (
            allow_trading_xml
            if allow_trading_xml is not None
            else (False if getattr(self, "_allow_trading_xml", True) is False else None)
        )
        policy = resolve_provider_policy(
            grant_for_classification,
            options=feature_options,
            auth_mode=auth_mode,
            modern_api_enabled=modern_api_enabled,
            allow_trading_xml=effective_allow_xml,
            browse_enrichment_enabled=browse_enrichment_enabled,
        )
        auth_state = policy.auth_state
        has_legacy_xml = policy.allow_trading_xml
        allow_modern = policy.allow_modern

        if allow_modern:
            feature_options[CONF_MODERN_API_ENABLED] = True
        missing_by_feature = missing_scopes_for_options(
            grant_for_classification, feature_options, auth_mode=policy.auth_mode
        )
        missing_scope_features = sorted(missing_by_feature)

        capability_cache = getattr(self, "capability_cache", None)
        previous_scopes = getattr(self, "_granted_scopes_snapshot", None)
        if (
            capability_cache is not None
            and previous_scopes is not None
            and previous_scopes != granted_set
        ):
            capability_cache.clear()
        self._granted_scopes_snapshot = set(granted_set)
        self._auth_state = auth_state.value
        self._has_legacy_xml = has_legacy_xml
        self._allow_trading_xml = has_legacy_xml
        self._allow_rest_browse = policy.allow_rest_browse
        self._runtime_policy = policy.runtime_policy.value
        self._allow_modern = allow_modern
        self._enabled_modern_capabilities = enabled_capabilities

        section_providers = dict(base.get("section_providers") or {})
        env_name = getattr(self, "environment", "")

        def _can_use_modern(
            operation: str,
            required_scopes: tuple[str, ...],
            *,
            capability: str | None = None,
            require_all: bool = True,
        ) -> bool:
            if not allow_modern:
                return False
            if (
                capability is not None
                and enabled_capabilities is not None
                and capability not in enabled_capabilities
            ):
                return False
            if capability_cache is not None:
                return capability_cache.can_use_modern(
                    operation,
                    granted_scopes=granted_set,
                    site_id=self.site_id,
                    required_scopes=required_scopes,
                    environment=env_name,
                    require_all=require_all,
                )
            return bool(granted_set) and all(s in granted_set for s in required_scopes)

        begin_budget = getattr(self, "_begin_modern_refresh_budget", None)
        end_budget = getattr(self, "_end_modern_refresh_budget", None)
        if callable(begin_budget):
            begin_budget()
        try:
            return await self._async_fetch_sections_body(
                sections=sections,
                base=base,
                watched=watched,
                bidding=bidding,
                selling=selling,
                selling_classification=selling_classification,
                seller_ops=seller_ops,
                section_last_fetched=section_last_fetched,
                section_last_attempt=section_last_attempt,
                section_last_success=section_last_success,
                partial_failures=partial_failures,
                truncated_collections=truncated_collections,
                missing_by_feature=missing_by_feature,
                missing_scope_features=missing_scope_features,
                granted_set=granted_set,
                has_legacy_xml=has_legacy_xml,
                enabled_capabilities=enabled_capabilities,
                capability_cache=capability_cache,
                section_providers=section_providers,
                _can_use_modern=_can_use_modern,
                buying_enabled=buying_enabled,
                selling_enabled=selling_enabled,
                analytics_enabled=analytics_enabled,
                fulfillment_enabled=fulfillment_enabled,
                seller_standards_enabled=seller_standards_enabled,
                feedback_enabled=feedback_enabled,
                messages_enabled=messages_enabled,
                account_privileges_enabled=account_privileges_enabled,
                finances_enabled=finances_enabled,
                ending_soon_threshold_seconds=ending_soon_threshold_seconds,
                refresh_start=refresh_start,
            )
        finally:
            if callable(end_budget):
                end_budget()

    async def _async_fetch_sections_body(
        self,
        *,
        sections: set[str],
        base: dict[str, Any],
        watched: dict[str, dict[str, Any]],
        bidding: dict[str, dict[str, Any]],
        selling: dict[str, dict[str, Any]],
        selling_classification: dict[str, str],
        seller_ops: dict[str, Any],
        section_last_fetched: dict[str, datetime],
        section_last_attempt: dict[str, datetime],
        section_last_success: dict[str, datetime],
        partial_failures: list[str],
        truncated_collections: dict[str, bool],
        missing_by_feature: dict[str, list[str]],
        missing_scope_features: list[str],
        granted_set: set[str],
        has_legacy_xml: bool,
        enabled_capabilities: list[str] | None,
        capability_cache: Any,
        section_providers: dict[str, str],
        _can_use_modern: Any,
        buying_enabled: bool,
        selling_enabled: bool,
        analytics_enabled: bool,
        fulfillment_enabled: bool,
        seller_standards_enabled: bool,
        feedback_enabled: bool,
        messages_enabled: bool,
        account_privileges_enabled: bool,
        finances_enabled: bool,
        ending_soon_threshold_seconds: int,
        refresh_start: float,
    ) -> dict[str, Any]:
        """Execute section fetch operations under an active refresh budget."""
        env_name = getattr(self, "environment", "")
        trading_sections = SECTION_BUYING in sections or SECTION_SELLING in sections
        if trading_sections:
            self._api_warnings = []
        self._partial_failure_details = []
        previous_last_api_failure = base.get("last_api_failure")
        self._last_api_failure = None

        sold_items_count = base["summary"].get("sold_items_count")
        unsold_items_count = base["summary"].get("unsold_items_count")
        sold_unsold_last_fetched = _parse_optional_datetime(
            base.get("sold_unsold_last_fetched")
            or (base.get("summary") or {}).get("sold_unsold_last_fetched")
        )

        if SECTION_BUYING in sections and buying_enabled:
            want_modern_watched = _can_use_modern(
                ListingQuery.USER_WATCH_LIST.value,
                (SCOPE_BUY_WATCHLIST_READ,),
                capability=MODERN_CAPABILITY_WATCHLIST,
            )
            want_modern_bidding = _can_use_modern(
                ListingQuery.USER_BIDDING_ACTIVITY.value,
                (SCOPE_BUY_AUCTION_READ,),
                capability=MODERN_CAPABILITY_BIDDING,
            )
            fetched_watched: dict[str, dict[str, Any]] = {}
            fetched_bidding: dict[str, dict[str, Any]] = {}
            watched_truncated = False
            bidding_truncated = False
            need_xml_watched = False
            need_xml_bidding = False

            if not want_modern_watched and not want_modern_bidding:
                if has_legacy_xml:
                    buying_denied = (
                        capability_cache is not None
                        and capability_cache.is_denied(
                            f"trading:{READ_ONLY_CALL_NAME}",
                            environment=env_name,
                            site_id=self.site_id,
                        )
                    )
                    if buying_denied:
                        watched_truncated = True
                        bidding_truncated = True
                        partial_failures.append("buying_trading_unavailable")
                        section_providers["watched"] = "unavailable"
                        section_providers["bidding"] = "unavailable"
                    else:
                        try:
                            (
                                fetched_watched,
                                fetched_bidding,
                                watched_truncated,
                                bidding_truncated,
                            ) = await self._fetch_buying_pages()
                            section_providers["watched"] = "trading_xml"
                            section_providers["bidding"] = "trading_xml"
                        except EbayTradingOperationUnavailableError as exc:
                            _LOGGER.debug(
                                "Trading GetMyeBayBuying unavailable error=%s",
                                _safe_exception_context(exc),
                            )
                            if capability_cache is not None:
                                reason = getattr(
                                    exc, "reason", "operation_decommissioned"
                                )
                                capability_cache.fallback_reasons["watched"] = reason
                                capability_cache.fallback_reasons["bidding"] = reason
                            watched_truncated = True
                            bidding_truncated = True
                            partial_failures.append("buying_trading_unavailable")
                            section_providers["watched"] = "unavailable"
                            section_providers["bidding"] = "unavailable"
                else:
                    watched_truncated = True
                    bidding_truncated = True
                    partial_failures.append("buying_missing_scope")
                    section_providers["watched"] = "unavailable"
                    section_providers["bidding"] = "unavailable"
            else:
                if want_modern_watched:
                    try:
                        (
                            fetched_watched,
                            watched_truncated,
                        ) = await self.async_fetch_modern_watchlist()
                        section_providers["watched"] = "graphql"
                    except EbayGraphQLPermissionError:
                        if capability_cache is not None:
                            capability_cache.fallback_reasons["watched"] = (
                                "permission_denied"
                            )
                        if not has_legacy_xml:
                            raise
                        need_xml_watched = True
                elif has_legacy_xml:
                    need_xml_watched = True
                else:
                    watched_truncated = True
                    section_providers["watched"] = "unavailable"

                if want_modern_bidding:
                    try:
                        (
                            fetched_bidding,
                            bidding_truncated,
                        ) = await self.async_fetch_modern_bidding()
                        section_providers["bidding"] = "graphql"
                    except EbayGraphQLPermissionError:
                        if capability_cache is not None:
                            capability_cache.fallback_reasons["bidding"] = (
                                "permission_denied"
                            )
                        if not has_legacy_xml:
                            raise
                        need_xml_bidding = True
                elif has_legacy_xml:
                    need_xml_bidding = True
                else:
                    bidding_truncated = True
                    section_providers["bidding"] = "unavailable"

                if need_xml_watched or need_xml_bidding:
                    buying_denied = (
                        capability_cache is not None
                        and capability_cache.is_denied(
                            f"trading:{READ_ONLY_CALL_NAME}",
                            environment=env_name,
                            site_id=self.site_id,
                        )
                    )
                    if buying_denied:
                        if need_xml_watched:
                            watched_truncated = True
                            section_providers["watched"] = "unavailable"
                        if need_xml_bidding:
                            bidding_truncated = True
                            section_providers["bidding"] = "unavailable"
                        if "buying_trading_unavailable" not in partial_failures:
                            partial_failures.append("buying_trading_unavailable")
                    else:
                        try:
                            (
                                xml_watched,
                                xml_bidding,
                                xml_watched_trunc,
                                xml_bidding_trunc,
                            ) = await self._fetch_buying_pages()
                            if need_xml_watched:
                                fetched_watched = xml_watched
                                watched_truncated = xml_watched_trunc
                                section_providers["watched"] = "trading_xml"
                            if need_xml_bidding:
                                fetched_bidding = xml_bidding
                                bidding_truncated = xml_bidding_trunc
                                section_providers["bidding"] = "trading_xml"
                        except EbayTradingOperationUnavailableError as exc:
                            _LOGGER.debug(
                                "Trading GetMyeBayBuying fallback unavailable error=%s",
                                _safe_exception_context(exc),
                            )
                            if capability_cache is not None:
                                reason = getattr(
                                    exc, "reason", "operation_decommissioned"
                                )
                                if need_xml_watched:
                                    capability_cache.fallback_reasons["watched"] = (
                                        reason
                                    )
                                if need_xml_bidding:
                                    capability_cache.fallback_reasons["bidding"] = (
                                        reason
                                    )
                            if need_xml_watched:
                                watched_truncated = True
                                section_providers["watched"] = "unavailable"
                            if need_xml_bidding:
                                bidding_truncated = True
                                section_providers["bidding"] = "unavailable"
                            if "buying_trading_unavailable" not in partial_failures:
                                partial_failures.append("buying_trading_unavailable")

            stabilize_estimated_end_times(fetched_watched, base.get("watched"))
            stabilize_estimated_end_times(fetched_bidding, base.get("bidding"))
            truncated_collections["watched"] = watched_truncated
            truncated_collections["bidding"] = bidding_truncated
            if watched_truncated:
                if "buying_truncated" not in partial_failures:
                    partial_failures.append("buying_truncated")
                retained_watched = dict(base.get("watched") or {})
                retained_watched.update(fetched_watched)
                watched = retained_watched
            else:
                watched = fetched_watched

            if bidding_truncated:
                if "buying_truncated" not in partial_failures:
                    partial_failures.append("buying_truncated")
                retained_bidding = dict(base.get("bidding") or {})
                retained_bidding.update(fetched_bidding)
                bidding = retained_bidding
            else:
                bidding = fetched_bidding

            buying_success = not (watched_truncated or bidding_truncated)
            _stamp_section_attempt(
                SECTION_BUYING,
                success=buying_success,
                section_last_attempt=section_last_attempt,
                section_last_success=section_last_success,
                section_last_fetched=section_last_fetched,
            )

        if SECTION_SELLING in sections and selling_enabled:
            previous_selling = dict(base["selling"])
            previous_classification = dict(base.get("selling_classification") or {})
            want_modern_selling = _can_use_modern(
                ListingQuery.ACTIVE_TELEMETRY.value,
                (SCOPE_SELL_LISTING_READ,),
                capability=MODERN_CAPABILITY_LISTINGS,
            )
            fetched_selling: dict[str, dict[str, Any]] = {}
            selling_truncated = False
            if want_modern_selling:
                try:
                    (
                        fetched_selling,
                        selling_truncated,
                    ) = await self.async_fetch_modern_selling_listings()
                    section_providers["selling"] = "graphql"
                except EbayGraphQLPermissionError:
                    if capability_cache is not None:
                        capability_cache.fallback_reasons["selling"] = (
                            "permission_denied"
                        )
                    if not has_legacy_xml:
                        raise
                    selling_denied = (
                        capability_cache is not None
                        and capability_cache.is_denied(
                            f"trading:{SELLING_CALL_NAME}",
                            environment=env_name,
                            site_id=self.site_id,
                        )
                    )
                    if selling_denied:
                        selling_truncated = True
                        partial_failures.append("selling_trading_unavailable")
                        section_providers["selling"] = "unavailable"
                    else:
                        try:
                            (
                                fetched_selling,
                                selling_truncated,
                            ) = await self._fetch_selling_pages()
                            section_providers["selling"] = "trading_xml"
                        except EbayTradingOperationUnavailableError as exc:
                            _LOGGER.debug(
                                "Trading GetMyeBaySelling fallback unavailable error=%s",
                                _safe_exception_context(exc),
                            )
                            if capability_cache is not None:
                                capability_cache.fallback_reasons["selling"] = getattr(
                                    exc, "reason", "operation_decommissioned"
                                )
                            selling_truncated = True
                            partial_failures.append("selling_trading_unavailable")
                            section_providers["selling"] = "unavailable"
            elif has_legacy_xml:
                selling_denied = (
                    capability_cache is not None
                    and capability_cache.is_denied(
                        f"trading:{SELLING_CALL_NAME}",
                        environment=env_name,
                        site_id=self.site_id,
                    )
                )
                if selling_denied:
                    selling_truncated = True
                    partial_failures.append("selling_trading_unavailable")
                    section_providers["selling"] = "unavailable"
                else:
                    try:
                        (
                            fetched_selling,
                            selling_truncated,
                        ) = await self._fetch_selling_pages()
                        section_providers["selling"] = "trading_xml"
                    except EbayTradingOperationUnavailableError as exc:
                        _LOGGER.debug(
                            "Trading GetMyeBaySelling unavailable error=%s",
                            _safe_exception_context(exc),
                        )
                        if capability_cache is not None:
                            capability_cache.fallback_reasons["selling"] = getattr(
                                exc, "reason", "operation_decommissioned"
                            )
                        selling_truncated = True
                        partial_failures.append("selling_trading_unavailable")
                        section_providers["selling"] = "unavailable"
            else:
                selling_truncated = True
                partial_failures.append("selling_missing_scope")
                section_providers["selling"] = "unavailable"

            stabilize_estimated_end_times(fetched_selling, previous_selling)
            truncated_collections["selling"] = selling_truncated
            if selling_truncated:
                partial_failures.append("selling_truncated")
                retained_selling = dict(previous_selling)
                retained_selling.update(fetched_selling)
                selling = retained_selling
            else:
                selling = fetched_selling
            fetch_now = datetime.now(UTC)
            if _should_fetch_sold_unsold(
                previous_selling,
                selling,
                sold_unsold_last_fetched,
                now=fetch_now,
            ):
                has_order_or_commitment = bool(
                    (
                        (
                            enabled_capabilities is None
                            or MODERN_CAPABILITY_ORDERS in enabled_capabilities
                        )
                        and (
                            granted_set
                            & {SCOPE_SELL_ORDER_READ, SCOPE_FULFILLMENT_READONLY}
                        )
                    )
                    or (
                        (
                            enabled_capabilities is None
                            or MODERN_CAPABILITY_COMMITMENTS in enabled_capabilities
                        )
                        and (SCOPE_SELL_COMMITMENT_READ in granted_set)
                    )
                )
                want_modern_sold_unsold = (
                    _can_use_modern(
                        ListingQuery.ENDED_TELEMETRY.value,
                        (SCOPE_SELL_LISTING_READ,),
                        capability=MODERN_CAPABILITY_LISTINGS,
                    )
                    and has_order_or_commitment
                )
                try:
                    if want_modern_sold_unsold:
                        try:
                            (
                                new_classification,
                                sold_items_count,
                                unsold_items_count,
                                sold_unsold_truncated,
                            ) = await self.async_fetch_modern_sold_unsold_classification()
                            merged_classification: dict[str, str] = {}
                            for lid, status in new_classification.items():
                                if status == "unknown" and previous_classification.get(
                                    lid
                                ) in ("sold", "unsold"):
                                    merged_classification[lid] = (
                                        previous_classification[lid]
                                    )
                                else:
                                    merged_classification[lid] = status
                            selling_classification = merged_classification
                            sold_items_count = sum(
                                1
                                for status in selling_classification.values()
                                if status == "sold"
                            )
                            unsold_items_count = sum(
                                1
                                for status in selling_classification.values()
                                if status == "unsold"
                            )
                            section_providers["sold_unsold"] = "graphql"
                        except EbayGraphQLPermissionError:
                            if capability_cache is not None:
                                capability_cache.fallback_reasons["sold_unsold"] = (
                                    "permission_denied"
                                )
                            if not has_legacy_xml:
                                raise
                            (
                                selling_classification,
                                sold_items_count,
                                unsold_items_count,
                                sold_unsold_truncated,
                            ) = await self.async_fetch_sold_unsold_classification()
                            section_providers["sold_unsold"] = "trading_xml"
                    elif has_legacy_xml and not (
                        capability_cache is not None
                        and capability_cache.is_denied(
                            f"trading:{SELLING_CALL_NAME}",
                            environment=env_name,
                            site_id=self.site_id,
                        )
                    ):
                        (
                            selling_classification,
                            sold_items_count,
                            unsold_items_count,
                            sold_unsold_truncated,
                        ) = await self.async_fetch_sold_unsold_classification()
                        section_providers["sold_unsold"] = "trading_xml"
                    else:
                        sold_unsold_truncated = True
                        section_providers["sold_unsold"] = "unavailable"
                        if not selling_classification:
                            selling_classification = dict(
                                base.get("selling_classification") or {}
                            )
                        if sold_items_count is None:
                            sold_items_count = base.get("summary", {}).get(
                                "sold_items_count"
                            )
                        if unsold_items_count is None:
                            unsold_items_count = base.get("summary", {}).get(
                                "unsold_items_count"
                            )
                    truncated_collections["sold_unsold"] = sold_unsold_truncated
                    if (
                        sold_unsold_truncated
                        and section_providers.get("sold_unsold") != "unavailable"
                    ):
                        partial_failures.append("sold_unsold_truncated")
                    if not sold_unsold_truncated:
                        sold_unsold_last_fetched = fetch_now
                except EbayAuthError:
                    raise
                except (EbayError, aiohttp.ClientError, TimeoutError) as exc:
                    _LOGGER.debug(
                        "Optional sold/unsold classification failed error=%s",
                        _safe_exception_context(exc),
                    )
                    partial_failures.append("sold_unsold_classification")
                    # Preserve existing classification and counts on transient failure
                    if not selling_classification:
                        selling_classification = dict(
                            base.get("selling_classification") or {}
                        )
                    if sold_items_count is None:
                        sold_items_count = base.get("summary", {}).get(
                            "sold_items_count"
                        )
                    if unsold_items_count is None:
                        unsold_items_count = base.get("summary", {}).get(
                            "unsold_items_count"
                        )
                    truncated_collections["sold_unsold"] = True

            if has_legacy_xml and not (
                capability_cache is not None
                and capability_cache.is_denied(
                    f"trading:{SELLER_LIST_CALL_NAME}",
                    environment=env_name,
                    site_id=self.site_id,
                )
            ):
                try:
                    (
                        seller_list_views,
                        seller_list_views_truncated,
                    ) = await self._fetch_seller_list_views()
                    for item_id, views in seller_list_views.items():
                        if item_id in selling:
                            selling[item_id]["views"] = views
                    truncated_collections["seller_list_views"] = (
                        seller_list_views_truncated
                    )
                    if seller_list_views_truncated:
                        partial_failures.append("seller_list_views_truncated")
                    section_providers["views"] = "trading_xml"
                except (EbayError, aiohttp.ClientError, TimeoutError) as exc:
                    _LOGGER.debug(
                        "Optional GetSellerList views failed error=%s",
                        _safe_exception_context(exc),
                    )
                    partial_failures.append("seller_list_views")
                    # Preserve prior views on transient failure
                    for item_id in selling:
                        if (
                            item_id in previous_selling
                            and "views" in previous_selling[item_id]
                        ):
                            selling[item_id]["views"] = previous_selling[item_id][
                                "views"
                            ]
            else:
                # Modern GraphQL ListingV2 does not expose lifetime hit counts;
                # represent views honestly as None rather than substituting 30d analytics.
                section_providers["views"] = "unavailable"
                truncated_collections["seller_list_views"] = False

            want_modern_offers = _can_use_modern(
                ListingQuery.SELLER_NEGOTIATION_HISTORY.value,
                (SCOPE_SELL_OFFER_READ,),
                capability=MODERN_CAPABILITY_OFFERS,
            )
            if want_modern_offers:
                try:
                    (
                        active_offer_counts,
                        active_offers_truncated,
                    ) = await self.async_fetch_modern_active_offers()
                    for item_id in selling:
                        selling[item_id]["offers"] = active_offer_counts.get(item_id, 0)
                    truncated_collections["active_offers"] = active_offers_truncated
                    if active_offers_truncated:
                        partial_failures.append("active_offers_truncated")
                    section_providers["active_offers"] = "graphql"
                except EbayGraphQLPermissionError as exc:
                    if capability_cache is not None:
                        capability_cache.fallback_reasons["active_offers"] = (
                            "permission_denied"
                        )
                    if has_legacy_xml:
                        await self._fetch_legacy_best_offers_into(
                            selling,
                            previous_selling,
                            partial_failures,
                            truncated_collections,
                        )
                        section_providers["active_offers"] = "trading_xml"
                    else:
                        _LOGGER.debug(
                            "Modern sellerNegotiationHistory denied error=%s",
                            _safe_exception_context(exc),
                        )
                        partial_failures.append("active_offers")
                        for item_id in selling:
                            if (
                                item_id in previous_selling
                                and "offers" in previous_selling[item_id]
                            ):
                                selling[item_id]["offers"] = previous_selling[item_id][
                                    "offers"
                                ]
                except (EbayError, aiohttp.ClientError, TimeoutError) as exc:
                    _LOGGER.debug(
                        "Optional modern best offers failed error=%s",
                        _safe_exception_context(exc),
                    )
                    partial_failures.append("active_offers")
                    for item_id in selling:
                        if (
                            item_id in previous_selling
                            and "offers" in previous_selling[item_id]
                        ):
                            selling[item_id]["offers"] = previous_selling[item_id][
                                "offers"
                            ]
            elif has_legacy_xml and not (
                capability_cache is not None
                and capability_cache.is_denied(
                    f"trading:{BEST_OFFERS_CALL_NAME}",
                    environment=env_name,
                    site_id=self.site_id,
                )
            ):
                await self._fetch_legacy_best_offers_into(
                    selling,
                    previous_selling,
                    partial_failures,
                    truncated_collections,
                )
                section_providers["active_offers"] = "trading_xml"
            else:
                section_providers["active_offers"] = "unavailable"
                truncated_collections["active_offers"] = False
            selling_success = not (
                selling_truncated
                or truncated_collections.get("sold_unsold", False)
                or truncated_collections.get("seller_list_views", False)
                or truncated_collections.get("active_offers", False)
            )
            _stamp_section_attempt(
                SECTION_SELLING,
                success=selling_success,
                section_last_attempt=section_last_attempt,
                section_last_success=section_last_success,
                section_last_fetched=section_last_fetched,
            )

        if SECTION_ANALYTICS in sections and analytics_enabled and selling_enabled:
            analytics_ok = True
            if CONF_ANALYTICS_ENABLED in missing_by_feature:
                partial_failures.append("analytics_views_missing_scope")
                analytics_ok = False
            elif not capability_supported(
                self.site_id,
                SECTION_SPECS[SECTION_ANALYTICS].marketplace_capability or "",
            ):
                _LOGGER.debug(
                    "Skipping analytics traffic report; unsupported for site_id=%s",
                    self.site_id,
                )
                partial_failures.append("analytics_views_unsupported")
                analytics_ok = False
            else:
                try:
                    (
                        views_by_id,
                        analytics_partial,
                    ) = await self.async_fetch_analytics_views(list(selling))
                    for item_id, views in views_by_id.items():
                        if item_id in selling:
                            selling[item_id]["analytics_views_30d"] = views
                    if analytics_partial:
                        partial_failures.append("analytics_views")
                        analytics_ok = False
                        # Preserve prior analytics for items that could not be refreshed
                        for item_id in selling:
                            if (
                                "analytics_views_30d" not in selling[item_id]
                                and item_id in previous_selling
                                and "analytics_views_30d" in previous_selling[item_id]
                            ):
                                selling[item_id]["analytics_views_30d"] = (
                                    previous_selling[item_id]["analytics_views_30d"]
                                )
                except EbayAuthError:
                    raise
                except (EbayError, aiohttp.ClientError, TimeoutError) as exc:
                    _LOGGER.debug(
                        "Optional analytics views failed error=%s",
                        _safe_exception_context(exc),
                    )
                    partial_failures.append("analytics_views")
                    analytics_ok = False
                    for item_id in selling:
                        if (
                            item_id in previous_selling
                            and "analytics_views_30d" in previous_selling[item_id]
                        ):
                            selling[item_id]["analytics_views_30d"] = previous_selling[
                                item_id
                            ]["analytics_views_30d"]
            _stamp_section_attempt(
                SECTION_ANALYTICS,
                success=analytics_ok,
                section_last_attempt=section_last_attempt,
                section_last_success=section_last_success,
                section_last_fetched=section_last_fetched,
            )

        if SECTION_FULFILLMENT in sections and fulfillment_enabled:
            fulfillment_ok = True
            if CONF_FULFILLMENT_ENABLED in missing_by_feature:
                partial_failures.append("orders_missing_scope")
                partial_failures.append("payment_disputes_missing_scope")
                fulfillment_ok = False
            else:
                try:
                    orders_summary, orders_truncated = await self.async_fetch_orders()
                    seller_ops["orders"] = orders_summary
                    truncated_collections["orders"] = orders_truncated
                    if orders_truncated:
                        partial_failures.append("orders_truncated")
                except EbayAuthError:
                    raise
                except (EbayError, aiohttp.ClientError, TimeoutError) as exc:
                    _LOGGER.debug(
                        "Optional orders fetch failed error=%s",
                        _safe_exception_context(exc),
                    )
                    partial_failures.append("orders")
                    fulfillment_ok = False
                try:
                    (
                        disputes_summary,
                        disputes_truncated,
                    ) = await self.async_fetch_payment_disputes()
                    seller_ops["disputes"] = disputes_summary
                    truncated_collections["payment_disputes"] = disputes_truncated
                    if disputes_truncated:
                        partial_failures.append("payment_disputes_truncated")
                except EbayAuthError:
                    raise
                except (EbayError, aiohttp.ClientError, TimeoutError) as exc:
                    _LOGGER.debug(
                        "Optional payment disputes fetch failed error=%s",
                        _safe_exception_context(exc),
                    )
                    partial_failures.append("payment_disputes")
                    fulfillment_ok = False
            _stamp_section_attempt(
                SECTION_FULFILLMENT,
                success=fulfillment_ok,
                section_last_attempt=section_last_attempt,
                section_last_success=section_last_success,
                section_last_fetched=section_last_fetched,
            )

        if SECTION_SELLER_STANDARDS in sections and seller_standards_enabled:
            standards_ok = True
            if CONF_SELLER_STANDARDS_ENABLED in missing_by_feature:
                partial_failures.append("seller_standards_missing_scope")
                standards_ok = False
            else:
                try:
                    seller_ops["standards"] = await self.async_fetch_seller_standards()
                except EbayAuthError:
                    raise
                except (EbayError, aiohttp.ClientError, TimeoutError) as exc:
                    _LOGGER.debug(
                        "Optional seller standards fetch failed error=%s",
                        _safe_exception_context(exc),
                    )
                    partial_failures.append("seller_standards")
                    standards_ok = False
            _stamp_section_attempt(
                SECTION_SELLER_STANDARDS,
                success=standards_ok,
                section_last_attempt=section_last_attempt,
                section_last_success=section_last_success,
                section_last_fetched=section_last_fetched,
            )

        if SECTION_FEEDBACK in sections and feedback_enabled:
            feedback_ok = True
            if CONF_FEEDBACK_ENABLED in missing_by_feature:
                partial_failures.append("feedback_missing_scope")
                feedback_ok = False
            else:
                try:
                    seller_ops["feedback"] = await self.async_fetch_feedback()
                except EbayAuthError:
                    raise
                except EbayPartialFailure as exc:
                    failure = exc.category or "feedback"
                    _LOGGER.debug(
                        "Optional feedback fetch failed error=%s",
                        _safe_exception_context(exc),
                    )
                    partial_failures.append(failure)
                    feedback_ok = False
                except (EbayError, aiohttp.ClientError, TimeoutError) as exc:
                    _LOGGER.debug(
                        "Optional feedback fetch failed error=%s",
                        _safe_exception_context(exc),
                    )
                    partial_failures.append("feedback")
                    feedback_ok = False
            _stamp_section_attempt(
                SECTION_FEEDBACK,
                success=feedback_ok,
                section_last_attempt=section_last_attempt,
                section_last_success=section_last_success,
                section_last_fetched=section_last_fetched,
            )

        if SECTION_MESSAGES in sections and messages_enabled:
            messages_ok = True
            if CONF_MESSAGES_ENABLED in missing_by_feature:
                partial_failures.append("messages_missing_scope")
                messages_ok = False
            else:
                try:
                    (
                        messages_summary,
                        messages_truncated,
                    ) = await self.async_fetch_messages()
                    seller_ops["messages"] = messages_summary
                    truncated_collections["messages"] = messages_truncated
                    if messages_truncated:
                        partial_failures.append("messages_truncated")
                except EbayAuthError:
                    raise
                except (EbayError, aiohttp.ClientError, TimeoutError) as exc:
                    _LOGGER.debug(
                        "Optional messages fetch failed error=%s",
                        _safe_exception_context(exc),
                    )
                    partial_failures.append("messages")
                    messages_ok = False
            _stamp_section_attempt(
                SECTION_MESSAGES,
                success=messages_ok,
                section_last_attempt=section_last_attempt,
                section_last_success=section_last_success,
                section_last_fetched=section_last_fetched,
            )

        if SECTION_ACCOUNT_PRIVILEGES in sections and account_privileges_enabled:
            privileges_ok = True
            if CONF_ACCOUNT_PRIVILEGES_ENABLED in missing_by_feature:
                partial_failures.append("account_privileges_missing_scope")
                privileges_ok = False
            elif not capability_supported(
                self.site_id,
                SECTION_SPECS[SECTION_ACCOUNT_PRIVILEGES].marketplace_capability or "",
            ):
                _LOGGER.debug(
                    "Skipping account privileges; unsupported for site_id=%s",
                    self.site_id,
                )
                partial_failures.append("account_privileges_unsupported")
                privileges_ok = False
            else:
                try:
                    seller_ops[
                        "account_privileges"
                    ] = await self.async_fetch_account_privileges()
                except EbayAuthError:
                    raise
                except (EbayError, aiohttp.ClientError, TimeoutError) as exc:
                    _LOGGER.debug(
                        "Optional account privileges fetch failed error=%s",
                        _safe_exception_context(exc),
                    )
                    partial_failures.append("account_privileges")
                    privileges_ok = False
            _stamp_section_attempt(
                SECTION_ACCOUNT_PRIVILEGES,
                success=privileges_ok,
                section_last_attempt=section_last_attempt,
                section_last_success=section_last_success,
                section_last_fetched=section_last_fetched,
            )

        if SECTION_FINANCES in sections and finances_enabled:
            finances_ok = True
            if CONF_FINANCES_ENABLED in missing_by_feature:
                partial_failures.append("finances_missing_scope")
                finances_ok = False
            elif not capability_supported(
                self.site_id,
                SECTION_SPECS[SECTION_FINANCES].marketplace_capability or "",
            ):
                # Many marketplaces need digital request signing for Finances;
                # treat those as unsupported rather than attempting unsigned calls.
                _LOGGER.debug(
                    "Skipping finances; unsupported (signing may be required) for site_id=%s",
                    self.site_id,
                )
                partial_failures.append("finances_unsupported")
                finances_ok = False
            else:
                try:
                    seller_ops["finances"] = await self.async_fetch_finances()
                except EbayAuthError:
                    raise
                except (EbayError, aiohttp.ClientError, TimeoutError) as exc:
                    _LOGGER.debug(
                        "Optional finances fetch failed error=%s",
                        _safe_exception_context(exc),
                    )
                    partial_failures.append("finances")
                    finances_ok = False
            _stamp_section_attempt(
                SECTION_FINANCES,
                success=finances_ok,
                section_last_attempt=section_last_attempt,
                section_last_success=section_last_success,
                section_last_fetched=section_last_fetched,
            )

        if trading_sections:
            api_warnings = dedupe_trading_warnings(self._api_warnings)
        else:
            api_warnings = list(base.get("api_warnings") or [])
        if api_warnings and "trading_warning" not in partial_failures:
            partial_failures.append("trading_warning")

        # Keep missing-scope markers accurate even when a section was skipped.
        for feature_key, category in (
            (CONF_ANALYTICS_ENABLED, "analytics_views_missing_scope"),
            (CONF_FULFILLMENT_ENABLED, "orders_missing_scope"),
            (CONF_FULFILLMENT_ENABLED, "payment_disputes_missing_scope"),
            (CONF_SELLER_STANDARDS_ENABLED, "seller_standards_missing_scope"),
            (CONF_FEEDBACK_ENABLED, "feedback_missing_scope"),
            (CONF_MESSAGES_ENABLED, "messages_missing_scope"),
            (CONF_ACCOUNT_PRIVILEGES_ENABLED, "account_privileges_missing_scope"),
            (CONF_FINANCES_ENABLED, "finances_missing_scope"),
        ):
            if feature_key in missing_by_feature:
                if category not in partial_failures:
                    partial_failures.append(category)
            elif category in partial_failures:
                partial_failures = [c for c in partial_failures if c != category]

        partial_failure_details = merge_partial_failure_details(
            base.get("partial_failure_details"),
            self._partial_failure_details,
            partial_failures,
        )
        if self._last_api_failure is not None:
            last_api_failure: dict[str, Any] | None = self._last_api_failure.to_dict()
        elif (
            isinstance(previous_last_api_failure, dict)
            and previous_last_api_failure.get("mapped_category") in partial_failures
        ):
            last_api_failure = previous_last_api_failure
        else:
            last_api_failure = None

        now = datetime.now(UTC)
        summary = summarize_payload(
            watched,
            bidding,
            selling,
            ending_soon_threshold_seconds,
            section_providers=section_providers,
        )
        summary.update(_seller_ops_summary_keys(seller_ops))
        summary["sold_items_count"] = sold_items_count
        summary["unsold_items_count"] = unsold_items_count
        summary["sold_unsold_window_days"] = SOLD_UNSOLD_DURATION_DAYS
        summary["sold_unsold_last_fetched"] = (
            sold_unsold_last_fetched.isoformat()
            if isinstance(sold_unsold_last_fetched, datetime)
            else sold_unsold_last_fetched
        )
        summary["missing_scopes"] = missing_by_feature
        summary["missing_scope_features"] = missing_scope_features
        summary["section_last_fetched"] = {
            key: value.isoformat() if isinstance(value, datetime) else value
            for key, value in section_last_fetched.items()
        }
        summary["section_last_attempt"] = {
            key: value.isoformat() if isinstance(value, datetime) else value
            for key, value in section_last_attempt.items()
        }
        summary["section_last_success"] = {
            key: value.isoformat() if isinstance(value, datetime) else value
            for key, value in section_last_success.items()
        }
        sold_item_ids = sorted(
            item_id
            for item_id, status in selling_classification.items()
            if status == "sold"
        )
        unsold_item_ids = sorted(
            item_id
            for item_id, status in selling_classification.items()
            if status == "unsold"
        )
        if capability_cache is not None:
            capability_cache.last_provider_by_section.update(section_providers)

        _LOGGER.debug(
            "eBay API section refresh completed sections=%s watched_count=%s bidding_count=%s selling_count=%s partial_failures=%s truncated_collections=%s duration_ms=%.1f",
            sorted(sections),
            len(watched),
            len(bidding),
            len(selling),
            partial_failures,
            truncated_collections,
            _duration_ms(refresh_start),
        )
        return {
            "watched": watched,
            "bidding": bidding,
            "selling": selling,
            "seller_ops": seller_ops,
            "selling_classification": selling_classification,
            "sold_item_ids": sold_item_ids,
            "unsold_item_ids": unsold_item_ids,
            "summary": summary,
            "last_update": now,
            "last_successful_update": now,
            "partial_failures": partial_failures,
            "truncated_collections": truncated_collections,
            "api_warnings": api_warnings,
            "partial_failure_details": partial_failure_details,
            "last_api_failure": last_api_failure,
            "missing_scopes": missing_by_feature,
            "missing_scope_features": missing_scope_features,
            "section_last_fetched": section_last_fetched,
            "section_last_attempt": section_last_attempt,
            "section_last_success": section_last_success,
            "sold_unsold_last_fetched": sold_unsold_last_fetched,
            "section_providers": section_providers,
            "refreshed_sections": sorted(sections),
        }

    async def _fetch_legacy_best_offers_into(
        self,
        selling: dict[str, dict[str, Any]],
        previous_selling: dict[str, dict[str, Any]],
        partial_failures: list[str],
        truncated_collections: dict[str, bool],
    ) -> None:
        """Fetch active best-offer counts via legacy Trading ``GetBestOffers``."""
        try:
            page = 1
            total_pages = 1
            active_offer_counts: dict[str, int] = {}
            while page <= min(total_pages, BEST_OFFERS_MAX_PAGES):
                offers = await self.async_call_trading_api(
                    BEST_OFFERS_CALL_NAME, build_get_best_offers_xml(page=page)
                )
                total_pages = pagination_total_pages(offers)
                page_offers = active_offers_by_item_id(offers)
                for item_id, count in page_offers.items():
                    if item_id in selling:
                        active_offer_counts[item_id] = (
                            active_offer_counts.get(item_id, 0) + count
                        )
                _LOGGER.debug(
                    "Fetched active offers page=%s offer_item_count=%s total_pages=%s",
                    page,
                    len(page_offers),
                    total_pages,
                )
                page += 1
            for item_id, count in active_offer_counts.items():
                selling[item_id]["offers"] = count
            active_offers_truncated = total_pages > BEST_OFFERS_MAX_PAGES
            truncated_collections["active_offers"] = active_offers_truncated
            if active_offers_truncated:
                partial_failures.append("active_offers_truncated")
        except (EbayError, aiohttp.ClientError, TimeoutError) as exc:
            _LOGGER.debug(
                "Optional GetBestOffers failed error=%s",
                _safe_exception_context(exc),
            )
            partial_failures.append("active_offers")
            for item_id in selling:
                if (
                    item_id in previous_selling
                    and "offers" in previous_selling[item_id]
                ):
                    selling[item_id]["offers"] = previous_selling[item_id]["offers"]
