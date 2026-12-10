"""Behavior checks for malformed payloads, identity edges, and missing values."""

from __future__ import annotations

from datetime import datetime, UTC
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from custom_components.ebay.account_identity import (
    AccountBindingState,
    AccountIdentifierType,
    AccountIdentity,
    AccountIdentityProvenance,
    IdentityFailureReason,
    _modern_identity_from_user,
    merge_verified_reauth_identity,
)
from custom_components.ebay.clients.errors import EbayParseError
from custom_components.ebay.clients.graphql import (
    _classify_graphql_errors,
    _listing_page,
    _safe_error_code,
)
from custom_components.ebay.diagnostics import _safe_warnings
from custom_components.ebay.events import (
    _currencies_compatible,
    _decimal_payload,
    _is_active_ending_soon,
    _provider_transitioned,
)
from custom_components.ebay.parsers.modern_items import (
    classify_modern_sold_unsold_detailed,
    extract_listing_id,
    normalize_modern_bidding_item,
)
from custom_components.ebay.seller_ops import (
    parse_account_privileges,
    parse_feedback_items,
    parse_feedback_summary,
    parse_payout_status_page,
    summarize_messages,
)
from custom_components.ebay.sensor import (
    DIAGNOSTIC_SENSORS,
    SUMMARY_SENSORS,
    EbaySummarySensor,
    _parse_item_sensor_unique_id,
)


def test_malformed_sold_unsold_rows_do_not_hide_a_confirmed_order() -> None:
    """Junk order rows are ignored while a confirmed line item still counts as sold."""
    now = datetime(2026, 12, 1, tzinfo=UTC)
    classes, details, sold_count, unsold_count = classify_modern_sold_unsold_detailed(
        ended_listings={"2008": {}},
        graphql_orders=[
            "not-an-order",
            {
                "confirmedAt": "2020-01-01T00:00:00Z",
                "orderState": {"__typename": "OrderConfirmed"},
                "orderLineItems": [{"lineItem": {"item": {"itemId": "2008"}}}],
            },
            {
                "confirmedAt": "2026-11-20T00:00:00Z",
                "orderState": {
                    "__typename": "OrderConfirmed",
                    "fundingState": {"__typename": "PaymentsCompleted"},
                },
                "orderLineItems": [
                    "not-a-line",
                    {"lineItem": "not-a-source"},
                    {"lineItem": {"item": "not-an-item"}},
                    {"lineItem": {"item": {"itemId": "2008"}}},
                ],
            },
        ],
        rest_orders={"bad": "not-an-order"},
        commitments=["not-a-commitment"],
        now=now,
    )
    assert classes["2008"] == "sold"
    assert details["2008"] == "completed"
    assert sold_count == 1
    assert unsold_count == 0


def test_bidding_normalization_uses_browse_and_rejects_ended_auctions() -> None:
    """Active bids fill a missing price from Browse and drop auctions that already ended."""
    now = datetime(2026, 6, 1, tzinfo=UTC)
    assert extract_listing_id("v1|not-a-number|0") is None
    ended = normalize_modern_bidding_item(
        {
            "itemId": "555",
            "auctionDataSummary": {
                "biddingEndedAt": "2026-05-01T00:00:00Z",
                "endAtOrAfter": "2026-07-01T00:00:00Z",
            },
        },
        now=now,
    )
    assert ended is None

    active = normalize_modern_bidding_item(
        {
            "itemId": "555",
            "auctionDataSummary": {
                "bidderAuctionDetails": {
                    "userBiddingStatus": "WINNING",
                    "maxBid": {"original": {"value": "12.50", "currency": "USD"}},
                }
            },
        },
        browse_detail={
            "itemEndDate": "2026-07-01T00:00:00Z",
            "currentBidPrice": {"value": "10.00", "currency": "USD"},
        },
        now=now,
    )
    assert active is not None
    assert active["item_id"] == "555"
    assert active["current_price"] == 10.0
    assert active["currency"] == "USD"
    assert active["winning"] is True
    assert active["max_bid"] == 12.5


def test_feedback_parsers_skip_unknown_rows_and_count_each_rating() -> None:
    """Non-object feedback rows are ignored; neutral and negative ratings still count."""
    summary = parse_feedback_summary(
        {
            "feedbackRatingSummary": [
                "not-a-summary",
                {
                    "ratingSummaryByRatingType": [
                        "not-a-rating",
                        {"ratingType": "SOMETHING_ELSE", "feedbackScore": 9},
                        {
                            "ratingType": "OVERALL_EXPERIENCE",
                            "feedbackRatingValueDistribution": [
                                {"ratingValue": "POSITIVE", "count": 3},
                                {"ratingValue": "NEUTRAL", "count": 1},
                                {"ratingValue": "NEGATIVE", "count": 2},
                            ],
                        },
                    ]
                },
            ]
        }
    )
    assert summary["score"] is None
    assert summary["recent_positive"] == 3
    assert summary["recent_neutral"] == 1
    assert summary["recent_negative"] == 2
    items = parse_feedback_items(
        {
            "feedbackItems": [
                "not-an-item",
                {"commentType": "NEUTRAL", "feedbackId": "n1"},
                {"commentType": "NEGATIVE", "feedbackId": "x1"},
                {"commentType": "POSITIVE", "feedbackId": "p1"},
            ]
        }
    )
    assert items["recent_neutral"] == 1
    assert items["recent_negative"] == 1
    assert items["recent_positive"] == 1
    assert items["negative_ids"] == ["x1"]


def test_seller_payload_shapes_tolerate_wrapped_and_empty_values() -> None:
    """Wrapped payouts, privilege lists, and unanswered-message gaps stay countable."""
    failed = parse_payout_status_page(
        {"payouts": {"payoutDate": "2026-06-01T00:00:00Z"}, "total": 1},
        status_kind="failed",
    )
    assert failed["failed_payout_count"] == 1
    empty = parse_payout_status_page({"payouts": "not-a-list"}, status_kind="failed")
    assert empty["failed_payout_count"] == 0
    skipped = parse_payout_status_page(
        {"payouts": ["not-a-payout", {"payoutDate": "not-a-date"}]},
        status_kind="returned",
    )
    assert skipped["returned_payout_count"] == 1
    assert skipped["last_failed_payout_date"] is None

    privileges = parse_account_privileges(
        {
            "sellingLimit": [
                {"quantity": 4, "amount": {"value": "10", "currency": "USD"}}
            ]
        }
    )
    assert privileges["quantity_remaining"] == 4
    assert (
        parse_account_privileges({"sellingLimit": "nope"})["quantity_remaining"] is None
    )

    now = datetime(2026, 6, 2, tzinfo=UTC)
    messages = summarize_messages(
        [
            {
                "conversation_id": "c1",
                "is_buyer_question": True,
                "waiting_on_seller": False,
                "timestamp": "not-a-datetime",
            },
            {
                "conversation_id": "c2",
                "waiting_on_seller": True,
                "timestamp": datetime(2026, 6, 1, tzinfo=UTC),
            },
        ],
        now=now,
    )
    assert messages["buyer_question_count"] == 0
    assert messages["oldest_unanswered_hours"] == 24.0


def test_graphql_pages_and_error_codes_reject_unsafe_values() -> None:
    """Symbolic GraphQL errors stay bounded, and incomplete pages do not look exhausted."""
    assert _safe_error_code("  ") is None
    assert _safe_error_code("x" * 65) is None
    assert _safe_error_code("has space") is None
    assert _safe_error_code("access_denied") == "ACCESS_DENIED"
    assert _classify_graphql_errors(["not-an-error", {"message": "plain"}])[0] == (
        "execution"
    )
    assert _listing_page({}, "listings") is None
    with pytest.raises(EbayParseError):
        _listing_page({"listings": [], "pagination": "bad"}, "listings")


def test_identity_merge_keeps_durable_id_when_modern_id_is_absent() -> None:
    """A verified EIAS identity remains the account id when reauth has no modern id."""
    existing = AccountIdentity(
        environment="production",
        client_id="cid",
        account_id="EIAS-1",
        identifier_type=AccountIdentifierType.EIASTOKEN,
        username="seller",
        binding_state=AccountBindingState.VERIFIED,
        provenance=AccountIdentityProvenance.DUAL_VERIFIED,
        eias_token="EIAS-1",
    )
    fresh = AccountIdentity(
        environment="production",
        client_id="cid",
        account_id="EIAS-1",
        identifier_type=AccountIdentifierType.EIASTOKEN,
        username="seller",
        binding_state=AccountBindingState.VERIFIED,
        provenance=AccountIdentityProvenance.AUTHENTICATED_GET_USER,
        eias_token="EIAS-1",
    )
    merged = merge_verified_reauth_identity(existing, fresh)
    assert merged.account_id == "EIAS-1"
    assert merged.identifier_type == AccountIdentifierType.EIASTOKEN
    assert merged.provenance == AccountIdentityProvenance.DUAL_VERIFIED


def test_modern_user_ids_reject_whitespace_and_control_characters() -> None:
    """Durable modern IDs must be a single visible token."""
    provenance = AccountIdentityProvenance.AUTHENTICATED_GRAPHQL_USER
    accepted = _modern_identity_from_user(
        {"userId": "MOD-1", "username": "seller"},
        environment="production",
        client_id="cid",
        provenance=provenance,
    )
    assert accepted.binding_state == AccountBindingState.VERIFIED
    assert accepted.account_id == "MOD-1"
    for user_id in (None, "has space", "bad\x01id", "bad\u200bid"):
        rejected = _modern_identity_from_user(
            {"userId": user_id},
            environment="production",
            client_id="cid",
            provenance=provenance,
        )
        expected = (
            IdentityFailureReason.MISSING_IDENTIFIER
            if user_id is None
            else IdentityFailureReason.MALFORMED_RESPONSE
        )
        assert rejected.binding_state == AccountBindingState.FAILED
        assert rejected.failure_reason == expected


def test_warning_redaction_drops_non_objects_and_keeps_severity() -> None:
    """Diagnostic warnings keep a symbolic severity and never echo remote text."""
    assert _safe_warnings(
        [
            "not-a-warning",
            {"code": "21917062", "severity": "Warning", "short_message": "secret text"},
        ]
    ) == [
        {
            "code": "21917062",
            "severity": "Warning",
            "short_message": "[redacted]",
        }
    ]


def test_event_rules_treat_missing_currency_and_bad_providers_as_incomplete() -> None:
    """Missing currencies can be compared; a non-map provider stamp is not a transition."""
    assert _currencies_compatible(None, None) is True
    assert _decimal_payload(None) is None
    assert (
        _provider_transitioned(
            {"section_providers": ["graphql"]},
            {"section_providers": {}},
            "selling",
        )
        is False
    )
    assert (
        _is_active_ending_soon(
            {"end_time": "2026-07-01T00:00:00Z"},
            3600,
            datetime(2026, 6, 1, tzinfo=UTC),
        )
        is False
    )


def test_summary_sensors_omit_currency_and_unknown_item_ids_stay_unparsed() -> None:
    """Funds sensors without a currency stay unitless, and stray unique IDs are not items."""
    coordinator = SimpleNamespace(
        data={
            "summary": {
                "available_funds": 12.5,
                "seller_level": None,
                "last_update": None,
            },
            "selling": {},
            "watched": {},
            "bidding": {},
        }
    )
    funds = EbaySummarySensor(
        coordinator,
        Mock(entry_id="entry-1"),
        next(item for item in SUMMARY_SENSORS if item.key == "available_funds"),
    )
    level = EbaySummarySensor(
        coordinator,
        Mock(entry_id="entry-1"),
        next(item for item in SUMMARY_SENSORS if item.key == "seller_level"),
    )
    assert "currency" not in funds.extra_state_attributes
    assert funds.native_value == 12.5
    assert level.native_value is None
    assert "raw_value" not in level.extra_state_attributes
    assert _parse_item_sensor_unique_id("entry-1", "entry-1_other_1_price") is None
    assert _parse_item_sensor_unique_id("entry-1", "entry-1_selling_123_nope") is None
    assert _parse_item_sensor_unique_id("entry-1", "entry-1_selling__price") is None

    truncated = next(
        item for item in DIAGNOSTIC_SENSORS if item.key == "truncated_collection_count"
    )
    failures = next(
        item for item in DIAGNOSTIC_SENSORS if item.key == "partial_failure_count"
    )
    named = SimpleNamespace(
        truncated_collection_names=["selling"],
        partial_failure_categories=["orders"],
        data=None,
    )
    assert truncated.value_fn(named) == 1
    assert failures.value_fn(named) == 1
    assert truncated.attrs_fn(named)["truncated_collections"] == ["selling"]
