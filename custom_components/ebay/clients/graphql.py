"""Read-only eBay GraphQL transport and modernized account/listing readers.

All query documents are fixed, allowlisted, read-only operations verified against
eBay's official federated GraphQL schema (eBay_Graph.graphqls). No mutations or
arbitrary GraphQL documents are permitted.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, UTC
from enum import StrEnum
import json
import logging
import time
from typing import Any

import aiohttp

from ..marketplace import marketplace_id_for_site
from ..parsers.modern_items import (
    classify_modern_sold_unsold,
    extract_listing_id,
    normalize_modern_bidding_item,
    normalize_modern_selling_listing,
    normalize_modern_watched_item,
    parse_seller_negotiation_active_offers,
    rest_item_id_for_listing,
)
from ..parsers.xml import _to_int
from .capabilities import ApiCapabilityCache
from .errors import (
    EbayApiError,
    EbayAuthError,
    EbayGraphQLPermissionError,
    EbayGraphQLRateLimitError,
    EbayParseError,
)
from .resilience import (
    BoundedRetryPolicy,
    graphql_budget_bucket,
    graphql_cooldown_family,
    parse_retry_after,
)
from .scopes import (
    CORE_SCOPE,
    SCOPE_FULFILLMENT_READONLY,
    SCOPE_SELL_COMMITMENT_READ,
    SCOPE_SELL_ORDER_READ,
)

_LOGGER = logging.getLogger(__name__)
_MAX_PAGES = 20
_PAGE_SIZE = 100
_BIDDING_PAGE_SIZE = 20
_OFFER_PAGE_SIZE = 50
_ORDER_PAGE_SIZE = 50
_DETAIL_CONCURRENCY = 4
_MAX_DETAIL_CALLS_PER_POLL = 25
_METADATA_CACHE_TTL_SECONDS = 300.0
_METADATA_CACHE_MAX_ENTRIES = 500
_MAX_MODERN_REQUESTS_PER_REFRESH = 60
_BROWSE_BUDGET_PER_REFRESH = 20

_LISTING_V2_FIELDS = """
listingId
marketplace
relistParentListingId
sellerProduct {
  title
  ebayGeneratedTitle
  images {
    ebayImageUrl
    externalImageUrl
    order
  }
}
unansweredQuestions {
  count
}
listingTerms {
  listingFormat
  totalQuantityAvailable
  lifecycleTerms {
    listingStatus
    actualEndAt
    scheduledEndAt
    startAt
    endListingReason
  }
}
items {
  itemId
  itemIdRestReference
  sku
  itemTerms {
    availability {
      quantityAvailable
      quantitySold
    }
    pricingTerms {
      fixedPrice {
        original { value currency }
        converted { value currency }
      }
      auctionPrice {
        startingBidPrice {
          original { value currency }
          converted { value currency }
        }
      }
    }
  }
  auctionDataSummary {
    endAtOrAfter
    biddingEndedAt
    leadingBid {
      bidAmount {
        original { value currency }
        converted { value currency }
      }
    }
    bidStatistics {
      userSubmittedBidCount
    }
  }
  itemOfferOverview {
    negotiationCount
  }
}
"""

_GRAPHQL_RATE_LIMIT_CODES = frozenset(
    {"RATE_LIMITED", "THROTTLED", "TOO_MANY_REQUESTS"}
)
_GRAPHQL_AUTH_CODES = frozenset(
    {"UNAUTHENTICATED", "INVALID_TOKEN", "TOKEN_EXPIRED", "EXPIRED_TOKEN"}
)
_GRAPHQL_PERMISSION_CODES = frozenset(
    {
        "FORBIDDEN",
        "PERMISSION_DENIED",
        "ACCESS_DENIED",
        "INSUFFICIENT_SCOPE",
        "UNAUTHORIZED_SCOPE",
        "UNAUTHORIZED",
    }
)
_GRAPHQL_VALIDATION_CODES = frozenset(
    {"QUERY_COMPLEXITY_EXCEEDED", "VALIDATION_ERROR", "BAD_USER_INPUT"}
)
_GRAPHQL_TRANSIENT_CODES = frozenset(
    {"INTERNAL_SERVER_ERROR", "SERVICE_UNAVAILABLE", "BAD_GATEWAY", "GATEWAY_TIMEOUT"}
)


class ListingQuery(StrEnum):
    """Allowlisted, read-only eBay GraphQL operations."""

    ACTIVE = "ActiveListings"
    ENDED = "EndedListings"
    DETAILS = "ListingDetails"
    ACTIVE_TELEMETRY = "ActiveListingsTelemetry"
    ENDED_TELEMETRY = "EndedListingsTelemetry"
    USER_WATCH_LIST = "UserWatchList"
    USER_BIDDING_ACTIVITY = "UserBiddingActivity"
    SELLER_NEGOTIATION_HISTORY = "SellerNegotiationHistory"
    CURRENT_USER = "CurrentUser"
    SELLER_ORDERS = "SellerOrders"
    SELLER_COMMITMENTS = "SellerCommitments"


GraphQLOperation = ListingQuery


_QUERIES: dict[ListingQuery, str] = {
    ListingQuery.ACTIVE: """
query ActiveListings($input: SellerActiveListingSearchInput) {
  sellerListingSearch {
    activeListings(searchInput: $input) {
      __typename
      ... on SellerListings {
        listings { listingId }
        pagination { nextCursor totalElements totalPages }
      }
    }
  }
}
""",
    ListingQuery.ENDED: """
query EndedListings($input: SellerEndedListingSearchInput) {
  sellerListingSearch {
    endedListings(searchInput: $input) {
      __typename
      ... on SellerListings {
        listings { listingId }
        pagination { nextCursor totalElements totalPages }
      }
    }
  }
}
""",
    ListingQuery.DETAILS: f"""
query ListingDetails($input: SellerListingsInput!) {{
  sellerListings(input: $input) {{
    __typename
    ... on ListingsSuccess {{
      listings {{
        __typename
        ... on ListingSuccess {{
          listingId
          listing {{
{_LISTING_V2_FIELDS}
          }}
        }}
        ... on ListingPartialSuccess {{
          listingId
          listing {{
{_LISTING_V2_FIELDS}
          }}
          errors {{ errorCode errorMessage }}
        }}
      }}
    }}
    ... on ListingIdsMaxLimitError {{
      errorCode
      errorMessage
      maxAllowed
    }}
  }}
}}
""",
    ListingQuery.ACTIVE_TELEMETRY: f"""
query ActiveListingsTelemetry($input: SellerActiveListingSearchInput) {{
  sellerListingSearch {{
    activeListings(searchInput: $input) {{
      __typename
      ... on SellerListings {{
        listings {{
          listingId
          listing {{
{_LISTING_V2_FIELDS}
          }}
        }}
        pagination {{ nextCursor totalElements totalPages }}
      }}
      ... on SellerListingSearchInvalidInput {{
        errorCode
        errorMessage
      }}
    }}
  }}
}}
""",
    ListingQuery.ENDED_TELEMETRY: """
query EndedListingsTelemetry($input: SellerEndedListingSearchInput) {
  sellerListingSearch {
    endedListings(searchInput: $input) {
      __typename
      ... on SellerListings {
        listings {
          listingId
          listing {
            listingId
            listingTerms {
              totalQuantityAvailable
              lifecycleTerms {
                listingStatus
                actualEndAt
                endListingReason
              }
            }
            items {
              itemId
              itemTerms {
                availability {
                  quantityAvailable
                  quantitySold
                }
              }
            }
          }
        }
        pagination { nextCursor totalElements totalPages }
      }
      ... on SellerListingSearchInvalidInput {
        errorCode
        errorMessage
      }
    }
  }
}
""",
    ListingQuery.USER_WATCH_LIST: """
query UserWatchList($input: UserWatchListInput) {
  userWatchList(input: $input) {
    items {
      startedWatchingAt
      startedWatchingPrice {
        original { value currency }
        converted { value currency }
      }
      item {
        itemId
        itemIdRestReference
        itemTerms {
          availability {
            quantityAvailable
            quantitySold
          }
          pricingTerms {
            fixedPrice {
              original { value currency }
              converted { value currency }
            }
            auctionPrice {
              startingBidPrice {
                original { value currency }
                converted { value currency }
              }
            }
          }
        }
        auctionDataSummary {
          endAtOrAfter
          biddingEndedAt
          leadingBid {
            bidAmount {
              original { value currency }
              converted { value currency }
            }
          }
          bidStatistics {
            userSubmittedBidCount
          }
        }
      }
    }
    pagination {
      nextCursor
      previousCursor
    }
    watchListCount
    watchListMaximum
  }
}
""",
    ListingQuery.USER_BIDDING_ACTIVITY: """
query UserBiddingActivity($input: UserBiddingActivityInput!) {
  userBiddingActivity(input: $input) {
    auctions {
      itemId
      itemIdRestReference
      itemTerms {
        pricingTerms {
          auctionPrice {
            startingBidPrice {
              original { value currency }
              converted { value currency }
            }
          }
        }
      }
      auctionDataSummary {
        itemId
        endAtOrAfter
        biddingEndedAt
        leadingBid {
          bidAmount {
            original { value currency }
            converted { value currency }
          }
        }
        bidStatistics {
          userSubmittedBidCount
        }
        bidderAuctionDetails {
          maxBid {
            original { value currency }
            converted { value currency }
          }
          userBiddingStatus
        }
      }
    }
    paginationOutput {
      nextCursor
      previousCursor
    }
  }
}
""",
    ListingQuery.SELLER_NEGOTIATION_HISTORY: """
query SellerNegotiationHistory($input: SellerNegotiationHistoryInput!) {
  sellerNegotiationHistory(input: $input) {
    __typename
    ... on SellerNegotiationHistorySuccess {
      itemNegotiations {
        item {
          itemId
          itemIdRestReference
        }
        negotiations {
          negotiationId
          latestOffer {
            offerId
            status
            offerCreatorRole
            quantity
            createdAt
            updatedAt
            expiresAt
          }
        }
      }
      pagination {
        nextCursor
        previousCursor
      }
    }
  }
}
""",
    ListingQuery.CURRENT_USER: """
query CurrentUser {
  user {
    userId
    username
    registrationMarketPlace
    userIdChanged
  }
}
""",
    ListingQuery.SELLER_ORDERS: """
query SellerOrders($input: OrdersInput!) {
  orders {
    sellerOrders(input: $input) {
      orders {
        orderId
        orderState {
          __typename
          ... on OrderConfirmed {
            fundingState { __typename }
            cancelState { __typename }
            fulfillmentState { __typename }
          }
        }
        confirmedAt
        placedAt
        updatedAt
        orderLineItems {
          orderLineItemId
          lineItem {
            __typename
            ... on ContractListingItem {
              quantity
              item {
                itemId
                itemIdRestReference
              }
            }
          }
        }
      }
      pagination {
        nextCursor
        previousCursor
      }
    }
  }
}
""",
    ListingQuery.SELLER_COMMITMENTS: """
query SellerCommitments($input: ItemCommitmentsInput!) {
  itemCommitments {
    sellerItemCommitments(input: $input) {
      itemCommitments {
        itemCommitmentId
        state {
          __typename
          ... on ItemCommitmentActive {
            fundingState { __typename }
            cancelState { __typename }
            fulfillmentState { __typename }
          }
        }
        createdAt
        lineItem {
          quantity
          item {
            itemId
            itemIdRestReference
          }
        }
      }
      pagination {
        nextCursor
        previousCursor
      }
    }
  }
}
""",
}


def _safe_error_code(raw: Any) -> str | None:
    """Return a safe symbolic error code without arbitrary remote prose."""
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned or len(cleaned) > 64:
        return None
    if all(c.isalnum() or c in "_-." for c in cleaned):
        return cleaned.upper()
    return None


def _classify_graphql_errors(
    errors: list[Any],
) -> tuple[str, str | None, int | None]:
    """Classify HTTP 200 GraphQL execution errors using safe symbolic metadata only."""
    for err in errors:
        if not isinstance(err, dict):
            continue
        ext = err.get("extensions")
        if not isinstance(ext, dict):
            ext = {}
        http_status = _to_int(ext.get("httpStatus") or ext.get("status"))
        candidates = (
            _safe_error_code(ext.get("code")),
            _safe_error_code(ext.get("classification")),
            _safe_error_code(ext.get("errorCode")),
            _safe_error_code(err.get("code")),
        )
        codes = [c for c in candidates if c is not None]
        primary_code = codes[0] if codes else None

        if http_status == 429 or any(c in _GRAPHQL_RATE_LIMIT_CODES for c in codes):
            return "rate_limited", primary_code, 429
        if http_status == 401 or any(c in _GRAPHQL_AUTH_CODES for c in codes):
            return "auth", primary_code, 401
        if http_status == 403 or any(c in _GRAPHQL_PERMISSION_CODES for c in codes):
            return "permission", primary_code, 403
        if http_status == 400 or any(c in _GRAPHQL_VALIDATION_CODES for c in codes):
            return "validation", primary_code, 400
        if http_status in {500, 502, 503, 504} or any(
            c in _GRAPHQL_TRANSIENT_CODES for c in codes
        ):
            return "transient", primary_code, http_status or 503
    return "execution", None, None


def _next_cursor_from_paging(
    paging: dict[str, Any] | None,
    seen_cursors: set[str],
    *,
    error_label: str,
) -> str | None:
    """Validate and return the next pagination cursor, or None when exhausted."""
    if paging is None:
        return None
    cursor = paging.get("nextCursor")
    if cursor is None or cursor == "":
        return None
    if not isinstance(cursor, str) or cursor in seen_cursors:
        raise EbayParseError(f"Invalid eBay {error_label} pagination cursor")
    seen_cursors.add(cursor)
    return cursor


class GraphQLClientMixin:
    """Read-only GraphQL transport and normalized buyer/seller/identity queries."""

    @property
    def capability_cache(self) -> ApiCapabilityCache:
        """Return the per-client ApiCapabilityCache instance."""
        cache = getattr(self, "_capability_cache", None)
        if cache is None:
            cache = ApiCapabilityCache()
            self._capability_cache = cache
        return cache

    def _begin_modern_refresh_budget(
        self,
        *,
        max_requests: int = _MAX_MODERN_REQUESTS_PER_REFRESH,
        browse_max: int = _BROWSE_BUDGET_PER_REFRESH,
    ) -> None:
        """Initialize per-refresh aggregate GraphQL/Browse request budgets."""
        self._modern_refresh_budget = {
            "remaining": max_requests,
            "browse_remaining": browse_max,
            "browse_attempted": set(),
            "exhausted": False,
        }

    def _end_modern_refresh_budget(self) -> None:
        """Clear per-refresh request budget state after section refresh."""
        self._modern_refresh_budget = None

    def _consume_modern_request_budget(
        self,
        *,
        operation: ListingQuery | None = None,
        browse: bool = False,
    ) -> bool:
        """Consume one request from active refresh and cumulative hourly/daily budgets."""
        budget = getattr(self, "_modern_refresh_budget", None)
        if isinstance(budget, dict):
            if budget.get("remaining", 0) <= 0:
                budget["exhausted"] = True
                return False
            if browse and budget.get("browse_remaining", 0) <= 0:
                return False
        tracker = getattr(self, "rate_limit_tracker", None)
        if tracker is not None and callable(
            getattr(tracker, "can_consume_budget", None)
        ):
            bucket = (
                "browse.get_item"
                if browse
                else (
                    graphql_budget_bucket(operation.value)
                    if operation is not None
                    else None
                )
            )
            if bucket and not tracker.can_consume_budget(
                bucket, getattr(self, "client_id", None)
            ):
                if isinstance(budget, dict):
                    budget["exhausted"] = True
                return False
        if isinstance(budget, dict):
            budget["remaining"] -= 1
            if browse:
                budget["browse_remaining"] -= 1
        return True

    def _metadata_cache_dict(self) -> dict[str, tuple[float, dict[str, Any]]]:
        """Return the per-client short-TTL metadata cache."""
        cache = getattr(self, "_metadata_cache", None)
        if cache is None:
            cache = {}
            self._metadata_cache = cache
        return cache

    def _get_cached_metadata(self, key: str) -> dict[str, Any] | None:
        entry = self._metadata_cache_dict().get(key)
        if entry is None:
            return None
        expires_at, data = entry
        if time.monotonic() >= expires_at:
            self._metadata_cache_dict().pop(key, None)
            return None
        return data

    def _set_cached_metadata(self, key: str, data: dict[str, Any]) -> None:
        cache = self._metadata_cache_dict()
        now = time.monotonic()
        if len(cache) >= _METADATA_CACHE_MAX_ENTRIES:
            expired = [k for k, (exp, _v) in cache.items() if now >= exp]
            for k in expired:
                cache.pop(k, None)
            while len(cache) >= _METADATA_CACHE_MAX_ENTRIES:
                oldest_key = next(iter(cache))
                cache.pop(oldest_key, None)
        cache[key] = (
            now + _METADATA_CACHE_TTL_SECONDS,
            data,
        )

    async def _async_graphql_query(
        self, operation: ListingQuery, variables: dict[str, Any]
    ) -> dict[str, Any]:
        """Execute an allowlisted read-only query with bounded retries and one auth refresh."""
        if not isinstance(operation, ListingQuery):
            raise ValueError("Unsupported GraphQL operation")
        if not isinstance(variables, dict):
            raise ValueError("GraphQL variables must be a mapping")
        marketplace = marketplace_id_for_site(self.site_id)
        if marketplace is None:
            raise EbayApiError("Unsupported GraphQL marketplace")
        policy = getattr(self, "retry_policy", None) or BoundedRetryPolicy()
        family = graphql_cooldown_family(self.environment, operation.value)
        tracker = self.rate_limit_tracker
        if tracker.is_throttled(family, self.client_id):
            raise EbayGraphQLRateLimitError(
                "eBay GraphQL operation in cooldown",
                retry_after=tracker.cooldown_remaining(family, self.client_id),
            )
        refreshed = False
        try:
            async with asyncio.timeout(policy.total_timeout):
                for attempt in range(policy.max_retries + 1):
                    if attempt > 0:
                        self._last_retry_count = (
                            getattr(self, "_last_retry_count", 0) + 1
                        )
                    token = await self.async_get_access_token()
                    try:
                        return await self._async_graphql_once(
                            operation, variables, marketplace, token, family
                        )
                    except EbayAuthError:
                        if refreshed or attempt == policy.max_retries:
                            raise
                        refreshed = True
                        await self.async_refresh_access_token(failed_token=token)
                        continue
                    except EbayGraphQLPermissionError, EbayGraphQLRateLimitError:
                        raise
                    except EbayApiError as exc:
                        if exc.status not in {500, 502, 503, 504}:
                            raise
                        if attempt == policy.max_retries:
                            raise
                    except aiohttp.ClientError, TimeoutError:
                        if attempt == policy.max_retries:
                            raise EbayApiError(
                                "eBay GraphQL transport failed"
                            ) from None
                    await policy.async_wait(policy.compute_backoff(attempt))
        except TimeoutError:
            raise EbayApiError(
                "eBay GraphQL request budget exhausted", status=504
            ) from None
        raise EbayApiError("eBay GraphQL retry budget exhausted")

    async def _async_graphql_once(
        self,
        operation: ListingQuery,
        variables: dict[str, Any],
        marketplace: str,
        token: str,
        family: str,
    ) -> dict[str, Any]:
        """Execute a single GraphQL POST; reject errors and never log remote prose."""
        headers = {
            "Authorization": f"Bearer {token}",
            "X-EBAY-C-MARKETPLACE-ID": marketplace,
            "Content-Type": "application/json",
        }
        accept_lang = getattr(self, "_accept_language", None)
        if accept_lang:
            headers["Accept-Language"] = accept_lang
        tracker = self.rate_limit_tracker
        if callable(getattr(tracker, "try_consume_budget", None)):
            allowed, reason = tracker.try_consume_budget(
                graphql_budget_bucket(operation.value),
                getattr(self, "client_id", None),
            )
            if not allowed:
                raise EbayGraphQLRateLimitError(
                    f"eBay GraphQL local {reason} for {operation.value}",
                    retry_after=60.0,
                )
        async with self._session.post(
            self._endpoints.graphql,
            headers=headers,
            json={
                "query": _QUERIES[operation],
                "operationName": operation.value,
                "variables": variables,
            },
            timeout=aiohttp.ClientTimeout(total=30),
            allow_redirects=False,
        ) as response:
            status = response.status
            if status == 401:
                raise EbayAuthError(
                    "eBay GraphQL authentication failed", failed_token=token
                )
            if status == 403:
                self.capability_cache.mark_denied(
                    operation.value,
                    "http_403",
                    environment=self.environment,
                    site_id=self.site_id,
                )
                _LOGGER.debug(
                    "eBay GraphQL forbidden operation=%s status=403", operation.value
                )
                raise EbayGraphQLPermissionError(
                    "eBay GraphQL operation forbidden", error_code="HTTP_403"
                )
            if status == 429:
                delay = parse_retry_after(
                    response.headers.get("Retry-After"), default_delay=60.0
                )
                self.rate_limit_tracker.record_throttled(family, delay, self.client_id)
                raise EbayGraphQLRateLimitError(
                    "eBay GraphQL operation rate limited", retry_after=delay
                )
            if status != 200:
                raise EbayApiError("eBay GraphQL HTTP failure", status=status)
            try:
                payload = await response.json()
            except json.JSONDecodeError, UnicodeDecodeError, aiohttp.ContentTypeError:
                raise EbayParseError("Invalid eBay GraphQL JSON") from None
        if not isinstance(payload, dict):
            raise EbayParseError("Invalid eBay GraphQL response")
        errors = payload.get("errors")
        if errors:
            kind, code, err_status = _classify_graphql_errors(
                errors if isinstance(errors, list) else []
            )
            _LOGGER.debug(
                "eBay GraphQL execution failed operation=%s kind=%s code=%s",
                operation.value,
                kind,
                code,
            )
            if kind == "rate_limited":
                self.rate_limit_tracker.record_throttled(family, 60.0, self.client_id)
                raise EbayGraphQLRateLimitError(
                    "eBay GraphQL operation rate limited", retry_after=60.0
                )
            if kind == "auth":
                raise EbayAuthError(
                    "eBay GraphQL authentication failed", failed_token=token
                )
            if kind == "permission":
                self.capability_cache.mark_denied(
                    operation.value,
                    code or "forbidden",
                    environment=self.environment,
                    site_id=self.site_id,
                )
                raise EbayGraphQLPermissionError(
                    "eBay GraphQL operation forbidden", error_code=code
                )
            if err_status is not None:
                raise EbayApiError("eBay GraphQL execution failed", status=err_status)
            raise EbayApiError("eBay GraphQL execution failed")
        data = payload.get("data")
        if not isinstance(data, dict):
            raise EbayParseError("Missing eBay GraphQL data")
        return data

    # ------------------------------------------------------------------
    # Seller Listing Discovery & Details
    # ------------------------------------------------------------------

    async def async_fetch_modern_listing_ids(
        self, *, ended: bool = False
    ) -> tuple[set[str], bool]:
        """Return seller listing IDs and an explicit truncation flag."""
        operation = ListingQuery.ENDED if ended else ListingQuery.ACTIVE
        field = "endedListings" if ended else "activeListings"
        listing_ids: set[str] = set()
        pagination: dict[str, Any] = {"maxPageSize": _PAGE_SIZE}
        seen_cursors: set[str] = set()
        for page in range(_MAX_PAGES):
            if not self._consume_modern_request_budget(operation=operation):
                return listing_ids, True
            data = await self._async_graphql_query(
                operation, {"input": {"pagination": pagination}}
            )
            search = data.get("sellerListingSearch")
            result = search.get(field) if isinstance(search, dict) else None
            if (
                not isinstance(result, dict)
                or result.get("__typename") != "SellerListings"
            ):
                raise EbayParseError("Unexpected eBay listing search result")
            listings = result.get("listings")
            paging = result.get("pagination")
            if listings is None and paging is None:
                return listing_ids, False
            if not isinstance(listings, list):
                raise EbayParseError("Incomplete eBay listing search result")
            if paging is None:
                if listings:
                    raise EbayParseError("Incomplete eBay listing search result")
                return listing_ids, False
            if not isinstance(paging, dict):
                raise EbayParseError("Incomplete eBay listing search result")
            for listing in listings:
                item_id = (
                    listing.get("listingId") if isinstance(listing, dict) else None
                )
                if not isinstance(item_id, str) or not item_id.isdecimal():
                    raise EbayParseError("Invalid eBay listing identifier")
                listing_ids.add(item_id)
            total = paging.get("totalElements")
            if total is not None and (type(total) is not int or total < 0):
                raise EbayParseError("Invalid eBay listing total")
            cursor = _next_cursor_from_paging(
                paging, seen_cursors, error_label="listing"
            )
            if cursor is None:
                truncated = total is not None and len(listing_ids) != total
                return listing_ids, truncated
            pagination = {"pageCursor": cursor, "pageIndex": page + 1}
        return listing_ids, True

    async def async_fetch_modern_listing(self, item_id: str) -> dict[str, Any]:
        """Retrieve a single listing detail object with strict ID & union validation."""
        if not isinstance(item_id, str) or not item_id.isdecimal():
            raise ValueError("Invalid listing identifier")
        data = await self._async_graphql_query(
            ListingQuery.DETAILS,
            {"input": {"listings": [{"listingId": item_id}]}},
        )
        result = data.get("sellerListings")
        if not isinstance(result, dict):
            raise EbayParseError("Unexpected eBay listing detail result")
        typename = result.get("__typename")
        if typename == "ListingIdsMaxLimitError":
            raise EbayApiError("eBay listing detail batch limit exceeded", status=400)
        if typename != "ListingsSuccess":
            raise EbayParseError("Unexpected eBay listing detail result")
        listings = result.get("listings")
        if not isinstance(listings, list) or len(listings) != 1:
            raise EbayParseError("Incomplete eBay listing detail result")
        row = listings[0]
        if not isinstance(row, dict):
            raise EbayParseError("Unexpected eBay listing identity")
        row_type = row.get("__typename")
        if row_type == "ListingPartialSuccess":
            if row.get("listingId") != item_id or not isinstance(
                row.get("listing"), dict
            ):
                raise EbayApiError("eBay listing detail partial failure")
            return row["listing"]
        if (
            row_type != "ListingSuccess"
            or row.get("listingId") != item_id
            or not isinstance(row.get("listing"), dict)
            or row["listing"].get("listingId") != item_id
        ):
            raise EbayParseError("Unexpected eBay listing identity")
        return row["listing"]

    async def async_fetch_modern_selling_listings(
        self,
    ) -> tuple[dict[str, dict[str, Any]], bool]:
        """Fetch active selling listings via GraphQL with bounded detail enrichment.

        Prefers the inline ``listing`` projection on ``sellerListingSearch`` so
        large seller accounts do not trigger N+1 ``sellerListings`` requests.
        Falls back to bounded, cached ``sellerListings`` calls only for rows
        lacking inline listing details.
        """
        raw_listings: dict[str, dict[str, Any]] = {}
        missing_detail_ids: list[str] = []
        seen_ids: set[str] = set()
        pagination: dict[str, Any] = {"maxPageSize": _PAGE_SIZE}
        seen_cursors: set[str] = set()
        truncated = False
        reported_total: int | None = None

        for page in range(_MAX_PAGES):
            if not self._consume_modern_request_budget(
                operation=ListingQuery.ACTIVE_TELEMETRY
            ):
                truncated = True
                break
            data = await self._async_graphql_query(
                ListingQuery.ACTIVE_TELEMETRY,
                {"input": {"pagination": pagination}},
            )
            search = data.get("sellerListingSearch")
            result = search.get("activeListings") if isinstance(search, dict) else None
            if not isinstance(result, dict):
                raise EbayParseError("Unexpected eBay active listings result")
            typename = result.get("__typename")
            if typename == "SellerListingSearchInvalidInput":
                raise EbayApiError(
                    "Invalid eBay active listing search input", status=400
                )
            if typename != "SellerListings":
                raise EbayParseError("Unexpected eBay active listings result")
            listings = result.get("listings")
            paging = result.get("pagination")
            if listings is None and paging is None:
                break
            if not isinstance(listings, list):
                raise EbayParseError("Incomplete eBay active listings result")
            if paging is None:
                if listings:
                    raise EbayParseError("Incomplete eBay active listings result")
                break
            if not isinstance(paging, dict):
                raise EbayParseError("Incomplete eBay active listings result")
            for row in listings:
                if not isinstance(row, dict):
                    raise EbayParseError("Invalid eBay listing row")
                item_id = row.get("listingId")
                if not isinstance(item_id, str) or not item_id.isdecimal():
                    raise EbayParseError("Invalid eBay listing identifier")
                if item_id in seen_ids:
                    continue
                seen_ids.add(item_id)
                projected = row.get("listing")
                if (
                    isinstance(projected, dict)
                    and projected.get("listingId") == item_id
                ):
                    self._set_cached_metadata(
                        f"selling:{self.environment}:{item_id}", projected
                    )
                    raw_listings[item_id] = projected
                else:
                    cached = self._get_cached_metadata(
                        f"selling:{self.environment}:{item_id}"
                    )
                    if cached is not None:
                        raw_listings[item_id] = cached
                    else:
                        missing_detail_ids.append(item_id)
            total = paging.get("totalElements")
            if total is not None and (type(total) is not int or total < 0):
                raise EbayParseError("Invalid eBay listing total")
            reported_total = total
            cursor = _next_cursor_from_paging(
                paging, seen_cursors, error_label="listing"
            )
            if cursor is None:
                if total is not None and len(seen_ids) != total:
                    truncated = True
                break
            pagination = {"pageCursor": cursor, "pageIndex": page + 1}
        else:
            truncated = True

        if missing_detail_ids:
            budget_ids = missing_detail_ids[:_MAX_DETAIL_CALLS_PER_POLL]
            if len(missing_detail_ids) > _MAX_DETAIL_CALLS_PER_POLL:
                truncated = True
            semaphore = asyncio.Semaphore(_DETAIL_CONCURRENCY)

            async def _fetch_one(lid: str) -> tuple[str, dict[str, Any] | None]:
                async with semaphore:
                    if not self._consume_modern_request_budget(
                        operation=ListingQuery.DETAILS
                    ):
                        return lid, None
                    try:
                        detail = await self.async_fetch_modern_listing(lid)
                        self._set_cached_metadata(
                            f"selling:{self.environment}:{lid}", detail
                        )
                        return lid, detail
                    except EbayAuthError, EbayGraphQLPermissionError:
                        raise
                    except EbayApiError, EbayParseError:
                        return lid, None

            results = await asyncio.gather(*(_fetch_one(lid) for lid in budget_ids))
            for lid, detail in results:
                if detail is None:
                    truncated = True
                else:
                    raw_listings[lid] = detail

        now = datetime.now(UTC)
        normalized: dict[str, dict[str, Any]] = {}
        for lid, listing in raw_listings.items():
            item = normalize_modern_selling_listing(listing, now=now)
            if item is not None:
                normalized[lid] = item
        if reported_total is not None and len(normalized) < len(seen_ids):
            truncated = True
        return normalized, truncated

    async def async_fetch_modern_ended_listings(
        self, *, lookback_days: int = 60
    ) -> tuple[dict[str, dict[str, Any]], bool]:
        """Fetch ended seller listings within the lookback window."""
        now = datetime.now(UTC)
        start = now - timedelta(days=lookback_days)
        end_range = {
            "startAt": start.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "endAt": now.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        }
        ended: dict[str, dict[str, Any]] = {}
        pagination: dict[str, Any] = {"maxPageSize": _PAGE_SIZE}
        seen_cursors: set[str] = set()
        truncated = False

        for page in range(_MAX_PAGES):
            if not self._consume_modern_request_budget(
                operation=ListingQuery.ENDED_TELEMETRY
            ):
                return ended, True
            data = await self._async_graphql_query(
                ListingQuery.ENDED_TELEMETRY,
                {
                    "input": {
                        "filters": {"endAtRange": end_range},
                        "pagination": pagination,
                    }
                },
            )
            search = data.get("sellerListingSearch")
            result = search.get("endedListings") if isinstance(search, dict) else None
            if not isinstance(result, dict):
                raise EbayParseError("Unexpected eBay ended listings result")
            typename = result.get("__typename")
            if typename == "SellerListingSearchInvalidInput":
                raise EbayApiError(
                    "Invalid eBay ended listing search input", status=400
                )
            if typename != "SellerListings":
                raise EbayParseError("Unexpected eBay ended listings result")
            listings = result.get("listings")
            paging = result.get("pagination")
            if listings is None and paging is None:
                return ended, False
            if not isinstance(listings, list):
                raise EbayParseError("Incomplete eBay ended listings result")
            if paging is None:
                if listings:
                    raise EbayParseError("Incomplete eBay ended listings result")
                return ended, False
            if not isinstance(paging, dict):
                raise EbayParseError("Incomplete eBay ended listings result")
            for row in listings:
                if not isinstance(row, dict):
                    raise EbayParseError("Invalid eBay ended listing row")
                item_id = row.get("listingId")
                if not isinstance(item_id, str) or not item_id.isdecimal():
                    raise EbayParseError("Invalid eBay ended listing identifier")
                listing = row.get("listing")
                if not isinstance(listing, dict):
                    listing = {}
                terms = listing.get("listingTerms") or {}
                lifecycle = (
                    terms.get("lifecycleTerms") if isinstance(terms, dict) else {}
                ) or {}
                qty_sold = 0
                has_qty_sold = False
                qty_avail = 0
                has_qty_avail = False
                for sub_item in listing.get("items") or ():
                    if not isinstance(sub_item, dict):
                        continue
                    avail = (
                        (sub_item.get("itemTerms") or {}).get("availability")
                    ) or {}
                    qs = _to_int(avail.get("quantitySold"))
                    if qs is not None:
                        qty_sold += qs
                        has_qty_sold = True
                    qa = _to_int(avail.get("quantityAvailable"))
                    if qa is not None:
                        qty_avail += qa
                        has_qty_avail = True
                ended[item_id] = {
                    "listing_id": item_id,
                    "listing_status": lifecycle.get("listingStatus"),
                    "actual_end_at": lifecycle.get("actualEndAt"),
                    "end_listing_reason": lifecycle.get("endListingReason"),
                    "quantity_sold": qty_sold if has_qty_sold else None,
                    "quantity_available": (
                        qty_avail
                        if has_qty_avail
                        else (
                            _to_int(terms.get("totalQuantityAvailable"))
                            if isinstance(terms, dict)
                            else None
                        )
                    ),
                }
            total = paging.get("totalElements")
            if total is not None and (type(total) is not int or total < 0):
                raise EbayParseError("Invalid eBay ended listing total")
            cursor = _next_cursor_from_paging(
                paging, seen_cursors, error_label="ended listing"
            )
            if cursor is None:
                if total is not None and len(ended) != total:
                    truncated = True
                return ended, truncated
            pagination = {"pageCursor": cursor, "pageIndex": page + 1}
        return ended, True

    # ------------------------------------------------------------------
    # Buyer Watchlist & Bidding Activity
    # ------------------------------------------------------------------

    async def async_fetch_modern_watchlist(
        self, *, enrich_browse: bool = True
    ) -> tuple[dict[str, dict[str, Any]], bool]:
        """Fetch the authenticated user's default Watchlist via ``userWatchList``."""
        raw_entries: dict[str, dict[str, Any]] = {}
        pagination: dict[str, Any] = {"maxPageSize": _PAGE_SIZE}
        seen_cursors: set[str] = set()
        expected_total: int | None = None
        truncated = False

        for _ in range(_MAX_PAGES):
            if not self._consume_modern_request_budget(
                operation=ListingQuery.USER_WATCH_LIST
            ):
                truncated = True
                break
            data = await self._async_graphql_query(
                ListingQuery.USER_WATCH_LIST,
                {"input": {"pagination": pagination}},
            )
            result = data.get("userWatchList")
            if not isinstance(result, dict):
                raise EbayParseError("Unexpected eBay userWatchList result")
            items = result.get("items")
            paging = result.get("pagination")
            watch_count = result.get("watchListCount")
            if (
                not isinstance(items, list)
                or type(watch_count) is not int
                or watch_count < 0
            ):
                raise EbayParseError("Incomplete eBay userWatchList result")
            if paging is not None and not isinstance(paging, dict):
                raise EbayParseError("Invalid eBay userWatchList pagination")
            expected_total = watch_count

            for entry in items:
                if not isinstance(entry, dict) or not isinstance(
                    entry.get("item"), dict
                ):
                    raise EbayParseError("Invalid eBay watched item entry")
                item_node = entry["item"]
                lid = extract_listing_id(
                    item_node.get("itemId"), item_node.get("itemIdRestReference")
                )
                if not lid:
                    raise EbayParseError("Invalid eBay watched item identifier")
                raw_entries[lid] = entry

            cursor = _next_cursor_from_paging(
                paging, seen_cursors, error_label="userWatchList"
            )
            if cursor is None:
                if len(raw_entries) < expected_total:
                    truncated = True
                break
            pagination = {"maxPageSize": _PAGE_SIZE, "pageCursor": cursor}
        else:
            truncated = True

        browse_by_id = await self._maybe_enrich_via_browse(
            [
                (
                    lid,
                    rest_item_id_for_listing(
                        lid, entry["item"].get("itemIdRestReference")
                    ),
                )
                for lid, entry in raw_entries.items()
            ],
            enabled=enrich_browse,
        )

        now = datetime.now(UTC)
        watched: dict[str, dict[str, Any]] = {}
        for lid, entry in raw_entries.items():
            normalized = normalize_modern_watched_item(
                entry, browse_detail=browse_by_id.get(lid), now=now
            )
            if normalized is not None:
                watched[lid] = normalized
        return watched, truncated

    async def async_fetch_modern_bidding(
        self, *, enrich_browse: bool = True
    ) -> tuple[dict[str, dict[str, Any]], bool]:
        """Fetch active auction bids via ``userBiddingActivity``."""
        raw_items: dict[str, dict[str, Any]] = {}
        pagination: dict[str, Any] = {"maxPageSize": _BIDDING_PAGE_SIZE}
        seen_cursors: set[str] = set()
        truncated = False
        now = datetime.now(UTC)

        for _ in range(_MAX_PAGES):
            if not self._consume_modern_request_budget(
                operation=ListingQuery.USER_BIDDING_ACTIVITY
            ):
                truncated = True
                break
            data = await self._async_graphql_query(
                ListingQuery.USER_BIDDING_ACTIVITY,
                {"input": {"filter": {"paginationInput": pagination}}},
            )
            result = data.get("userBiddingActivity")
            if not isinstance(result, dict):
                raise EbayParseError("Unexpected eBay userBiddingActivity result")
            auctions = result.get("auctions")
            paging = result.get("paginationOutput")
            if not isinstance(auctions, list) or not isinstance(paging, dict):
                raise EbayParseError("Incomplete eBay userBiddingActivity result")
            for item_node in auctions:
                if not isinstance(item_node, dict):
                    raise EbayParseError("Invalid eBay bidding item")
                lid = extract_listing_id(
                    item_node.get("itemId"), item_node.get("itemIdRestReference")
                )
                if not lid:
                    raise EbayParseError("Invalid eBay bidding item identifier")
                raw_items[lid] = item_node

            cursor = _next_cursor_from_paging(
                paging, seen_cursors, error_label="userBiddingActivity"
            )
            if cursor is None:
                break
            pagination = {"maxPageSize": _BIDDING_PAGE_SIZE, "pageCursor": cursor}
        else:
            truncated = True

        # Pre-filter active auctions before Browse enrichment to avoid wasted calls.
        active_raw: dict[str, dict[str, Any]] = {}
        for lid, item_node in raw_items.items():
            if normalize_modern_bidding_item(item_node, now=now) is not None:
                active_raw[lid] = item_node

        browse_by_id = await self._maybe_enrich_via_browse(
            [
                (
                    lid,
                    rest_item_id_for_listing(lid, item_node.get("itemIdRestReference")),
                )
                for lid, item_node in active_raw.items()
            ],
            enabled=enrich_browse,
        )

        bidding: dict[str, dict[str, Any]] = {}
        for lid, item_node in active_raw.items():
            normalized = normalize_modern_bidding_item(
                item_node, browse_detail=browse_by_id.get(lid), now=now
            )
            if normalized is not None:
                bidding[lid] = normalized
        return bidding, truncated

    async def _maybe_enrich_via_browse(
        self,
        items: list[tuple[str, str | None]],
        *,
        enabled: bool,
    ) -> dict[str, dict[str, Any]]:
        """Optionally enrich GraphQL buyer items with Browse getItem metadata."""
        if not enabled or not items:
            return {}
        if getattr(self, "_allow_rest_browse", True) is False:
            return {}
        granted = getattr(self, "_granted_scopes", set()) or set()
        if CORE_SCOPE not in granted:
            return {}
        enrich_fn = getattr(self, "async_enrich_items_via_browse", None)
        if enrich_fn is None:
            return {}
        return await enrich_fn(items)

    # ------------------------------------------------------------------
    # Best Offers (Seller Negotiation History)
    # ------------------------------------------------------------------

    async def async_fetch_modern_active_offers(
        self,
    ) -> tuple[dict[str, int], bool]:
        """Fetch active buyer-initiated best offers per listing via ``sellerNegotiationHistory``."""
        counts: dict[str, int] = {}
        seen_negotiation_ids: set[str] = set()
        pagination: dict[str, Any] = {"maxPageSize": _OFFER_PAGE_SIZE}
        seen_cursors: set[str] = set()
        now = datetime.now(UTC)

        for _ in range(_MAX_PAGES):
            if not self._consume_modern_request_budget(
                operation=ListingQuery.SELLER_NEGOTIATION_HISTORY
            ):
                return counts, True
            data = await self._async_graphql_query(
                ListingQuery.SELLER_NEGOTIATION_HISTORY,
                {
                    "input": {
                        "filters": {
                            "negotiationCreatorRole": "BUYER",
                            "statusFilter": "ACTIONABLE",
                            "pagination": pagination,
                        }
                    }
                },
            )
            result = data.get("sellerNegotiationHistory")
            if not isinstance(result, dict):
                raise EbayParseError("Unexpected eBay sellerNegotiationHistory result")
            typename = result.get("__typename")
            if typename is not None and typename != "SellerNegotiationHistorySuccess":
                raise EbayParseError("Unexpected eBay sellerNegotiationHistory result")
            item_negotiations = result.get("itemNegotiations")
            paging = result.get("pagination")
            if not isinstance(item_negotiations, list) or not isinstance(paging, dict):
                raise EbayParseError("Incomplete eBay sellerNegotiationHistory result")
            page_counts = parse_seller_negotiation_active_offers(
                item_negotiations,
                seen_negotiation_ids=seen_negotiation_ids,
                now=now,
            )
            for lid, count in page_counts.items():
                counts[lid] = counts.get(lid, 0) + count

            cursor = _next_cursor_from_paging(
                paging, seen_cursors, error_label="negotiation"
            )
            if cursor is None:
                return counts, False
            pagination = {"maxPageSize": _OFFER_PAGE_SIZE, "pageCursor": cursor}
        return counts, True

    # ------------------------------------------------------------------
    # Orders, Commitments & Sold/Unsold Classification
    # ------------------------------------------------------------------

    async def async_fetch_modern_seller_orders(
        self, *, lookback_days: int = 60
    ) -> tuple[list[dict[str, Any]], bool]:
        """Fetch seller orders via GraphQL Order API within lookback window."""
        now = datetime.now(UTC)
        start = now - timedelta(days=lookback_days)
        first_page_input = {
            "ordersFirstPage": {
                "filter": {
                    "dateRange": {
                        "dateTimeRange": {
                            "startDateTime": start.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                            "endDateTime": now.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                        },
                        "dateType": "UPDATED",
                    },
                    "filter": {
                        "includeAbandoned": False,
                        "includeCancelled": True,
                        "includeConfirmed": True,
                        "includePlaced": True,
                    },
                    "sort": {"sortField": "UPDATED_AT", "sortOrder": "DESC"},
                },
                "maxPageSize": _ORDER_PAGE_SIZE,
            }
        }
        orders_out: list[dict[str, Any]] = []
        seen_cursors: set[str] = set()
        query_input: dict[str, Any] = first_page_input

        for _ in range(_MAX_PAGES):
            if not self._consume_modern_request_budget(
                operation=ListingQuery.SELLER_ORDERS
            ):
                return orders_out, True
            data = await self._async_graphql_query(
                ListingQuery.SELLER_ORDERS, {"input": query_input}
            )
            orders_root = data.get("orders")
            result = (
                orders_root.get("sellerOrders")
                if isinstance(orders_root, dict)
                else None
            )
            if not isinstance(result, dict):
                raise EbayParseError("Unexpected eBay sellerOrders result")
            orders_page = result.get("orders")
            paging = result.get("pagination")
            if not isinstance(orders_page, list) or not isinstance(paging, dict):
                raise EbayParseError("Incomplete eBay sellerOrders result")
            orders_out.extend(o for o in orders_page if isinstance(o, dict))
            cursor = _next_cursor_from_paging(
                paging, seen_cursors, error_label="sellerOrders"
            )
            if cursor is None:
                return orders_out, False
            query_input = {
                "ordersPage": {"maxPageSize": _ORDER_PAGE_SIZE, "pageCursor": cursor}
            }
        return orders_out, True

    async def async_fetch_modern_seller_commitments(
        self, *, lookback_days: int = 60
    ) -> tuple[list[dict[str, Any]], bool]:
        """Fetch seller item commitments via GraphQL Item Commitment API."""
        now = datetime.now(UTC)
        start = now - timedelta(days=lookback_days)
        query_input: dict[str, Any] = {
            "itemCommitmentsFirstPage": {
                "filter": {
                    "dateRange": {
                        "dateTimeRange": {
                            "startDateTime": start.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                            "endDateTime": now.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
                        },
                        "dateType": "CREATED",
                    },
                    "filter": {
                        "includeAbandoned": False,
                        "includeActive": True,
                        "includeCancelled": True,
                        "includeCompleted": True,
                        "includeLocked": True,
                    },
                    "sort": {"sortField": "CREATED_AT", "sortOrder": "DESC"},
                },
                "maxPageSize": _ORDER_PAGE_SIZE,
            }
        }
        commitments_out: list[dict[str, Any]] = []
        seen_cursors: set[str] = set()

        for _ in range(_MAX_PAGES):
            if not self._consume_modern_request_budget(
                operation=ListingQuery.SELLER_COMMITMENTS
            ):
                return commitments_out, True
            data = await self._async_graphql_query(
                ListingQuery.SELLER_COMMITMENTS, {"input": query_input}
            )
            root = data.get("itemCommitments")
            result = (
                root.get("sellerItemCommitments") if isinstance(root, dict) else None
            )
            if not isinstance(result, dict):
                raise EbayParseError("Unexpected eBay sellerItemCommitments result")
            rows = result.get("itemCommitments")
            paging = result.get("pagination")
            if not isinstance(rows, list) or not isinstance(paging, dict):
                raise EbayParseError("Incomplete eBay sellerItemCommitments result")
            commitments_out.extend(c for c in rows if isinstance(c, dict))
            cursor = _next_cursor_from_paging(
                paging, seen_cursors, error_label="commitments"
            )
            if cursor is None:
                return commitments_out, False
            query_input = {
                "itemCommitmentsPage": {
                    "maxPageSize": _ORDER_PAGE_SIZE,
                    "pageCursor": cursor,
                }
            }
        return commitments_out, True

    async def async_fetch_modern_sold_unsold_classification(
        self, *, lookback_days: int = 60
    ) -> tuple[dict[str, str], int, int, bool]:
        """Classify ended listings into sold/unsold using modern GraphQL/REST surfaces."""
        now = datetime.now(UTC)
        ended_listings, ended_truncated = await self.async_fetch_modern_ended_listings(
            lookback_days=lookback_days
        )
        granted = getattr(self, "_granted_scopes", set()) or set()
        enabled_caps = getattr(self, "_enabled_modern_capabilities", None)
        orders_cap_enabled = enabled_caps is None or "orders" in enabled_caps
        commitments_cap_enabled = enabled_caps is None or "commitments" in enabled_caps
        graphql_orders: list[dict[str, Any]] | None = None
        rest_orders: dict[str, dict[str, Any]] | None = None
        commitments: list[dict[str, Any]] | None = None
        evidence_truncated = False

        if orders_cap_enabled and self.capability_cache.can_use_modern(
            ListingQuery.SELLER_ORDERS.value,
            granted_scopes=granted,
            site_id=self.site_id,
            required_scopes=(SCOPE_SELL_ORDER_READ,),
            environment=self.environment,
        ):
            try:
                (
                    graphql_orders,
                    orders_trunc,
                ) = await self.async_fetch_modern_seller_orders(
                    lookback_days=lookback_days
                )
                evidence_truncated = evidence_truncated or orders_trunc
            except EbayGraphQLPermissionError:
                graphql_orders = None
        if (
            orders_cap_enabled
            and graphql_orders is None
            and SCOPE_FULFILLMENT_READONLY in granted
        ):
            orders_summary, orders_trunc = await self.async_fetch_orders(
                lookback_days=lookback_days
            )
            rest_orders = orders_summary.get("by_id") or {}
            evidence_truncated = evidence_truncated or orders_trunc

        if commitments_cap_enabled and self.capability_cache.can_use_modern(
            ListingQuery.SELLER_COMMITMENTS.value,
            granted_scopes=granted,
            site_id=self.site_id,
            required_scopes=(SCOPE_SELL_COMMITMENT_READ,),
            environment=self.environment,
        ):
            try:
                (
                    commitments,
                    comm_trunc,
                ) = await self.async_fetch_modern_seller_commitments(
                    lookback_days=lookback_days
                )
                evidence_truncated = evidence_truncated or comm_trunc
            except EbayGraphQLPermissionError:
                commitments = None

        classified, sold_count, unsold_count = classify_modern_sold_unsold(
            ended_listings,
            graphql_orders=graphql_orders,
            rest_orders=rest_orders,
            commitments=commitments,
            lookback_days=lookback_days,
            now=now,
            evidence_truncated=evidence_truncated,
        )
        return (
            classified,
            sold_count,
            unsold_count,
            ended_truncated or evidence_truncated,
        )

    # ------------------------------------------------------------------
    # GraphQL User Identity
    # ------------------------------------------------------------------

    async def async_fetch_graphql_user(self) -> dict[str, Any]:
        """Fetch authenticated user identity via GraphQL ``user`` query."""
        data = await self._async_graphql_query(ListingQuery.CURRENT_USER, {})
        user = data.get("user")
        if not isinstance(user, dict):
            raise EbayParseError("Missing eBay GraphQL user data")
        user_id = user.get("userId")
        if not isinstance(user_id, str) or not user_id.strip():
            raise EbayParseError("Missing eBay GraphQL userId")
        return user
