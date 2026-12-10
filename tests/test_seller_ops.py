"""Seller-ops parser and aggregate tests."""

from __future__ import annotations

from datetime import datetime, timedelta, UTC

from custom_components.ebay.seller_ops import (
    normalize_conversation,
    normalize_dispute,
    normalize_order,
    parse_feedback_items,
    parse_feedback_summary,
    parse_seller_standards_profiles,
    summarize_messages,
    summarize_orders,
)


def test_normalize_order_awaiting_and_overdue() -> None:
    now = datetime(2026, 7, 11, 15, 0, tzinfo=UTC)
    yesterday = (now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    order = normalize_order(
        {
            "orderId": "order-1",
            "orderPaymentStatus": "PAID",
            "orderFulfillmentStatus": "NOT_STARTED",
            "creationDate": "2026-07-10T12:00:00.000Z",
            "lineItems": [
                {
                    "legacyItemId": "111",
                    "title": "Widget",
                    "lineItemFulfillmentInstructions": {"shipByDate": yesterday},
                }
            ],
            "shippingFulfillments": [],
        },
        now=now,
    )
    assert order["awaiting_shipment"] is True
    assert order["overdue"] is True
    assert order["shipped"] is False
    assert order["item_id"] == "111"


def test_normalize_order_tracking_and_shipped() -> None:
    order = normalize_order(
        {
            "orderId": "order-2",
            "orderPaymentStatus": "PAID",
            "orderFulfillmentStatus": "FULFILLED",
            "lineItems": [{"legacyItemId": "222", "title": "Gadget"}],
            "shippingFulfillments": [{"shipmentTrackingNumber": "1Z999"}],
        }
    )
    assert order["shipped"] is True
    assert order["has_tracking"] is True
    summary = summarize_orders([order])
    assert summary["shipped"] == 1
    assert "order-2" in summary["by_id"]


def test_normalize_dispute_strips_buyer_username() -> None:
    dispute = normalize_dispute(
        {
            "paymentDisputeId": "d1",
            "orderId": "o1",
            "paymentDisputeStatus": "OPEN",
            "reason": "FRAUD",
            "buyerUsername": "secret-buyer",
            "openDate": "2026-07-01T00:00:00.000Z",
        }
    )
    assert dispute["dispute_id"] == "d1"
    assert "buyerUsername" not in dispute
    assert "secret-buyer" not in str(dispute)


def test_parse_seller_standards_at_risk() -> None:
    parsed = parse_seller_standards_profiles(
        {
            "standardsProfiles": [
                {
                    "standardsLevel": "BELOW_STANDARD",
                    "program": "PROGRAM_US",
                    "defaultProgram": True,
                    "cycle": {
                        "cycleType": "CURRENT",
                        "evaluationDate": "2026-08-01T00:00:00.000Z",
                    },
                    "metrics": [
                        {
                            "metricKey": "TRANSACTION_DEFECT_RATE",
                            "value": {"value": "2.5"},
                            "level": "BELOW_STANDARD",
                        },
                        {
                            "metricKey": "LATE_SHIPMENT_RATE",
                            "value": {"value": "1.1"},
                            "level": "ABOVE_STANDARD",
                        },
                    ],
                }
            ]
        }
    )
    assert parsed["seller_level"] == "BELOW_STANDARD"
    assert parsed["at_risk"] is True
    assert parsed["transaction_defect_rate"] == 2.5


def test_parse_feedback_summary_and_items() -> None:
    summary = parse_feedback_summary(
        {
            "sellerMetrics": {
                "feedbackScore": 120,
                "positiveFeedbackPercent": 99.5,
            }
        }
    )
    assert summary["score"] == 120
    assert summary["positive_percent"] == 99.5
    counts = parse_feedback_items(
        {
            "feedbackEntries": [
                {
                    "feedbackId": "fb-1",
                    "commentType": "POSITIVE",
                    "commentText": "secret",
                    "user": "buyer",
                },
                {"feedbackId": "fb-2", "commentType": "NEGATIVE"},
            ]
        }
    )
    assert counts == {
        "recent_positive": 1,
        "recent_neutral": 0,
        "recent_negative": 1,
        "ids": ["fb-1", "fb-2"],
        "negative_ids": ["fb-2"],
    }


def test_parse_feedback_summary_documented_shape() -> None:
    """Parse feedbackRatingSummary / ratingSummaryByRatingType / metrics."""
    summary = parse_feedback_summary(
        {
            "feedbackRatingSummary": {
                "ratingSummaryByRatingType": [
                    {
                        "ratingType": "OVERALL_EXPERIENCE",
                        "period": {"value": 30, "unit": "DAY"},
                        "feedbackMetrics": [
                            {"metricName": "FEEDBACK_SCORE", "value": "88"},
                            {
                                "metricName": "POSITIVE_FEEDBACK_PERCENTAGE",
                                "value": "98.5",
                            },
                        ],
                        "feedbackRatingValueDistribution": [
                            {"ratingValue": "POSITIVE", "count": 40},
                            {"ratingValue": "NEUTRAL", "count": 2},
                            {"ratingValue": "NEGATIVE", "count": 1},
                        ],
                    }
                ]
            }
        }
    )
    assert summary == {
        "score": 88,
        "positive_percent": 98.5,
        "recent_positive": 40,
        "recent_neutral": 2,
        "recent_negative": 1,
    }


def test_normalize_conversation_no_body() -> None:
    convo = normalize_conversation(
        {
            "conversationId": "c1",
            "conversationTitle": "Is this available?",
            "conversationStatus": "UNREAD",
            "reference": {"referenceId": "333", "referenceType": "LISTING"},
            "latestMessage": {
                "messageBody": "full secret body",
                "messageType": "QUESTION",
                "creationDate": "2026-07-11T10:00:00.000Z",
            },
            "otherPartyUsername": "buyer123",
        }
    )
    assert convo["unread"] is True
    assert convo["is_buyer_question"] is True
    assert convo["listing_id"] == "333"
    assert "full secret body" not in str(convo)
    assert "buyer123" not in str(convo)
    summary = summarize_messages([convo], now=datetime(2026, 7, 11, 12, tzinfo=UTC))
    assert summary["unread_count"] == 1
    assert summary["buyer_question_count"] == 1
    assert summary["oldest_unanswered_hours"] == 2.0


def test_parse_account_privileges_remaining_and_near_limit() -> None:
    from custom_components.ebay.seller_ops import parse_account_privileges

    parsed = parse_account_privileges(
        {
            "sellerRegistrationCompleted": True,
            "sellingLimit": {
                "amount": {"value": "50.00", "currency": "USD"},
                "quantity": 5,
            },
        }
    )
    assert parsed["seller_registration_completed"] is True
    assert parsed["amount_remaining"] == 50.0
    assert parsed["amount_currency"] == "USD"
    assert parsed["quantity_remaining"] == 5
    assert parsed["amount_used"] is None
    assert parsed["quantity_used"] is None
    assert parsed["near_limit"] is True


def test_parse_account_privileges_used_and_ratio_near_limit() -> None:
    from custom_components.ebay.seller_ops import parse_account_privileges

    parsed = parse_account_privileges(
        {
            "sellerRegistrationCompleted": True,
            "sellingLimit": {
                "amount": {"value": "200.00", "currency": "USD"},
                "amountUsed": {"value": "1800.00", "currency": "USD"},
                "quantity": 100,
                "quantityUsed": 900,
            },
        }
    )
    assert parsed["amount_remaining"] == 200.0
    assert parsed["amount_used"] == 1800.0
    assert parsed["amount_currency"] == "USD"
    assert parsed["quantity_remaining"] == 100
    assert parsed["quantity_used"] == 900
    # Remaining thresholds alone would be False (qty 100, amount 200), but
    # used/(used+remaining) is 0.9 for both → near_limit.
    assert parsed["near_limit"] is True


def test_parse_account_privileges_defensive_empty() -> None:
    from custom_components.ebay.seller_ops import parse_account_privileges

    parsed = parse_account_privileges({})
    assert parsed["seller_registration_completed"] is None
    assert parsed["amount_remaining"] is None
    assert parsed["near_limit"] is None


def test_parse_finances_funds_and_last_payout() -> None:
    from custom_components.ebay.seller_ops import (
        parse_last_payout,
        parse_seller_funds_summary,
    )

    funds = parse_seller_funds_summary(
        {
            "availableFunds": {"value": "120.5", "currency": "USD"},
            "processingFunds": {"value": "10", "currency": "USD"},
            "fundsOnHold": {"value": "5", "currency": "USD"},
            "totalFunds": {"value": "135.5", "currency": "USD"},
        }
    )
    assert funds["available_funds"] == 120.5
    assert funds["pending_funds"] == 10.0
    assert funds["held_funds"] == 5.0
    assert funds["funds_currency"] == "USD"

    payout = parse_last_payout(
        {
            "payouts": [
                {
                    "payoutStatus": "SUCCEEDED",
                    "amount": {"value": "99.99", "currency": "USD"},
                    "payoutDate": "2026-07-01T12:00:00.000Z",
                }
            ]
        }
    )
    assert payout["last_payout_amount"] == 99.99
    assert payout["last_payout_status"] == "SUCCEEDED"
    assert payout["last_payout_date"] is not None


def test_parse_failed_and_returned_payouts() -> None:
    from custom_components.ebay.seller_ops import (
        merge_failed_payout_stats,
        parse_payout_status_page,
        parse_payout_summary,
        parse_transaction_summary,
    )

    # The API returns filtered pages for each status; merge those real paths.
    mixed = merge_failed_payout_stats(
        parse_payout_status_page(
            {"payouts": [{"lastAttemptedPayoutDate": "2026-07-01T00:00:00.000Z"}]},
            status_kind="failed",
        ),
        parse_payout_status_page(
            {"payouts": [{"payoutDate": "2026-07-02T00:00:00.000Z"}]},
            status_kind="returned",
        ),
    )
    assert mixed["failed_payout_count"] == 1
    assert mixed["returned_payout_count"] == 1
    assert mixed["last_failed_payout_date"] == "2026-07-02T00:00:00+00:00"

    failed_page = parse_payout_status_page(
        {"total": 3, "payouts": [{"payoutStatus": "TERMINAL_FAILED"}]},
        status_kind="failed",
    )
    returned_page = parse_payout_status_page(
        {"total": 2, "payouts": [{"payoutStatus": "REVERSED"}]},
        status_kind="returned",
    )
    merged = merge_failed_payout_stats(failed_page, returned_page)
    assert merged["failed_payout_count"] == 3
    assert merged["returned_payout_count"] == 2

    summary = parse_transaction_summary(
        {
            "creditAmount": {"value": "100.00", "currency": "USD"},
            "refundAmount": {"value": "20.00", "currency": "USD"},
            "nonSaleChargeAmount": {"value": "5.00", "currency": "USD"},
        }
    )
    assert summary["fees"] == 5.0
    assert summary["refunds"] == 20.0
    assert summary["net"] == 75.0

    payout_sum = parse_payout_summary(
        {"amount": {"value": "50.00", "currency": "USD"}, "payoutCount": 2}
    )
    assert payout_sum["payout_total"] == 50.0
    assert payout_sum["payout_count"] == 2


def test_normalize_order_malformed_line_items_keep_valid_order() -> None:
    """Junk rows and a single object must not drop a real order or its listing."""
    now = datetime(2026, 7, 11, 15, 0, tzinfo=UTC)
    ship_by = (now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    order = normalize_order(
        {
            "orderId": "order-4",
            "orderPaymentStatus": "PAID",
            "orderFulfillmentStatus": "NOT_STARTED",
            "lineItems": [
                "not-a-line",
                None,
                {"lineItem": {"legacyItemId": "444", "title": "Kept"}},
                {
                    "legacyItemId": "444",
                    "title": "Kept",
                    "lineItemFulfillmentInstructions": "not-a-dict",
                },
                {
                    "legacyItemId": "445",
                    "title": "Later",
                    "lineItemFulfillmentInstructions": {"shipByDate": ship_by},
                },
            ],
            "shippingFulfillments": {"nope": 1},
        },
        now=now,
    )
    assert order["order_id"] == "order-4"
    assert order["item_id"] == "444"
    assert order["listing_ids"] == ["444", "445"]
    assert order["awaiting_shipment"] is True
    assert order["overdue"] is True
    assert order["_line_items_unreadable"] is False
    summary = summarize_orders([order])
    assert summary["awaiting_shipment"] == 1
    assert "_line_items_unreadable" not in summary["by_id"]["order-4"]

    single = normalize_order(
        {
            "orderId": "order-5",
            "orderPaymentStatus": "PAID",
            "orderFulfillmentStatus": "FULFILLED",
            "lineItems": {"legacyItemId": "555", "title": "Single object"},
        }
    )
    assert single["item_id"] == "555"
    assert single["shipped"] is True
    assert single["listing_ids"] == ["555"]


def test_normalize_order_nested_fulfillment_recovers_listing_and_tracking() -> None:
    """A nested fulfillment object still yields the listing id and tracking."""
    order = normalize_order(
        {
            "orderId": "order-6",
            "orderPaymentStatus": "PAID",
            "orderFulfillmentStatus": "FULFILLED",
            "shippingFulfillments": {
                "shippingFulfillment": {
                    "shippingStep": {"shipmentTrackingNumber": "1ZNEST"},
                    "lineItems": {
                        "lineItem": {
                            "legacyItemId": "666",
                            "title": "Nested",
                            "shipmentTrackingNumber": "1ZNEST",
                        }
                    },
                }
            },
        }
    )
    assert order["item_id"] == "666"
    assert order["listing_ids"] == ["666"]
    assert order["has_tracking"] is True
    assert order["shipped"] is True
    assert order["_line_items_unreadable"] is False


def test_normalize_order_unreadable_line_items_do_not_invent_a_listing() -> None:
    """Present but unreadable line items keep the order and flag incomplete evidence."""
    order = normalize_order(
        {
            "orderId": "order-7",
            "orderPaymentStatus": "PAID",
            "orderFulfillmentStatus": "NOT_STARTED",
            "lineItems": "not-a-collection",
        }
    )
    assert order["order_id"] == "order-7"
    assert order["listing_ids"] == []
    assert order["awaiting_shipment"] is True
    assert order["_line_items_unreadable"] is True
    assert normalize_order("not-an-order")["order_id"] == ""


def test_order_page_records_reject_incomplete_collections() -> None:
    from custom_components.ebay.seller_ops import order_page_records

    records, incomplete = order_page_records(
        {"orders": [{"orderId": "ok", "lineItems": []}, "junk"], "total": 2}
    )
    assert records == []
    assert incomplete is True
    empty, empty_incomplete = order_page_records({"orders": [], "total": 0})
    assert empty == []
    assert empty_incomplete is False
    missing, missing_incomplete = order_page_records({})
    assert missing == []
    assert missing_incomplete is True
    null_orders, null_incomplete = order_page_records({"orders": None, "total": 0})
    assert null_orders == []
    assert null_incomplete is False
    null_open, null_open_incomplete = order_page_records({"orders": None, "total": 2})
    assert null_open == []
    assert null_open_incomplete is True
    blank_row, blank_incomplete = order_page_records(
        {"orders": [{"note": "not-an-order"}], "total": 1}
    )
    assert blank_row == []
    assert blank_incomplete is True
    single, single_incomplete = order_page_records(
        {
            "orders": {"orderId": "only", "lineItems": {"legacyItemId": "777"}},
            "total": 1,
        }
    )
    assert single_incomplete is False
    assert single[0]["orderId"] == "only"


def test_normalize_order_title_and_nested_tracking() -> None:
    long_title = "T" * 130
    order = normalize_order(
        {
            "orderId": "order-3",
            "orderPaymentStatus": "PAID",
            "orderFulfillmentStatus": "IN_PROGRESS",
            "lineItems": [{"listingId": "333", "title": long_title}],
            "shippingFulfillments": [
                {"lineItems": [{"shipmentTrackingNumber": "TRACK1"}]}
            ],
        }
    )
    assert order["title"].endswith("…")
    assert len(order["title"]) == 120
    assert order["has_tracking"] is True
    assert order["item_id"] == "333"


def test_parse_ebay_datetime_edge_cases() -> None:
    from custom_components.ebay.seller_ops import _parse_ebay_datetime

    assert _parse_ebay_datetime(None) is None
    assert _parse_ebay_datetime("") is None
    assert _parse_ebay_datetime("   ") is None
    assert _parse_ebay_datetime("not-a-date") is None
    naive = _parse_ebay_datetime("2026-07-01T12:00:00")
    assert naive is not None and naive.tzinfo is not None
    aware = _parse_ebay_datetime("2026-07-01T12:00:00+00:00")
    assert aware is not None


def test_parse_seller_standards_fallback_profiles() -> None:
    empty = parse_seller_standards_profiles({"standardsProfiles": []})
    assert empty == {}

    current_only = parse_seller_standards_profiles(
        {
            "standardsProfiles": [
                {
                    "standardsLevel": "TOP_RATED",
                    "cycle": {"cycleType": "CURRENT"},
                    "metrics": [
                        {"metricKey": "TRANSACTION_DEFECT_RATE", "value": "x"},
                        {
                            "metricKey": "LATE_SHIPMENT_RATE",
                            "value": {"value": "0.5"},
                            "level": "ABOVE_STANDARD",
                        },
                    ],
                }
            ]
        }
    )
    assert current_only["seller_level"] == "TOP_RATED"
    assert current_only["late_shipment_rate"] == 0.5

    first_profile = parse_seller_standards_profiles(
        {
            "standardsProfiles": [
                {
                    "standardsLevel": "ABOVE_STANDARD",
                    "cycle": {"cycleType": "PROJECTED"},
                    "metrics": [],
                }
            ]
        }
    )
    assert first_profile["seller_level"] == "ABOVE_STANDARD"


def test_parse_feedback_period_summaries() -> None:
    summary = parse_feedback_summary(
        {
            "summary": {
                "periodSummaries": [
                    {
                        "periodInDays": 30,
                        "counts": {
                            "positiveFeedbackCount": 4,
                            "neutralFeedbackCount": 1,
                            "negativeFeedbackCount": 0,
                        },
                    },
                    {"periodInDays": 365, "counts": {"positive": "bad"}},
                ]
            }
        }
    )
    assert summary["recent_positive"] == 4
    assert summary["recent_neutral"] == 1
    assert summary["recent_negative"] == 0
