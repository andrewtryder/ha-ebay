#!/usr/bin/env python3
"""Opt-in, read-only parity validation tool for Trading XML vs Modern eBay APIs.

Compares normalized snapshots in memory and prints ONLY sanitized aggregate
coverage, mismatch counts, completeness flags, parity statuses, and timings.
Never saves or emits raw tokens, credentials, client IDs, account identifiers,
listing IDs, titles, usernames, or raw API response bodies.
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timedelta, timezone
from enum import StrEnum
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
    AccountEquivalence,
    AccountIdentity,
    AccountIdentityProvenance,
    async_verify_authenticated_account,
    async_verify_graphql_account_identity,
    async_verify_modern_account_identity,
    compare_account_identities,
)
from custom_components.ebay.api import EbayApiClient  # noqa: E402
from custom_components.ebay.clients.errors import (  # noqa: E402
    EbayApiError,
    EbayAuthError,
    EbayError,
    EbayGraphQLPermissionError,
)
from custom_components.ebay.clients.scopes import (  # noqa: E402
    CORE_SCOPE,
    SCOPE_ANALYTICS_READONLY,
    SCOPE_BUY_AUCTION_READ,
    SCOPE_BUY_WATCHLIST_READ,
    SCOPE_FULFILLMENT_READONLY,
    SCOPE_IDENTITY_READONLY,
    SCOPE_SELL_COMMITMENT_READ,
    SCOPE_SELL_LISTING_READ,
    SCOPE_SELL_OFFER_READ,
    SCOPE_SELL_ORDER_READ,
    parse_scope_set,
)
from custom_components.ebay.const import ENVIRONMENTS  # noqa: E402
from custom_components.ebay.marketplace import (  # noqa: E402
    is_known_site_id,
    marketplace_id_for_site,
)
from custom_components.ebay.parsers.trading_builders import (  # noqa: E402
    BEST_OFFERS_CALL_NAME,
    BEST_OFFERS_MAX_PAGES,
    build_get_best_offers_xml,
)
from custom_components.ebay.parsers.trading_items import (  # noqa: E402
    active_offers_by_item_id,
    pagination_total_pages,
)

EXIT_PASS = 0
EXIT_PARITY_OR_API_FAIL = 1
EXIT_CONFIG_ERROR = 2
EXIT_EXTERNALLY_BLOCKED = 3

ALL_OPERATIONS = (
    "identity",
    "watchlist",
    "bidding",
    "selling",
    "sold_unsold",
    "active_offers",
    "views",
)

_PLACEHOLDER_MARKERS = frozenset(
    {
        "parity-check",
        "parity-secret",
        "parity-runame",
        "placeholder",
        "changeme",
        "replace-me",
        "your-client-id",
        "your-client-secret",
        "test-client-id",
        "test-secret",
        "dummy",
        "example",
    }
)


class ParityStatus(StrEnum):
    """Explicit outcome classification for each parity check."""

    PASS = "PASS"
    FAIL = "FAIL"
    INCONCLUSIVE = "INCONCLUSIVE"
    UNSUPPORTED = "UNSUPPORTED"
    NOT_TESTED = "NOT_TESTED"
    EXTERNALLY_BLOCKED = "EXTERNALLY_BLOCKED"


class ParityConfigError(ValueError):
    """Raised when CLI/environment configuration is invalid before network execution."""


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


def _is_placeholder(value: str) -> bool:
    clean = value.strip().lower()
    return not clean or clean in _PLACEHOLDER_MARKERS or clean.startswith("your_")


def _parse_operations(raw: str | None) -> list[str]:
    if not raw or raw.strip().lower() == "all":
        return list(ALL_OPERATIONS)
    selected: list[str] = []
    for part in raw.split(","):
        op = part.strip().lower()
        if not op:
            continue
        if op not in ALL_OPERATIONS:
            raise ParityConfigError(
                f"Unknown operation {op!r}; choose from {', '.join(ALL_OPERATIONS)}"
            )
        if op not in selected:
            selected.append(op)
    if not selected:
        raise ParityConfigError("At least one parity operation must be selected")
    return selected


def _parse_expiry_timestamp(raw: str | None) -> datetime | None:
    if not raw or not raw.strip():
        return None
    text = raw.strip()
    try:
        epoch = float(text)
        return datetime.fromtimestamp(epoch, tz=timezone.utc)
    except ValueError:
        pass
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except ValueError as exc:
        raise ParityConfigError(
            "Invalid EBAY_ACCESS_TOKEN_EXPIRES_AT format (use ISO-8601 or epoch seconds)"
        ) from exc


def _validate_runtime_config(
    args: argparse.Namespace, *, dry_run: bool
) -> dict[str, Any]:
    env = (os.environ.get("EBAY_ENVIRONMENT") or args.environment).strip().lower()
    if env not in ENVIRONMENTS:
        raise ParityConfigError(
            f"Unsupported environment {env!r}; must be 'production' or 'sandbox'"
        )
    site_id = (os.environ.get("EBAY_SITE_ID") or args.site_id).strip()
    if not is_known_site_id(site_id) or marketplace_id_for_site(site_id) is None:
        raise ParityConfigError(f"Unsupported site_id {site_id!r}")

    operations = _parse_operations(getattr(args, "operations", "all"))

    allow_prod = bool(getattr(args, "allow_production", False)) or (
        os.environ.get("EBAY_ALLOW_PRODUCTION", "").strip().lower()
        in {"1", "true", "yes"}
    )
    if not dry_run and env == "production" and not allow_prod:
        raise ParityConfigError(
            "Production live parity execution requires explicit --allow-production "
            "or EBAY_ALLOW_PRODUCTION=1"
        )

    access_token = os.environ.get("EBAY_ACCESS_TOKEN", "").strip()
    refresh_token = os.environ.get("EBAY_REFRESH_TOKEN", "").strip() or None
    client_id = os.environ.get("EBAY_CLIENT_ID", "").strip()
    client_secret = os.environ.get("EBAY_CLIENT_SECRET", "").strip()
    runame = os.environ.get("EBAY_RUNAME", "").strip()
    scopes_raw = os.environ.get("EBAY_SCOPES", "").strip()
    expires_at = _parse_expiry_timestamp(os.environ.get("EBAY_ACCESS_TOKEN_EXPIRES_AT"))

    if not dry_run:
        if not access_token and not refresh_token:
            raise ParityConfigError(
                "Missing EBAY_ACCESS_TOKEN or EBAY_REFRESH_TOKEN environment variable"
            )
        if not access_token and refresh_token:
            if _is_placeholder(client_id) or _is_placeholder(client_secret):
                raise ParityConfigError(
                    "Refresh-token-only mode requires valid non-placeholder "
                    "EBAY_CLIENT_ID and EBAY_CLIENT_SECRET"
                )
        if expires_at is not None and expires_at <= datetime.now(timezone.utc):
            if (
                not refresh_token
                or _is_placeholder(client_id)
                or _is_placeholder(client_secret)
            ):
                raise ParityConfigError(
                    "EBAY_ACCESS_TOKEN is already expired and no valid refresh configuration is set"
                )

    granted_scopes = parse_scope_set(scopes_raw) if scopes_raw else None
    return {
        "environment": env,
        "site_id": site_id,
        "marketplace": marketplace_id_for_site(site_id),
        "operations": operations,
        "allow_production": allow_prod,
        "access_token": access_token,
        "access_token_expires_at": expires_at,
        "refresh_token": refresh_token,
        "client_id": client_id,
        "client_secret": client_secret,
        "runame": runame,
        "granted_scopes": granted_scopes,
        "scopes_configured": bool(scopes_raw),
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
    xml_sold_count: int | None = None,
    modern_sold_count: int | None = None,
    xml_unsold_count: int | None = None,
    modern_unsold_count: int | None = None,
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
    resolved_xml_sold = (
        xml_sold_count
        if xml_sold_count is not None
        else sum(1 for v in xml_classification.values() if v == "sold")
    )
    resolved_mod_sold = (
        modern_sold_count
        if modern_sold_count is not None
        else sum(1 for v in modern_classification.values() if v == "sold")
    )
    resolved_xml_unsold = (
        xml_unsold_count
        if xml_unsold_count is not None
        else sum(1 for v in xml_classification.values() if v == "unsold")
    )
    resolved_mod_unsold = (
        modern_unsold_count
        if modern_unsold_count is not None
        else sum(1 for v in modern_classification.values() if v == "unsold")
    )
    modern_unknown_count = sum(
        1 for v in modern_classification.values() if v == "unknown"
    )
    modern_unpaid_count = sum(
        1 for v in modern_classification.values() if v == "unpaid"
    )
    modern_cancelled_count = sum(
        1 for v in modern_classification.values() if v == "cancelled"
    )
    return {
        "xml_total": len(xml_classification),
        "modern_total": len(modern_classification),
        "xml_sold_count": resolved_xml_sold,
        "modern_sold_count": resolved_mod_sold,
        "sold_count_match": resolved_xml_sold == resolved_mod_sold,
        "xml_unsold_count": resolved_xml_unsold,
        "modern_unsold_count": resolved_mod_unsold,
        "unsold_count_match": resolved_xml_unsold == resolved_mod_unsold,
        "modern_unknown_count": modern_unknown_count,
        "modern_unpaid_count": modern_unpaid_count,
        "modern_cancelled_count": modern_cancelled_count,
        "overlap_count": len(shared_ids),
        "only_in_xml_count": len(set(xml_classification) - set(modern_classification)),
        "only_in_modern_count": len(
            set(modern_classification) - set(xml_classification)
        ),
        "matched_status_count": matched,
        "mismatched_status_count": len(shared_ids) - matched,
        "xml_truncated": bool(xml_truncated),
        "modern_truncated": bool(modern_truncated),
    }


def compare_offer_counts(
    xml_offers_by_item: dict[str, int] | dict[str, dict[str, Any]],
    modern_offer_counts: dict[str, int],
    *,
    xml_truncated: bool = False,
    modern_truncated: bool = False,
) -> dict[str, Any]:
    """Compare per-listing active offer counts without emitting listing IDs."""
    normalized_xml: dict[str, int] = {}
    for item_id, val in xml_offers_by_item.items():
        if isinstance(val, dict):
            raw = val.get("offers")
            if raw is not None:
                normalized_xml[item_id] = int(raw)
        elif val is not None:
            normalized_xml[item_id] = int(val)

    all_ids = set(normalized_xml) | set(modern_offer_counts)
    matched = 0
    mismatched = 0
    for item_id in all_ids:
        xml_offers = normalized_xml.get(item_id, 0)
        modern_offers = modern_offer_counts.get(item_id, 0)
        if int(xml_offers) == int(modern_offers):
            matched += 1
        else:
            mismatched += 1
    return {
        "compared_listings": matched + mismatched,
        "matched_offer_counts": matched,
        "mismatched_offer_counts": mismatched,
        "xml_listings_with_offers": sum(
            1 for count in normalized_xml.values() if count > 0
        ),
        "modern_listings_with_offers": sum(
            1 for count in modern_offer_counts.values() if count > 0
        ),
        "xml_truncated": bool(xml_truncated),
        "modern_truncated": bool(modern_truncated),
    }


def compare_views_semantics(
    xml_views_by_item: dict[str, int] | dict[str, dict[str, Any]],
    analytics_views_30d: dict[str, int],
    *,
    xml_truncated: bool = False,
    analytics_partial: bool = False,
) -> dict[str, Any]:
    """Compare Trading GetSellerList lifetime views against Sell Analytics 30d views."""
    normalized_xml: dict[str, int] = {}
    for item_id, val in xml_views_by_item.items():
        if isinstance(val, dict):
            raw = val.get("views")
            if raw is not None:
                normalized_xml[item_id] = int(raw)
        elif val is not None:
            normalized_xml[item_id] = int(val)

    both = 0
    equal = 0
    lifetime_higher = 0
    for item_id, lifetime in normalized_xml.items():
        rolling_30d = analytics_views_30d.get(item_id)
        if rolling_30d is None:
            continue
        both += 1
        if int(lifetime) == int(rolling_30d):
            equal += 1
        elif int(lifetime) > int(rolling_30d):
            lifetime_higher += 1
    return {
        "xml_items_with_lifetime_views": len(normalized_xml),
        "analytics_items_with_30d_views": len(analytics_views_30d),
        "overlap_count": both,
        "exact_equal_count": equal,
        "lifetime_exceeded_30d_count": lifetime_higher,
        "xml_truncated": bool(xml_truncated),
        "analytics_partial": bool(analytics_partial),
        "modern_lifetime_views_available": False,
        "semantic_parity": False,
    }


def compare_identities(
    xml_identity: AccountIdentity | None,
    rest_identity: AccountIdentity | None,
    graphql_identity: AccountIdentity | None,
    dual_identity: AccountIdentity | None = None,
) -> dict[str, Any]:
    """Compare XML, REST Identity, GraphQL User, and dual verification results safely."""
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

    dual_continuity: bool | None = None
    if dual_identity is not None:
        if (
            dual_identity.is_verified
            and dual_identity.provenance == AccountIdentityProvenance.DUAL_VERIFIED
            and rest_identity is not None
            and xml_identity is not None
        ):
            dual_continuity = (
                compare_account_identities(dual_identity, rest_identity)
                == AccountEquivalence.SAME
                and compare_account_identities(dual_identity, xml_identity)
                == AccountEquivalence.SAME
            )
        else:
            dual_continuity = False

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
        "dual_verified_durable_continuity": dual_continuity,
    }


def build_sanitized_parity_report(
    *,
    environment: str,
    site_id: str,
    sections: dict[str, Any],
    timings_ms: dict[str, float],
    errors: dict[str, str],
    mode: str = "live",
    overall_status: str | None = None,
    operation_statuses: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Assemble a strict privacy-safe aggregate parity report."""
    report: dict[str, Any] = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "mode": mode,
        "environment": environment,
        "site_id": site_id,
        "sections": sections,
        "timings_ms": {k: round(v, 1) for k, v in timings_ms.items()},
        "errors": dict(errors),
    }
    if overall_status is not None:
        report["overall_status"] = overall_status
    if operation_statuses is not None:
        report["operation_statuses"] = dict(operation_statuses)
    return report


def _has_required_scope(granted: set[str] | None, *needed: str) -> bool:
    if granted is None:
        return True
    return all(scope in granted for scope in needed)


def _has_any_scope(granted: set[str] | None, *choices: str) -> bool:
    if granted is None:
        return True
    return any(scope in granted for scope in choices)


def _classify_error_status(exc: Exception) -> str:
    if isinstance(exc, (EbayGraphQLPermissionError, EbayAuthError)):
        return ParityStatus.EXTERNALLY_BLOCKED.value
    if isinstance(exc, EbayApiError) and exc.status in (401, 403):
        return ParityStatus.EXTERNALLY_BLOCKED.value
    return ParityStatus.FAIL.value


def _item_collection_status(comparison: dict[str, Any]) -> str:
    if comparison["xml_truncated"] or comparison["modern_truncated"]:
        return ParityStatus.INCONCLUSIVE.value
    if comparison["only_in_xml_count"] or comparison["only_in_modern_count"]:
        return ParityStatus.FAIL.value
    for stats in (comparison.get("field_stats") or {}).values():
        if stats.get("mismatched", 0) > 0:
            return ParityStatus.FAIL.value
    return ParityStatus.PASS.value


async def _fetch_xml_best_offers(client: EbayApiClient) -> tuple[dict[str, int], bool]:
    """Fetch active best offers via the actual Trading ``GetBestOffers`` operation."""
    page = 1
    total_pages = 1
    counts: dict[str, int] = {}
    while page <= min(total_pages, BEST_OFFERS_MAX_PAGES):
        root = await client.async_call_trading_api(
            BEST_OFFERS_CALL_NAME, build_get_best_offers_xml(page=page)
        )
        total_pages = pagination_total_pages(root)
        page_offers = active_offers_by_item_id(root)
        for item_id, count in page_offers.items():
            counts[item_id] = counts.get(item_id, 0) + count
        page += 1
    return counts, total_pages > BEST_OFFERS_MAX_PAGES


async def _run_live_parity(config: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """Execute read-only XML vs modern API comparisons using validated credentials."""
    env: str = config["environment"]
    site_id: str = config["site_id"]
    selected_ops: list[str] = config["operations"]
    granted_scopes: set[str] | None = config["granted_scopes"]

    sections: dict[str, Any] = {}
    timings_ms: dict[str, float] = {}
    errors: dict[str, str] = {}
    statuses: dict[str, str] = {
        op: ParityStatus.NOT_TESTED.value for op in ALL_OPERATIONS
    }

    async with aiohttp.ClientSession() as session:
        client = EbayApiClient(
            session,
            environment=env,
            client_id=config["client_id"],
            client_secret=config["client_secret"],
            runame=config["runame"],
            refresh_token=config["refresh_token"],
            site_id=site_id,
        )
        if config["access_token"]:
            client._access_token = config["access_token"]
            client._access_token_expires_at = config["access_token_expires_at"] or (
                datetime.now(timezone.utc) + timedelta(hours=2)
            )
        if granted_scopes is not None:
            client._granted_scopes = set(granted_scopes)

        try:
            token = await client.async_get_access_token()
        except EbayError as exc:
            errors["auth"] = type(exc).__name__
            report = build_sanitized_parity_report(
                environment=env,
                site_id=site_id,
                sections=sections,
                timings_ms=timings_ms,
                errors=errors,
                mode="live",
                overall_status=ParityStatus.EXTERNALLY_BLOCKED.value,
                operation_statuses=statuses,
            )
            return report, EXIT_EXTERNALLY_BLOCKED

        # Always run identity verification first so all snapshots are proven
        # to belong to the same authenticated account.
        t0 = time.monotonic()
        xml_id: AccountIdentity | None = None
        if _has_required_scope(granted_scopes, CORE_SCOPE):
            xml_id = await async_verify_authenticated_account(
                session,
                environment=env,
                access_token=token,
                client_id=config["client_id"],
                site_id=site_id,
                granted_scopes=CORE_SCOPE,
            )
        rest_id: AccountIdentity | None = None
        gql_id: AccountIdentity | None = None
        dual_id: AccountIdentity | None = None
        if _has_required_scope(granted_scopes, SCOPE_IDENTITY_READONLY):
            rest_id = await async_verify_modern_account_identity(
                session,
                environment=env,
                access_token=token,
                client_id=config["client_id"],
                site_id=site_id,
            )
            gql_id = await async_verify_graphql_account_identity(
                session,
                environment=env,
                access_token=token,
                client_id=config["client_id"],
                site_id=site_id,
            )
            if _has_required_scope(granted_scopes, CORE_SCOPE, SCOPE_IDENTITY_READONLY):
                dual_id = await async_verify_authenticated_account(
                    session,
                    environment=env,
                    access_token=token,
                    client_id=config["client_id"],
                    site_id=site_id,
                    granted_scopes=f"{CORE_SCOPE} {SCOPE_IDENTITY_READONLY}",
                )
        timings_ms["identity"] = (time.monotonic() - t0) * 1000
        id_summary = compare_identities(xml_id, rest_id, gql_id, dual_id)
        sections["identity"] = id_summary

        same_account_ok = True
        if not _has_required_scope(granted_scopes, SCOPE_IDENTITY_READONLY):
            id_status = ParityStatus.EXTERNALLY_BLOCKED.value
            errors["identity_scope"] = "missing_identity_readonly_scope"
        elif (
            id_summary["rest_identity_verified"]
            and id_summary["graphql_user_verified"]
            and id_summary["rest_and_graphql_user_id_match"] is True
            and (
                not _has_required_scope(granted_scopes, CORE_SCOPE)
                or (
                    id_summary["xml_verified"]
                    and id_summary["dual_verified_durable_continuity"] is True
                    and id_summary["username_consistent"] is not False
                )
            )
        ):
            id_status = ParityStatus.PASS.value
        elif (
            rest_id is not None
            and not rest_id.is_verified
            and rest_id.failure_reason.value == "auth_failed"
        ) or (
            gql_id is not None
            and not gql_id.is_verified
            and gql_id.failure_reason.value == "auth_failed"
        ):
            id_status = ParityStatus.EXTERNALLY_BLOCKED.value
            same_account_ok = False
        else:
            id_status = ParityStatus.FAIL.value
            same_account_ok = False

        if "identity" in selected_ops:
            statuses["identity"] = id_status
        else:
            statuses["identity"] = id_status

        if (
            rest_id is not None
            and gql_id is not None
            and rest_id.is_verified
            and gql_id.is_verified
            and compare_account_identities(rest_id, gql_id)
            == AccountEquivalence.DIFFERENT
        ):
            same_account_ok = False
            errors["identity_mismatch"] = "rest_and_graphql_account_mismatch"

        if not same_account_ok and any(op != "identity" for op in selected_ops):
            errors["aborted"] = "identity_continuity_not_verified"
            report = build_sanitized_parity_report(
                environment=env,
                site_id=site_id,
                sections=sections,
                timings_ms=timings_ms,
                errors=errors,
                mode="live",
                overall_status=id_status,
                operation_statuses=statuses,
            )
            exit_code = (
                EXIT_EXTERNALLY_BLOCKED
                if id_status == ParityStatus.EXTERNALLY_BLOCKED.value
                else EXIT_PARITY_OR_API_FAIL
            )
            return report, exit_code

        # Buying (Watchlist + Bidding)
        need_watchlist = "watchlist" in selected_ops
        need_bidding = "bidding" in selected_ops
        xml_watched: dict[str, dict[str, Any]] | None = None
        xml_bidding: dict[str, dict[str, Any]] | None = None
        xml_w_trunc = False
        xml_b_trunc = False
        xml_buying_status: str | None = None
        if need_watchlist or need_bidding:
            if not _has_required_scope(granted_scopes, CORE_SCOPE):
                xml_buying_status = ParityStatus.EXTERNALLY_BLOCKED.value
                errors["buying_xml"] = "missing_core_scope"
            else:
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
                    xml_buying_status = _classify_error_status(exc)

        if need_watchlist:
            if not _has_required_scope(granted_scopes, SCOPE_BUY_WATCHLIST_READ):
                statuses["watchlist"] = ParityStatus.EXTERNALLY_BLOCKED.value
                errors["watched_modern"] = "missing_buy_watchlist_read_scope"
            elif xml_watched is None:
                statuses["watchlist"] = xml_buying_status or ParityStatus.FAIL.value
            else:
                try:
                    t0 = time.monotonic()
                    (
                        modern_watched,
                        mod_w_trunc,
                    ) = await client.async_fetch_modern_watchlist()
                    timings_ms["watched_modern"] = (time.monotonic() - t0) * 1000
                    comp = compare_item_collections(
                        "watched",
                        xml_watched,
                        modern_watched,
                        xml_truncated=xml_w_trunc,
                        modern_truncated=mod_w_trunc,
                    )
                    sections["watched"] = comp
                    statuses["watchlist"] = _item_collection_status(comp)
                except EbayError as exc:
                    errors["watched_modern"] = type(exc).__name__
                    statuses["watchlist"] = _classify_error_status(exc)

        if need_bidding:
            if not _has_required_scope(granted_scopes, SCOPE_BUY_AUCTION_READ):
                statuses["bidding"] = ParityStatus.EXTERNALLY_BLOCKED.value
                errors["bidding_modern"] = "missing_buy_auction_read_scope"
            elif xml_bidding is None:
                statuses["bidding"] = xml_buying_status or ParityStatus.FAIL.value
            else:
                try:
                    t0 = time.monotonic()
                    (
                        modern_bidding,
                        mod_b_trunc,
                    ) = await client.async_fetch_modern_bidding()
                    timings_ms["bidding_modern"] = (time.monotonic() - t0) * 1000
                    comp = compare_item_collections(
                        "bidding",
                        xml_bidding,
                        modern_bidding,
                        xml_truncated=xml_b_trunc,
                        modern_truncated=mod_b_trunc,
                    )
                    sections["bidding"] = comp
                    statuses["bidding"] = _item_collection_status(comp)
                except EbayError as exc:
                    errors["bidding_modern"] = type(exc).__name__
                    statuses["bidding"] = _classify_error_status(exc)

        # Selling active listings
        xml_selling: dict[str, dict[str, Any]] | None = None
        xml_s_trunc = False
        if "selling" in selected_ops:
            if not _has_required_scope(granted_scopes, CORE_SCOPE):
                statuses["selling"] = ParityStatus.EXTERNALLY_BLOCKED.value
                errors["selling_xml"] = "missing_core_scope"
            elif not _has_required_scope(granted_scopes, SCOPE_SELL_LISTING_READ):
                statuses["selling"] = ParityStatus.EXTERNALLY_BLOCKED.value
                errors["selling_modern"] = "missing_sell_listing_read_scope"
            else:
                xml_selling_err_status: str | None = None
                try:
                    t0 = time.monotonic()
                    xml_selling, xml_s_trunc = await client._fetch_selling_pages()
                    timings_ms["selling_xml"] = (time.monotonic() - t0) * 1000
                except EbayError as exc:
                    errors["selling_xml"] = type(exc).__name__
                    xml_selling_err_status = _classify_error_status(exc)

                if xml_selling is None:
                    statuses["selling"] = (
                        xml_selling_err_status or ParityStatus.FAIL.value
                    )
                else:
                    try:
                        t0 = time.monotonic()
                        (
                            modern_selling,
                            mod_s_trunc,
                        ) = await client.async_fetch_modern_selling_listings()
                        timings_ms["selling_modern"] = (time.monotonic() - t0) * 1000
                        comp = compare_item_collections(
                            "selling",
                            xml_selling,
                            modern_selling,
                            xml_truncated=xml_s_trunc,
                            modern_truncated=mod_s_trunc,
                        )
                        sections["selling"] = comp
                        statuses["selling"] = _item_collection_status(comp)
                    except EbayError as exc:
                        errors["selling_modern"] = type(exc).__name__
                        statuses["selling"] = _classify_error_status(exc)

        # Sold / Unsold classification & exact counts
        if "sold_unsold" in selected_ops:
            has_order_or_commitment = _has_any_scope(
                granted_scopes,
                SCOPE_SELL_ORDER_READ,
                SCOPE_FULFILLMENT_READONLY,
                SCOPE_SELL_COMMITMENT_READ,
            )
            if not _has_required_scope(granted_scopes, CORE_SCOPE):
                statuses["sold_unsold"] = ParityStatus.EXTERNALLY_BLOCKED.value
                errors["sold_unsold_xml"] = "missing_core_scope"
            elif not (
                _has_required_scope(granted_scopes, SCOPE_SELL_LISTING_READ)
                and has_order_or_commitment
            ):
                statuses["sold_unsold"] = ParityStatus.EXTERNALLY_BLOCKED.value
                errors["sold_unsold_modern"] = "missing_sold_unsold_scopes"
            else:
                xml_cls_data: tuple[dict[str, str], int, int, bool] | None = None
                xml_cls_err: str | None = None
                try:
                    t0 = time.monotonic()
                    xml_cls_data = await client.async_fetch_sold_unsold_classification()
                    timings_ms["sold_unsold_xml"] = (time.monotonic() - t0) * 1000
                except EbayError as exc:
                    errors["sold_unsold_xml"] = type(exc).__name__
                    xml_cls_err = _classify_error_status(exc)

                if xml_cls_data is None:
                    statuses["sold_unsold"] = xml_cls_err or ParityStatus.FAIL.value
                else:
                    try:
                        t0 = time.monotonic()
                        (
                            mod_cls,
                            mod_sold,
                            mod_unsold,
                            mod_cls_trunc,
                        ) = await client.async_fetch_modern_sold_unsold_classification()
                        timings_ms["sold_unsold_modern"] = (
                            time.monotonic() - t0
                        ) * 1000
                        xml_cls, xml_sold, xml_unsold, xml_cls_trunc = xml_cls_data
                        comp = compare_classification(
                            xml_cls,
                            mod_cls,
                            xml_sold_count=xml_sold,
                            modern_sold_count=mod_sold,
                            xml_unsold_count=xml_unsold,
                            modern_unsold_count=mod_unsold,
                            xml_truncated=xml_cls_trunc,
                            modern_truncated=mod_cls_trunc,
                        )
                        sections["sold_unsold"] = comp
                        if comp["xml_truncated"] or comp["modern_truncated"]:
                            statuses["sold_unsold"] = ParityStatus.INCONCLUSIVE.value
                        elif (
                            not comp["sold_count_match"]
                            or not comp["unsold_count_match"]
                            or comp["mismatched_status_count"] > 0
                            or comp["only_in_xml_count"] > 0
                            or comp["only_in_modern_count"] > 0
                            or comp["modern_unknown_count"] > 0
                        ):
                            statuses["sold_unsold"] = ParityStatus.FAIL.value
                        else:
                            statuses["sold_unsold"] = ParityStatus.PASS.value
                    except EbayError as exc:
                        errors["sold_unsold_modern"] = type(exc).__name__
                        statuses["sold_unsold"] = _classify_error_status(exc)

        # Active Best Offers via actual GetBestOffers vs sellerNegotiationHistory
        if "active_offers" in selected_ops:
            if not _has_required_scope(granted_scopes, CORE_SCOPE):
                statuses["active_offers"] = ParityStatus.EXTERNALLY_BLOCKED.value
                errors["offers_xml"] = "missing_core_scope"
            elif not _has_required_scope(granted_scopes, SCOPE_SELL_OFFER_READ):
                statuses["active_offers"] = ParityStatus.EXTERNALLY_BLOCKED.value
                errors["offers_modern"] = "missing_sell_offer_read_scope"
            else:
                xml_offers: dict[str, int] | None = None
                xml_offers_trunc = False
                xml_offers_err: str | None = None
                try:
                    t0 = time.monotonic()
                    xml_offers, xml_offers_trunc = await _fetch_xml_best_offers(client)
                    timings_ms["offers_xml"] = (time.monotonic() - t0) * 1000
                except EbayError as exc:
                    errors["offers_xml"] = type(exc).__name__
                    xml_offers_err = _classify_error_status(exc)

                if xml_offers is None:
                    statuses["active_offers"] = (
                        xml_offers_err or ParityStatus.FAIL.value
                    )
                else:
                    try:
                        t0 = time.monotonic()
                        (
                            modern_offers,
                            mod_offers_trunc,
                        ) = await client.async_fetch_modern_active_offers()
                        timings_ms["offers_modern"] = (time.monotonic() - t0) * 1000
                        comp = compare_offer_counts(
                            xml_offers,
                            modern_offers,
                            xml_truncated=xml_offers_trunc,
                            modern_truncated=mod_offers_trunc,
                        )
                        sections["active_offers"] = comp
                        if comp["xml_truncated"] or comp["modern_truncated"]:
                            statuses["active_offers"] = ParityStatus.INCONCLUSIVE.value
                        elif comp["mismatched_offer_counts"] > 0:
                            statuses["active_offers"] = ParityStatus.FAIL.value
                        else:
                            statuses["active_offers"] = ParityStatus.PASS.value
                    except EbayError as exc:
                        errors["offers_modern"] = type(exc).__name__
                        statuses["active_offers"] = _classify_error_status(exc)

        # Views: GetSellerList lifetime views vs optional 30d Analytics (never equivalent)
        if "views" in selected_ops:
            if not _has_required_scope(granted_scopes, CORE_SCOPE):
                statuses["views"] = ParityStatus.EXTERNALLY_BLOCKED.value
                errors["views_xml"] = "missing_core_scope"
            else:
                xml_views: dict[str, int] | None = None
                xml_views_trunc = False
                try:
                    t0 = time.monotonic()
                    xml_views, xml_views_trunc = await client._fetch_seller_list_views()
                    timings_ms["views_xml"] = (time.monotonic() - t0) * 1000
                except EbayError as exc:
                    errors["views_xml"] = type(exc).__name__
                    statuses["views"] = _classify_error_status(exc)

                if xml_views is not None:
                    analytics_views: dict[str, int] = {}
                    analytics_partial = False
                    if _has_required_scope(granted_scopes, SCOPE_ANALYTICS_READONLY):
                        try:
                            t0 = time.monotonic()
                            (
                                analytics_views,
                                analytics_partial,
                            ) = await client.async_fetch_analytics_views(
                                list(xml_views)
                            )
                            timings_ms["views_analytics_30d"] = (
                                time.monotonic() - t0
                            ) * 1000
                        except EbayError as exc:
                            errors["views_analytics_30d"] = type(exc).__name__
                            analytics_partial = True
                    sections["views"] = compare_views_semantics(
                        xml_views,
                        analytics_views,
                        xml_truncated=xml_views_trunc,
                        analytics_partial=analytics_partial,
                    )
                    statuses["views"] = ParityStatus.UNSUPPORTED.value

    selected_statuses = [statuses[op] for op in selected_ops]
    if any(s == ParityStatus.FAIL.value for s in selected_statuses):
        overall = ParityStatus.FAIL.value
        exit_code = EXIT_PARITY_OR_API_FAIL
    elif any(s == ParityStatus.INCONCLUSIVE.value for s in selected_statuses):
        overall = ParityStatus.INCONCLUSIVE.value
        exit_code = EXIT_PARITY_OR_API_FAIL
    elif any(s == ParityStatus.NOT_TESTED.value for s in selected_statuses):
        overall = ParityStatus.NOT_TESTED.value
        exit_code = EXIT_PARITY_OR_API_FAIL
    elif any(s == ParityStatus.EXTERNALLY_BLOCKED.value for s in selected_statuses):
        overall = ParityStatus.EXTERNALLY_BLOCKED.value
        exit_code = EXIT_EXTERNALLY_BLOCKED
    elif selected_ops == ["views"] or (
        len(selected_ops) == 1
        and selected_statuses[0] == ParityStatus.UNSUPPORTED.value
    ):
        overall = ParityStatus.UNSUPPORTED.value
        exit_code = EXIT_PARITY_OR_API_FAIL
    elif any(s == ParityStatus.UNSUPPORTED.value for s in selected_statuses):
        overall = ParityStatus.UNSUPPORTED.value
        exit_code = EXIT_PASS
    else:
        overall = ParityStatus.PASS.value
        exit_code = EXIT_PASS

    report = build_sanitized_parity_report(
        environment=env,
        site_id=site_id,
        sections=sections,
        timings_ms=timings_ms,
        errors=errors,
        mode="live",
        overall_status=overall,
        operation_statuses={op: statuses[op] for op in selected_ops},
    )
    return report, exit_code


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for opt-in read-only parity validation."""
    parser = argparse.ArgumentParser(
        description="Read-only eBay XML vs Modern API parity validation tool."
    )
    parser.add_argument("--environment", default="sandbox")
    parser.add_argument("--site-id", default="0")
    parser.add_argument(
        "--operations",
        default="all",
        help=(
            "Comma-separated subset of operations to verify "
            f"({', '.join(ALL_OPERATIONS)}, or all)."
        ),
    )
    parser.add_argument(
        "--allow-production",
        action="store_true",
        help="Explicit opt-in required for live production execution.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate configuration without making network calls.",
    )
    args = parser.parse_args(argv)
    try:
        config = _validate_runtime_config(args, dry_run=args.dry_run)
    except ParityConfigError as exc:
        print(
            json.dumps(
                {
                    "status": ParityStatus.NOT_TESTED.value,
                    "error_category": "configuration_error",
                    "error": str(exc),
                },
                indent=2,
            ),
            file=sys.stderr,
        )
        return EXIT_CONFIG_ERROR

    if args.dry_run:
        has_token = bool(config["access_token"] or config["refresh_token"])
        report = build_sanitized_parity_report(
            environment=config["environment"],
            site_id=config["site_id"],
            sections={
                "dry_run": {
                    "credentials_configured": has_token,
                    "scopes_configured": config["scopes_configured"],
                    "selected_operations": config["operations"],
                    "allow_production": config["allow_production"],
                }
            },
            timings_ms={},
            errors={},
            mode="dry_run",
            overall_status=ParityStatus.NOT_TESTED.value,
            operation_statuses={
                op: ParityStatus.NOT_TESTED.value for op in config["operations"]
            },
        )
        print(json.dumps(report, indent=2))
        return EXIT_PASS

    report, exit_code = asyncio.run(_run_live_parity(config))
    print(json.dumps(report, indent=2))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
