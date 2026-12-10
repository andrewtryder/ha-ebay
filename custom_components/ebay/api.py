"""Read-only eBay API client facade."""

from __future__ import annotations

import asyncio
from datetime import datetime
import logging
from typing import Any

import aiohttp

from .clients.buyer_provider import BuyerDataProvider
from .clients.capabilities import ApiCapabilityCache
from .clients.endpoints import endpoints_for
from .clients.errors import (
    EbayApiError,
    EbayAuthError,
    EbayAuthTransientError,
    EbayError,
    EbayParseError,
    EbayPartialFailure,
)
from .clients.graphql import GraphQLClientMixin, ListingQuery
from .clients.http import RestClientMixin
from .clients.resilience import graphql_cooldown_family
from .clients.rest_apis import RestApisClientMixin
from .clients.scopes import MODERN_READ_SCOPES, parse_scope_set
from .clients.trading import TradingClientMixin
from .const import (
    CONF_ACCOUNT_PRIVILEGES_ENABLED,
    CONF_ANALYTICS_ENABLED,
    CONF_BUYING_ENABLED,
    CONF_FEEDBACK_ENABLED,
    CONF_FINANCES_ENABLED,
    CONF_FULFILLMENT_ENABLED,
    CONF_MESSAGES_ENABLED,
    CONF_SELLER_STANDARDS_ENABLED,
    CONF_SELLING_ENABLED,
)
from .marketplace import accept_language_for_site
from .models import ApiFailure
from .section_fetch import SectionFetchMixin
from .sections import enabled_sections_for_options

__all__ = [
    "EbayApiClient",
    "EbayApiError",
    "EbayAuthError",
    "EbayAuthTransientError",
    "EbayError",
    "EbayParseError",
    "EbayPartialFailure",
]

_LOGGER = logging.getLogger(__name__)


class EbayApiClient(
    RestClientMixin,
    TradingClientMixin,
    GraphQLClientMixin,
    RestApisClientMixin,
    SectionFetchMixin,
):
    """Async read-only eBay API client."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        *,
        environment: str,
        client_id: str,
        client_secret: str,
        runame: str,
        refresh_token: str | None,
        site_id: str,
        oauth_session: Any | None = None,
        rate_limit_tracker: Any | None = None,
        retry_policy: Any | None = None,
        allow_trading_xml: bool = True,
        buyer_provider: BuyerDataProvider | None = None,
    ) -> None:
        self._session = session
        self._oauth_session = oauth_session
        self.environment = environment
        self.client_id = client_id
        self._client_secret = client_secret
        self.runame = runame
        self.refresh_token = refresh_token
        self.site_id = site_id
        self._endpoints = endpoints_for(environment)
        self._access_token: str | None = None
        self._access_token_expires_at: datetime | None = None
        # Cached authenticated eBay username for Feedback API user_id params.
        self._feedback_user_id: str | None = None
        self._granted_scopes: set[str] = set()
        self._api_warnings: list[dict[str, str | None]] = []
        self._partial_failure_details: list[dict[str, Any]] = []
        self._last_api_failure: ApiFailure | None = None
        self._accept_language = accept_language_for_site(site_id)
        self._token_refresh_lock: asyncio.Lock | None = None
        self._rate_limit_tracker = rate_limit_tracker
        self._retry_policy = retry_policy
        self._last_retry_count = 0
        self._capability_cache = ApiCapabilityCache()
        self._metadata_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._auth_state: str | None = None
        self._has_legacy_xml: bool | None = None
        self._allow_trading_xml: bool = bool(allow_trading_xml)
        self._allow_rest_browse: bool = True
        self._runtime_policy: str | None = None
        self._allow_modern: bool | None = None
        self._granted_scopes_explicit: bool = False
        self._granted_scopes_snapshot: set[str] | None = None
        self._enabled_modern_capabilities: list[str] | None = None
        self._modern_refresh_budget: dict[str, Any] | None = None
        self._token_response_scopes: set[str] | None = None
        self._buyer_provider: BuyerDataProvider | None = buyer_provider

    def get_modern_api_diagnostics(self) -> dict[str, Any]:
        """Return sanitized modern GraphQL/REST capability and cooldown diagnostics."""
        tracker = self.rate_limit_tracker
        graphql_cooldowns: dict[str, float] = {}
        for op in ListingQuery:
            family = graphql_cooldown_family(self.environment, op.value)
            remaining = tracker.cooldown_remaining(family, self.client_id)
            if remaining > 0.0:
                graphql_cooldowns[op.value] = round(remaining, 1)
        granted = getattr(self, "_granted_scopes", set()) or set()
        return {
            "auth_state": getattr(self, "_auth_state", None),
            "runtime_policy": getattr(self, "_runtime_policy", None),
            "allow_trading_xml": getattr(self, "_allow_trading_xml", True),
            "allow_rest_browse": getattr(self, "_allow_rest_browse", True),
            "active_providers": dict(self.capability_cache.last_provider_by_section),
            "denied_operations": self.capability_cache.denied_operations(),
            "fallback_reasons": dict(self.capability_cache.fallback_reasons),
            "graphql_cooldowns_seconds": graphql_cooldowns,
            "budget_usage": (
                tracker.budget_usage_snapshot(self.client_id)
                if callable(getattr(tracker, "budget_usage_snapshot", None))
                else {}
            ),
            "granted_modern_scopes": sorted(
                scope for scope in MODERN_READ_SCOPES if scope in granted
            ),
        }

    async def async_fetch_data(
        self,
        *,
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
        sections: set[str] | None = None,
        previous: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Fetch and normalize configured read-only telemetry.

        When ``sections`` is None, all enabled sections are fetched (full refresh).
        Otherwise only the requested sections are refreshed and merged into
        ``previous`` (or an empty shell).
        """
        self._granted_scopes = parse_scope_set(granted_scopes)
        enabled_sections = enabled_sections_for_options(
            {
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
        )
        due = enabled_sections if sections is None else (sections & enabled_sections)
        return await self.async_fetch_sections(
            due,
            previous=previous,
            buying_enabled=buying_enabled,
            selling_enabled=selling_enabled,
            analytics_enabled=analytics_enabled,
            fulfillment_enabled=fulfillment_enabled,
            seller_standards_enabled=seller_standards_enabled,
            feedback_enabled=feedback_enabled,
            messages_enabled=messages_enabled,
            account_privileges_enabled=account_privileges_enabled,
            finances_enabled=finances_enabled,
            modern_api_enabled=modern_api_enabled,
            modern_capabilities=modern_capabilities,
            auth_mode=auth_mode,
            allow_trading_xml=allow_trading_xml,
            browse_enrichment_enabled=browse_enrichment_enabled,
            ending_soon_threshold_seconds=ending_soon_threshold_seconds,
            granted_scopes=granted_scopes,
        )
