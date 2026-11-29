"""Read-only eBay GraphQL transport and seller listing discovery.

The fixed query documents use fields and input types published in eBay's
official listing-management-dotnet-sdk. No arbitrary GraphQL is accepted.
"""

from __future__ import annotations

import asyncio
import json
import logging
from enum import StrEnum
from typing import Any

import aiohttp

from ..marketplace import marketplace_id_for_site
from .errors import EbayApiError, EbayAuthError, EbayParseError
from .resilience import BoundedRetryPolicy, parse_retry_after

_LOGGER = logging.getLogger(__name__)
_MAX_PAGES = 20
_PAGE_SIZE = 100


class ListingQuery(StrEnum):
    """Allowlisted, read-only operations."""

    ACTIVE = "ActiveListings"
    ENDED = "EndedListings"
    DETAILS = "ListingDetails"


_QUERIES = {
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
    ListingQuery.DETAILS: """
query ListingDetails($input: SellerListingsInput!) {
  sellerListings(input: $input) {
    __typename
    ... on ListingsSuccess {
      listings {
        __typename
        ... on ListingSuccess {
          listingId
          listing {
            listingId
            sellerProduct { title images { ebayImageUrl order } }
            listingTerms {
              listingFormat
              lifecycleTerms { listingStatus actualEndAt scheduledEndAt }
              totalQuantityAvailable
            }
          }
        }
      }
    }
  }
}
""",
}


class GraphQLClientMixin:
    """Expose modern listing reads without changing existing polling contracts."""

    async def _async_graphql_query(
        self, operation: ListingQuery, variables: dict[str, Any]
    ) -> dict[str, Any]:
        """Execute a fixed query with bounded retries and one auth refresh."""
        if not isinstance(operation, ListingQuery):
            raise ValueError("Unsupported GraphQL operation")
        marketplace = marketplace_id_for_site(self.site_id)
        if marketplace is None:
            raise EbayApiError("Unsupported GraphQL marketplace")
        policy = getattr(self, "retry_policy", None) or BoundedRetryPolicy()
        family = f"graphql:{self.environment}:{operation.value}"
        tracker = self.rate_limit_tracker
        if tracker.is_throttled(family, self.client_id):
            raise EbayApiError("eBay GraphQL operation in cooldown", status=429)
        refreshed = False
        try:
            async with asyncio.timeout(policy.total_timeout):
                for attempt in range(policy.max_retries + 1):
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
                    except EbayApiError as exc:
                        if exc.status not in {500, 502, 503, 504}:
                            raise
                        if attempt == policy.max_retries:
                            raise
                    except (aiohttp.ClientError, TimeoutError):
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
        """Reject incomplete results and never log remote response text."""
        async with self._session.post(
            self._endpoints.graphql,
            headers={
                "Authorization": f"Bearer {token}",
                "X-EBAY-C-MARKETPLACE-ID": marketplace,
                "Content-Type": "application/json",
            },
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
            if status == 429:
                delay = parse_retry_after(
                    response.headers.get("Retry-After"), default_delay=60.0
                )
                self.rate_limit_tracker.record_throttled(family, delay, self.client_id)
            if status != 200:
                raise EbayApiError("eBay GraphQL HTTP failure", status=status)
            try:
                payload = await response.json()
            except (json.JSONDecodeError, UnicodeDecodeError, aiohttp.ContentTypeError):
                raise EbayParseError("Invalid eBay GraphQL JSON") from None
        if not isinstance(payload, dict):
            raise EbayParseError("Invalid eBay GraphQL response")
        if payload.get("errors"):
            _LOGGER.debug("eBay GraphQL execution failed operation=%s", operation.value)
            raise EbayApiError("eBay GraphQL execution failed")
        data = payload.get("data")
        if not isinstance(data, dict):
            raise EbayParseError("Missing eBay GraphQL data")
        return data

    async def async_fetch_modern_listing_ids(
        self, *, ended: bool = False
    ) -> tuple[set[str], bool]:
        """Return seller listing IDs and an explicit completeness flag.

        Used for migration validation, not coordinator state replacement.
        """
        operation = ListingQuery.ENDED if ended else ListingQuery.ACTIVE
        field = "endedListings" if ended else "activeListings"
        listing_ids: set[str] = set()
        pagination: dict[str, Any] = {"maxPageSize": _PAGE_SIZE}
        seen_cursors: set[str] = set()
        for page in range(_MAX_PAGES):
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
            if not isinstance(listings, list) or not isinstance(paging, dict):
                raise EbayParseError("Incomplete eBay listing search result")
            for listing in listings:
                item_id = (
                    listing.get("listingId") if isinstance(listing, dict) else None
                )
                if not isinstance(item_id, str) or not item_id.isdecimal():
                    raise EbayParseError("Invalid eBay listing identifier")
                listing_ids.add(item_id)
            cursor = paging.get("nextCursor")
            total = paging.get("totalElements")
            if type(total) is not int or total < 0:
                raise EbayParseError("Invalid eBay listing total")
            if cursor is None:
                return listing_ids, len(listing_ids) != total
            if not isinstance(cursor, str) or not cursor or cursor in seen_cursors:
                raise EbayParseError("Invalid eBay listing pagination cursor")
            seen_cursors.add(cursor)
            pagination = {"pageCursor": cursor, "pageIndex": page + 1}
        return listing_ids, True

    async def async_fetch_modern_listing(self, item_id: str) -> dict[str, Any]:
        """Retrieve a narrow listing detail candidate for parity validation."""
        if not isinstance(item_id, str) or not item_id.isdecimal():
            raise ValueError("Invalid listing identifier")
        data = await self._async_graphql_query(
            ListingQuery.DETAILS,
            {"input": {"listings": [{"listingId": item_id}]}},
        )
        result = data.get("sellerListings")
        if (
            not isinstance(result, dict)
            or result.get("__typename") != "ListingsSuccess"
        ):
            raise EbayParseError("Unexpected eBay listing detail result")
        listings = result.get("listings")
        if not isinstance(listings, list) or len(listings) != 1:
            raise EbayParseError("Incomplete eBay listing detail result")
        row = listings[0]
        if (
            not isinstance(row, dict)
            or row.get("__typename") != "ListingSuccess"
            or row.get("listingId") != item_id
            or not isinstance(row.get("listing"), dict)
            or row["listing"].get("listingId") != item_id
        ):
            raise EbayParseError("Unexpected eBay listing identity")
        return row["listing"]
