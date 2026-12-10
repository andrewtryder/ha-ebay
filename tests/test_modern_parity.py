"""Tests for the opt-in read-only modern parity validation tool."""

from __future__ import annotations

from datetime import datetime, timedelta, UTC
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from custom_components.ebay.account_identity import (
    AccountBindingState,
    AccountIdentifierType,
    AccountIdentity,
    AccountIdentityProvenance,
)
from scripts.validate_modern_parity import (
    EXIT_CONFIG_ERROR,
    EXIT_EXTERNALLY_BLOCKED,
    EXIT_PARITY_OR_API_FAIL,
    EXIT_PASS,
    ParityStatus,
    _item_collection_status,
    _run_live_parity,
    build_sanitized_parity_report,
    compare_classification,
    compare_identities,
    compare_item_collections,
    compare_offer_counts,
    compare_views_semantics,
    main,
)


def test_compare_item_collections_is_sanitized_and_accurate() -> None:
    end = datetime(2099, 1, 1, tzinfo=UTC)
    xml_items = {
        "secret-listing-1": {
            "title": "Secret Rare Camera",
            "listing_type": "FixedPriceItem",
            "current_price": 100.0,
            "currency": "USD",
            "end_time": end,
            "bid_count": 0,
            "url": "https://www.ebay.com/itm/secret-listing-1",
            "image": "https://img/1.jpg",
        },
        "secret-listing-2": {
            "title": "Only XML",
            "listing_type": "Chinese",
            "current_price": 50.0,
            "currency": "USD",
            "end_time": end,
            "bid_count": 2,
            "url": "https://www.ebay.com/itm/secret-listing-2",
            "image": None,
        },
    }
    modern_items = {
        "secret-listing-1": {
            "title": "Secret Rare Camera",
            "listing_type": "FixedPriceItem",
            "current_price": 100.0,
            "currency": "USD",
            "end_time": end + timedelta(seconds=1),
            "bid_count": 0,
            "url": "https://www.ebay.com/itm/secret-listing-1",
            "image": None,
        },
    }
    stats = compare_item_collections(
        "watched", xml_items, modern_items, xml_truncated=False, modern_truncated=False
    )
    assert stats["xml_count"] == 2
    assert stats["modern_count"] == 1
    assert stats["overlap_count"] == 1
    assert stats["only_in_xml_count"] == 1
    assert stats["field_stats"]["title"]["matched"] == 1
    assert stats["field_stats"]["image"]["modern_missing"] == 1
    blob = json.dumps(stats)
    assert "secret-listing-1" not in blob
    assert "Secret Rare Camera" not in blob


def test_compare_classification_offers_views_and_identities() -> None:
    cls_res = compare_classification(
        {"1": "sold", "2": "unsold"},
        {"1": "sold", "2": "sold", "3": "unsold"},
    )
    assert cls_res["matched_status_count"] == 1
    assert cls_res["mismatched_status_count"] == 1

    offers_res = compare_offer_counts(
        {"1": {"offers": 2}, "2": {"offers": 0}},
        {"1": 2},
    )
    assert offers_res["matched_offer_counts"] == 2
    assert offers_res["mismatched_offer_counts"] == 0

    views_res = compare_views_semantics(
        {"1": {"views": 120}, "2": {"views": 10}},
        {"1": 45, "2": 10},
    )
    assert views_res["overlap_count"] == 2
    assert views_res["exact_equal_count"] == 1
    assert views_res["lifetime_exceeded_30d_count"] == 1
    assert views_res["semantic_parity"] is False

    xml_id = AccountIdentity(
        account_id="EIAS-SECRET",
        identifier_type=AccountIdentifierType.EIASTOKEN,
        username="secret_handle",
        binding_state=AccountBindingState.VERIFIED,
    )
    rest_id = AccountIdentity(
        account_id="MOD-SECRET",
        identifier_type=AccountIdentifierType.MODERN_USER_ID,
        username="secret_handle",
        binding_state=AccountBindingState.VERIFIED,
    )
    gql_id = AccountIdentity(
        account_id="MOD-SECRET",
        identifier_type=AccountIdentifierType.MODERN_USER_ID,
        username="secret_handle",
        binding_state=AccountBindingState.VERIFIED,
    )
    id_res = compare_identities(xml_id, rest_id, gql_id)
    assert id_res["rest_and_graphql_user_id_match"] is True
    assert id_res["username_consistent"] is True
    assert "EIAS-SECRET" not in json.dumps(id_res)
    assert "MOD-SECRET" not in json.dumps(id_res)
    assert "secret_handle" not in json.dumps(id_res)


def test_parity_report_and_cli_dry_run(capsys: object) -> None:
    report = build_sanitized_parity_report(
        environment="sandbox",
        site_id="0",
        sections={"ok": True},
        timings_ms={"watched": 12.345},
        errors={},
    )
    assert report["timings_ms"]["watched"] == 12.3
    assert main(["--dry-run"]) == 0


def test_parity_cli_auth_validation_and_live_orchestration(
    monkeypatch: object, tmp_path: object
) -> None:
    """Exercise auth edge cases, mocked live orchestration, exit codes, and sanitization."""
    import asyncio
    from unittest.mock import AsyncMock, MagicMock

    from custom_components.ebay.clients.scopes import (
        CORE_SCOPE,
        SCOPE_ANALYTICS_READONLY,
        SCOPE_BUY_AUCTION_READ,
        SCOPE_BUY_WATCHLIST_READ,
        SCOPE_IDENTITY_READONLY,
        SCOPE_SELL_LISTING_READ,
        SCOPE_SELL_OFFER_READ,
        SCOPE_SELL_ORDER_READ,
    )
    from scripts.validate_modern_parity import (
        EXIT_CONFIG_ERROR,
        EXIT_PARITY_OR_API_FAIL,
        EXIT_PASS,
        ParityStatus,
    )

    # 1. Config errors: production requires --allow-production; refresh-only rejects placeholders
    monkeypatch.setenv("EBAY_ACCESS_TOKEN", "raw-secret-access-token")
    monkeypatch.setenv("EBAY_ENVIRONMENT", "production")
    assert main([]) == EXIT_CONFIG_ERROR

    monkeypatch.delenv("EBAY_ACCESS_TOKEN")
    monkeypatch.setenv("EBAY_REFRESH_TOKEN", "raw-secret-refresh-token")
    monkeypatch.setenv("EBAY_CLIENT_ID", "placeholder")
    monkeypatch.setenv("EBAY_CLIENT_SECRET", "placeholder")
    assert main(["--allow-production"]) == EXIT_CONFIG_ERROR

    # 2. Live orchestration with access token WITHOUT expiry does not attempt refresh
    all_scopes = " ".join(
        [
            CORE_SCOPE,
            SCOPE_IDENTITY_READONLY,
            SCOPE_BUY_WATCHLIST_READ,
            SCOPE_BUY_AUCTION_READ,
            SCOPE_SELL_LISTING_READ,
            SCOPE_SELL_ORDER_READ,
            SCOPE_SELL_OFFER_READ,
            SCOPE_ANALYTICS_READONLY,
        ]
    )
    monkeypatch.setenv("EBAY_ACCESS_TOKEN", "live-secret-access")
    monkeypatch.delenv("EBAY_ACCESS_TOKEN_EXPIRES_AT", raising=False)
    monkeypatch.setenv("EBAY_ENVIRONMENT", "sandbox")
    monkeypatch.setenv("EBAY_CLIENT_ID", "real-app-id-123")
    monkeypatch.setenv("EBAY_CLIENT_SECRET", "real-app-secret-456")
    monkeypatch.setenv("EBAY_SCOPES", all_scopes)

    shared_end = datetime(2099, 1, 1, tzinfo=UTC)
    watched_item = {
        "title": "SENSITIVE_ITEM_TITLE",
        "listing_type": "FixedPriceItem",
        "current_price": 42.0,
        "currency": "USD",
        "end_time": shared_end,
        "bid_count": 0,
        "url": "https://www.ebay.com/itm/999888777",
        "image": "https://img.example/1.jpg",
    }
    bidding_item = {
        "title": "SENSITIVE_ITEM_TITLE",
        "current_price": 42.0,
        "currency": "USD",
        "max_bid": 55.0,
        "winning": True,
        "end_time": shared_end,
        "bid_count": 3,
        "url": "https://www.ebay.com/itm/999888777",
        "image": "https://img.example/1.jpg",
    }
    selling_item = {
        "title": "SENSITIVE_ITEM_TITLE",
        "listing_type": "FixedPriceItem",
        "current_price": 42.0,
        "currency": "USD",
        "end_time": shared_end,
        "bid_count": 0,
        "questions": 0,
        "quantity": 3,
        "quantity_available": 2,
        "quantity_sold": 1,
        "url": "https://www.ebay.com/itm/999888777",
        "image": "https://img.example/1.jpg",
        "views": 120,
        "offers": 2,
    }
    mock_client = MagicMock()
    mock_client._access_token = None
    mock_client._access_token_expires_at = None
    mock_client._granted_scopes = set()
    mock_client.async_refresh_access_token = AsyncMock(
        side_effect=AssertionError("Must not refresh valid access token without expiry")
    )

    async def _get_token() -> str:
        assert mock_client._access_token == "live-secret-access"
        return mock_client._access_token

    mock_client.async_get_access_token = AsyncMock(side_effect=_get_token)
    mock_client._fetch_buying_pages = AsyncMock(
        return_value=(
            {"999888777": watched_item},
            {"999888777": bidding_item},
            False,
            False,
        )
    )
    mock_client.async_fetch_modern_watchlist = AsyncMock(
        return_value=({"999888777": watched_item}, False)
    )
    mock_client.async_fetch_modern_bidding = AsyncMock(
        return_value=({"999888777": bidding_item}, False)
    )
    mock_client._fetch_selling_pages = AsyncMock(
        return_value=({"999888777": selling_item}, False)
    )
    mock_client.async_fetch_modern_selling_listings = AsyncMock(
        return_value=({"999888777": {**selling_item, "watchers": None}}, False)
    )
    mock_client.async_fetch_sold_unsold_classification = AsyncMock(
        return_value=({"999888777": "sold"}, 1, 0, False)
    )
    mock_client.async_fetch_modern_sold_unsold_classification = AsyncMock(
        return_value=({"999888777": "sold"}, 1, 0, False)
    )
    mock_client.async_call_trading_api = AsyncMock(
        return_value="<GetBestOffersResponse/>"
    )
    mock_client.async_fetch_modern_active_offers = AsyncMock(
        return_value=({"999888777": 2}, False)
    )
    mock_client._fetch_seller_list_views = AsyncMock(
        return_value=({"999888777": 120}, False)
    )
    mock_client.async_fetch_analytics_views = AsyncMock(
        return_value=({"999888777": 30}, False)
    )

    xml_id = AccountIdentity(
        account_id="SECRET-EIAS-TOKEN",
        identifier_type=AccountIdentifierType.EIASTOKEN,
        username="secret_seller_user",
        eias_token="SECRET-EIAS-TOKEN",
        binding_state=AccountBindingState.VERIFIED,
    )
    mod_id = AccountIdentity(
        account_id="SECRET-MOD-ID",
        identifier_type=AccountIdentifierType.MODERN_USER_ID,
        username="secret_seller_user",
        modern_user_id="SECRET-MOD-ID",
        binding_state=AccountBindingState.VERIFIED,
    )
    dual_id = AccountIdentity(
        account_id="SECRET-EIAS-TOKEN",
        identifier_type=AccountIdentifierType.EIASTOKEN,
        username="secret_seller_user",
        eias_token="SECRET-EIAS-TOKEN",
        modern_user_id="SECRET-MOD-ID",
        provenance=AccountIdentityProvenance.DUAL_VERIFIED,
        binding_state=AccountBindingState.VERIFIED,
    )

    with (
        patch("scripts.validate_modern_parity.EbayApiClient", return_value=mock_client),
        patch(
            "scripts.validate_modern_parity.async_verify_authenticated_account",
            AsyncMock(side_effect=[xml_id, dual_id]),
        ),
        patch(
            "scripts.validate_modern_parity.async_verify_modern_account_identity",
            AsyncMock(return_value=mod_id),
        ),
        patch(
            "scripts.validate_modern_parity.async_verify_graphql_account_identity",
            AsyncMock(return_value=mod_id),
        ),
        patch(
            "scripts.validate_modern_parity.pagination_total_pages",
            return_value=1,
        ),
        patch(
            "scripts.validate_modern_parity.active_offers_by_item_id",
            return_value={"999888777": 2},
        ),
    ):
        report, exit_code = asyncio.run(
            _run_live_parity(
                {
                    "environment": "sandbox",
                    "site_id": "0",
                    "operations": [
                        "identity",
                        "watchlist",
                        "bidding",
                        "selling",
                        "sold_unsold",
                        "active_offers",
                        "views",
                    ],
                    "approved_waivers": [
                        "seller_watchers",
                        "seller_questions",
                        "lifetime_views",
                    ],
                    "no_browse": False,
                    "allow_production": False,
                    "access_token": "live-secret-access",
                    "access_token_expires_at": None,
                    "refresh_token": None,
                    "client_id": "real-app-id-123",
                    "client_secret": "real-app-secret-456",
                    "runame": "",
                    "granted_scopes": set(all_scopes.split()),
                    "scopes_configured": True,
                }
            )
        )

    assert exit_code == EXIT_PASS
    assert report["live_verification_performed"] is True
    assert report["operation_statuses"]["identity"] == ParityStatus.PASS.value
    assert report["operation_statuses"]["watchlist"] == ParityStatus.PASS.value
    assert report["operation_statuses"]["bidding"] == ParityStatus.PASS.value
    assert report["operation_statuses"]["selling"] == ParityStatus.PASS.value
    assert report["operation_statuses"]["sold_unsold"] == ParityStatus.PASS.value
    assert report["operation_statuses"]["active_offers"] == ParityStatus.PASS.value
    assert report["operation_statuses"]["views"] == ParityStatus.PASS.value
    assert report["retirement_readiness"]["xml_retirement_ready"] is True
    assert report["retirement_readiness"]["approved_feature_limitations"] == [
        "selling.questions",
        "selling.watchers",
        "views.lifetime_views",
    ]
    mock_client.async_call_trading_api.assert_awaited()
    mock_client._fetch_seller_list_views.assert_awaited_once()
    serialized = json.dumps(report)
    for sensitive in (
        "live-secret-access",
        "real-app-secret-456",
        "SECRET-EIAS-TOKEN",
        "SECRET-MOD-ID",
        "secret_seller_user",
        "999888777",
        "SENSITIVE_ITEM_TITLE",
    ):
        assert sensitive not in serialized

    # 3. Single 'views' -> EXIT_PARITY_OR_API_FAIL (UNSUPPORTED), truncated -> INCONCLUSIVE,
    #    XML error -> FAIL (not empty), missing scope -> EXIT_EXTERNALLY_BLOCKED.
    mock_client.async_call_trading_api = AsyncMock(
        side_effect=__import__(
            "custom_components.ebay.clients.errors", fromlist=["EbayApiError"]
        ).EbayApiError("xml boom")
    )
    mock_client._fetch_buying_pages = AsyncMock(return_value=({}, {}, True, False))
    mock_client.async_fetch_modern_watchlist = AsyncMock(return_value=({}, False))
    with (
        patch("scripts.validate_modern_parity.EbayApiClient", return_value=mock_client),
        patch(
            "scripts.validate_modern_parity.async_verify_authenticated_account",
            AsyncMock(side_effect=[xml_id, dual_id]),
        ),
        patch(
            "scripts.validate_modern_parity.async_verify_modern_account_identity",
            AsyncMock(return_value=mod_id),
        ),
        patch(
            "scripts.validate_modern_parity.async_verify_graphql_account_identity",
            AsyncMock(return_value=mod_id),
        ),
    ):
        views_rep, views_code = asyncio.run(
            _run_live_parity(
                {
                    "environment": "sandbox",
                    "site_id": "0",
                    "operations": ["views"],
                    "allow_production": False,
                    "access_token": "live-secret-access",
                    "access_token_expires_at": None,
                    "refresh_token": None,
                    "client_id": "real-app-id-123",
                    "client_secret": "real-app-secret-456",
                    "runame": "",
                    "granted_scopes": set(all_scopes.split()),
                    "scopes_configured": True,
                }
            )
        )
    assert views_code == EXIT_PARITY_OR_API_FAIL
    assert views_rep["overall_status"] == ParityStatus.UNSUPPORTED.value

    with (
        patch("scripts.validate_modern_parity.EbayApiClient", return_value=mock_client),
        patch(
            "scripts.validate_modern_parity.async_verify_authenticated_account",
            AsyncMock(side_effect=[xml_id, dual_id]),
        ),
        patch(
            "scripts.validate_modern_parity.async_verify_modern_account_identity",
            AsyncMock(return_value=mod_id),
        ),
        patch(
            "scripts.validate_modern_parity.async_verify_graphql_account_identity",
            AsyncMock(return_value=mod_id),
        ),
    ):
        fail_rep, fail_code = asyncio.run(
            _run_live_parity(
                {
                    "environment": "sandbox",
                    "site_id": "0",
                    "operations": ["watchlist", "active_offers"],
                    "allow_production": False,
                    "access_token": "live-secret-access",
                    "access_token_expires_at": None,
                    "refresh_token": None,
                    "client_id": "real-app-id-123",
                    "client_secret": "real-app-secret-456",
                    "runame": "",
                    "granted_scopes": set(all_scopes.split()),
                    "scopes_configured": True,
                }
            )
        )
    assert fail_code == EXIT_PARITY_OR_API_FAIL
    assert (
        fail_rep["operation_statuses"]["watchlist"] == ParityStatus.INCONCLUSIVE.value
    )
    assert fail_rep["operation_statuses"]["active_offers"] == ParityStatus.FAIL.value

    with (
        patch("scripts.validate_modern_parity.EbayApiClient", return_value=mock_client),
        patch(
            "scripts.validate_modern_parity.async_verify_modern_account_identity",
            AsyncMock(return_value=mod_id),
        ),
        patch(
            "scripts.validate_modern_parity.async_verify_graphql_account_identity",
            AsyncMock(return_value=mod_id),
        ),
    ):
        blocked_rep, blocked_code = asyncio.run(
            _run_live_parity(
                {
                    "environment": "sandbox",
                    "site_id": "0",
                    "operations": ["watchlist"],
                    "allow_production": False,
                    "access_token": "live-secret-access",
                    "access_token_expires_at": None,
                    "refresh_token": None,
                    "client_id": "real-app-id-123",
                    "client_secret": "real-app-secret-456",
                    "runame": "",
                    "granted_scopes": {SCOPE_IDENTITY_READONLY},
                    "scopes_configured": True,
                }
            )
        )
    assert blocked_code == EXIT_EXTERNALLY_BLOCKED
    assert blocked_rep["overall_status"] == ParityStatus.EXTERNALLY_BLOCKED.value


def test_strict_parity_rejects_missing_modern_both_absent_and_empty_datasets(
    capsys: object,
) -> None:
    """Missing modern values, both-absent fields, empty datasets, and truncation never pass."""
    end = datetime(2099, 1, 1, tzinfo=UTC)
    base_watched = {
        "title": "Camera",
        "listing_type": "FixedPriceItem",
        "current_price": 100.0,
        "currency": "USD",
        "end_time": end,
        "bid_count": 0,
        "url": "https://www.ebay.com/itm/1",
        "image": "https://img/1.jpg",
    }

    # 1. Required field missing from modern must FAIL parity
    comp_mod_missing = compare_item_collections(
        "watched",
        {"1": base_watched},
        {"1": {**base_watched, "title": None}},
    )
    assert comp_mod_missing["field_stats"]["title"]["modern_missing"] == 1
    assert "title" in comp_mod_missing["field_coverage"]["required"]["failed_fields"]
    assert _item_collection_status(comp_mod_missing) == ParityStatus.FAIL.value
    assert comp_mod_missing["xml_retirement_ready"] is False
    assert comp_mod_missing["required_field_parity_verified"] is False

    # 2. Required field absent from BOTH providers must NOT count as matched & stays INCONCLUSIVE
    comp_both_absent = compare_item_collections(
        "watched",
        {"1": {**base_watched, "title": None}},
        {"1": {**base_watched, "title": None}},
    )
    assert comp_both_absent["field_stats"]["title"]["matched"] == 0
    assert comp_both_absent["field_stats"]["title"]["both_absent"] == 1
    assert (
        "title"
        in comp_both_absent["field_coverage"]["required"]["unverified_absent_fields"]
    )
    assert _item_collection_status(comp_both_absent) == ParityStatus.INCONCLUSIVE.value
    assert comp_both_absent["xml_retirement_ready"] is False

    # 3. Empty collections must NOT establish feature parity (INCONCLUSIVE, not PASS)
    comp_empty = compare_item_collections("watched", {}, {})
    assert comp_empty["representative_data_available"] is False
    assert comp_empty["compared_records"] == 0
    assert (
        "insufficient_representative_data"
        in comp_empty["unmet_retirement_requirements"]
    )
    assert _item_collection_status(comp_empty) == ParityStatus.INCONCLUSIVE.value
    assert comp_empty["xml_retirement_ready"] is False

    # 4. Optional vs required distinction + unsupported required field fails parity
    comp_opt_missing = compare_item_collections(
        "watched",
        {"1": base_watched},
        {"1": {**base_watched, "image": None}},
    )
    assert _item_collection_status(comp_opt_missing) == ParityStatus.PASS.value
    assert (
        "image"
        in comp_opt_missing["field_coverage"]["optional"]["modern_missing_fields"]
    )
    assert comp_opt_missing["xml_retirement_ready"] is True

    comp_opt_mismatch = compare_item_collections(
        "watched",
        {"1": base_watched},
        {"1": {**base_watched, "bid_count": 9}},
    )
    assert _item_collection_status(comp_opt_mismatch) == ParityStatus.FAIL.value
    assert comp_opt_mismatch["xml_retirement_ready"] is False

    comp_unsupported_req = compare_item_collections(
        "watched",
        {"1": base_watched},
        {"1": {**base_watched, "title": None}},
        unsupported_fields={"title"},
    )
    assert _item_collection_status(comp_unsupported_req) == ParityStatus.FAIL.value
    assert comp_unsupported_req["xml_retirement_ready"] is False

    # Unsupported non-required field (e.g. selling.watchers) stays UNSUPPORTED without waiver
    base_selling = {
        "title": "Camera",
        "listing_type": "FixedPriceItem",
        "current_price": 100.0,
        "currency": "USD",
        "end_time": end,
        "bid_count": 0,
        "questions": 0,
        "quantity": 1,
        "quantity_available": 1,
        "quantity_sold": 0,
        "url": "https://www.ebay.com/itm/1",
        "image": "https://img/1.jpg",
        "watchers": 4,
    }
    comp_unwaived_watchers = compare_item_collections(
        "selling",
        {"1": base_selling},
        {"1": {**base_selling, "watchers": None}},
    )
    assert (
        _item_collection_status(comp_unwaived_watchers)
        == ParityStatus.UNSUPPORTED.value
    )
    assert comp_unwaived_watchers["xml_retirement_ready"] is False

    # 5. Truncated response remains INCONCLUSIVE even when overlapping fields match
    comp_trunc = compare_item_collections(
        "watched",
        {"1": base_watched},
        {"1": base_watched},
        modern_truncated=True,
    )
    assert _item_collection_status(comp_trunc) == ParityStatus.INCONCLUSIVE.value
    assert comp_trunc["xml_retirement_ready"] is False

    # 6. Dry-run never claims live verification or retirement readiness
    assert main(["--dry-run"]) == EXIT_PASS
    dry_payload = json.loads(capsys.readouterr().out)
    assert dry_payload["live_verification_performed"] is False
    assert dry_payload["overall_status"] == ParityStatus.NOT_TESTED.value
    assert dry_payload["retirement_readiness"]["xml_retirement_ready"] is False
    assert dry_payload["retirement_readiness"]["api_access_verified"] is False
    assert main(["--approve-waiver", "bogus_waiver"]) == EXIT_CONFIG_ERROR


def test_strict_parity_waivers_empty_collections_and_failed_requests() -> None:
    """Verify unwaived unsupported fields, empty collections, and failed API calls."""
    import asyncio
    from unittest.mock import AsyncMock, MagicMock

    from custom_components.ebay.clients.errors import EbayApiError, EbayParseError
    from custom_components.ebay.clients.scopes import (
        CORE_SCOPE,
        SCOPE_ANALYTICS_READONLY,
        SCOPE_BUY_AUCTION_READ,
        SCOPE_BUY_WATCHLIST_READ,
        SCOPE_IDENTITY_READONLY,
        SCOPE_SELL_LISTING_READ,
        SCOPE_SELL_OFFER_READ,
        SCOPE_SELL_ORDER_READ,
    )

    all_scopes = {
        CORE_SCOPE,
        SCOPE_IDENTITY_READONLY,
        SCOPE_BUY_WATCHLIST_READ,
        SCOPE_BUY_AUCTION_READ,
        SCOPE_SELL_LISTING_READ,
        SCOPE_SELL_ORDER_READ,
        SCOPE_SELL_OFFER_READ,
        SCOPE_ANALYTICS_READONLY,
    }
    xml_id = AccountIdentity(
        account_id="EIAS-1",
        identifier_type=AccountIdentifierType.EIASTOKEN,
        username="seller_user",
        eias_token="EIAS-1",
        binding_state=AccountBindingState.VERIFIED,
    )
    mod_id = AccountIdentity(
        account_id="MOD-1",
        identifier_type=AccountIdentifierType.MODERN_USER_ID,
        username="seller_user",
        modern_user_id="MOD-1",
        binding_state=AccountBindingState.VERIFIED,
    )
    dual_id = AccountIdentity(
        account_id="EIAS-1",
        identifier_type=AccountIdentifierType.EIASTOKEN,
        username="seller_user",
        eias_token="EIAS-1",
        modern_user_id="MOD-1",
        provenance=AccountIdentityProvenance.DUAL_VERIFIED,
        binding_state=AccountBindingState.VERIFIED,
    )

    shared_end = datetime(2099, 1, 1, tzinfo=UTC)
    selling_item = {
        "title": "Listing",
        "listing_type": "FixedPriceItem",
        "current_price": 20.0,
        "currency": "USD",
        "end_time": shared_end,
        "bid_count": 0,
        "questions": 0,
        "quantity": 1,
        "quantity_available": 1,
        "quantity_sold": 0,
        "url": "https://www.ebay.com/itm/100",
        "image": "https://img/100.jpg",
    }

    # 1. Unwaived selling.watchers & views -> UNSUPPORTED, xml_retirement_ready=False, exit 1
    mock_client = MagicMock()
    mock_client._access_token = "tok"
    mock_client._access_token_expires_at = None
    mock_client._granted_scopes = set()
    mock_client.async_get_access_token = AsyncMock(return_value="tok")
    mock_client._fetch_selling_pages = AsyncMock(
        return_value=({"100": {**selling_item, "watchers": 4}}, False)
    )
    mock_client.async_fetch_modern_selling_listings = AsyncMock(
        return_value=({"100": {**selling_item, "watchers": None}}, False)
    )
    mock_client._fetch_seller_list_views = AsyncMock(return_value=({"100": 50}, False))
    mock_client.async_fetch_analytics_views = AsyncMock(
        return_value=({"100": 10}, False)
    )

    with (
        patch("scripts.validate_modern_parity.EbayApiClient", return_value=mock_client),
        patch(
            "scripts.validate_modern_parity.async_verify_authenticated_account",
            AsyncMock(side_effect=[xml_id, dual_id]),
        ),
        patch(
            "scripts.validate_modern_parity.async_verify_modern_account_identity",
            AsyncMock(return_value=mod_id),
        ),
        patch(
            "scripts.validate_modern_parity.async_verify_graphql_account_identity",
            AsyncMock(return_value=mod_id),
        ),
    ):
        unwaived_rep, unwaived_code = asyncio.run(
            _run_live_parity(
                {
                    "environment": "sandbox",
                    "site_id": "0",
                    "operations": ["selling", "views"],
                    "approved_waivers": [],
                    "no_browse": False,
                    "allow_production": False,
                    "access_token": "tok",
                    "access_token_expires_at": None,
                    "refresh_token": None,
                    "client_id": "cid",
                    "client_secret": "csec",
                    "runame": "",
                    "granted_scopes": all_scopes,
                    "scopes_configured": True,
                }
            )
        )
    assert unwaived_code == EXIT_PARITY_OR_API_FAIL
    assert (
        unwaived_rep["operation_statuses"]["selling"] == ParityStatus.UNSUPPORTED.value
    )
    assert unwaived_rep["operation_statuses"]["views"] == ParityStatus.UNSUPPORTED.value
    assert (
        unwaived_rep["operation_assessments"]["selling"]["api_access_verified"] is True
    )
    assert (
        unwaived_rep["operation_assessments"]["selling"]["xml_retirement_ready"]
        is False
    )
    assert (
        "waiver_required:seller_watchers"
        in (
            unwaived_rep["operation_assessments"]["selling"][
                "unmet_retirement_requirements"
            ]
        )
    )
    assert (
        "waiver_required:seller_questions"
        in (
            unwaived_rep["operation_assessments"]["selling"][
                "unmet_retirement_requirements"
            ]
        )
    )
    assert (
        "waiver_required:lifetime_views"
        in (
            unwaived_rep["operation_assessments"]["views"][
                "unmet_retirement_requirements"
            ]
        )
    )

    # 2. Empty collections across watchlist, sold_unsold, active_offers + parse failure on selling -> never pass
    mock_client._fetch_buying_pages = AsyncMock(return_value=({}, {}, False, False))
    mock_client.async_fetch_modern_watchlist = AsyncMock(return_value=({}, False))
    mock_client.async_fetch_sold_unsold_classification = AsyncMock(
        return_value=({}, 0, 0, False)
    )
    mock_client.async_fetch_modern_sold_unsold_classification = AsyncMock(
        return_value=({}, 0, 0, False)
    )
    mock_client.async_call_trading_api = AsyncMock(
        return_value="<GetBestOffersResponse/>"
    )
    mock_client.async_fetch_modern_active_offers = AsyncMock(return_value=({}, False))
    mock_client.async_fetch_modern_selling_listings = AsyncMock(
        side_effect=EbayParseError("schema drift")
    )
    mock_client.async_fetch_modern_bidding = AsyncMock(
        side_effect=EbayApiError("gateway error", status=502)
    )

    with (
        patch("scripts.validate_modern_parity.EbayApiClient", return_value=mock_client),
        patch(
            "scripts.validate_modern_parity.async_verify_authenticated_account",
            AsyncMock(side_effect=[xml_id, dual_id]),
        ),
        patch(
            "scripts.validate_modern_parity.async_verify_modern_account_identity",
            AsyncMock(return_value=mod_id),
        ),
        patch(
            "scripts.validate_modern_parity.async_verify_graphql_account_identity",
            AsyncMock(return_value=mod_id),
        ),
        patch("scripts.validate_modern_parity.pagination_total_pages", return_value=1),
        patch(
            "scripts.validate_modern_parity.active_offers_by_item_id", return_value={}
        ),
    ):
        empty_fail_rep, empty_fail_code = asyncio.run(
            _run_live_parity(
                {
                    "environment": "sandbox",
                    "site_id": "0",
                    "operations": [
                        "watchlist",
                        "bidding",
                        "selling",
                        "sold_unsold",
                        "active_offers",
                    ],
                    "approved_waivers": ["seller_watchers", "seller_questions"],
                    "no_browse": True,
                    "allow_production": False,
                    "access_token": "tok",
                    "access_token_expires_at": None,
                    "refresh_token": None,
                    "client_id": "cid",
                    "client_secret": "csec",
                    "runame": "",
                    "granted_scopes": all_scopes,
                    "scopes_configured": True,
                }
            )
        )
    assert empty_fail_code == EXIT_PARITY_OR_API_FAIL
    for empty_op in ("watchlist", "sold_unsold", "active_offers"):
        assert (
            empty_fail_rep["operation_statuses"][empty_op]
            == ParityStatus.INCONCLUSIVE.value
        )
        assert (
            empty_fail_rep["operation_assessments"][empty_op]["api_access_verified"]
            is True
        )
        assert (
            empty_fail_rep["operation_assessments"][empty_op][
                "representative_data_available"
            ]
            is False
        )
        assert (
            empty_fail_rep["operation_assessments"][empty_op]["xml_retirement_ready"]
            is False
        )
    assert empty_fail_rep["operation_statuses"]["selling"] == ParityStatus.FAIL.value
    assert (
        empty_fail_rep["operation_assessments"]["selling"][
            "schema_compatibility_verified"
        ]
        is False
    )
    assert empty_fail_rep["operation_statuses"]["bidding"] == ParityStatus.FAIL.value
    assert (
        empty_fail_rep["operation_assessments"]["bidding"]["api_access_verified"]
        is False
    )


def test_authorize_modern_oauth_prepare_and_exchange_isolated(
    tmp_path, monkeypatch
) -> None:
    """Standalone OAuth helper prepares 8 seller-available scopes and exchanges safely."""
    from unittest.mock import AsyncMock, MagicMock, patch

    from scripts.authorize_modern_oauth import (
        BUYER_PENDING_SCOPES,
        SELLER_AVAILABLE_SCOPES,
        exchange_callback_async,
        prepare_consent,
    )

    monkeypatch.delenv("EBAY_CLIENT_ID", raising=False)
    monkeypatch.delenv("EBAY_APP_ID", raising=False)
    monkeypatch.delenv("EBAY_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("EBAY_CERT_ID", raising=False)
    monkeypatch.delenv("EBAY_RUNAME", raising=False)
    monkeypatch.delenv("EBAY_CALLBACK_URL", raising=False)
    monkeypatch.delenv("EBAY_REDIRECT_URL", raising=False)
    monkeypatch.delenv("EBAY_ENV", raising=False)
    monkeypatch.delenv("EBAY_ENVIRONMENT", raising=False)

    source_env = tmp_path / ".env"
    source_env.write_text(
        "EBAY_ENV=production\n"
        "EBAY_APP_ID=RealAppId12345\n"
        "EBAY_CERT_ID=RealCertSecret999\n"
        "EBAY_RUNAME=Real-App-Runame-PRD-123\n"
        "EBAY_CALLBACK_URL=https://example.invalid/callback\n",
        encoding="utf-8",
    )
    original_env_text = source_env.read_text(encoding="utf-8")
    state_file = tmp_path / ".env.modern-test.state"
    consent_file = tmp_path / "consent_url.local.txt"
    output_env = tmp_path / ".env.modern-test"

    prep = prepare_consent(
        source_env=source_env,
        state_file=state_file,
        consent_file=consent_file,
    )
    assert prep["environment"] == "production"
    assert prep["expected_callback_origin"] == "https://example.invalid"
    assert prep["expected_callback_path"] == "/callback"
    assert prep["requested_scopes"] == list(SELLER_AVAILABLE_SCOPES)
    assert prep["excluded_scopes"] == list(BUYER_PENDING_SCOPES)
    assert "RealAppId12345" not in json.dumps(prep)
    assert "RealCertSecret999" not in json.dumps(prep)
    assert source_env.read_text(encoding="utf-8") == original_env_text

    import stat

    assert stat.S_IMODE(state_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(consent_file.stat().st_mode) == 0o600

    state_payload = json.loads(state_file.read_text(encoding="utf-8"))
    assert len(state_payload["state"]) >= 40
    assert state_payload["used"] is False
    consent_url = consent_file.read_text(encoding="utf-8").strip()
    assert f"state={state_payload['state']}" in consent_url
    assert "buy.watchlist.read" not in consent_url
    assert "buy.auction.read" not in consent_url
    assert "sell.listing.read" in consent_url

    mock_client = MagicMock()
    mock_client.async_exchange_authorization_code = AsyncMock(
        return_value={
            "access_token": "tok-access-123",
            "refresh_token": "tok-refresh-456",
            "expires_in": 7200,
            "scope": " ".join(SELLER_AVAILABLE_SCOPES),
        }
    )
    callback_url = f"https://example.invalid/callback?code=auth-code-xyz&state={state_payload['state']}"
    with patch(
        "scripts.authorize_modern_oauth.EbayApiClient", return_value=mock_client
    ):
        import asyncio

        res = asyncio.run(
            exchange_callback_async(
                callback_url,
                source_env=source_env,
                state_file=state_file,
                output_env=output_env,
                consent_file=consent_file,
            )
        )
    assert res["status"] == "exchanged"
    assert res["has_refresh_token"] is True
    assert res["missing_requested_scopes"] == []
    assert "tok-access-123" not in json.dumps(res)
    assert "tok-refresh-456" not in json.dumps(res)
    assert source_env.read_text(encoding="utf-8") == original_env_text
    assert not state_file.exists()
    assert not consent_file.exists()
    assert stat.S_IMODE(output_env.stat().st_mode) == 0o600
    out_text = output_env.read_text(encoding="utf-8")
    assert "tok-access-123" in out_text
    assert "tok-refresh-456" in out_text


def test_authorize_modern_oauth_security_hardening(
    tmp_path, capsys, monkeypatch
) -> None:
    """Verify state TTL, single-use, origin checks, input hardening, and zero secret leaks."""
    import asyncio
    from datetime import datetime, timedelta
    import io
    from unittest.mock import AsyncMock, MagicMock, patch

    from custom_components.ebay.clients.errors import EbayAuthError
    from scripts.authorize_modern_oauth import (
        OAuthHelperConfigError,
        _ensure_gitignored_if_in_repo,
        exchange_callback_async,
        main as oauth_main,
        prepare_consent,
    )

    for key in (
        "EBAY_CLIENT_ID",
        "EBAY_APP_ID",
        "EBAY_CLIENT_SECRET",
        "EBAY_CERT_ID",
        "EBAY_RUNAME",
        "EBAY_CALLBACK_URL",
        "EBAY_REDIRECT_URL",
        "EBAY_ENV",
        "EBAY_ENVIRONMENT",
    ):
        monkeypatch.delenv(key, raising=False)

    source_env = tmp_path / ".env"
    source_env.write_text(
        "EBAY_ENV=production\n"
        "EBAY_APP_ID=RealAppIdSecret999\n"
        "EBAY_CERT_ID=RealCertSecret999\n"
        "EBAY_RUNAME=Real-App-Runame-PRD-999\n"
        "EBAY_CALLBACK_URL=https://ha.example.invalid/auth/ebay/callback\n",
        encoding="utf-8",
    )
    state_file = tmp_path / ".env.modern-test.state"
    consent_file = tmp_path / "consent_url.local.txt"
    output_env = tmp_path / ".env.modern-test"

    # 1. Missing callback URL fails closed; CLI --callback-url and --skip-state-check are rejected.
    no_cb_env = tmp_path / ".env.no_cb"
    no_cb_env.write_text(
        "EBAY_ENV=production\nEBAY_APP_ID=Cid123\nEBAY_CERT_ID=Sec123\nEBAY_RUNAME=Run-1\n",
        encoding="utf-8",
    )
    with pytest.raises(OAuthHelperConfigError, match="EBAY_CALLBACK_URL"):
        prepare_consent(
            source_env=no_cb_env,
            state_file=state_file,
            consent_file=consent_file,
        )
    with pytest.raises(SystemExit):
        oauth_main(["exchange", "--callback-url", "https://example.invalid/?code=1"])
    with pytest.raises(SystemExit):
        oauth_main(["exchange", "--skip-state-check"])

    # 2. Origin mismatch, path mismatch, state mismatch, and raw non-URL code all fail closed.
    prepare_consent(
        source_env=source_env,
        state_file=state_file,
        consent_file=consent_file,
    )
    state_val = json.loads(state_file.read_text(encoding="utf-8"))["state"]

    for bad_cb in (
        f"https://evil.invalid/auth/ebay/callback?code=secret-code-1&state={state_val}",
        f"http://ha.example.invalid/auth/ebay/callback?code=secret-code-1&state={state_val}",
        f"https://ha.example.invalid/wrong/path?code=secret-code-1&state={state_val}",
        "https://ha.example.invalid/auth/ebay/callback?code=secret-code-1&state=wrong-state",
        "raw-code-without-callback-url",
    ):
        with pytest.raises(OAuthHelperConfigError):
            asyncio.run(
                exchange_callback_async(
                    bad_cb,
                    source_env=source_env,
                    state_file=state_file,
                    output_env=output_env,
                )
            )

    # 3. Expired state is rejected and cleaned up.
    expired_payload = json.loads(state_file.read_text(encoding="utf-8"))
    expired_payload["expires_at"] = (
        datetime.now(UTC) - timedelta(seconds=5)
    ).isoformat()
    state_file.write_text(json.dumps(expired_payload), encoding="utf-8")
    with pytest.raises(OAuthHelperConfigError, match="expired"):
        asyncio.run(
            exchange_callback_async(
                f"https://ha.example.invalid/auth/ebay/callback?code=c1&state={state_val}",
                source_env=source_env,
                state_file=state_file,
                output_env=output_env,
            )
        )
    assert not state_file.exists()

    # 4. Single-use state: consumed before token exchange so failure cannot replay.
    prepare_consent(
        source_env=source_env,
        state_file=state_file,
        consent_file=consent_file,
    )
    state_val = json.loads(state_file.read_text(encoding="utf-8"))["state"]
    failing_client = MagicMock()
    failing_client.async_exchange_authorization_code = AsyncMock(
        side_effect=EbayAuthError("raw_secret_token_error_leak_check")
    )
    cb_file = tmp_path / "cb.local.txt"
    cb_file.write_text(
        f"https://ha.example.invalid/auth/ebay/callback?code=secret-code-999&state={state_val}\n",
        encoding="utf-8",
    )
    # Permissive 0o644 code-file must be rejected before reading.
    cb_file.chmod(0o644)
    rc_perm = oauth_main(
        [
            "exchange",
            "--source-env",
            str(source_env),
            "--state-file",
            str(state_file),
            "--output-env",
            str(output_env),
            "--code-file",
            str(cb_file),
        ]
    )
    assert rc_perm == 2
    capsys.readouterr()

    cb_file.chmod(0o600)
    with patch(
        "scripts.authorize_modern_oauth.EbayApiClient", return_value=failing_client
    ):
        rc_fail = oauth_main(
            [
                "exchange",
                "--source-env",
                str(source_env),
                "--state-file",
                str(state_file),
                "--output-env",
                str(output_env),
                "--code-file",
                str(cb_file),
                "--delete-code-file",
            ]
        )
    assert rc_fail == 2
    assert not cb_file.exists()
    captured_fail = capsys.readouterr()
    for secret_str in (
        "RealAppIdSecret999",
        "RealCertSecret999",
        "Real-App-Runame-PRD-999",
        "secret-code-999",
        state_val,
        "raw_secret_token_error_leak_check",
    ):
        assert secret_str not in captured_fail.out
        assert secret_str not in captured_fail.err

    # Replaying the same state must fail closed because state was marked used.
    with pytest.raises(OAuthHelperConfigError, match="already been used"):
        asyncio.run(
            exchange_callback_async(
                f"https://ha.example.invalid/auth/ebay/callback?code=secret-code-999&state={state_val}",
                source_env=source_env,
                state_file=state_file,
                output_env=output_env,
            )
        )

    # 5. Interactive hidden prompt (getpass) and stdin pipe work cleanly without leaks.
    prepare_consent(
        source_env=source_env,
        state_file=state_file,
        consent_file=consent_file,
    )
    state_tty = json.loads(state_file.read_text(encoding="utf-8"))["state"]
    ok_client = MagicMock()
    ok_client.async_exchange_authorization_code = AsyncMock(
        return_value={
            "access_token": "tok-tty-secret",
            "refresh_token": "ref-tty-secret",
            "expires_in": 7200,
            "scope": "https://api.ebay.com/oauth/api_scope",
        }
    )
    tty_cb = f"https://ha.example.invalid/auth/ebay/callback?code=code-tty-secret&state={state_tty}"
    with (
        patch("scripts.authorize_modern_oauth.EbayApiClient", return_value=ok_client),
        patch("sys.stdin", new=MagicMock(isatty=MagicMock(return_value=True))),
        patch("getpass.getpass", return_value=tty_cb) as mock_getpass,
    ):
        rc_tty = oauth_main(
            [
                "exchange",
                "--source-env",
                str(source_env),
                "--state-file",
                str(state_file),
                "--output-env",
                str(output_env),
            ]
        )
    assert rc_tty == 0
    mock_getpass.assert_called_once()
    tty_out = capsys.readouterr()
    for secret_str in (
        "tok-tty-secret",
        "ref-tty-secret",
        "code-tty-secret",
        state_tty,
    ):
        assert secret_str not in tty_out.out
        assert secret_str not in tty_out.err

    # Stdin pipe path
    prepare_consent(
        source_env=source_env,
        state_file=state_file,
        consent_file=consent_file,
    )
    state_pipe = json.loads(state_file.read_text(encoding="utf-8"))["state"]
    pipe_cb = f"https://ha.example.invalid/auth/ebay/callback?code=code-pipe-secret&state={state_pipe}\n"
    fake_stdin = io.StringIO(pipe_cb)
    fake_stdin.isatty = lambda: False  # type: ignore[method-assign]
    with (
        patch("scripts.authorize_modern_oauth.EbayApiClient", return_value=ok_client),
        patch("sys.stdin", new=fake_stdin),
    ):
        rc_pipe = oauth_main(
            [
                "exchange",
                "--source-env",
                str(source_env),
                "--state-file",
                str(state_file),
                "--output-env",
                str(output_env),
            ]
        )
    assert rc_pipe == 0
    capsys.readouterr()

    # 6. Symlink writes and non-gitignored repo paths are refused.
    symlink_target = tmp_path / "sym_state"
    symlink_target.symlink_to(tmp_path / "other")
    with pytest.raises(OAuthHelperConfigError, match="symbolic link"):
        prepare_consent(
            source_env=source_env,
            state_file=symlink_target,
            consent_file=consent_file,
        )
    repo_root = Path(__file__).resolve().parent.parent
    with pytest.raises(OAuthHelperConfigError, match="non-gitignored"):
        _ensure_gitignored_if_in_repo(repo_root / "custom_components" / "leak.txt")


def test_validate_modern_parity_env_file_and_individual_probes(
    tmp_path, capsys, monkeypatch
) -> None:
    """--env-file loads isolated credentials and --probe-apis probes all 9 APIs safely."""
    import asyncio
    from unittest.mock import AsyncMock, MagicMock

    from custom_components.ebay.clients.errors import EbayGraphQLPermissionError
    from custom_components.ebay.clients.scopes import (
        CORE_SCOPE,
        SCOPE_ANALYTICS_READONLY,
        SCOPE_FULFILLMENT_READONLY,
        SCOPE_IDENTITY_READONLY,
        SCOPE_SELL_COMMITMENT_READ,
        SCOPE_SELL_LISTING_READ,
        SCOPE_SELL_OFFER_READ,
        SCOPE_SELL_ORDER_READ,
    )

    for key in (
        "EBAY_ENVIRONMENT",
        "EBAY_ENV",
        "EBAY_ACCESS_TOKEN",
        "EBAY_REFRESH_TOKEN",
        "EBAY_CLIENT_ID",
        "EBAY_CLIENT_SECRET",
        "EBAY_SCOPES",
        "EBAY_ALLOW_PRODUCTION",
    ):
        monkeypatch.delenv(key, raising=False)

    env_file = tmp_path / ".env.modern-test"
    scopes = " ".join(
        [
            CORE_SCOPE,
            SCOPE_IDENTITY_READONLY,
            SCOPE_SELL_LISTING_READ,
            SCOPE_SELL_OFFER_READ,
            SCOPE_SELL_ORDER_READ,
            SCOPE_SELL_COMMITMENT_READ,
            SCOPE_FULFILLMENT_READONLY,
            SCOPE_ANALYTICS_READONLY,
        ]
    )
    env_file.write_text(
        f'EBAY_ENVIRONMENT="production"\n'
        f'EBAY_SITE_ID="0"\n'
        f'EBAY_CLIENT_ID="RealCid123"\n'
        f'EBAY_CLIENT_SECRET="RealSecret123"\n'
        f'EBAY_RUNAME="Real-Runame"\n'
        f'EBAY_ACCESS_TOKEN="tok-123"\n'
        f'EBAY_REFRESH_TOKEN="ref-456"\n'
        f'EBAY_SCOPES="{scopes}"\n',
        encoding="utf-8",
    )

    code = main(["--dry-run", "--env-file", str(env_file), "--allow-production"])
    assert code == EXIT_PASS
    dry_out = json.loads(capsys.readouterr().out)
    assert dry_out["environment"] == "production"
    assert dry_out["sections"]["dry_run"]["credentials_configured"] is True

    mock_client = MagicMock()
    mock_client.async_fetch_modern_selling_listings = AsyncMock(
        return_value=({"111222333": {"item_id": "111222333"}}, False)
    )
    mock_client.async_fetch_modern_listing = AsyncMock(
        return_value={"listingId": "111222333"}
    )
    mock_client.async_fetch_modern_seller_orders = AsyncMock(
        return_value=([{"orderId": "ORD-1"}], False)
    )
    mock_client.async_fetch_modern_seller_commitments = AsyncMock(
        side_effect=EbayGraphQLPermissionError("forbidden")
    )
    mock_client.async_fetch_modern_active_offers = AsyncMock(
        return_value=({"111222333": 2}, False)
    )
    mock_client.async_fetch_browse_item_summary = AsyncMock(
        return_value={"title": "Secret Item Title"}
    )
    mock_client.async_fetch_orders = AsyncMock(
        return_value=({"by_id": {"ORD-1": {"order_id": "ORD-1"}}}, False)
    )
    mock_client.async_fetch_analytics_views = AsyncMock(
        return_value=({"111222333": 42}, False)
    )
    rest_id = AccountIdentity(
        account_id="MOD-1",
        identifier_type=AccountIdentifierType.MODERN_USER_ID,
        username="secret_seller",
        binding_state=AccountBindingState.VERIFIED,
    )
    from scripts.validate_modern_parity import _run_individual_api_probes

    probes = asyncio.run(
        _run_individual_api_probes(
            mock_client,
            MagicMock(),
            environment="production",
            site_id="0",
            access_token="tok-123",
            client_id="RealCid123",
            granted_scopes=set(scopes.split()),
            rest_identity=rest_id,
        )
    )
    assert set(probes) == {
        "graphql_seller_listing_search",
        "graphql_seller_listing_details",
        "graphql_seller_orders",
        "graphql_seller_commitments",
        "graphql_seller_negotiations",
        "rest_identity",
        "rest_browse",
        "rest_fulfillment",
        "rest_analytics",
    }
    assert probes["graphql_seller_listing_search"]["status"] == ParityStatus.PASS.value
    assert probes["graphql_seller_listing_details"]["status"] == ParityStatus.PASS.value
    assert probes["graphql_seller_orders"]["status"] == ParityStatus.PASS.value
    assert (
        probes["graphql_seller_commitments"]["status"]
        == ParityStatus.EXTERNALLY_BLOCKED.value
    )
    assert probes["graphql_seller_commitments"]["connectivity_ok"] is True
    assert probes["graphql_seller_commitments"]["entitled"] is False
    assert probes["graphql_seller_negotiations"]["status"] == ParityStatus.PASS.value
    assert probes["rest_identity"]["status"] == ParityStatus.PASS.value
    assert probes["rest_browse"]["status"] == ParityStatus.PASS.value
    assert probes["rest_fulfillment"]["status"] == ParityStatus.PASS.value
    assert probes["rest_analytics"]["status"] == ParityStatus.PASS.value
    blob = json.dumps(probes)
    assert "111222333" not in blob
    assert "Secret Item Title" not in blob
    assert "secret_seller" not in blob
    assert "ORD-1" not in blob


def test_canonical_url_and_eps_image_parity_matching() -> None:
    """Slugged vs canonical /itm/ URLs and EPS image size variants match; real mismatches fail."""
    end = datetime(2099, 1, 1, tzinfo=UTC)
    xml_items = {
        "1234567890": {
            "title": "Test Item",
            "listing_type": "FixedPriceItem",
            "current_price": 20.0,
            "currency": "USD",
            "end_time": end,
            "quantity": 1,
            "quantity_available": 1,
            "quantity_sold": 0,
            "url": "https://www.ebay.com/itm/test-seo-slug/1234567890",
            "image": "https://i.ebayimg.com/images/g/ZYEAAeSwtFxpcOlC/s-l140.jpg",
        }
    }
    modern_match = {
        "1234567890": {
            "title": "Test Item",
            "listing_type": "FixedPriceItem",
            "current_price": 20.0,
            "currency": "USD",
            "end_time": end,
            "quantity": 1,
            "quantity_available": 1,
            "quantity_sold": 0,
            "url": "https://www.ebay.com/itm/1234567890",
            "image": "https://i.ebayimg.com/00/s/MTYwMFgxMjAw/z/ZYEAAeSwtFxpcOlC/$_1.JPG?set_id=880000500F",
        }
    }
    matched = compare_item_collections("selling", xml_items, modern_match)
    assert matched["required_field_parity_verified"] is True
    assert matched["field_stats"]["url"]["matched"] == 1
    assert matched["field_stats"]["image"]["matched"] == 1

    # Different listing ID in URL, spoofed host, or different EPS image hash must fail.
    modern_mismatch = {
        "1234567890": {
            **modern_match["1234567890"],
            "url": "https://www.ebay.com/itm/9999999999",
            "image": "https://i.ebayimg.com/00/s/MTYwMFgxMjAw/z/DIFFERENTHASH/$_1.JPG?set_id=880000500F",
        }
    }
    mismatched = compare_item_collections("selling", xml_items, modern_mismatch)
    assert mismatched["required_field_parity_verified"] is False
    assert mismatched["field_stats"]["url"]["mismatched"] == 1
    assert mismatched["field_stats"]["image"]["mismatched"] == 1

    spoofed = compare_item_collections(
        "selling",
        xml_items,
        {
            "1234567890": {
                **modern_match["1234567890"],
                "url": "https://evil.ebay.attacker.com/itm/1234567890",
            }
        },
    )
    assert spoofed["required_field_parity_verified"] is False
    assert spoofed["field_stats"]["url"]["mismatched"] == 1


def test_run_live_parity_executes_probes_while_session_is_open(tmp_path) -> None:
    """Verify _run_live_parity calls _run_individual_api_probes before ClientSession closes."""
    import asyncio
    from unittest.mock import AsyncMock

    from custom_components.ebay.clients.scopes import (
        CORE_SCOPE,
        SCOPE_IDENTITY_READONLY,
    )

    env_file = tmp_path / ".env.modern-test"
    env_file.write_text(
        "\n".join(
            [
                "EBAY_CLIENT_ID=RealCid123",
                "EBAY_CLIENT_SECRET=RealSecret123",
                "EBAY_RUNAME=RealRuName123",
                "EBAY_ACCESS_TOKEN=tok-123",
                f'EBAY_SCOPES="{CORE_SCOPE} {SCOPE_IDENTITY_READONLY}"',
            ]
        ),
        encoding="utf-8",
    )

    ident = AccountIdentity(
        account_id="EIAS-1",
        identifier_type=AccountIdentifierType.EIASTOKEN,
        username="seller_user",
        binding_state=AccountBindingState.VERIFIED,
        provenance=AccountIdentityProvenance.DUAL_VERIFIED,
        eias_token="EIAS-1",
        modern_user_id="MOD-1",
    )
    session_states: list[bool] = []

    async def fake_probes(client, session, **kwargs):
        session_states.append(bool(session.closed))
        return {"rest_identity": {"status": "PASS"}}

    config = {
        "environment": "production",
        "site_id": "0",
        "operations": ["identity"],
        "approved_waivers": [],
        "no_browse": False,
        "probe_apis": True,
        "allow_production": True,
        "access_token": "tok-123",
        "access_token_expires_at": datetime.now(UTC) + timedelta(hours=1),
        "refresh_token": "ref-123",
        "client_id": "RealCid123",
        "client_secret": "RealSecret123",
        "runame": "RealRuName123",
        "granted_scopes": {CORE_SCOPE, SCOPE_IDENTITY_READONLY},
        "scopes_configured": True,
    }

    with (
        patch(
            "scripts.validate_modern_parity.async_verify_authenticated_account",
            AsyncMock(return_value=ident),
        ),
        patch(
            "scripts.validate_modern_parity.async_verify_modern_account_identity",
            AsyncMock(return_value=ident),
        ),
        patch(
            "scripts.validate_modern_parity.async_verify_graphql_account_identity",
            AsyncMock(return_value=ident),
        ),
        patch(
            "scripts.validate_modern_parity._run_individual_api_probes",
            side_effect=fake_probes,
        ),
    ):
        report, code = asyncio.run(_run_live_parity(config))

    assert code == EXIT_PASS
    assert session_states == [False]
    assert report["individual_api_access"] == {"rest_identity": {"status": "PASS"}}


async def test_individual_probes_handle_missing_scopes_and_empty_data() -> None:
    """Unavailable scopes do not invoke APIs; empty datasets stay inconclusive."""
    from unittest.mock import AsyncMock, MagicMock

    from custom_components.ebay.clients.scopes import SCOPE_SELL_LISTING_READ
    from scripts.validate_modern_parity import _run_individual_api_probes

    client = MagicMock()
    client.async_fetch_modern_selling_listings = AsyncMock(return_value=({}, False))
    client.async_fetch_modern_listing = AsyncMock()
    probes = await _run_individual_api_probes(
        client,
        MagicMock(),
        environment="production",
        site_id="0",
        access_token="secret-token",
        client_id="secret-client",
        granted_scopes={SCOPE_SELL_LISTING_READ},
    )
    assert probes["graphql_seller_listing_search"]["status"] == "INCONCLUSIVE"
    detail = probes["graphql_seller_listing_details"]
    assert detail["note"] == "no_active_selling_listing_id_for_detail_probe"
    assert detail["record_count"] == 0
    assert probes["graphql_seller_orders"]["error_class"] == "missing_scope"
    client.async_fetch_modern_listing.assert_not_awaited()
    client.async_fetch_modern_seller_orders.assert_not_called()
    assert "secret-token" not in json.dumps(probes)
    assert "secret-client" not in json.dumps(probes)


async def test_individual_probes_report_partial_analytics_and_api_errors() -> None:
    """Partial analytics fail and service errors keep their sanitized classification."""
    from unittest.mock import AsyncMock, MagicMock

    from custom_components.ebay.clients.errors import EbayApiError
    from custom_components.ebay.clients.scopes import (
        SCOPE_ANALYTICS_READONLY,
        SCOPE_SELL_ORDER_READ,
    )
    from scripts.validate_modern_parity import _run_individual_api_probes

    client = MagicMock()
    client.async_fetch_modern_seller_orders = AsyncMock(
        side_effect=EbayApiError("private detail", status=500)
    )
    client.async_fetch_analytics_views = AsyncMock(return_value=({"123": 4}, True))
    probes = await _run_individual_api_probes(
        client,
        MagicMock(),
        environment="production",
        site_id="0",
        access_token="secret-token",
        client_id="secret-client",
        granted_scopes={SCOPE_SELL_ORDER_READ, SCOPE_ANALYTICS_READONLY},
        discovered_selling_ids=["123"],
    )
    orders = probes["graphql_seller_orders"]
    assert (orders["status"], orders["connectivity_ok"], orders["error_class"]) == (
        "FAIL",
        False,
        "EbayApiError",
    )
    analytics = probes["rest_analytics"]
    assert (
        analytics["status"],
        analytics["connectivity_ok"],
        analytics["record_count"],
    ) == ("FAIL", False, 1)
    assert "private detail" not in json.dumps(probes)
