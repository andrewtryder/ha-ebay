#!/usr/bin/env python3
"""Opt-in, read-only parity validation tool for Trading XML vs Modern eBay APIs.

Compares normalized snapshots in memory and prints ONLY sanitized aggregate
coverage, mismatch counts, completeness flags, and timing metrics. Never saves
or emits raw tokens, credentials, account identifiers, listing IDs, titles, or
raw API response bodies.
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import time
from typing import Any

import aiohttp

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from custom_components.ebay.account_identity import (  # noqa: E402
    AccountIdentity,
    async_verify_authenticated_account,
    async_verify_graphql_account_identity,
    async_verify_modern_account_identity,
)
from custom_components.ebay.api import EbayApiClient  # noqa: E402
from custom_components.ebay.clients.errors import EbayError  # noqa: E402

_COMPARED_FIELDS: dict[str, tuple[str, ...]] = {
    "watched": (
        "title",
        "listing_type",
        "current_price",
        "currency",
        "end_time",
        "bid_count",
        "url",
        "image",
    ),
    "bidding": (
        "title",
        "current_price",
        "currency",
        "max_bid",
        "winning",
        "end_time",
        "bid_count",
        "url",
    ),
    "selling": (
        "title",
        "listing_type",
        "current_price",
        "currency",
        "end_time",
        "bid_count",
        "questions",
        "quantity",
        "quantity_available",
        "quantity_sold",
        "url",
        "image",
    ),
}


def _values_match(left: Any, right: Any) -> bool:
    """Compare normalized scalar/datetime values with minor float tolerance."""
    if isinstance(left, datetime) and isinstance(right, datetime):
        return abs((left - right).total_seconds()) <= 5.0
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        if isinstance(left, bool) or isinstance(right, bool):
            return left is right
        return abs(float(left) - float(right)) <= 1e-4
    return left == right


def compare_item_collections(
    kind: str,
    xml_items: dict[str, dict[str, Any]],
    modern_items: dict[str, dict[str, Any]],
    *,
    xml_truncated: bool = False,
    modern_truncated: bool = False,
) -> dict[str, Any]:
    """Compare normalized XML and modern item collections without leaking IDs or titles."""
    xml_ids = set(xml_items)
    modern_ids = set(modern_items)
    shared_ids = xml_ids & modern_ids
    fields = _COMPARED_FIELDS.get(
        kind, ("title", "current_price", "currency", "end_time")
    )

    field_stats: dict[str, dict[str, int]] = {}
    for field in fields:
        matched = 0
        mismatched = 0
        modern_missing = 0
        xml_missing = 0
        for item_id in shared_ids:
            left = xml_items[item_id].get(field)
            right = modern_items[item_id].get(field)
            if left is None and right is None:
                matched += 1
            elif left is not None and right is None:
                modern_missing += 1
            elif left is None and right is not None:
                xml_missing += 1
            elif _values_match(left, right):
                matched += 1
            else:
                mismatched += 1
        field_stats[field] = {
            "matched": matched,
            "mismatched": mismatched,
            "modern_missing": modern_missing,
            "xml_missing": xml_missing,
        }

    return {
        "kind": kind,
        "xml_count": len(xml_ids),
        "modern_count": len(modern_ids),
        "overlap_count": len(shared_ids),
        "only_in_xml_count": len(xml_ids - modern_ids),
        "only_in_modern_count": len(modern_ids - xml_ids),
        "xml_truncated": bool(xml_truncated),
        "modern_truncated": bool(modern_truncated),
        "field_stats": field_stats,
    }


def compare_classification(
    xml_classification: dict[str, str],
    modern_classification: dict[str, str],
    *,
    xml_truncated: bool = False,
    modern_truncated: bool = False,
) -> dict[str, Any]:
    """Compare sold/unsold classification parity using aggregate counts only."""
    shared_ids = set(xml_classification) & set(modern_classification)
    matched = sum(
        1
        for item_id in shared_ids
        if xml_classification[item_id] == modern_classification[item_id]
    )
    return {
        "xml_total": len(xml_classification),
        "modern_total": len(modern_classification),
        "xml_sold_count": sum(1 for v in xml_classification.values() if v == "sold"),
        "modern_sold_count": sum(
            1 for v in modern_classification.values() if v == "sold"
        ),
        "xml_unsold_count": sum(
            1 for v in xml_classification.values() if v == "unsold"
        ),
        "modern_unsold_count": sum(
            1 for v in modern_classification.values() if v == "unsold"
        ),
        "overlap_count": len(shared_ids),
        "matched_status_count": matched,
        "mismatched_status_count": len(shared_ids) - matched,
        "xml_truncated": bool(xml_truncated),
        "modern_truncated": bool(modern_truncated),
    }


def compare_offer_counts(
    xml_selling: dict[str, dict[str, Any]],
    modern_offer_counts: dict[str, int],
) -> dict[str, Any]:
    """Compare per-listing active offer counts without emitting listing IDs."""
    matched = 0
    mismatched = 0
    for item_id, item in xml_selling.items():
        xml_offers = item.get("offers")
        if xml_offers is None:
            continue
        modern_offers = modern_offer_counts.get(item_id, 0)
        if int(xml_offers) == int(modern_offers):
            matched += 1
        else:
            mismatched += 1
    return {
        "compared_listings": matched + mismatched,
        "matched_offer_counts": matched,
        "mismatched_offer_counts": mismatched,
        "modern_listings_with_offers": sum(
            1 for count in modern_offer_counts.values() if count > 0
        ),
    }


def compare_views_semantics(
    xml_selling: dict[str, dict[str, Any]],
    analytics_views_30d: dict[str, int],
) -> dict[str, Any]:
    """Compare Trading lifetime hit counts against Sell Analytics 30-day views."""
    both = 0
    equal = 0
    lifetime_higher = 0
    for item_id, item in xml_selling.items():
        lifetime = item.get("views")
        rolling_30d = analytics_views_30d.get(item_id)
        if lifetime is None or rolling_30d is None:
            continue
        both += 1
        if int(lifetime) == int(rolling_30d):
            equal += 1
        elif int(lifetime) > int(rolling_30d):
            lifetime_higher += 1
    return {
        "xml_items_with_lifetime_views": sum(
            1 for item in xml_selling.values() if item.get("views") is not None
        ),
        "analytics_items_with_30d_views": len(analytics_views_30d),
        "overlap_count": both,
        "exact_equal_count": equal,
        "lifetime_exceeded_30d_count": lifetime_higher,
        "semantic_parity": False,
    }


def compare_identities(
    xml_identity: AccountIdentity | None,
    rest_identity: AccountIdentity | None,
    graphql_identity: AccountIdentity | None,
) -> dict[str, Any]:
    """Compare XML, REST Identity, and GraphQL User verification results safely."""
    rest_vs_gql_match: bool | None = None
    if (
        rest_identity is not None
        and graphql_identity is not None
        and rest_identity.effective_modern_user_id
        and graphql_identity.effective_modern_user_id
    ):
        rest_vs_gql_match = (
            rest_identity.effective_modern_user_id
            == graphql_identity.effective_modern_user_id
        )

    username_consistent: bool | None = None
    usernames = {
        ident.username
        for ident in (xml_identity, rest_identity, graphql_identity)
        if ident is not None and ident.username
    }
    if usernames:
        username_consistent = len(usernames) == 1

    return {
        "xml_verified": bool(xml_identity and xml_identity.is_verified),
        "xml_has_eias": bool(xml_identity and xml_identity.effective_eias_token),
        "rest_identity_verified": bool(rest_identity and rest_identity.is_verified),
        "rest_has_modern_user_id": bool(
            rest_identity and rest_identity.effective_modern_user_id
        ),
        "graphql_user_verified": bool(
            graphql_identity and graphql_identity.is_verified
        ),
        "graphql_has_modern_user_id": bool(
            graphql_identity and graphql_identity.effective_modern_user_id
        ),
        "rest_and_graphql_user_id_match": rest_vs_gql_match,
        "username_consistent": username_consistent,
    }


def build_sanitized_parity_report(
    *,
    environment: str,
    site_id: str,
    sections: dict[str, Any],
    timings_ms: dict[str, float],
    errors: dict[str, str],
) -> dict[str, Any]:
    """Assemble a strict privacy-safe aggregate parity report."""
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "environment": environment,
        "site_id": site_id,
        "sections": sections,
        "timings_ms": {k: round(v, 1) for k, v in timings_ms.items()},
        "errors": dict(errors),
    }


async def _run_live_parity(args: argparse.Namespace) -> dict[str, Any]:
    """Execute read-only XML vs modern API comparisons using env credentials."""
    env = os.environ.get("EBAY_ENVIRONMENT", args.environment)
    site_id = os.environ.get("EBAY_SITE_ID", args.site_id)
    access_token = os.environ.get("EBAY_ACCESS_TOKEN", "").strip()
    refresh_token = os.environ.get("EBAY_REFRESH_TOKEN", "").strip() or None
    client_id = os.environ.get("EBAY_CLIENT_ID", "parity-check").strip()
    client_secret = os.environ.get("EBAY_CLIENT_SECRET", "parity-secret").strip()
    runame = os.environ.get("EBAY_RUNAME", "parity-runame").strip()
    scopes = os.environ.get("EBAY_SCOPES", "").strip()

    if not access_token and not refresh_token:
        raise RuntimeError(
            "Missing EBAY_ACCESS_TOKEN or EBAY_REFRESH_TOKEN environment variable"
        )

    sections: dict[str, Any] = {}
    timings_ms: dict[str, float] = {}
    errors: dict[str, str] = {}

    async with aiohttp.ClientSession() as session:
        client = EbayApiClient(
            session,
            environment=env,
            client_id=client_id,
            client_secret=client_secret,
            runame=runame,
            refresh_token=refresh_token,
            site_id=site_id,
        )
        if access_token:
            client._access_token = access_token
        if scopes:
            from custom_components.ebay.clients.scopes import parse_scope_set

            client._granted_scopes = parse_scope_set(scopes)

        token = access_token or await client.async_get_access_token()

        # Identity parity
        t0 = time.monotonic()
        xml_id = await async_verify_authenticated_account(
            session,
            environment=env,
            access_token=token,
            client_id=client_id,
            site_id=site_id,
        )
        rest_id = await async_verify_modern_account_identity(
            session,
            environment=env,
            access_token=token,
            client_id=client_id,
            site_id=site_id,
        )
        gql_id = await async_verify_graphql_account_identity(
            session,
            environment=env,
            access_token=token,
            client_id=client_id,
            site_id=site_id,
        )
        timings_ms["identity"] = (time.monotonic() - t0) * 1000
        sections["identity"] = compare_identities(xml_id, rest_id, gql_id)

        # Buying parity
        xml_watched: dict[str, dict[str, Any]] = {}
        xml_bidding: dict[str, dict[str, Any]] = {}
        xml_w_trunc = False
        xml_b_trunc = False
        try:
            t0 = time.monotonic()
            (
                xml_watched,
                xml_bidding,
                xml_w_trunc,
                xml_b_trunc,
            ) = await client._fetch_buying_pages()
            timings_ms["buying_xml"] = (time.monotonic() - t0) * 1000
        except EbayError as exc:
            errors["buying_xml"] = type(exc).__name__

        try:
            t0 = time.monotonic()
            modern_watched, mod_w_trunc = await client.async_fetch_modern_watchlist()
            timings_ms["watched_modern"] = (time.monotonic() - t0) * 1000
            sections["watched"] = compare_item_collections(
                "watched",
                xml_watched,
                modern_watched,
                xml_truncated=xml_w_trunc,
                modern_truncated=mod_w_trunc,
            )
        except EbayError as exc:
            errors["watched_modern"] = type(exc).__name__

        try:
            t0 = time.monotonic()
            modern_bidding, mod_b_trunc = await client.async_fetch_modern_bidding()
            timings_ms["bidding_modern"] = (time.monotonic() - t0) * 1000
            sections["bidding"] = compare_item_collections(
                "bidding",
                xml_bidding,
                modern_bidding,
                xml_truncated=xml_b_trunc,
                modern_truncated=mod_b_trunc,
            )
        except EbayError as exc:
            errors["bidding_modern"] = type(exc).__name__

        # Selling parity
        xml_selling: dict[str, dict[str, Any]] = {}
        xml_s_trunc = False
        try:
            t0 = time.monotonic()
            xml_selling, xml_s_trunc = await client._fetch_selling_pages()
            timings_ms["selling_xml"] = (time.monotonic() - t0) * 1000
        except EbayError as exc:
            errors["selling_xml"] = type(exc).__name__

        try:
            t0 = time.monotonic()
            (
                modern_selling,
                mod_s_trunc,
            ) = await client.async_fetch_modern_selling_listings()
            timings_ms["selling_modern"] = (time.monotonic() - t0) * 1000
            sections["selling"] = compare_item_collections(
                "selling",
                xml_selling,
                modern_selling,
                xml_truncated=xml_s_trunc,
                modern_truncated=mod_s_trunc,
            )
        except EbayError as exc:
            errors["selling_modern"] = type(exc).__name__

        try:
            t0 = time.monotonic()
            modern_offers, _ = await client.async_fetch_modern_active_offers()
            timings_ms["offers_modern"] = (time.monotonic() - t0) * 1000
            sections["active_offers"] = compare_offer_counts(xml_selling, modern_offers)
        except EbayError as exc:
            errors["offers_modern"] = type(exc).__name__

    return build_sanitized_parity_report(
        environment=env,
        site_id=site_id,
        sections=sections,
        timings_ms=timings_ms,
        errors=errors,
    )


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for opt-in read-only parity validation."""
    parser = argparse.ArgumentParser(
        description="Read-only eBay XML vs Modern API parity validation tool."
    )
    parser.add_argument("--environment", default="production")
    parser.add_argument("--site-id", default="0")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate configuration presence without making network calls.",
    )
    args = parser.parse_args(argv)
    if args.dry_run:
        has_token = bool(
            os.environ.get("EBAY_ACCESS_TOKEN") or os.environ.get("EBAY_REFRESH_TOKEN")
        )
        report = build_sanitized_parity_report(
            environment=os.environ.get("EBAY_ENVIRONMENT", args.environment),
            site_id=os.environ.get("EBAY_SITE_ID", args.site_id),
            sections={"dry_run": {"credentials_configured": has_token}},
            timings_ms={},
            errors={},
        )
        print(json.dumps(report, indent=2))
        return 0
    try:
        report = asyncio.run(_run_live_parity(args))
    except RuntimeError as exc:
        print(json.dumps({"error": str(exc)}, indent=2), file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
