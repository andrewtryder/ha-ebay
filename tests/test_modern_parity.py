"""Tests for the opt-in read-only modern parity validation tool."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json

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
    end = datetime(2099, 1, 1, tzinfo=timezone.utc)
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
    from unittest.mock import AsyncMock, MagicMock, patch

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

    shared_end = datetime(2099, 1, 1, tzinfo=timezone.utc)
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
                    "approved_waivers": ["seller_watchers", "lifetime_views"],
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
    end = datetime(2099, 1, 1, tzinfo=timezone.utc)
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
    from unittest.mock import AsyncMock, MagicMock, patch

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

    shared_end = datetime(2099, 1, 1, tzinfo=timezone.utc)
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
                    "approved_waivers": ["seller_watchers"],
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
