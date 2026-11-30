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
    EbayParseError,
    EbayPartialFailure,
)
from custom_components.ebay.clients.graphql import ListingQuery
from custom_components.ebay.clients.resilience import BoundedRetryPolicy
from custom_components.ebay.clients.scopes import SCOPE_IDENTITY_READONLY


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
                    "listings": [{"listingId": value} for value in ids],
                    "pagination": {"nextCursor": cursor, "totalElements": total},
                }
            }
        }
    }


def test_graphql_listing_pagination() -> None:
    client = _client()
    client._session.post.side_effect = [
        _response(_page(["100"], 2, "next")),
        _response(_page(["200"], 2)),
    ]
    ids, truncated = asyncio.run(client.async_fetch_modern_listing_ids())
    assert ids == {"100", "200"}
    assert truncated is False
    first, second = client._session.post.call_args_list
    assert first.args[0] == "https://graphqlapi.ebay.com/graphql"
    assert first.kwargs["headers"]["X-EBAY-C-MARKETPLACE-ID"] == "EBAY_US"
    assert first.kwargs["headers"]["Authorization"] == "Bearer access"
    assert first.kwargs["allow_redirects"] is False
    assert first.kwargs["json"]["operationName"] == "ActiveListings"
    assert first.kwargs["json"]["variables"] == {
        "input": {"pagination": {"maxPageSize": 100}}
    }
    assert second.kwargs["json"]["variables"] == {
        "input": {"pagination": {"pageCursor": "next", "pageIndex": 1}}
    }


def test_graphql_ended_sandbox_search() -> None:
    client = _client(environment="sandbox", site_id="77")
    client._session.post.return_value = _response(_page([], 0, ended=True))
    assert asyncio.run(client.async_fetch_modern_listing_ids(ended=True)) == (
        set(),
        False,
    )
    call = client._session.post.call_args
    assert call.args[0] == "https://graphqlapi.sandbox.ebay.com/graphql"
    assert call.kwargs["headers"]["X-EBAY-C-MARKETPLACE-ID"] == "EBAY_DE"
    assert call.kwargs["json"]["operationName"] == "EndedListings"


def test_graphql_missing_listings_are_not_complete() -> None:
    client = _client()
    client._session.post.return_value = _response(_page(["100"], 2))
    assert asyncio.run(client.async_fetch_modern_listing_ids()) == ({"100"}, True)


def test_graphql_repeated_cursor_is_rejected() -> None:
    client = _client()
    client._session.post.return_value = _response(_page(["100"], 2, "repeat"))
    with pytest.raises(EbayParseError, match="pagination cursor"):
        asyncio.run(client.async_fetch_modern_listing_ids())


def test_graphql_page_limit_marks_truncation() -> None:
    client = _client()
    client._session.post.side_effect = [
        _response(_page([str(i)], 100, str(i))) for i in range(1, 21)
    ]
    ids, truncated = asyncio.run(client.async_fetch_modern_listing_ids())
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
        asyncio.run(client.async_fetch_modern_listing_ids())


def test_graphql_execution_errors_are_not_logged(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = _client()
    payload = _page(["100"], 1)
    payload["errors"] = [{"message": "private-user@example.com secret"}]
    client._session.post.return_value = _response(payload)
    with pytest.raises(EbayApiError) as err:
        asyncio.run(client.async_fetch_modern_listing_ids())
    assert "private-user" not in str(err.value)
    assert "private-user" not in caplog.text


def test_graphql_auth_refresh_and_retry() -> None:
    client = _client()
    client._session.post.side_effect = [
        _response({}, 401),
        _response({}, 503),
        _response(_page([], 0)),
    ]
    assert asyncio.run(client.async_fetch_modern_listing_ids()) == (set(), False)
    client.async_refresh_access_token.assert_awaited_once_with(failed_token="access")


def test_graphql_second_401_requires_reauth() -> None:
    client = _client()
    client._session.post.return_value = _response({}, 401)
    with pytest.raises(EbayAuthError):
        asyncio.run(client.async_fetch_modern_listing_ids())
    assert client._session.post.call_count == 2


def test_graphql_rate_limit_is_operation_scoped() -> None:
    client = _client()
    client._session.post.return_value = _response({}, 429, {"Retry-After": "60"})
    for _ in range(2):
        with pytest.raises(EbayApiError) as err:
            asyncio.run(client.async_fetch_modern_listing_ids())
        assert err.value.status == 429
    assert client._session.post.call_count == 1
    client._session.post.return_value = _response(_page([], 0, ended=True))
    assert asyncio.run(client.async_fetch_modern_listing_ids(ended=True)) == (
        set(),
        False,
    )


def test_graphql_rejects_unlisted_query() -> None:
    client = _client()
    with pytest.raises(ValueError, match="Unsupported GraphQL operation"):
        asyncio.run(client._async_graphql_query("mutation", {}))
    client._session.post.assert_not_called()


def test_graphql_unknown_marketplace_does_not_send_token() -> None:
    client = _client(site_id="unknown")
    with pytest.raises(EbayApiError, match="Unsupported GraphQL marketplace"):
        asyncio.run(client.async_fetch_modern_listing_ids())
    client._session.post.assert_not_called()


def test_graphql_cancellation_propagates() -> None:
    client = _client()
    client._session.post.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(client.async_fetch_modern_listing_ids())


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
