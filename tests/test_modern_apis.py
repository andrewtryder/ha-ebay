"""Tests for schema-backed modern API adapters and read-only transport."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.ebay.api import EbayApiClient
from custom_components.ebay.clients.errors import (
    EbayApiError,
    EbayAuthError,
    EbayGraphQLPermissionError,
    EbayGraphQLRateLimitError,
    EbayParseError,
    EbayPartialFailure,
)
from custom_components.ebay.clients.graphql import ListingQuery
from custom_components.ebay.clients.resilience import BoundedRetryPolicy
from custom_components.ebay.clients.scopes import (
    CORE_SCOPE,
    SCOPE_IDENTITY_READONLY,
    SCOPE_SELL_COMMITMENT_READ,
    SCOPE_SELL_ORDER_READ,
)
from datetime import UTC


def _client(*, environment: str = "production", site_id: str = "0") -> EbayApiClient:
    client = EbayApiClient(
        MagicMock(),
        environment=environment,
        client_id="client",
        client_secret="secret",
        runame="runame",
        refresh_token="refresh",
        site_id=site_id,
        retry_policy=BoundedRetryPolicy(base_delay=0),
    )
    client.async_get_access_token = AsyncMock(return_value="access")
    client.async_refresh_access_token = AsyncMock(return_value="fresh")
    return client


def _response(
    payload: Any, status: int = 200, headers: dict[str, str] | None = None
) -> MagicMock:
    response = MagicMock(status=status, headers=headers or {})
    response.json = AsyncMock(return_value=payload)
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=response)
    context.__aexit__ = AsyncMock(return_value=False)
    return context


def _page(
    ids: list[str], total: int, cursor: str | None = None, *, ended: bool = False
) -> dict[str, Any]:
    field = "endedListings" if ended else "activeListings"
    return {
        "data": {
            "sellerListingSearch": {
                field: {
                    "__typename": "SellerListings",
                    "listings": [
                        {"listingId": value, "listing": {"listingId": value}}
                        for value in ids
                    ],
                    "pagination": {"nextCursor": cursor, "totalElements": total},
                }
            }
        }
    }


async def _fetch_listing_ids(client: EbayApiClient, *, ended: bool = False):
    """Exercise the refresh paths while comparing their returned listing IDs."""
    if ended:
        listings, truncated = await client.async_fetch_modern_ended_listings()
    else:
        listings, truncated = await client.async_fetch_modern_selling_listings()
    return set(listings), truncated


def test_graphql_listing_pagination() -> None:
    client = _client()
    client._session.post.side_effect = [
        _response(_page(["100"], 2, "next")),
        _response(_page(["200"], 2)),
    ]
    ids, truncated = asyncio.run(_fetch_listing_ids(client))
    assert ids == {"100", "200"}
    assert truncated is False
    first, second = client._session.post.call_args_list
    assert first.args[0] == "https://graphqlapi.ebay.com/graphql"
    assert first.kwargs["headers"]["X-EBAY-C-MARKETPLACE-ID"] == "EBAY_US"
    assert first.kwargs["headers"]["Authorization"] == "Bearer access"
    assert first.kwargs["allow_redirects"] is False
    assert first.kwargs["json"]["operationName"] == "ActiveListingsTelemetry"
    assert first.kwargs["json"]["variables"] == {
        "input": {"pagination": {"maxPageSize": 100}}
    }
    assert second.kwargs["json"]["variables"] == {
        "input": {"pagination": {"pageCursor": "next", "pageIndex": 1}}
    }


def test_graphql_ended_sandbox_search() -> None:
    client = _client(environment="sandbox", site_id="77")
    client._session.post.return_value = _response(_page([], 0, ended=True))
    assert asyncio.run(_fetch_listing_ids(client, ended=True)) == (
        set(),
        False,
    )
    call = client._session.post.call_args
    assert call.args[0] == "https://graphqlapi.sandbox.ebay.com/graphql"
    assert call.kwargs["headers"]["X-EBAY-C-MARKETPLACE-ID"] == "EBAY_DE"
    assert call.kwargs["json"]["operationName"] == "EndedListingsTelemetry"


def test_graphql_missing_listings_are_not_complete() -> None:
    client = _client()
    client._session.post.return_value = _response(_page(["100"], 2))
    assert asyncio.run(_fetch_listing_ids(client)) == ({"100"}, True)


def test_graphql_repeated_cursor_is_rejected() -> None:
    client = _client()
    client._session.post.return_value = _response(_page(["100"], 2, "repeat"))
    with pytest.raises(EbayParseError, match="pagination cursor"):
        asyncio.run(_fetch_listing_ids(client))


def test_graphql_page_limit_marks_truncation() -> None:
    client = _client()
    client._session.post.side_effect = [
        _response(_page([str(i)], 100, str(i))) for i in range(1, 21)
    ]
    ids, truncated = asyncio.run(_fetch_listing_ids(client))
    assert len(ids) == 20
    assert truncated is True


@pytest.mark.parametrize(
    "payload",
    [
        [],
        {"data": None},
        {"data": {}},
        {"data": {"sellerListingSearch": {"activeListings": {"__typename": "Error"}}}},
        _page(["not-an-id"], 1),
        _page(["100"], -1),
    ],
)
def test_graphql_invalid_payload_is_not_empty_success(payload: Any) -> None:
    client = _client()
    client._session.post.return_value = _response(payload)
    with pytest.raises(EbayParseError):
        asyncio.run(_fetch_listing_ids(client))


def test_graphql_execution_errors_are_not_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = _client()
    payload = _page(["100"], 1)
    payload["errors"] = [{"message": "private-user@example.com secret"}]
    client._session.post.return_value = _response(payload)
    with pytest.raises(EbayApiError) as err:
        asyncio.run(_fetch_listing_ids(client))
    assert "private-user" not in str(err.value)
    assert "private-user" not in caplog.text


def test_graphql_auth_refresh_and_retry() -> None:
    client = _client()
    client._session.post.side_effect = [
        _response({}, 401),
        _response({}, 503),
        _response(_page([], 0)),
    ]
    assert asyncio.run(_fetch_listing_ids(client)) == (set(), False)
    client.async_refresh_access_token.assert_awaited_once_with(failed_token="access")


def test_graphql_second_401_requires_reauth() -> None:
    client = _client()
    client._session.post.return_value = _response({}, 401)
    with pytest.raises(EbayAuthError):
        asyncio.run(_fetch_listing_ids(client))
    assert client._session.post.call_count == 2


def test_graphql_rate_limit_is_operation_scoped() -> None:
    client = _client()
    client._session.post.return_value = _response({}, 429, {"Retry-After": "60"})
    for _ in range(2):
        with pytest.raises(EbayApiError) as err:
            asyncio.run(_fetch_listing_ids(client))
        assert err.value.status == 429
    assert client._session.post.call_count == 1
    # Query variants of the same canonical operation (sellerListingSearch) share cooldown.
    with pytest.raises(EbayGraphQLRateLimitError) as ended_err:
        asyncio.run(_fetch_listing_ids(client, ended=True))
    assert ended_err.value.status == 429
    assert client._session.post.call_count == 1
    # A distinct canonical operation (ListingDetails -> sellerListings) is unaffected.
    client._session.post.return_value = _response(
        {
            "data": {
                "sellerListings": {
                    "__typename": "ListingsSuccess",
                    "listings": [
                        {
                            "__typename": "ListingSuccess",
                            "listingId": "1234567890",
                            "listing": {"listingId": "1234567890"},
                        }
                    ],
                }
            }
        }
    )
    assert asyncio.run(client.async_fetch_modern_listing("1234567890")) == {
        "listingId": "1234567890"
    }
    assert client._session.post.call_count == 2


def test_graphql_rejects_unlisted_query() -> None:
    client = _client()
    with pytest.raises(ValueError, match="Unsupported GraphQL operation"):
        asyncio.run(client._async_graphql_query("mutation", {}))
    client._session.post.assert_not_called()


def test_graphql_unknown_marketplace_does_not_send_token() -> None:
    client = _client(site_id="unknown")
    with pytest.raises(EbayApiError, match="Unsupported GraphQL marketplace"):
        asyncio.run(_fetch_listing_ids(client))
    client._session.post.assert_not_called()


def test_graphql_cancellation_propagates() -> None:
    client = _client()
    client._session.post.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(_fetch_listing_ids(client))


def test_graphql_detail_requires_matching_identifier() -> None:
    client = _client()
    listing = {"listingId": "100", "sellerProduct": {"title": "Item"}}
    payload = {
        "data": {
            "sellerListings": {
                "__typename": "ListingsSuccess",
                "listings": [
                    {
                        "__typename": "ListingSuccess",
                        "listingId": "100",
                        "listing": listing,
                    }
                ],
            }
        }
    }
    client._session.post.return_value = _response(payload)
    assert asyncio.run(client.async_fetch_modern_listing("100")) == listing
    assert client._session.post.call_args.kwargs["json"]["operationName"] == (
        ListingQuery.DETAILS.value
    )
    with pytest.raises(EbayParseError, match="listing identity"):
        asyncio.run(client.async_fetch_modern_listing("200"))


def test_feedback_rest_identity_when_scope_already_granted() -> None:
    client = _client()
    client._granted_scopes = {SCOPE_IDENTITY_READONLY}
    client._async_rest_get = AsyncMock(
        return_value={
            "username": "seller",
            "userId": "opaque",
            "businessAccount": {"email": "private@example.com"},
        }
    )
    client.async_call_trading_api = AsyncMock()
    assert asyncio.run(client.async_get_feedback_user_id()) == "seller"
    assert asyncio.run(client.async_get_feedback_user_id()) == "seller"
    client._async_rest_get.assert_awaited_once_with(
        "https://apiz.ebay.com/commerce/identity/v1/user/",
        partial_category="feedback_user_lookup",
        operation="identity.get_user",
    )
    client.async_call_trading_api.assert_not_awaited()


def test_feedback_identity_missing_username_does_not_use_unverified_id() -> None:
    client = _client()
    client._granted_scopes = {SCOPE_IDENTITY_READONLY}
    client._async_rest_get = AsyncMock(return_value={"userId": "opaque"})
    with pytest.raises(EbayPartialFailure, match="feedback_user_lookup"):
        asyncio.run(client.async_get_feedback_user_id())
    assert client._feedback_user_id is None


def test_graphql_403_marks_capability_denied_without_retry() -> None:
    client = _client()
    client._session.post.return_value = _response({}, 403)
    with pytest.raises(EbayGraphQLPermissionError) as err:
        asyncio.run(_fetch_listing_ids(client))
    assert err.value.status == 403
    assert client._session.post.call_count == 1
    client.async_refresh_access_token.assert_not_awaited()
    assert client.capability_cache.is_denied(
        ListingQuery.ACTIVE_TELEMETRY.value, environment="production", site_id="0"
    )


def test_graphql_http_200_error_classifications() -> None:
    # 1. RATE_LIMITED -> records cooldown & raises EbayGraphQLRateLimitError
    c_rl = _client()
    c_rl._session.post.return_value = _response(
        {"errors": [{"message": "too fast", "extensions": {"code": "RATE_LIMITED"}}]}
    )
    with pytest.raises(EbayGraphQLRateLimitError) as err:
        asyncio.run(_fetch_listing_ids(c_rl))
    assert err.value.status == 429
    assert c_rl._session.post.call_count == 1
    assert c_rl.rate_limit_tracker.is_throttled(
        f"graphql:production:{ListingQuery.ACTIVE_TELEMETRY.value}", "client"
    )
    assert c_rl.rate_limit_tracker.is_throttled(
        f"graphql:production:{ListingQuery.ENDED_TELEMETRY.value}", "client"
    )

    # 2. UNAUTHENTICATED -> single forced refresh & retry succeeds
    c_auth = _client()
    c_auth._session.post.side_effect = [
        _response(
            {
                "errors": [
                    {"message": "expired", "extensions": {"code": "UNAUTHENTICATED"}}
                ]
            }
        ),
        _response(_page([], 0)),
    ]
    assert asyncio.run(_fetch_listing_ids(c_auth)) == (set(), False)
    c_auth.async_refresh_access_token.assert_awaited_once_with(failed_token="access")

    # 3. FORBIDDEN -> permanent denial, no retries
    c_perm = _client()
    c_perm._session.post.return_value = _response(
        {"errors": [{"message": "nope", "extensions": {"code": "FORBIDDEN"}}]}
    )
    with pytest.raises(EbayGraphQLPermissionError):
        asyncio.run(_fetch_listing_ids(c_perm))
    assert c_perm._session.post.call_count == 1
    assert c_perm.capability_cache.is_denied(
        ListingQuery.ACTIVE_TELEMETRY.value, environment="production", site_id="0"
    )

    # 4. QUERY_COMPLEXITY_EXCEEDED -> 400 non-retryable
    c_cx = _client()
    c_cx._session.post.return_value = _response(
        {
            "errors": [
                {
                    "message": "too complex",
                    "extensions": {"code": "QUERY_COMPLEXITY_EXCEEDED"},
                }
            ]
        }
    )
    with pytest.raises(EbayApiError) as err_cx:
        asyncio.run(_fetch_listing_ids(c_cx))
    assert err_cx.value.status == 400
    assert c_cx._session.post.call_count == 1

    # 5. SERVICE_UNAVAILABLE -> bounded retry succeeds
    c_srv = _client()
    c_srv._session.post.side_effect = [
        _response(
            {
                "errors": [
                    {
                        "message": "busy",
                        "extensions": {"code": "SERVICE_UNAVAILABLE"},
                    }
                ]
            }
        ),
        _response(_page(["111"], 1)),
    ]
    assert asyncio.run(_fetch_listing_ids(c_srv)) == ({"111"}, False)
    assert c_srv._session.post.call_count == 2


def test_graphql_detail_union_errors() -> None:
    client = _client()
    client._session.post.return_value = _response(
        {
            "data": {
                "sellerListings": {
                    "__typename": "ListingIdsMaxLimitError",
                    "errorCode": "MAX_LIMIT",
                    "errorMessage": "too many",
                    "maxAllowed": 1,
                }
            }
        }
    )
    with pytest.raises(EbayApiError) as err:
        asyncio.run(client.async_fetch_modern_listing("100"))
    assert err.value.status == 400

    client._session.post.return_value = _response(
        {
            "data": {
                "sellerListings": {
                    "__typename": "ListingsSuccess",
                    "listings": [
                        {
                            "__typename": "ListingPartialSuccess",
                            "listingId": "100",
                            "listing": None,
                            "errors": [{"errorCode": "PARTIAL", "errorMessage": "x"}],
                        }
                    ],
                }
            }
        }
    )
    with pytest.raises(EbayApiError, match="partial failure"):
        asyncio.run(client.async_fetch_modern_listing("100"))


def test_graphql_modern_selling_inline_and_variation_normalization() -> None:
    client = _client()
    payload = {
        "data": {
            "sellerListingSearch": {
                "activeListings": {
                    "__typename": "SellerListings",
                    "listings": [
                        {
                            "listingId": "1001",
                            "listing": {
                                "listingId": "1001",
                                "marketplace": "EBAY_US",
                                "sellerProduct": {
                                    "title": "Widget Pack",
                                    "images": [
                                        {
                                            "ebayImageUrl": "https://img/b.jpg",
                                            "order": 2,
                                        },
                                        {
                                            "ebayImageUrl": "https://img/a.jpg",
                                            "order": 1,
                                        },
                                    ],
                                },
                                "unansweredQuestions": {"count": 2},
                                "listingTerms": {
                                    "listingFormat": "FIXED_PRICE",
                                    "totalQuantityAvailable": 8,
                                    "lifecycleTerms": {
                                        "listingStatus": "ACTIVE",
                                        "scheduledEndAt": "2099-01-01T00:00:00Z",
                                    },
                                },
                                "items": [
                                    {
                                        "itemId": "1001",
                                        "itemTerms": {
                                            "availability": {
                                                "quantityAvailable": 5,
                                                "quantitySold": 2,
                                            },
                                            "pricingTerms": {
                                                "fixedPrice": {
                                                    "original": {
                                                        "value": "19.99",
                                                        "currency": "USD",
                                                    }
                                                }
                                            },
                                        },
                                    },
                                    {
                                        "itemId": "1002",
                                        "itemTerms": {
                                            "availability": {
                                                "quantityAvailable": 3,
                                                "quantitySold": 1,
                                            },
                                            "pricingTerms": {
                                                "fixedPrice": {
                                                    "original": {
                                                        "value": "24.99",
                                                        "currency": "USD",
                                                    }
                                                }
                                            },
                                        },
                                    },
                                ],
                            },
                        }
                    ],
                    "pagination": {"nextCursor": None, "totalElements": 1},
                }
            }
        }
    }
    client._session.post.return_value = _response(payload)
    selling, truncated = asyncio.run(client.async_fetch_modern_selling_listings())
    assert truncated is False
    assert set(selling) == {"1001"}
    item = selling["1001"]
    assert item["title"] == "Widget Pack"
    assert item["listing_type"] == "FixedPriceItem"
    assert item["current_price"] == 19.99
    assert item["currency"] == "USD"
    assert item["questions"] is None
    assert item["unanswered_questions"] == 2
    assert item["quantity_available"] == 8
    assert item["quantity_sold"] == 3
    assert item["quantity"] == 11
    assert item["image"] == "https://img/a.jpg"
    assert item["url"] == "https://www.ebay.com/itm/1001"
    # Missing telemetry must remain None rather than silent 0
    assert item["watchers"] is None
    assert item["views"] is None
    assert client._session.post.call_count == 1


def test_graphql_modern_selling_detail_fallback_and_cache() -> None:
    client = _client()
    search_payload = {
        "data": {
            "sellerListingSearch": {
                "activeListings": {
                    "__typename": "SellerListings",
                    "listings": [{"listingId": "2001", "listing": None}],
                    "pagination": {"nextCursor": None, "totalElements": 1},
                }
            }
        }
    }
    detail_payload = {
        "data": {
            "sellerListings": {
                "__typename": "ListingsSuccess",
                "listings": [
                    {
                        "__typename": "ListingSuccess",
                        "listingId": "2001",
                        "listing": {
                            "listingId": "2001",
                            "sellerProduct": {"title": "Camera"},
                            "listingTerms": {
                                "listingFormat": "AUCTION",
                                "totalQuantityAvailable": 1,
                                "lifecycleTerms": {
                                    "listingStatus": "ACTIVE",
                                    "scheduledEndAt": "2099-02-01T00:00:00Z",
                                },
                            },
                            "items": [
                                {
                                    "itemId": "2001",
                                    "auctionDataSummary": {
                                        "leadingBid": {
                                            "bidAmount": {
                                                "original": {
                                                    "value": "125.00",
                                                    "currency": "USD",
                                                }
                                            }
                                        },
                                        "bidStatistics": {"userSubmittedBidCount": 4},
                                    },
                                }
                            ],
                        },
                    }
                ],
            }
        }
    }
    client._session.post.side_effect = [
        _response(search_payload),
        _response(detail_payload),
        _response(search_payload),
    ]
    selling1, trunc1 = asyncio.run(client.async_fetch_modern_selling_listings())
    assert trunc1 is False
    assert selling1["2001"]["bid_count"] == 4
    assert selling1["2001"]["listing_type"] == "Chinese"
    assert client._session.post.call_count == 2

    # Second call hits metadata cache for 2001 (only 1 search call, 0 detail calls)
    selling2, trunc2 = asyncio.run(client.async_fetch_modern_selling_listings())
    assert trunc2 is False
    assert selling2["2001"]["title"] == "Camera"
    assert client._session.post.call_count == 3


def test_graphql_modern_watchlist_pagination_completeness_and_browse_enrichment() -> (
    None
):
    client = _client()
    client._granted_scopes = {CORE_SCOPE}
    page1 = {
        "data": {
            "userWatchList": {
                "items": [
                    {
                        "startedWatchingAt": "2026-12-01T00:00:00Z",
                        "startedWatchingPrice": {
                            "original": {"value": "50.00", "currency": "USD"}
                        },
                        "item": {
                            "itemId": "3001",
                            "itemIdRestReference": "v1|3001|0",
                            "auctionDataSummary": {
                                "endAtOrAfter": "2099-01-01T00:00:00Z",
                                "leadingBid": {
                                    "bidAmount": {
                                        "original": {
                                            "value": "55.00",
                                            "currency": "USD",
                                        }
                                    }
                                },
                                "bidStatistics": {"userSubmittedBidCount": 3},
                            },
                        },
                    }
                ],
                "pagination": {"nextCursor": "c2", "previousCursor": None},
                "watchListCount": 2,
                "watchListMaximum": 400,
            }
        }
    }
    page2 = {
        "data": {
            "userWatchList": {
                "items": [
                    {
                        "startedWatchingAt": "2026-12-02T00:00:00Z",
                        "startedWatchingPrice": {
                            "original": {"value": "20.00", "currency": "USD"}
                        },
                        "item": {
                            "itemId": "3002",
                            "itemIdRestReference": "v1|3002|0",
                            "itemTerms": {
                                "pricingTerms": {
                                    "fixedPrice": {
                                        "original": {
                                            "value": "18.50",
                                            "currency": "USD",
                                        }
                                    }
                                }
                            },
                        },
                    }
                ],
                "pagination": {"nextCursor": None, "previousCursor": "c1"},
                "watchListCount": 2,
                "watchListMaximum": 400,
            }
        }
    }
    client._session.post.side_effect = [_response(page1), _response(page2)]
    client.async_fetch_browse_item_summary = AsyncMock(
        side_effect=[
            {
                "title": "Vintage Lens",
                "image": {"imageUrl": "https://img/3001.jpg"},
                "itemWebUrl": "https://www.ebay.com/itm/3001",
                "buyingOptions": ["AUCTION"],
                "bidCount": 3,
            },
            {
                "title": "Tripod",
                "image": {"imageUrl": "https://img/3002.jpg"},
                "itemWebUrl": "https://www.ebay.com/itm/3002",
                "buyingOptions": ["FIXED_PRICE"],
            },
        ]
    )
    watched, truncated = asyncio.run(client.async_fetch_modern_watchlist())
    assert truncated is False
    assert set(watched) == {"3001", "3002"}
    assert watched["3001"]["title"] == "Vintage Lens"
    assert watched["3001"]["current_price"] == 55.0
    assert watched["3001"]["bid_count"] == 3
    assert watched["3002"]["current_price"] == 18.5
    assert watched["3002"]["listing_type"] == "FixedPriceItem"

    # Cursor loop rejected
    client._session.post.side_effect = None
    client._session.post.return_value = _response(page1)
    with pytest.raises(EbayParseError, match="pagination cursor"):
        asyncio.run(client.async_fetch_modern_watchlist(enrich_browse=False))

    # Truncated when returned count < watchListCount
    incomplete_page = {
        "data": {
            "userWatchList": {
                "items": [],
                "pagination": {"nextCursor": None},
                "watchListCount": 2,
                "watchListMaximum": 400,
            }
        }
    }
    client._session.post.return_value = _response(incomplete_page)
    watched_inc, trunc_inc = asyncio.run(
        client.async_fetch_modern_watchlist(enrich_browse=False)
    )
    assert watched_inc == {}
    assert trunc_inc is True


def test_graphql_modern_bidding_statuses_and_active_filtering() -> None:
    client = _client()
    payload = {
        "data": {
            "userBiddingActivity": {
                "auctions": [
                    {
                        "itemId": "4001",
                        "itemIdRestReference": "v1|4001|0",
                        "auctionDataSummary": {
                            "itemId": "4001",
                            "endAtOrAfter": "2099-01-01T00:00:00Z",
                            "biddingEndedAt": None,
                            "leadingBid": {
                                "bidAmount": {
                                    "original": {"value": "100.0", "currency": "USD"}
                                }
                            },
                            "bidStatistics": {"userSubmittedBidCount": 5},
                            "bidderAuctionDetails": {
                                "maxBid": {
                                    "original": {"value": "120.0", "currency": "USD"}
                                },
                                "userBiddingStatus": "WINNING",
                            },
                        },
                    },
                    {
                        "itemId": "4002",
                        "itemIdRestReference": "v1|4002|0",
                        "auctionDataSummary": {
                            "itemId": "4002",
                            "endAtOrAfter": "2099-01-02T00:00:00Z",
                            "biddingEndedAt": None,
                            "leadingBid": {
                                "bidAmount": {
                                    "original": {"value": "80.0", "currency": "USD"}
                                }
                            },
                            "bidStatistics": {"userSubmittedBidCount": 2},
                            "bidderAuctionDetails": {
                                "maxBid": {
                                    "original": {"value": "75.0", "currency": "USD"}
                                },
                                "userBiddingStatus": "OUTBID",
                            },
                        },
                    },
                    {
                        # Already ended historical auction must be excluded
                        "itemId": "4003",
                        "auctionDataSummary": {
                            "itemId": "4003",
                            "endAtOrAfter": "2020-01-01T00:00:00Z",
                            "biddingEndedAt": "2020-01-01T00:00:00Z",
                            "bidStatistics": {"userSubmittedBidCount": 1},
                            "bidderAuctionDetails": {"userBiddingStatus": "WINNING"},
                        },
                    },
                ],
                "paginationOutput": {"nextCursor": None, "previousCursor": None},
            }
        }
    }
    client._session.post.return_value = _response(payload)
    bidding, truncated = asyncio.run(
        client.async_fetch_modern_bidding(enrich_browse=False)
    )
    assert truncated is False
    assert set(bidding) == {"4001", "4002"}
    assert bidding["4001"]["winning"] is True
    assert bidding["4001"]["max_bid"] == 120.0
    assert bidding["4002"]["winning"] is False
    assert bidding["4002"]["current_price"] == 80.0


def test_graphql_seller_negotiation_active_offers_dedup_and_filtering() -> None:
    client = _client()
    page1 = {
        "data": {
            "sellerNegotiationHistory": {
                "__typename": "SellerNegotiationHistorySuccess",
                "itemNegotiations": [
                    {
                        "item": {"itemId": "5001", "itemIdRestReference": "v1|5001|0"},
                        "negotiations": [
                            {
                                "negotiationId": "neg-1",
                                "latestOffer": {
                                    "offerId": "off-1",
                                    "status": "PENDING",
                                    "offerCreatorRole": "BUYER",
                                    "expiresAt": "2099-01-01T00:00:00Z",
                                },
                            },
                            {
                                # Expired offer must NOT count
                                "negotiationId": "neg-2",
                                "latestOffer": {
                                    "offerId": "off-2",
                                    "status": "PENDING",
                                    "offerCreatorRole": "BUYER",
                                    "expiresAt": "2020-01-01T00:00:00Z",
                                },
                            },
                            {
                                # Historical accepted/declined must NOT count
                                "negotiationId": "neg-3",
                                "latestOffer": {
                                    "offerId": "off-3",
                                    "status": "DECLINED",
                                    "offerCreatorRole": "BUYER",
                                    "expiresAt": "2099-01-01T00:00:00Z",
                                },
                            },
                        ],
                    }
                ],
                "pagination": {"nextCursor": "p2", "previousCursor": None},
            }
        }
    }
    page2 = {
        "data": {
            "sellerNegotiationHistory": {
                "__typename": "SellerNegotiationHistorySuccess",
                "itemNegotiations": [
                    {
                        "item": {"itemId": "5001", "itemIdRestReference": "v1|5001|0"},
                        "negotiations": [
                            {
                                # Duplicate negotiationId across pages must deduplicate
                                "negotiationId": "neg-1",
                                "latestOffer": {
                                    "offerId": "off-1",
                                    "status": "PENDING",
                                    "offerCreatorRole": "BUYER",
                                    "expiresAt": "2099-01-01T00:00:00Z",
                                },
                            },
                            {
                                "negotiationId": "neg-4",
                                "latestOffer": {
                                    "offerId": "off-4",
                                    "status": "COUNTERED",
                                    "offerCreatorRole": "SELLER",
                                    "expiresAt": "2099-01-01T00:00:00Z",
                                },
                            },
                        ],
                    }
                ],
                "pagination": {"nextCursor": None, "previousCursor": "p1"},
            }
        }
    }
    client._session.post.side_effect = [_response(page1), _response(page2)]
    counts, truncated = asyncio.run(client.async_fetch_modern_active_offers())
    assert truncated is False
    assert counts == {"5001": 2}


def test_graphql_sold_unsold_distinguishes_orders_commitments_cancellations() -> None:
    client = _client()
    client._granted_scopes = {SCOPE_SELL_ORDER_READ, SCOPE_SELL_COMMITMENT_READ}
    ended_payload = {
        "data": {
            "sellerListingSearch": {
                "endedListings": {
                    "__typename": "SellerListings",
                    "listings": [
                        {"listingId": "6001", "listing": {"listingId": "6001"}},
                        {"listingId": "6002", "listing": {"listingId": "6002"}},
                        {"listingId": "6003", "listing": {"listingId": "6003"}},
                        {"listingId": "6004", "listing": {"listingId": "6004"}},
                        {
                            "listingId": "6005",
                            "listing": {
                                "listingId": "6005",
                                "listingTerms": {
                                    "lifecycleTerms": {
                                        "listingStatus": "ENDED",
                                        "endListingReason": "NOT_SOLD",
                                    }
                                },
                                "items": [
                                    {
                                        "itemId": "6005",
                                        "itemTerms": {
                                            "availability": {"quantitySold": 0}
                                        },
                                    }
                                ],
                            },
                        },
                    ],
                    "pagination": {"nextCursor": None, "totalElements": 5},
                }
            }
        }
    }
    orders_payload = {
        "data": {
            "orders": {
                "sellerOrders": {
                    "orders": [
                        {
                            "orderId": "o1",
                            "orderState": {
                                "__typename": "OrderConfirmed",
                                "fundingState": {"__typename": "PaymentsCompleted"},
                            },
                            "orderLineItems": [
                                {
                                    "orderLineItemId": "li1",
                                    "lineItem": {
                                        "__typename": "ContractListingItem",
                                        "quantity": 1,
                                        "item": {"itemId": "6001"},
                                    },
                                }
                            ],
                        },
                        {
                            # Cancelled order must NOT classify 6003 as sold
                            "orderId": "o2",
                            "orderState": {"__typename": "OrderCancelled"},
                            "orderLineItems": [
                                {
                                    "orderLineItemId": "li2",
                                    "lineItem": {
                                        "__typename": "ContractListingItem",
                                        "quantity": 1,
                                        "item": {"itemId": "6003"},
                                    },
                                }
                            ],
                        },
                    ],
                    "pagination": {"nextCursor": None},
                }
            }
        }
    }
    commitments_payload = {
        "data": {
            "itemCommitments": {
                "sellerItemCommitments": {
                    "itemCommitments": [
                        {
                            "itemCommitmentId": "c1",
                            "state": {
                                "__typename": "ItemCommitmentActive",
                                "fundingState": {"__typename": "PaymentsCompleted"},
                            },
                            "lineItem": {
                                "quantity": 1,
                                "item": {"itemId": "6002"},
                            },
                        },
                        {
                            "itemCommitmentId": "c2",
                            "state": {"__typename": "ItemCommitmentCancelled"},
                            "lineItem": {
                                "quantity": 1,
                                "item": {"itemId": "6004"},
                            },
                        },
                    ],
                    "pagination": {"nextCursor": None},
                }
            }
        }
    }
    client._session.post.side_effect = [
        _response(ended_payload),
        _response(orders_payload),
        _response(commitments_payload),
    ]
    classified, sold_count, unsold_count, truncated = asyncio.run(
        client.async_fetch_modern_sold_unsold_classification()
    )
    assert truncated is False
    assert classified == {
        "6001": "sold",
        "6002": "sold",
        "6003": "cancelled",
        "6004": "cancelled",
        "6005": "unsold",
    }
    assert sold_count == 2
    assert unsold_count == 1


def test_graphql_current_user_and_browse_403_suppression() -> None:
    client = _client()
    client._session.post.return_value = _response(
        {"data": {"user": {"userId": "u-123", "username": "buyer_name"}}}
    )
    user = asyncio.run(client.async_fetch_graphql_user())
    assert user["userId"] == "u-123"

    client._session.post.return_value = _response({"data": {"user": {}}})
    with pytest.raises(EbayParseError, match="userId"):
        asyncio.run(client.async_fetch_graphql_user())

    # Browse 403 marks browse.get_item denied so subsequent enrichment makes 0 calls
    client.async_fetch_browse_item_summary = AsyncMock(
        side_effect=EbayPartialFailure(
            "browse_item",
            failure=MagicMock(http_status=403),
        )
    )
    assert (
        asyncio.run(client.async_enrich_items_via_browse([("100", "v1|100|0")])) == {}
    )
    assert client.capability_cache.is_denied(
        "browse.get_item", environment="production", site_id="0"
    )
    assert (
        asyncio.run(client.async_enrich_items_via_browse([("101", "v1|101|0")])) == {}
    )
    assert client.async_fetch_browse_item_summary.await_count == 1


def test_modern_item_parsers_edge_cases_and_browse_enrichment() -> None:
    """Cover variation/fallback normalizers, Browse helpers, and sold/unsold classification edges."""
    from datetime import datetime

    from custom_components.ebay.parsers.modern_items import (
        classify_modern_sold_unsold,
        extract_listing_id,
        extract_money,
        normalize_modern_bidding_item,
        normalize_modern_selling_listing,
        normalize_modern_watched_item,
        parse_seller_negotiation_active_offers,
        rest_item_id_for_listing,
    )

    assert extract_listing_id(None, "v1|987654|12") == "987654"
    assert extract_listing_id("12345") == "12345"
    assert extract_listing_id("bad-id", " ") is None
    assert rest_item_id_for_listing("123", "v1|123|5") == "v1|123|5"
    assert rest_item_id_for_listing("bad", None) is None

    assert extract_money({"converted": {"value": "12.50", "currency": "eur"}}) == (
        12.5,
        "EUR",
    )
    assert extract_money("not-a-dict") == (None, None)

    assert normalize_modern_selling_listing("bad") is None  # type: ignore[arg-type]
    assert normalize_modern_selling_listing({"listingId": "bad"}) is None

    now = datetime(2026, 12, 1, tzinfo=UTC)
    gen_selling = normalize_modern_selling_listing(
        {
            "listingId": "777",
            "sellerProduct": {
                "ebayGeneratedTitle": "Generated",
                "images": [{"externalImageUrl": "https://ext/img.jpg", "order": 1}],
            },
            "listingTerms": {
                "listingFormat": "CLASSIFIED_AD",
                "totalQuantityAvailable": 2,
                "lifecycleTerms": {},
            },
            "items": [
                {
                    "itemId": "777",
                    "itemTerms": {
                        "pricingTerms": {
                            "auctionPrice": {
                                "startingBidPrice": {
                                    "original": {"value": "9.99", "currency": "GBP"}
                                }
                            }
                        }
                    },
                    "auctionDataSummary": {"endAtOrAfter": "2099-01-01T00:00:00Z"},
                }
            ],
        },
        now=now,
    )
    assert gen_selling is not None
    assert gen_selling["title"] == "Generated"
    assert gen_selling["listing_type"] == "AdType"
    assert gen_selling["current_price"] == 9.99
    assert gen_selling["currency"] == "GBP"
    assert gen_selling["image"] == "https://ext/img.jpg"
    assert gen_selling["quantity"] == 2

    assert normalize_modern_watched_item("bad") is None  # type: ignore[arg-type]
    assert normalize_modern_watched_item({"item": {"itemId": "bad"}}) is None
    watched_browse = normalize_modern_watched_item(
        {
            "startedWatchingPrice": {"original": {"value": "14.0", "currency": "USD"}},
            "item": {"itemId": "888"},
        },
        browse_detail={
            "title": "Browse Item",
            "currentBidPrice": {"value": "15.0", "currency": "usd"},
            "itemEndDate": "2099-01-01T00:00:00Z",
            "buyingOptions": ["CLASSIFIED_AD"],
            "bidCount": 2,
            "image": {"imageUrl": "https://img/888.jpg"},
            "itemWebUrl": "https://www.ebay.com/itm/888",
        },
        now=now,
    )
    assert watched_browse is not None
    assert watched_browse["current_price"] == 15.0
    assert watched_browse["listing_type"] == "AdType"
    assert watched_browse["bid_count"] == 2

    # Bidding item missing auctionDataSummary or ended -> None
    assert normalize_modern_bidding_item({"itemId": "900"}) is None
    assert (
        normalize_modern_bidding_item(
            {
                "itemId": "901",
                "auctionDataSummary": {
                    "endAtOrAfter": "2020-01-01T00:00:00Z",
                },
            },
            now=now,
        )
        is None
    )

    # Active offers malformed / invalid entries safely ignored
    assert (
        parse_seller_negotiation_active_offers(
            [
                "bad",  # type: ignore[list-item]
                {"item": "bad"},
                {"item": {"itemId": "bad"}, "negotiations": []},
                {"item": {"itemId": "910"}, "negotiations": "bad"},
                {
                    "item": {"itemId": "910"},
                    "negotiations": [
                        "bad",
                        {"negotiationId": "n1", "latestOffer": "bad"},
                    ],
                },
            ]
        )
        == {}
    )

    # Sold/unsold classification via REST orders + end_listing_reason + aged-out sold
    cls_map, sold_n, unsold_n = classify_modern_sold_unsold(
        {
            "10": {"quantity_sold": 0, "end_listing_reason": "END_AUCTION_AND_SELL"},
            "11": {
                "quantity_sold": 2,
                "end_listing_reason": "END_ITEM_ON_ZERO_QUANTITY",
            },
            "12": {"quantity_sold": 0, "end_listing_reason": "LOST"},
            "13": {"quantity_sold": 0},
            "14": {"quantity_sold": 0, "end_listing_reason": "NOT_SOLD"},
        },
        rest_orders={
            "o1": {
                "cancel_status": "NONE_REQUESTED",
                "payment_status": "PAID",
                "creation_date": "2026-11-25T00:00:00Z",
                "listing_ids": ["12", "99"],
            },
            "o2": {"cancel_status": "CANCELLED", "listing_ids": ["13"]},
        },
        now=now,
    )
    assert cls_map == {
        "10": "sold",
        "11": "sold",
        "12": "sold",
        "13": "cancelled",
        "14": "unsold",
        "99": "sold",
    }
    assert sold_n == 4
    assert unsold_n == 1


def test_capability_cache_and_browse_transport_paths() -> None:
    """Cover ApiCapabilityCache helpers and Browse getItem HTTP paths."""
    from custom_components.ebay.clients.capabilities import ApiCapabilityCache

    cache = ApiCapabilityCache()
    cache.mark_denied("OpA", "http_403")
    assert cache.is_denied("OpA", environment="production", site_id="0")
    assert cache.denied_operations() == {"OpA": "http_403"}
    assert not cache.can_use_modern(
        "OpB", granted_scopes={"s1"}, site_id="unknown", required_scopes=("s1",)
    )
    assert cache.can_use_modern(
        "OpB",
        granted_scopes={"s2"},
        site_id="0",
        required_scopes=("s1", "s2"),
        require_all=False,
    )
    assert cache.can_use_modern(
        "OpB", granted_scopes=set(), site_id="0", required_scopes=()
    )
    cache.clear()
    assert cache.denied_operations() == {}

    client = _client()
    assert asyncio.run(client.async_fetch_browse_item_summary("")) is None
    client._async_rest_get = AsyncMock(return_value={"title": "Cached"})
    res = asyncio.run(client.async_fetch_browse_item_summary("v1|100|0"))
    assert res == {"title": "Cached"}
    assert client._async_rest_get.await_count == 1

    # Enrichment caches results and enforces max_calls + ignores blank ids
    enriched1 = asyncio.run(
        client.async_enrich_items_via_browse(
            [("", None), ("100", "v1|100|0"), ("101", "v1|101|0")],
            max_calls=1,
        )
    )
    assert list(enriched1) == ["100"]
    # Second call returns 100 from metadata cache without hitting _async_rest_get again
    enriched2 = asyncio.run(
        client.async_enrich_items_via_browse([("100", "v1|100|0")], max_calls=1)
    )
    assert enriched2 == {"100": {"title": "Cached"}}
    assert client._async_rest_get.await_count == 2

    # Unsupported marketplace returns None for Browse getItem
    us_client = _client(site_id="unknown")
    assert asyncio.run(us_client.async_fetch_browse_item_summary("v1|100|0")) is None

    # Browse 403 marks operation permanently denied; transient errors soft-fail; auth raises
    import aiohttp

    browse_client = _client()
    browse_client.async_fetch_browse_item_summary = AsyncMock(
        side_effect=EbayPartialFailure("browse_item", details={"status": 500})
    )
    assert (
        asyncio.run(browse_client.async_enrich_items_via_browse([("10", "v1|10|0")]))
        == {}
    )
    from custom_components.ebay.models import ApiFailure

    rec_403 = ApiFailure(
        operation="browse.get_item",
        endpoint_key="browse",
        http_status=403,
        ebay_error_id=None,
        ebay_domain=None,
        ebay_category=None,
        message="forbidden",
        classification="permission",
        mapped_category="browse_item",
    )
    browse_client.async_fetch_browse_item_summary = AsyncMock(
        side_effect=EbayPartialFailure("browse_item", failure=rec_403)
    )
    assert (
        asyncio.run(browse_client.async_enrich_items_via_browse([("10", "v1|10|0")]))
        == {}
    )
    assert browse_client.capability_cache.is_denied(
        "browse.get_item", environment="production", site_id="0"
    )
    # Subsequent call short-circuits without invoking async_fetch_browse_item_summary
    browse_client.async_fetch_browse_item_summary.reset_mock()
    assert (
        asyncio.run(browse_client.async_enrich_items_via_browse([("10", "v1|10|0")]))
        == {}
    )
    assert browse_client.async_fetch_browse_item_summary.await_count == 0

    transient_client = _client()
    transient_client.async_fetch_browse_item_summary = AsyncMock(
        side_effect=aiohttp.ClientError("boom")
    )
    assert (
        asyncio.run(transient_client.async_enrich_items_via_browse([("10", "v1|10|0")]))
        == {}
    )
    auth_client = _client()
    auth_client.async_fetch_browse_item_summary = AsyncMock(
        side_effect=EbayAuthError("bad token")
    )
    with pytest.raises(EbayAuthError):
        asyncio.run(auth_client.async_enrich_items_via_browse([("10", "v1|10|0")]))


def test_graphql_ended_orders_commitments_and_error_branches() -> None:
    """Cover ended listings, GraphQL orders/commitments pagination, and error guards."""
    client = _client()
    # Ended listings pagination + invalid input error branch
    ended_p1 = {
        "data": {
            "sellerListingSearch": {
                "endedListings": {
                    "__typename": "SellerListings",
                    "listings": [
                        {
                            "listingId": "701",
                            "listing": {
                                "listingId": "701",
                                "listingTerms": {
                                    "lifecycleTerms": {
                                        "listingStatus": "ENDED",
                                        "endListingReason": "END_AUCTION_AND_SELL",
                                    }
                                },
                                "items": [
                                    {
                                        "itemId": "701",
                                        "itemTerms": {
                                            "availability": {"quantitySold": 1}
                                        },
                                    }
                                ],
                            },
                        }
                    ],
                    "pagination": {"nextCursor": "c2", "totalElements": 2},
                }
            }
        }
    }
    ended_p2 = {
        "data": {
            "sellerListingSearch": {
                "endedListings": {
                    "__typename": "SellerListings",
                    "listings": [{"listingId": "702", "listing": None}],
                    "pagination": {"nextCursor": None, "totalElements": 2},
                }
            }
        }
    }
    client._session.post.side_effect = [_response(ended_p1), _response(ended_p2)]
    ended, trunc = asyncio.run(client.async_fetch_modern_ended_listings())
    assert trunc is False
    assert ended["701"]["quantity_sold"] == 1
    assert "702" in ended

    # Multi-page seller orders & commitments
    orders_p1 = {
        "data": {
            "orders": {
                "sellerOrders": {
                    "orders": [{"orderId": "o1"}],
                    "pagination": {"nextCursor": "oc2"},
                }
            }
        }
    }
    orders_p2 = {
        "data": {
            "orders": {
                "sellerOrders": {
                    "orders": [{"orderId": "o2"}],
                    "pagination": {"nextCursor": None},
                }
            }
        }
    }
    comm_p1 = {
        "data": {
            "itemCommitments": {
                "sellerItemCommitments": {
                    "itemCommitments": [{"itemCommitmentId": "c1"}],
                    "pagination": {"nextCursor": "cc2"},
                }
            }
        }
    }
    comm_p2 = {
        "data": {
            "itemCommitments": {
                "sellerItemCommitments": {
                    "itemCommitments": [{"itemCommitmentId": "c2"}],
                    "pagination": {"nextCursor": None},
                }
            }
        }
    }
    client._session.post.side_effect = [
        _response(orders_p1),
        _response(orders_p2),
        _response(comm_p1),
        _response(comm_p2),
    ]
    orders, o_trunc = asyncio.run(client.async_fetch_modern_seller_orders())
    comms, c_trunc = asyncio.run(client.async_fetch_modern_seller_commitments())
    assert not o_trunc and len(orders) == 2
    assert not c_trunc and len(comms) == 2

    # Sold/unsold REST Fulfillment fallback when SCOPE_SELL_ORDER_READ absent
    client._granted_scopes = {SCOPE_SELL_COMMITMENT_READ}
    from custom_components.ebay.clients.scopes import SCOPE_FULFILLMENT_READONLY

    client._granted_scopes = {SCOPE_FULFILLMENT_READONLY}
    client.async_fetch_modern_ended_listings = AsyncMock(
        return_value=({"801": {"quantity_sold": 0}}, False)
    )
    client.async_fetch_orders = AsyncMock(
        return_value=(
            {
                "by_id": {
                    "o1": {
                        "cancel_status": "NONE_REQUESTED",
                        "payment_status": "PAID",
                        "listing_ids": ["801"],
                    },
                    "o2": {
                        "listing_ids": ["802"],
                    },
                }
            },
            False,
        )
    )
    cls_res, sold_n, unsold_n, trunc_res = asyncio.run(
        client.async_fetch_modern_sold_unsold_classification()
    )
    assert cls_res == {"801": "sold"}
    assert sold_n == 1 and unsold_n == 0 and trunc_res is False


def test_graphql_transport_and_detail_error_guards() -> None:
    """Cover GraphQL transport validation, retries, caching, and sellerListings error branches."""
    import aiohttp

    client = _client()
    client._accept_language = "en-US"
    # Invalid variables type
    with pytest.raises(ValueError):
        asyncio.run(client._async_graphql_query(ListingQuery.ACTIVE, ["bad"]))  # type: ignore[arg-type]

    # Unsupported marketplace
    bad_site = _client(site_id="99999")
    with pytest.raises(EbayApiError):
        asyncio.run(bad_site._async_graphql_query(ListingQuery.ACTIVE, {}))

    # Expired metadata cache entry is evicted cleanly
    client._set_cached_metadata("k1", {"x": 1})
    key_ts, key_val = client._metadata_cache["k1"]
    client._metadata_cache["k1"] = (key_ts - 999999, key_val)
    assert client._get_cached_metadata("k1") is None

    # Transport error retries and raises EbayApiError when exhausted
    retry_client = EbayApiClient(
        MagicMock(),
        environment="production",
        client_id="client",
        client_secret="secret",
        runame="runame",
        refresh_token="refresh",
        site_id="0",
        retry_policy=BoundedRetryPolicy(max_retries=1, base_delay=0),
    )
    retry_client.async_get_access_token = AsyncMock(return_value="access")
    retry_client._session.post.side_effect = aiohttp.ClientError("network down")
    with pytest.raises(EbayApiError, match="transport failed"):
        asyncio.run(retry_client._async_graphql_query(ListingQuery.CURRENT_USER, {}))

    # Non-5xx HTTP failure is not retried; 503 retries then exhausts
    retry_client._session.post.side_effect = [_response({}, status=400)]
    with pytest.raises(EbayApiError, match="HTTP failure"):
        asyncio.run(retry_client._async_graphql_query(ListingQuery.CURRENT_USER, {}))

    retry_client._session.post.side_effect = [
        _response({}, status=503),
        _response({}, status=503),
    ]
    with pytest.raises(EbayApiError):
        asyncio.run(retry_client._async_graphql_query(ListingQuery.CURRENT_USER, {}))

    # Invalid JSON / non-dict response / missing data
    # Trigger UnicodeDecodeError / aiohttp.ContentTypeError path
    resp_ct = MagicMock(status=200, headers={})
    resp_ct.json = AsyncMock(side_effect=aiohttp.ContentTypeError(MagicMock(), ()))
    ctx_ct = MagicMock()
    ctx_ct.__aenter__ = AsyncMock(return_value=resp_ct)
    ctx_ct.__aexit__ = AsyncMock(return_value=False)
    client._session.post.side_effect = [ctx_ct]
    with pytest.raises(EbayParseError, match="Invalid eBay GraphQL JSON"):
        asyncio.run(client._async_graphql_query(ListingQuery.CURRENT_USER, {}))

    client._session.post.side_effect = [_response(["not", "dict"], status=200)]
    with pytest.raises(EbayParseError, match="Invalid eBay GraphQL response"):
        asyncio.run(client._async_graphql_query(ListingQuery.CURRENT_USER, {}))

    client._session.post.side_effect = [_response({"data": None}, status=200)]
    with pytest.raises(EbayParseError, match="Missing eBay GraphQL data"):
        asyncio.run(client._async_graphql_query(ListingQuery.CURRENT_USER, {}))

    # sellerListings error unions and invalid ID guards
    with pytest.raises(ValueError):
        asyncio.run(client.async_fetch_modern_listing("abc"))

    client._session.post.side_effect = [
        _response({"data": {"sellerListings": None}}),
        _response(
            {
                "data": {
                    "sellerListings": {
                        "__typename": "ListingIdsMaxLimitError",
                    }
                }
            }
        ),
        _response(
            {
                "data": {
                    "sellerListings": {
                        "__typename": "UnexpectedUnion",
                    }
                }
            }
        ),
        _response(
            {
                "data": {
                    "sellerListings": {
                        "__typename": "ListingsSuccess",
                        "listings": [],
                    }
                }
            }
        ),
        _response(
            {
                "data": {
                    "sellerListings": {
                        "__typename": "ListingsSuccess",
                        "listings": ["bad-row"],
                    }
                }
            }
        ),
        _response(
            {
                "data": {
                    "sellerListings": {
                        "__typename": "ListingsSuccess",
                        "listings": [
                            {
                                "__typename": "ListingPartialSuccess",
                                "listingId": "123",
                                "listing": {"listingId": "123", "title": "Partial"},
                            }
                        ],
                    }
                }
            }
        ),
        _response(
            {
                "data": {
                    "sellerListings": {
                        "__typename": "ListingsSuccess",
                        "listings": [
                            {
                                "__typename": "ListingPartialSuccess",
                                "listingId": "999",
                                "listing": None,
                            }
                        ],
                    }
                }
            }
        ),
    ]
    for _ in range(5):
        with pytest.raises((EbayParseError, EbayApiError)):
            asyncio.run(client.async_fetch_modern_listing("123"))
    partial_ok = asyncio.run(client.async_fetch_modern_listing("123"))
    assert partial_ok["title"] == "Partial"
    with pytest.raises(EbayApiError, match="partial failure"):
        asyncio.run(client.async_fetch_modern_listing("123"))


def test_modern_items_parser_edge_cases() -> None:
    """Cover edge cases in parsers/modern_items.py for extraction & classification."""
    from datetime import datetime

    from custom_components.ebay.parsers.modern_items import (
        classify_modern_sold_unsold,
        extract_listing_id,
        extract_money,
        normalize_modern_bidding_item,
        normalize_modern_selling_listing,
        normalize_modern_watched_item,
        parse_seller_negotiation_active_offers,
    )

    assert extract_listing_id("v1|123456|0") == "123456"
    assert extract_listing_id("789012") == "789012"
    assert extract_listing_id("") is None
    assert extract_money({"original": {"value": "12.50", "currency": "GBP"}}) == (
        12.5,
        "GBP",
    )
    assert extract_money({"converted": {"value": "9.99", "currency": "EUR"}}) == (
        9.99,
        "EUR",
    )
    assert extract_money({"original": {"value": "bad", "currency": "USD"}}) == (
        None,
        None,
    )
    assert extract_money("not-a-dict") == (None, None)

    assert normalize_modern_selling_listing({"listingId": ""}) is None
    assert normalize_modern_watched_item({"item": None}) is None
    assert normalize_modern_bidding_item({"itemId": "bad-id"}) is None

    # Variation & multi-quantity selling listing
    now = datetime(2026, 5, 1, tzinfo=UTC)
    multi = normalize_modern_selling_listing(
        {
            "listingId": "5001",
            "sellerProduct": {"title": "Widget"},
            "listingTerms": {
                "listingFormat": "FIXED_PRICE",
                "lifecycleTerms": {
                    "listingStatus": "ACTIVE",
                    "scheduledEndAt": "2026-05-03T00:00:00Z",
                },
            },
            "items": [
                {
                    "itemId": "5001-1",
                    "itemTerms": {
                        "availability": {
                            "quantityAvailable": 2,
                            "quantitySold": 3,
                        }
                    },
                }
            ],
        },
        now=now,
    )
    assert multi is not None
    assert multi["quantity"] == 5
    assert multi["quantity_available"] == 2
    assert multi["quantity_sold"] == 3

    # Negotiations filtering (dedup, expired, declined, active offer)
    offers = parse_seller_negotiation_active_offers(
        [
            {
                "item": {"itemId": "v1|5001|0"},
                "negotiations": [
                    {
                        "negotiationId": "n1",
                        "latestOffer": {
                            "status": "PENDING",
                            "expiresAt": "2099-01-01T00:00:00Z",
                        },
                    },
                    {
                        "negotiationId": "n1",
                        "latestOffer": {
                            "status": "PENDING",
                            "expiresAt": "2099-01-01T00:00:00Z",
                        },
                    },
                    {
                        "negotiationId": "n2",
                        "latestOffer": {"status": "DECLINED"},
                    },
                    {
                        "negotiationId": "n3",
                        "latestOffer": {
                            "status": "PENDING",
                            "expiresAt": "2000-01-01T00:00:00Z",
                        },
                    },
                ],
            }
        ],
        now=now,
    )
    assert offers == {"5001": 1}

    # Sold/unsold classification edge cases (cancelled order, unpaid commitment, ended quantity)
    cls_map, s_cnt, u_cnt = classify_modern_sold_unsold(
        ended_listings={
            "601": {"quantity_sold": 0, "listing_status": "ENDED"},
            "602": {"quantity_sold": 1, "listing_status": "ENDED"},
            "603": {"quantity_sold": 0, "listing_status": "ENDED"},
            "604": {"quantity_sold": 0, "listing_status": "ENDED"},
            "605": {
                "quantity_sold": 0,
                "listing_status": "ENDED",
                "end_listing_reason": "NOT_SOLD",
            },
        },
        graphql_orders=[
            {
                "orderId": "o-cancelled",
                "orderState": {"__typename": "OrderCancelled"},
                "orderLineItems": [{"lineItem": {"item": {"itemId": "601"}}}],
            },
            {
                "orderId": "o-paid",
                "orderState": {
                    "__typename": "OrderConfirmed",
                    "fundingState": {"__typename": "PaymentsCompleted"},
                },
                "orderLineItems": [{"lineItem": {"item": {"itemId": "603"}}}],
            },
        ],
        commitments=[
            {
                "state": {"__typename": "ItemCommitmentCancelled"},
                "lineItem": {"item": {"itemId": "604"}},
            }
        ],
    )
    assert cls_map["601"] == "cancelled"
    assert cls_map["602"] == "sold"
    assert cls_map["603"] == "sold"
    assert cls_map["604"] == "cancelled"
    assert cls_map["605"] == "unsold"
    assert s_cnt == 2 and u_cnt == 1


def test_modern_selling_ended_and_watchlist_edge_cases() -> None:
    """Cover selling fallback detail enrichment, caching, and pagination error guards."""
    client = _client()
    # Active selling row missing inline listing falls back to sellerListings, caches,
    # deduplicates repeated listingIds, and marks truncated when totalElements != len
    active_p1 = {
        "data": {
            "sellerListingSearch": {
                "activeListings": {
                    "__typename": "SellerListings",
                    "listings": [
                        {"listingId": "901"},
                        {"listingId": "901"},
                    ],
                    "pagination": {"nextCursor": None, "totalElements": 2},
                }
            }
        }
    }
    detail_901 = {
        "data": {
            "sellerListings": {
                "__typename": "ListingsSuccess",
                "listings": [
                    {
                        "__typename": "ListingSuccess",
                        "listingId": "901",
                        "listing": {
                            "listingId": "901",
                            "sellerProduct": {"title": "Fallback Detail"},
                            "listingTerms": {
                                "listingFormat": "FIXED_PRICE",
                                "lifecycleTerms": {"listingStatus": "ACTIVE"},
                            },
                            "items": [],
                        },
                    }
                ],
            }
        }
    }
    client._session.post.side_effect = [_response(active_p1), _response(detail_901)]
    selling1, trunc1 = asyncio.run(client.async_fetch_modern_selling_listings())
    assert trunc1 is True
    assert selling1["901"]["title"] == "Fallback Detail"

    # Second call finds 901 in metadata cache without calling sellerListings again
    client._session.post.side_effect = [_response(active_p1)]
    selling2, trunc2 = asyncio.run(client.async_fetch_modern_selling_listings())
    assert trunc2 is True
    assert selling2["901"]["title"] == "Fallback Detail"

    # Error branches for async_fetch_modern_selling_listings
    bad_selling_payloads = [
        {"data": {"sellerListingSearch": {"activeListings": None}}},
        {
            "data": {
                "sellerListingSearch": {
                    "activeListings": {"__typename": "SellerListingSearchInvalidInput"}
                }
            }
        },
        {
            "data": {
                "sellerListingSearch": {"activeListings": {"__typename": "OtherError"}}
            }
        },
        {
            "data": {
                "sellerListingSearch": {
                    "activeListings": {
                        "__typename": "SellerListings",
                        "listings": None,
                        "pagination": {},
                    }
                }
            }
        },
        {
            "data": {
                "sellerListingSearch": {
                    "activeListings": {
                        "__typename": "SellerListings",
                        "listings": ["not-dict"],
                        "pagination": {},
                    }
                }
            }
        },
        {
            "data": {
                "sellerListingSearch": {
                    "activeListings": {
                        "__typename": "SellerListings",
                        "listings": [{"listingId": "not-decimal"}],
                        "pagination": {},
                    }
                }
            }
        },
        {
            "data": {
                "sellerListingSearch": {
                    "activeListings": {
                        "__typename": "SellerListings",
                        "listings": [],
                        "pagination": {"nextCursor": None, "totalElements": -1},
                    }
                }
            }
        },
        {
            "data": {
                "sellerListingSearch": {
                    "activeListings": {
                        "__typename": "SellerListings",
                        "listings": [],
                        "pagination": {"nextCursor": 123, "totalElements": 0},
                    }
                }
            }
        },
    ]
    for bad in bad_selling_payloads:
        client._session.post.side_effect = [_response(bad)]
        with pytest.raises((EbayParseError, EbayApiError)):
            asyncio.run(client.async_fetch_modern_selling_listings())

    # Real eBay GraphQL empty SellerListings responses with pagination: None or nextCursor: ""
    for empty_paging in (None, {"nextCursor": "", "totalElements": None}):
        client._session.post.side_effect = [
            _response(
                {
                    "data": {
                        "sellerListingSearch": {
                            "activeListings": {
                                "__typename": "SellerListings",
                                "listings": [],
                                "pagination": empty_paging,
                            }
                        }
                    }
                }
            )
        ]
        empty_selling, empty_trunc = asyncio.run(
            client.async_fetch_modern_selling_listings()
        )
        assert empty_selling == {}
        assert empty_trunc is False

    # Error branches for async_fetch_modern_ended_listings & userWatchList
    bad_ended_payloads = [
        {"data": {"sellerListingSearch": {"endedListings": None}}},
        {
            "data": {
                "sellerListingSearch": {
                    "endedListings": {"__typename": "SellerListingSearchInvalidInput"}
                }
            }
        },
        {
            "data": {
                "sellerListingSearch": {"endedListings": {"__typename": "Unexpected"}}
            }
        },
        {
            "data": {
                "sellerListingSearch": {
                    "endedListings": {
                        "__typename": "SellerListings",
                        "listings": [],
                        "pagination": {"nextCursor": None, "totalElements": "bad"},
                    }
                }
            }
        },
        {
            "data": {
                "sellerListingSearch": {
                    "endedListings": {
                        "__typename": "SellerListings",
                        "listings": [],
                        "pagination": {"nextCursor": 123, "totalElements": 0},
                    }
                }
            }
        },
    ]
    for bad in bad_ended_payloads:
        client._session.post.side_effect = [_response(bad)]
        with pytest.raises((EbayParseError, EbayApiError)):
            asyncio.run(client.async_fetch_modern_ended_listings())

    bad_watch_payloads = [
        {"data": {"userWatchList": None}},
        {"data": {"userWatchList": {"items": [], "watchListCount": -1}}},
        {
            "data": {
                "userWatchList": {
                    "items": [],
                    "watchListCount": 0,
                    "pagination": "bad",
                }
            }
        },
        {
            "data": {
                "userWatchList": {
                    "items": [{"item": None}],
                    "watchListCount": 1,
                    "pagination": {},
                }
            }
        },
        {
            "data": {
                "userWatchList": {
                    "items": [{"item": {"itemId": "bad-id"}}],
                    "watchListCount": 1,
                    "pagination": {},
                }
            }
        },
        {
            "data": {
                "userWatchList": {
                    "items": [],
                    "watchListCount": 0,
                    "pagination": {"nextCursor": 123},
                }
            }
        },
    ]
    for bad in bad_watch_payloads:
        client._session.post.side_effect = [_response(bad)]
        with pytest.raises(EbayParseError):
            asyncio.run(client.async_fetch_modern_watchlist(enrich_browse=False))


def test_schema_page_size_budgets_partial_success_and_retries() -> None:
    """Verify schema-verified pagination caps, partial detail extraction, retries, and cancellation."""
    from datetime import datetime

    from custom_components.ebay.clients.graphql import (
        _BIDDING_PAGE_SIZE,
        _BROWSE_BUDGET_PER_REFRESH,
        _MAX_DETAIL_CALLS_PER_POLL,
        _MAX_MODERN_REQUESTS_PER_REFRESH,
    )
    from custom_components.ebay.parsers.modern_items import (
        classify_modern_sold_unsold_detailed,
    )

    assert _BIDDING_PAGE_SIZE == 20
    assert _MAX_DETAIL_CALLS_PER_POLL == 25
    assert _MAX_MODERN_REQUESTS_PER_REFRESH == 60
    assert _BROWSE_BUDGET_PER_REFRESH == 20

    client = _client()
    # 1. ListingPartialSuccess includes partial `listing` data and is cached
    detail_payload = {
        "data": {
            "sellerListings": {
                "__typename": "ListingsSuccess",
                "listings": [
                    {
                        "__typename": "ListingPartialSuccess",
                        "listingId": "111",
                        "listing": {
                            "listingId": "111",
                            "sellerProduct": {"title": "Partial Still Extracted"},
                            "listingTerms": {
                                "listingFormat": "FIXED_PRICE",
                                "lifecycleTerms": {"listingStatus": "ACTIVE"},
                            },
                            "items": [],
                        },
                        "errors": [{"message": "minor warning"}],
                    }
                ],
            }
        }
    }
    client._session.post.side_effect = [_response(detail_payload)]
    details = asyncio.run(client.async_fetch_modern_listing("111"))
    assert details["listingId"] == "111"

    # 2. HTTP 503 retry increments _last_retry_count; HTTP 429 records rate-limit & fails fast
    retry_client = EbayApiClient(
        MagicMock(),
        environment="production",
        client_id="client",
        client_secret="secret",
        runame="runame",
        refresh_token="refresh",
        site_id="0",
        retry_policy=BoundedRetryPolicy(max_retries=1, base_delay=0),
    )
    retry_client.async_get_access_token = AsyncMock(return_value="access")
    retry_client._session.post.side_effect = [
        _response({"errors": [{"message": "Transient"}]}, status=503),
        _response({"data": {"user": {"userId": "u1", "username": "seller"}}}),
    ]
    user_data = asyncio.run(
        retry_client._async_graphql_query(ListingQuery.CURRENT_USER, {})
    )
    assert user_data["user"]["username"] == "seller"
    assert retry_client._last_retry_count == 1

    retry_client._session.post.side_effect = [
        _response(
            {"errors": [{"message": "Rate limit"}]},
            status=429,
            headers={"Retry-After": "12"},
        )
    ]
    with pytest.raises(EbayGraphQLRateLimitError):
        asyncio.run(retry_client._async_graphql_query(ListingQuery.CURRENT_USER, {}))

    # 3. CancelledError must propagate immediately without being wrapped or retried
    client._session.post.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(client._async_graphql_query(ListingQuery.CURRENT_USER, {}))

    # 4. Aggregate modern request budget and Browse deduplication/cap
    client._begin_modern_refresh_budget()
    try:
        for _ in range(_MAX_MODERN_REQUESTS_PER_REFRESH):
            assert client._consume_modern_request_budget() is True
        assert client._consume_modern_request_budget() is False
        assert client._modern_refresh_budget is not None
        assert client._modern_refresh_budget["exhausted"] is True
    finally:
        client._end_modern_refresh_budget()

    browse_client = _client()
    browse_client.async_fetch_browse_item_summary = AsyncMock(
        return_value={"title": "Browsed"}
    )
    browse_client._begin_modern_refresh_budget()
    try:
        items = [(str(1000 + i), f"v1|{1000 + i}|0") for i in range(25)]
        # Deduplication + per-refresh budget cap of 20 Browse lookups
        dup_items = items + items[:3]
        enriched = asyncio.run(browse_client.async_enrich_items_via_browse(dup_items))
        assert len(enriched) == _BROWSE_BUDGET_PER_REFRESH
        assert (
            browse_client.async_fetch_browse_item_summary.await_count
            == _BROWSE_BUDGET_PER_REFRESH
        )
    finally:
        browse_client._end_modern_refresh_budget()

    # 5. Adversarial classify_modern_sold_unsold_detailed matrix
    now = datetime(2026, 12, 1, tzinfo=UTC)
    cls_map, detail_map, sold_cnt, unsold_cnt = classify_modern_sold_unsold_detailed(
        ended_listings={
            "2001": {},  # Missing qty & no order/end_reason -> unknown (never unsold)
            "2002": {"quantity_sold": 0, "end_listing_reason": "NOT_SOLD"},
            "2003": {
                "quantity_sold": 1,
                "quantity_available": 2,
                "end_listing_reason": "LOST",
            },
            "2004": {},  # OrderMissingState -> unknown
            "2005": {},  # OrderPlaced -> unpaid
            "2006": {},  # ItemCommitmentActive (unpaid) -> unpaid
            "2007": {},  # ItemCommitmentLocked -> unpaid
            "2008": {},  # ItemCommitmentCompleted -> sold
            "2009": {},  # REST order missing status -> unknown
            "2010": {},  # Stale REST order (>60d) -> unknown
        },
        graphql_orders=[
            {
                "orderId": "o-missing-state",
                "orderState": None,
                "orderLineItems": [{"lineItem": {"item": {"itemId": "2004"}}}],
            },
            {
                "orderId": "o-placed",
                "orderState": {"__typename": "OrderPlaced"},
                "orderLineItems": [{"lineItem": {"item": {"itemId": "2005"}}}],
            },
            {
                "orderId": "o-completed-2003",
                "orderState": {
                    "__typename": "OrderConfirmed",
                    "fundingState": {"__typename": "PaymentsCompleted"},
                },
                "confirmedAt": "2026-11-28T00:00:00Z",
                "orderLineItems": [{"lineItem": {"item": {"itemId": "2003"}}}],
            },
        ],
        commitments=[
            {
                "state": {"__typename": "ItemCommitmentActive"},
                "lineItem": {"item": {"itemId": "2006"}},
            },
            {
                "state": {"__typename": "ItemCommitmentLocked"},
                "lineItem": {"item": {"itemId": "2007"}},
            },
            {
                "state": {"__typename": "ItemCommitmentCompleted"},
                "createdAt": "2026-11-29T00:00:00Z",
                "lineItem": {"item": {"itemId": "2008"}},
            },
        ],
        rest_orders={
            "ro-missing": {"listing_ids": ["2009"]},
            "ro-stale": {
                "cancel_status": "NONE_REQUESTED",
                "payment_status": "PAID",
                "creation_date": "2026-01-01T00:00:00Z",
                "listing_ids": ["2010"],
            },
            "ro-aged-out-valid": {
                "cancel_status": "NONE_REQUESTED",
                "payment_status": "PAID",
                "creation_date": "2026-11-25T00:00:00Z",
                "listing_ids": ["2999"],
            },
        },
        now=now,
        lookback_days=60,
        evidence_truncated=False,
    )
    assert detail_map == {
        "2001": "unknown",
        "2002": "unsold",
        "2003": "partially_sold",
        "2004": "unknown",
        "2005": "unpaid",
        "2006": "unpaid",
        "2007": "unpaid",
        "2008": "completed",
        "2009": "unknown",
        "2010": "unknown",
        "2999": "completed",
    }
    assert cls_map["2003"] == "sold"
    assert cls_map["2008"] == "sold"
    assert cls_map["2999"] == "sold"
    assert cls_map["2001"] == "unknown"
    assert cls_map["2002"] == "unsold"
    assert sold_cnt == 3
    assert unsold_cnt == 1

    # With evidence_truncated=True, an ended listing without sold evidence stays unknown
    trunc_cls, _det, _s, u_cnt = classify_modern_sold_unsold_detailed(
        ended_listings={"3001": {"quantity_sold": 0, "end_listing_reason": "NOT_SOLD"}},
        graphql_orders=[],
        evidence_truncated=True,
    )
    assert trunc_cls == {"3001": "unknown"}
    assert u_cnt == 0

    # 6. Additional GraphQL/REST order & commitment sub-states + 403 fallback + user errors
    from custom_components.ebay.parsers.modern_items import (
        _classify_commitment_state,
        _classify_graphql_order_state,
        _classify_rest_order_state,
    )

    assert (
        _classify_graphql_order_state(
            {
                "orderState": {
                    "__typename": "OrderConfirmed",
                    "cancelState": {"__typename": "ContractCancelCompleted"},
                }
            }
        )
        == "cancelled"
    )
    assert (
        _classify_graphql_order_state(
            {
                "orderState": {
                    "__typename": "OrderConfirmed",
                    "fundingState": {"__typename": "PaymentsFailure"},
                }
            }
        )
        == "unpaid"
    )
    assert (
        _classify_graphql_order_state({"orderState": {"__typename": "OrderAbandoned"}})
        == "cancelled"
    )
    assert (
        _classify_commitment_state(
            {
                "state": {
                    "__typename": "ItemCommitmentActive",
                    "cancelState": {"__typename": "ContractCancelCompleted"},
                }
            }
        )
        == "cancelled"
    )
    assert (
        _classify_rest_order_state(
            {"cancel_status": "NONE_REQUESTED", "payment_status": "PENDING"}
        )
        == "unpaid"
    )
    assert (
        _classify_rest_order_state(
            {"cancel_status": "NONE_REQUESTED", "payment_status": "FULLY_REFUNDED"}
        )
        == "cancelled"
    )

    # GraphQL orders 403 -> falls back to REST Fulfillment orders; commitments 403 -> continues safely
    from custom_components.ebay.clients.scopes import SCOPE_FULFILLMENT_READONLY

    fb_client = _client()
    fb_client._granted_scopes = {
        SCOPE_SELL_ORDER_READ,
        SCOPE_SELL_COMMITMENT_READ,
        SCOPE_FULFILLMENT_READONLY,
    }
    fb_client.async_fetch_modern_ended_listings = AsyncMock(
        return_value=({"850": {"quantity_sold": 0}}, False)
    )
    fb_client.async_fetch_modern_seller_orders = AsyncMock(
        side_effect=EbayGraphQLPermissionError("orders denied")
    )
    fb_client.async_fetch_modern_seller_commitments = AsyncMock(
        side_effect=EbayGraphQLPermissionError("commitments denied")
    )
    fb_client.async_fetch_orders = AsyncMock(
        return_value=(
            {
                "by_id": {
                    "ro1": {
                        "cancel_status": "NONE_REQUESTED",
                        "payment_status": "PAID",
                        "listing_ids": ["850"],
                    }
                }
            },
            False,
        )
    )
    fb_cls, fb_s, fb_u, fb_trunc = asyncio.run(
        fb_client.async_fetch_modern_sold_unsold_classification()
    )
    assert fb_cls == {"850": "sold"}
    assert fb_s == 1 and fb_u == 0 and fb_trunc is False

    # GraphQL user parser guards
    u_client = _client()
    for bad_user in (
        {"data": {"user": None}},
        {"data": {"user": {"userId": "  "}}},
    ):
        u_client._session.post.side_effect = [_response(bad_user)]
        with pytest.raises(EbayParseError):
            asyncio.run(u_client.async_fetch_graphql_user())
