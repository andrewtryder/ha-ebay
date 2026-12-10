"""Swappable buyer watchlist and bidding data providers.

Isolates legacy Trading XML ``GetMyeBayBuying`` (``WatchList`` / ``BidList``)
behind a small provider interface so it can remain on Trading XML while
supported and be replaced cleanly if eBay introduces an unrestricted modern
buyer API in the future.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import logging
from typing import Any, Protocol

from ..const import MODERN_CAPABILITY_BIDDING, MODERN_CAPABILITY_WATCHLIST
from ..parsers.trading_builders import READ_ONLY_CALL_NAME
from ..parsers.xml import _safe_exception_context
from .errors import (
    EbayGraphQLPermissionError,
    EbayTradingOperationUnavailableError,
)
from .graphql import ListingQuery
from .scopes import SCOPE_BUY_AUCTION_READ, SCOPE_BUY_WATCHLIST_READ

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class BuyerDataResult:
    """Normalized buyer watchlist and bidding payload with provider metadata."""

    watched: dict[str, dict[str, Any]]
    bidding: dict[str, dict[str, Any]]
    watched_truncated: bool
    bidding_truncated: bool
    watched_provider: str
    bidding_provider: str
    partial_failures: tuple[str, ...] = ()


class BuyerDataProvider(Protocol):
    """Protocol for fetching normalized buyer watchlist and bidding items."""

    async def async_fetch_buying(self) -> BuyerDataResult:
        """Fetch watched and bidding items along with truncation and provider info."""


class TradingXmlBuyerProvider:
    """Fetch WatchList and BidList via Trading XML ``GetMyeBayBuying``."""

    def __init__(self, client: Any) -> None:
        self._client = client

    async def async_fetch_buying(
        self,
        *,
        include_watched: bool = True,
        include_bidding: bool = True,
    ) -> BuyerDataResult:
        """Fetch buyer lists via Trading XML, respecting cached decommission denials."""
        cache = getattr(self._client, "capability_cache", None)
        env_name = getattr(self._client, "environment", "")
        site_id = getattr(self._client, "site_id", "0")
        buying_denied = cache is not None and cache.is_denied(
            f"trading:{READ_ONLY_CALL_NAME}",
            environment=env_name,
            site_id=site_id,
        )
        if buying_denied:
            return BuyerDataResult(
                watched={},
                bidding={},
                watched_truncated=include_watched,
                bidding_truncated=include_bidding,
                watched_provider="unavailable" if include_watched else "",
                bidding_provider="unavailable" if include_bidding else "",
                partial_failures=("buying_trading_unavailable",),
            )
        try:
            (
                fetched_watched,
                fetched_bidding,
                watched_truncated,
                bidding_truncated,
            ) = await self._client._fetch_buying_pages()
        except EbayTradingOperationUnavailableError as exc:
            _LOGGER.debug(
                "Trading GetMyeBayBuying unavailable error=%s",
                _safe_exception_context(exc),
            )
            if cache is not None:
                reason = getattr(exc, "reason", "operation_decommissioned")
                if include_watched:
                    cache.fallback_reasons["watched"] = reason
                if include_bidding:
                    cache.fallback_reasons["bidding"] = reason
            return BuyerDataResult(
                watched={},
                bidding={},
                watched_truncated=include_watched,
                bidding_truncated=include_bidding,
                watched_provider="unavailable" if include_watched else "",
                bidding_provider="unavailable" if include_bidding else "",
                partial_failures=("buying_trading_unavailable",),
            )
        return BuyerDataResult(
            watched=fetched_watched if include_watched else {},
            bidding=fetched_bidding if include_bidding else {},
            watched_truncated=watched_truncated if include_watched else False,
            bidding_truncated=bidding_truncated if include_bidding else False,
            watched_provider="trading_xml" if include_watched else "",
            bidding_provider="trading_xml" if include_bidding else "",
        )


class GraphQLBuyerProvider:
    """Fetch WatchList and BidList via GraphQL ``userWatchList`` / ``userBiddingActivity``."""

    def __init__(self, client: Any) -> None:
        self._client = client

    async def async_fetch_watchlist(self) -> tuple[dict[str, dict[str, Any]], bool]:
        """Fetch watched listings via GraphQL."""
        return await self._client.async_fetch_modern_watchlist()

    async def async_fetch_bidding(self) -> tuple[dict[str, dict[str, Any]], bool]:
        """Fetch active auction bids via GraphQL."""
        return await self._client.async_fetch_modern_bidding()


class ScopeAwareBuyerDataProvider:
    """Route buyer WatchList/BidList to GraphQL only when token scopes permit, else Trading XML."""

    def __init__(
        self,
        client: Any,
        *,
        can_use_modern: Callable[..., bool],
        has_legacy_xml: bool,
        trading_provider: TradingXmlBuyerProvider | None = None,
        graphql_provider: GraphQLBuyerProvider | None = None,
    ) -> None:
        self._client = client
        self._can_use_modern = can_use_modern
        self._has_legacy_xml = has_legacy_xml
        self._trading = trading_provider or TradingXmlBuyerProvider(client)
        self._graphql = graphql_provider or GraphQLBuyerProvider(client)

    async def async_fetch_buying(self) -> BuyerDataResult:
        """Fetch buyer data using GraphQL only when granted scopes allow; else fall back to XML."""
        want_modern_watched = self._can_use_modern(
            ListingQuery.USER_WATCH_LIST.value,
            (SCOPE_BUY_WATCHLIST_READ,),
            capability=MODERN_CAPABILITY_WATCHLIST,
        )
        want_modern_bidding = self._can_use_modern(
            ListingQuery.USER_BIDDING_ACTIVITY.value,
            (SCOPE_BUY_AUCTION_READ,),
            capability=MODERN_CAPABILITY_BIDDING,
        )
        if not want_modern_watched and not want_modern_bidding:
            if self._has_legacy_xml:
                return await self._trading.async_fetch_buying()
            return BuyerDataResult(
                watched={},
                bidding={},
                watched_truncated=True,
                bidding_truncated=True,
                watched_provider="unavailable",
                bidding_provider="unavailable",
                partial_failures=("buying_missing_scope",),
            )

        cache = getattr(self._client, "capability_cache", None)
        fetched_watched: dict[str, dict[str, Any]] = {}
        fetched_bidding: dict[str, dict[str, Any]] = {}
        watched_truncated = False
        bidding_truncated = False
        watched_provider = ""
        bidding_provider = ""
        need_xml_watched = False
        need_xml_bidding = False

        if want_modern_watched:
            try:
                (
                    fetched_watched,
                    watched_truncated,
                ) = await self._graphql.async_fetch_watchlist()
                watched_provider = "graphql"
            except EbayGraphQLPermissionError:
                if cache is not None:
                    cache.fallback_reasons["watched"] = "permission_denied"
                if not self._has_legacy_xml:
                    raise
                need_xml_watched = True
        elif self._has_legacy_xml:
            need_xml_watched = True
        else:
            watched_truncated = True
            watched_provider = "unavailable"

        if want_modern_bidding:
            try:
                (
                    fetched_bidding,
                    bidding_truncated,
                ) = await self._graphql.async_fetch_bidding()
                bidding_provider = "graphql"
            except EbayGraphQLPermissionError:
                if cache is not None:
                    cache.fallback_reasons["bidding"] = "permission_denied"
                if not self._has_legacy_xml:
                    raise
                need_xml_bidding = True
        elif self._has_legacy_xml:
            need_xml_bidding = True
        else:
            bidding_truncated = True
            bidding_provider = "unavailable"

        partial_failures: tuple[str, ...] = ()
        if need_xml_watched or need_xml_bidding:
            xml_result = await self._trading.async_fetch_buying(
                include_watched=need_xml_watched,
                include_bidding=need_xml_bidding,
            )
            if need_xml_watched:
                fetched_watched = xml_result.watched
                watched_truncated = xml_result.watched_truncated
                watched_provider = xml_result.watched_provider
            if need_xml_bidding:
                fetched_bidding = xml_result.bidding
                bidding_truncated = xml_result.bidding_truncated
                bidding_provider = xml_result.bidding_provider
            partial_failures = xml_result.partial_failures

        return BuyerDataResult(
            watched=fetched_watched,
            bidding=fetched_bidding,
            watched_truncated=watched_truncated,
            bidding_truncated=bidding_truncated,
            watched_provider=watched_provider,
            bidding_provider=bidding_provider,
            partial_failures=partial_failures,
        )
