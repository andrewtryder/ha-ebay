"""Tests for the opt-in read-only modern parity validation tool."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json

from custom_components.ebay.account_identity import (
    AccountBindingState,
    AccountIdentifierType,
    AccountIdentity,
)
from scripts.validate_modern_parity import (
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
