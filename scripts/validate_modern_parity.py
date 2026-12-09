#!/usr/bin/env python3
"""Opt-in, read-only parity validation tool for Trading XML vs Modern eBay APIs.

Compares normalized snapshots in memory and prints ONLY sanitized aggregate
coverage, mismatch counts, completeness flags, parity statuses, retirement
readiness assessments, and timings. Never saves or emits raw tokens,
credentials, client IDs, account identifiers, listing IDs, titles, usernames,
or raw API response bodies.
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timedelta, UTC
from enum import StrEnum
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any
from urllib.parse import urlparse

import aiohttp

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from custom_components.ebay.account_identity import (  # noqa: E402
    AccountEquivalence,
    AccountIdentity,
    AccountIdentityProvenance,
    IdentityFailureReason,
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
    EbayParseError,
    EbayPartialFailure,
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
from custom_components.ebay.parsers.modern_items import (  # noqa: E402
    rest_item_id_for_listing,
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

KNOWN_WAIVERS: dict[str, str] = {
    "seller_watchers": (
        "Approve retirement of GetMyeBaySelling WatchCount "
        "(ListingV2 schema does not expose watchCount)."
    ),
    "seller_questions": (
        "Approve deprecation of GetMyeBaySelling total QuestionCount "
        "(ListingV2 unansweredQuestions.count is semantically distinct and omitted when 0)."
    ),
    "lifetime_views": (
        "Approve retirement of GetSellerList lifetime HitCount "
        "(30-day Sell Analytics traffic_report is semantically distinct)."
    ),
    "buyer_metadata_without_browse": (
        "Approve titleless/imageless buyer watchlist and bidding listings "
        "when REST Browse enrichment is disabled or unavailable."
    ),
}

_COLLECTION_FIELD_SPECS: dict[str, dict[str, tuple[str, ...]]] = {
    "watched": {
        "required": (
            "title",
            "listing_type",
            "current_price",
            "currency",
            "end_time",
            "url",
        ),
        "optional": ("bid_count", "image"),
        "unsupported": (),
    },
    "bidding": {
        "required": (
            "title",
            "current_price",
            "currency",
            "max_bid",
            "winning",
            "end_time",
            "url",
        ),
        "optional": ("bid_count", "image"),
        "unsupported": (),
    },
    "selling": {
        "required": (
            "title",
            "listing_type",
            "current_price",
            "currency",
            "end_time",
            "quantity",
            "quantity_available",
            "quantity_sold",
            "url",
        ),
        "optional": ("bid_count", "image"),
        "unsupported": ("watchers", "questions"),
    },
}

_UNSUPPORTED_FIELD_WAIVERS: dict[tuple[str, str], str] = {
    ("selling", "watchers"): "seller_watchers",
    ("selling", "questions"): "seller_questions",
    ("views", "lifetime_views"): "lifetime_views",
}

_OPTIONAL_WAIVER_OVERRIDES: dict[str, set[tuple[str, str]]] = {
    "buyer_metadata_without_browse": {
        ("watched", "title"),
        ("bidding", "title"),
    },
}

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


def _parse_waivers(cli_waivers: list[str] | None, env_waivers: str | None) -> set[str]:
    tokens: list[str] = []
    for item in cli_waivers or []:
        tokens.extend(item.split(","))
    if env_waivers:
        tokens.extend(env_waivers.split(","))
    approved: set[str] = set()
    for token in tokens:
        waiver = token.strip().lower()
        if not waiver:
            continue
        if waiver not in KNOWN_WAIVERS:
            raise ParityConfigError(
                f"Unknown waiver {waiver!r}; choose from {', '.join(sorted(KNOWN_WAIVERS))}"
            )
        approved.add(waiver)
    return approved


def _parse_expiry_timestamp(raw: str | None) -> datetime | None:
    if not raw or not raw.strip():
        return None
    text = raw.strip()
    try:
        epoch = float(text)
        return datetime.fromtimestamp(epoch, tz=UTC)
    except ValueError:
        pass
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)
    except ValueError as exc:
        raise ParityConfigError(
            "Invalid EBAY_ACCESS_TOKEN_EXPIRES_AT format (use ISO-8601 or epoch seconds)"
        ) from exc


def _load_env_file(path: str | Path | None) -> dict[str, str]:
    """Parse a dotenv file into a dict without mutating os.environ."""
    if not path:
        return {}
    file_path = Path(path)
    if not file_path.is_file():
        raise ParityConfigError(f"Env file not found: {file_path}")
    values: dict[str, str] = {}
    for raw_line in file_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
            val = val[1:-1]
        if key:
            values[key] = val
    return values


def _validate_runtime_config(
    args: argparse.Namespace, *, dry_run: bool
) -> dict[str, Any]:
    file_env = _load_env_file(getattr(args, "env_file", None))

    def _env_get(*keys: str) -> str:
        for key in keys:
            val = os.environ.get(key)
            if val is not None and val.strip():
                return val.strip()
        for key in keys:
            val = file_env.get(key)
            if val is not None and val.strip():
                return val.strip()
        return ""

    env = (_env_get("EBAY_ENVIRONMENT", "EBAY_ENV") or args.environment).strip().lower()
    if env not in ENVIRONMENTS:
        raise ParityConfigError(
            f"Unsupported environment {env!r}; must be 'production' or 'sandbox'"
        )
    site_id = (_env_get("EBAY_SITE_ID") or args.site_id).strip()
    if not is_known_site_id(site_id) or marketplace_id_for_site(site_id) is None:
        raise ParityConfigError(f"Unsupported site_id {site_id!r}")

    operations = _parse_operations(getattr(args, "operations", "all"))
    approved_waivers = _parse_waivers(
        getattr(args, "approve_waiver", None),
        _env_get("EBAY_APPROVED_WAIVERS") or None,
    )

    allow_prod = bool(getattr(args, "allow_production", False)) or (
        _env_get("EBAY_ALLOW_PRODUCTION").lower() in {"1", "true", "yes"}
    )
    if not dry_run and env == "production" and not allow_prod:
        raise ParityConfigError(
            "Production live parity execution requires explicit --allow-production "
            "or EBAY_ALLOW_PRODUCTION=1"
        )

    access_token = _env_get("EBAY_ACCESS_TOKEN")
    refresh_token = _env_get("EBAY_REFRESH_TOKEN") or None
    client_id = _env_get("EBAY_CLIENT_ID", "EBAY_APP_ID")
    client_secret = _env_get("EBAY_CLIENT_SECRET", "EBAY_CERT_ID")
    runame = _env_get("EBAY_RUNAME")
    scopes_raw = _env_get("EBAY_SCOPES")
    expires_at = _parse_expiry_timestamp(
        _env_get("EBAY_ACCESS_TOKEN_EXPIRES_AT") or None
    )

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
        if expires_at is not None and expires_at <= datetime.now(UTC):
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
        "approved_waivers": sorted(approved_waivers),
        "no_browse": bool(getattr(args, "no_browse", False)),
        "probe_apis": bool(getattr(args, "probe_apis", False)),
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


_EBAY_HOST_RE = re.compile(
    r"^(?:[a-z0-9-]+\.)*ebay\.(?:com|co\.uk|de|fr|it|es|ca|com\.au|at|be|ch|ie|nl|pl|com\.hk|com\.my|ph|com\.sg)$"
)
_EBAY_ITM_PATH_RE = re.compile(r"^/itm/(?:[^/]+/)?(\d+)/?$")
_EBAY_EPS_HASH_RE = re.compile(r"/(?:images/g|z)/([^/]+)/")


def _canonical_ebay_item_url(raw: str) -> tuple[str, str, str] | None:
    """Return ``(scheme, host, item_id)`` for canonical eBay ``/itm/`` URLs."""
    parsed = urlparse(raw.strip())
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if scheme not in {"http", "https"} or not _EBAY_HOST_RE.fullmatch(host):
        return None
    match = _EBAY_ITM_PATH_RE.fullmatch(parsed.path)
    if match is None:
        return None
    return scheme, host, match.group(1)


def _canonical_ebay_image_asset(raw: str) -> tuple[str, str] | None:
    """Return ``(host, eps_hash)`` for eBay EPS ``i.ebayimg.com`` image URLs."""
    parsed = urlparse(raw.strip())
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if scheme != "https" or host != "i.ebayimg.com":
        return None
    match = _EBAY_EPS_HASH_RE.search(parsed.path)
    if match is None:
        return None
    return host, match.group(1)


def _values_match(left: Any, right: Any, *, field: str | None = None) -> bool:
    """Compare normalized scalar/datetime values with canonical URL/image and float tolerance."""
    if field == "url" and isinstance(left, str) and isinstance(right, str):
        if left == right:
            return True
        canon_left = _canonical_ebay_item_url(left)
        canon_right = _canonical_ebay_item_url(right)
        if canon_left is not None and canon_right is not None:
            return canon_left == canon_right
        return False
    if field == "image" and isinstance(left, str) and isinstance(right, str):
        if left == right:
            return True
        img_left = _canonical_ebay_image_asset(left)
        img_right = _canonical_ebay_image_asset(right)
        if img_left is not None and img_right is not None:
            return img_left == img_right
        return False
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
    approved_waivers: set[str]
    | frozenset[str]
    | tuple[str, ...]
    | list[str]
    | None = None,
    unsupported_fields: tuple[str, ...] | list[str] | set[str] | None = None,
) -> dict[str, Any]:
    """Compare normalized XML and modern item collections with strict field coverage.

    Never treats fields absent from both providers as positive parity evidence,
    distinguishes required/optional/unsupported fields, and tracks unmet
    retirement-gate requirements separately from API connectivity.
    """
    xml_ids = set(xml_items)
    modern_ids = set(modern_items)
    shared_ids = xml_ids & modern_ids
    waiver_set = set(approved_waivers or ())

    spec = _COLLECTION_FIELD_SPECS.get(
        kind,
        {
            "required": ("title", "current_price", "currency", "end_time"),
            "optional": (),
            "unsupported": (),
        },
    )
    extra_unsupported = set(unsupported_fields or ())
    base_required = list(spec["required"])
    base_optional = list(spec["optional"])
    base_unsupported = list(
        dict.fromkeys([*spec["unsupported"], *sorted(extra_unsupported)])
    )

    waived_optional_fields: set[str] = set()
    for waiver_id in waiver_set:
        for w_kind, w_field in _OPTIONAL_WAIVER_OVERRIDES.get(waiver_id, set()):
            if w_kind == kind:
                waived_optional_fields.add(w_field)

    required_fields: list[str] = []
    optional_fields: list[str] = []
    unsupported_only_fields: list[str] = list(base_unsupported)

    for field in base_required:
        if field in extra_unsupported:
            continue
        if field in waived_optional_fields:
            optional_fields.append(field)
        else:
            required_fields.append(field)
    for field in base_optional:
        if field not in extra_unsupported and field not in optional_fields:
            optional_fields.append(field)

    all_fields = list(
        dict.fromkeys([*required_fields, *optional_fields, *unsupported_only_fields])
    )
    field_stats: dict[str, dict[str, Any]] = {}

    req_verified: list[str] = []
    req_absent: list[str] = []
    req_failed: list[str] = []
    opt_verified: list[str] = []
    opt_absent: list[str] = []
    opt_mismatched: list[str] = []
    opt_modern_missing: list[str] = []
    opt_xml_missing: list[str] = []
    unmet: list[str] = []
    approved_limitations: list[str] = []

    if xml_truncated or modern_truncated:
        unmet.append("truncated_response")

    representative_data_available = len(shared_ids) > 0
    if len(xml_ids) == 0 and len(modern_ids) == 0:
        unmet.append("insufficient_representative_data")
    elif not representative_data_available:
        unmet.append("no_overlapping_records")

    only_xml = len(xml_ids - modern_ids)
    only_modern = len(modern_ids - xml_ids)
    if only_xml > 0 or only_modern > 0:
        unmet.append("item_set_mismatch")

    for field in all_fields:
        matched = 0
        both_absent = 0
        mismatched = 0
        modern_missing = 0
        xml_missing = 0
        for item_id in shared_ids:
            left = xml_items[item_id].get(field)
            right = modern_items[item_id].get(field)
            if left is None and right is None:
                both_absent += 1
            elif left is not None and right is None:
                modern_missing += 1
            elif left is None and right is not None:
                xml_missing += 1
            elif _values_match(left, right, field=field):
                matched += 1
            else:
                mismatched += 1

        if field in unsupported_only_fields:
            tier = "unsupported"
        elif field in required_fields:
            tier = "required"
        else:
            tier = "optional"

        field_stats[field] = {
            "tier": tier,
            "matched": matched,
            "both_absent": both_absent,
            "mismatched": mismatched,
            "modern_missing": modern_missing,
            "xml_missing": xml_missing,
            "compared_non_null": matched + mismatched,
        }

        if tier == "required":
            if mismatched > 0 or modern_missing > 0 or xml_missing > 0:
                req_failed.append(field)
                unmet.append(f"required_field_parity_failed:{field}")
            elif matched > 0:
                req_verified.append(field)
            else:
                req_absent.append(field)
                unmet.append(f"unverified_required_field:{field}")
        elif tier == "optional":
            if mismatched > 0:
                opt_mismatched.append(field)
                unmet.append(f"optional_field_mismatch:{field}")
            if modern_missing > 0:
                opt_modern_missing.append(field)
                if field in waived_optional_fields:
                    approved_limitations.append(f"{kind}.{field}")
            if xml_missing > 0:
                opt_xml_missing.append(field)
            if matched > 0 and mismatched == 0:
                opt_verified.append(field)
            elif (
                matched == 0
                and mismatched == 0
                and modern_missing == 0
                and xml_missing == 0
            ):
                opt_absent.append(field)
        else:
            waiver_id = _UNSUPPORTED_FIELD_WAIVERS.get((kind, field))
            if field in spec["required"] and field in extra_unsupported:
                # Explicitly unsupported required field must fail unless waived
                req_failed.append(field)
                if waiver_id and waiver_id in waiver_set:
                    approved_limitations.append(f"{kind}.{field}")
                else:
                    unmet.append(f"unsupported_required_field:{field}")
            elif waiver_id and waiver_id in waiver_set:
                approved_limitations.append(f"{kind}.{field}")
            elif waiver_id:
                unmet.append(f"waiver_required:{waiver_id}")
            else:
                unmet.append(f"unsupported_field:{field}")

    for field in waived_optional_fields:
        if f"{kind}.{field}" not in approved_limitations:
            approved_limitations.append(f"{kind}.{field}")

    required_field_parity_verified = (
        representative_data_available
        and not (xml_truncated or modern_truncated)
        and only_xml == 0
        and only_modern == 0
        and not req_failed
        and not req_absent
        and not opt_mismatched
    )

    return {
        "kind": kind,
        "xml_count": len(xml_ids),
        "modern_count": len(modern_ids),
        "overlap_count": len(shared_ids),
        "compared_records": len(shared_ids),
        "only_in_xml_count": only_xml,
        "only_in_modern_count": only_modern,
        "xml_truncated": bool(xml_truncated),
        "modern_truncated": bool(modern_truncated),
        "representative_data_available": representative_data_available,
        "required_field_parity_verified": required_field_parity_verified,
        "field_coverage": {
            "required": {
                "verified_fields": req_verified,
                "unverified_absent_fields": req_absent,
                "failed_fields": req_failed,
            },
            "optional": {
                "verified_fields": opt_verified,
                "unverified_absent_fields": opt_absent,
                "mismatched_fields": opt_mismatched,
                "modern_missing_fields": opt_modern_missing,
                "xml_missing_fields": opt_xml_missing,
            },
            "unsupported": list(unsupported_only_fields),
        },
        "unsupported_fields": list(unsupported_only_fields),
        "approved_waivers": sorted(waiver_set),
        "approved_feature_limitations": sorted(dict.fromkeys(approved_limitations)),
        "unmet_retirement_requirements": unmet,
        "xml_retirement_ready": len(unmet) == 0,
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
    total_records = (
        len(xml_classification)
        + len(modern_classification)
        + resolved_xml_sold
        + resolved_xml_unsold
        + resolved_mod_sold
        + resolved_mod_unsold
    )
    representative_data_available = total_records > 0
    return {
        "xml_total": len(xml_classification),
        "modern_total": len(modern_classification),
        "compared_records": len(shared_ids),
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
        "representative_data_available": representative_data_available,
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
    xml_with_offers = sum(1 for count in normalized_xml.values() if count > 0)
    modern_with_offers = sum(1 for count in modern_offer_counts.values() if count > 0)
    return {
        "compared_listings": matched + mismatched,
        "compared_records": matched + mismatched,
        "matched_offer_counts": matched,
        "mismatched_offer_counts": mismatched,
        "xml_listings_with_offers": xml_with_offers,
        "modern_listings_with_offers": modern_with_offers,
        "representative_data_available": (xml_with_offers + modern_with_offers) > 0,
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
        "compared_records": both,
        "exact_equal_count": equal,
        "lifetime_exceeded_30d_count": lifetime_higher,
        "xml_truncated": bool(xml_truncated),
        "analytics_partial": bool(analytics_partial),
        "representative_data_available": len(normalized_xml) > 0,
        "modern_lifetime_views_available": False,
        "semantic_parity": False,
        "unsupported_fields": ["lifetime_views"],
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


def _operation_assessment(
    *,
    status: str,
    api_access_verified: bool,
    schema_compatibility_verified: bool,
    representative_data_available: bool,
    required_field_parity_verified: bool,
    compared_records: int,
    field_coverage: dict[str, Any] | None = None,
    unsupported_fields: list[str] | None = None,
    approved_waivers: list[str] | None = None,
    approved_feature_limitations: list[str] | None = None,
    unmet_retirement_requirements: list[str] | None = None,
    externally_blocked: bool = False,
) -> dict[str, Any]:
    unmet = list(dict.fromkeys(unmet_retirement_requirements or ()))
    ready = (
        status == ParityStatus.PASS.value
        and api_access_verified
        and schema_compatibility_verified
        and representative_data_available
        and required_field_parity_verified
        and not externally_blocked
        and not unmet
    )
    return {
        "status": status,
        "api_access_verified": api_access_verified,
        "schema_compatibility_verified": schema_compatibility_verified,
        "representative_data_available": representative_data_available,
        "required_field_parity_verified": required_field_parity_verified,
        "compared_records": compared_records,
        "field_coverage": field_coverage
        or {
            "required": {
                "verified_fields": [],
                "unverified_absent_fields": [],
                "failed_fields": [],
            },
            "optional": {
                "verified_fields": [],
                "unverified_absent_fields": [],
                "mismatched_fields": [],
                "modern_missing_fields": [],
                "xml_missing_fields": [],
            },
            "unsupported": list(unsupported_fields or ()),
        },
        "unsupported_fields": list(unsupported_fields or ()),
        "approved_waivers": sorted(dict.fromkeys(approved_waivers or ())),
        "approved_feature_limitations": sorted(
            dict.fromkeys(approved_feature_limitations or ())
        ),
        "unmet_retirement_requirements": unmet,
        "xml_retirement_ready": ready,
        "externally_blocked": externally_blocked,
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
    operation_assessments: dict[str, dict[str, Any]] | None = None,
    approved_waivers: list[str] | None = None,
    individual_api_access: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Assemble a strict privacy-safe aggregate parity report."""
    is_live = mode == "live"
    report: dict[str, Any] = {
        "generated_at": datetime.now(UTC).isoformat(),
        "mode": mode,
        "live_verification_performed": is_live,
        "environment": environment,
        "site_id": site_id,
        "approved_waivers": sorted(dict.fromkeys(approved_waivers or ())),
        "sections": sections,
        "timings_ms": {k: round(v, 1) for k, v in timings_ms.items()},
        "errors": dict(errors),
    }
    if individual_api_access is not None:
        report["individual_api_access"] = dict(individual_api_access)
    if overall_status is not None:
        report["overall_status"] = overall_status
    if operation_statuses is not None:
        report["operation_statuses"] = dict(operation_statuses)
    if operation_assessments is not None:
        report["operation_assessments"] = dict(operation_assessments)
        selected_vals = list(operation_assessments.values())
        report["retirement_readiness"] = {
            "api_access_verified": is_live
            and bool(selected_vals)
            and all(v["api_access_verified"] for v in selected_vals),
            "schema_compatibility_verified": is_live
            and bool(selected_vals)
            and all(v["schema_compatibility_verified"] for v in selected_vals),
            "representative_data_available": is_live
            and bool(selected_vals)
            and all(v["representative_data_available"] for v in selected_vals),
            "required_field_parity_verified": is_live
            and bool(selected_vals)
            and all(v["required_field_parity_verified"] for v in selected_vals),
            "approved_feature_limitations": sorted(
                {
                    lim
                    for v in selected_vals
                    for lim in v.get("approved_feature_limitations") or ()
                }
            ),
            "xml_retirement_ready": is_live
            and bool(selected_vals)
            and all(v["xml_retirement_ready"] for v in selected_vals),
            "externally_blocked": any(v["externally_blocked"] for v in selected_vals),
            "ready_operations": sorted(
                op
                for op, v in operation_assessments.items()
                if v["xml_retirement_ready"]
            ),
            "blocked_operations": sorted(
                op
                for op, v in operation_assessments.items()
                if not v["xml_retirement_ready"]
            ),
        }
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
    field_cov = comparison.get("field_coverage") or {}
    req_cov = field_cov.get("required") or {}
    opt_cov = field_cov.get("optional") or {}
    if req_cov.get("failed_fields") or opt_cov.get("mismatched_fields"):
        return ParityStatus.FAIL.value
    # Fallback for direct/synthetic dicts that only include field_stats
    for stats in (comparison.get("field_stats") or {}).values():
        if stats.get("mismatched", 0) > 0:
            return ParityStatus.FAIL.value
        if stats.get("tier") == "required" and (
            stats.get("modern_missing", 0) > 0 or stats.get("xml_missing", 0) > 0
        ):
            return ParityStatus.FAIL.value
    if not comparison.get("representative_data_available", False):
        return ParityStatus.INCONCLUSIVE.value
    if req_cov.get("unverified_absent_fields"):
        return ParityStatus.INCONCLUSIVE.value
    unmet = comparison.get("unmet_retirement_requirements") or []
    if any(
        item.startswith("waiver_required:") or item.startswith("unsupported_field:")
        for item in unmet
    ):
        return ParityStatus.UNSUPPORTED.value
    if any(item.startswith("unsupported_required_field:") for item in unmet):
        return ParityStatus.FAIL.value
    return ParityStatus.PASS.value


def _assessment_from_item_comparison(
    comparison: dict[str, Any], status: str
) -> dict[str, Any]:
    return _operation_assessment(
        status=status,
        api_access_verified=True,
        schema_compatibility_verified=True,
        representative_data_available=bool(
            comparison.get("representative_data_available", False)
        ),
        required_field_parity_verified=bool(
            comparison.get("required_field_parity_verified", False)
        ),
        compared_records=int(comparison.get("compared_records", 0)),
        field_coverage=comparison.get("field_coverage"),
        unsupported_fields=comparison.get("unsupported_fields"),
        approved_waivers=comparison.get("approved_waivers"),
        approved_feature_limitations=comparison.get("approved_feature_limitations"),
        unmet_retirement_requirements=comparison.get("unmet_retirement_requirements"),
        externally_blocked=(status == ParityStatus.EXTERNALLY_BLOCKED.value),
    )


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


async def _run_individual_api_probes(
    client: EbayApiClient,
    session: aiohttp.ClientSession,
    *,
    environment: str,
    site_id: str,
    access_token: str,
    client_id: str,
    granted_scopes: set[str] | None,
    rest_identity: AccountIdentity | None = None,
    discovered_selling_ids: list[str] | None = None,
    discovered_watched_ids: list[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Verify individual modern GraphQL & REST API access without leaking PII."""
    probes: dict[str, dict[str, Any]] = {}

    def _entry(
        *,
        required_scope: str,
        status: str,
        connectivity_ok: bool,
        entitled: bool,
        representative_data_available: bool,
        record_count: int | None,
        timing_ms: float = 0.0,
        error_class: str | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        record: dict[str, Any] = {
            "status": status,
            "required_scope": required_scope,
            "scope_granted": _has_required_scope(granted_scopes, required_scope),
            "connectivity_ok": connectivity_ok,
            "entitled": entitled,
            "representative_data_available": representative_data_available,
            "record_count": record_count,
            "timing_ms": round(timing_ms, 1),
            "error_class": error_class,
        }
        if note:
            record["note"] = note
        return record

    def _probe_exc_status(exc: Exception) -> tuple[str, bool, bool]:
        if isinstance(exc, EbayGraphQLPermissionError):
            return ParityStatus.EXTERNALLY_BLOCKED.value, True, False
        if isinstance(exc, EbayAuthError):
            return ParityStatus.EXTERNALLY_BLOCKED.value, True, False
        if isinstance(exc, EbayPartialFailure):
            http_status = exc.failure.http_status if exc.failure else None
            if http_status in (401, 403):
                return ParityStatus.EXTERNALLY_BLOCKED.value, True, False
            return ParityStatus.FAIL.value, False, False
        if isinstance(exc, EbayApiError) and exc.status in (401, 403):
            return ParityStatus.EXTERNALLY_BLOCKED.value, True, False
        return ParityStatus.FAIL.value, False, False

    selling_ids: list[str] = list(discovered_selling_ids or ())

    # 1. GraphQL Seller Listing Search
    if not _has_required_scope(granted_scopes, SCOPE_SELL_LISTING_READ):
        probes["graphql_seller_listing_search"] = _entry(
            required_scope=SCOPE_SELL_LISTING_READ,
            status=ParityStatus.EXTERNALLY_BLOCKED.value,
            connectivity_ok=False,
            entitled=False,
            representative_data_available=False,
            record_count=None,
            error_class="missing_scope",
        )
    else:
        t0 = time.monotonic()
        try:
            modern_selling, _ = await client.async_fetch_modern_selling_listings()
            elapsed = (time.monotonic() - t0) * 1000
            if not selling_ids:
                selling_ids = sorted(modern_selling)
            count = len(modern_selling)
            probes["graphql_seller_listing_search"] = _entry(
                required_scope=SCOPE_SELL_LISTING_READ,
                status=(
                    ParityStatus.PASS.value
                    if count > 0
                    else ParityStatus.INCONCLUSIVE.value
                ),
                connectivity_ok=True,
                entitled=True,
                representative_data_available=count > 0,
                record_count=count,
                timing_ms=elapsed,
            )
        except (EbayError, aiohttp.ClientError, TimeoutError) as exc:
            elapsed = (time.monotonic() - t0) * 1000
            st, conn, ent = _probe_exc_status(exc)
            probes["graphql_seller_listing_search"] = _entry(
                required_scope=SCOPE_SELL_LISTING_READ,
                status=st,
                connectivity_ok=conn,
                entitled=ent,
                representative_data_available=False,
                record_count=None,
                timing_ms=elapsed,
                error_class=type(exc).__name__,
            )

    # 2. GraphQL Seller Listing Details (sellerListings)
    if not _has_required_scope(granted_scopes, SCOPE_SELL_LISTING_READ):
        probes["graphql_seller_listing_details"] = _entry(
            required_scope=SCOPE_SELL_LISTING_READ,
            status=ParityStatus.EXTERNALLY_BLOCKED.value,
            connectivity_ok=False,
            entitled=False,
            representative_data_available=False,
            record_count=None,
            error_class="missing_scope",
        )
    elif not selling_ids:
        probes["graphql_seller_listing_details"] = _entry(
            required_scope=SCOPE_SELL_LISTING_READ,
            status=ParityStatus.INCONCLUSIVE.value,
            connectivity_ok=True,
            entitled=True,
            representative_data_available=False,
            record_count=0,
            note="no_active_selling_listing_id_for_detail_probe",
        )
    else:
        t0 = time.monotonic()
        try:
            detail = await client.async_fetch_modern_listing(selling_ids[0])
            elapsed = (time.monotonic() - t0) * 1000
            has_detail = isinstance(detail, dict) and bool(detail.get("listingId"))
            probes["graphql_seller_listing_details"] = _entry(
                required_scope=SCOPE_SELL_LISTING_READ,
                status=(
                    ParityStatus.PASS.value
                    if has_detail
                    else ParityStatus.INCONCLUSIVE.value
                ),
                connectivity_ok=True,
                entitled=True,
                representative_data_available=has_detail,
                record_count=1 if has_detail else 0,
                timing_ms=elapsed,
            )
        except (EbayError, aiohttp.ClientError, TimeoutError) as exc:
            elapsed = (time.monotonic() - t0) * 1000
            st, conn, ent = _probe_exc_status(exc)
            probes["graphql_seller_listing_details"] = _entry(
                required_scope=SCOPE_SELL_LISTING_READ,
                status=st,
                connectivity_ok=conn,
                entitled=ent,
                representative_data_available=False,
                record_count=None,
                timing_ms=elapsed,
                error_class=type(exc).__name__,
            )

    # 3. GraphQL Seller Orders
    if not _has_required_scope(granted_scopes, SCOPE_SELL_ORDER_READ):
        probes["graphql_seller_orders"] = _entry(
            required_scope=SCOPE_SELL_ORDER_READ,
            status=ParityStatus.EXTERNALLY_BLOCKED.value,
            connectivity_ok=False,
            entitled=False,
            representative_data_available=False,
            record_count=None,
            error_class="missing_scope",
        )
    else:
        t0 = time.monotonic()
        try:
            orders, _ = await client.async_fetch_modern_seller_orders()
            elapsed = (time.monotonic() - t0) * 1000
            count = len(orders)
            probes["graphql_seller_orders"] = _entry(
                required_scope=SCOPE_SELL_ORDER_READ,
                status=(
                    ParityStatus.PASS.value
                    if count > 0
                    else ParityStatus.INCONCLUSIVE.value
                ),
                connectivity_ok=True,
                entitled=True,
                representative_data_available=count > 0,
                record_count=count,
                timing_ms=elapsed,
            )
        except (EbayError, aiohttp.ClientError, TimeoutError) as exc:
            elapsed = (time.monotonic() - t0) * 1000
            st, conn, ent = _probe_exc_status(exc)
            probes["graphql_seller_orders"] = _entry(
                required_scope=SCOPE_SELL_ORDER_READ,
                status=st,
                connectivity_ok=conn,
                entitled=ent,
                representative_data_available=False,
                record_count=None,
                timing_ms=elapsed,
                error_class=type(exc).__name__,
            )

    # 4. GraphQL Seller Commitments
    if not _has_required_scope(granted_scopes, SCOPE_SELL_COMMITMENT_READ):
        probes["graphql_seller_commitments"] = _entry(
            required_scope=SCOPE_SELL_COMMITMENT_READ,
            status=ParityStatus.EXTERNALLY_BLOCKED.value,
            connectivity_ok=False,
            entitled=False,
            representative_data_available=False,
            record_count=None,
            error_class="missing_scope",
        )
    else:
        t0 = time.monotonic()
        try:
            commitments, _ = await client.async_fetch_modern_seller_commitments()
            elapsed = (time.monotonic() - t0) * 1000
            count = len(commitments)
            probes["graphql_seller_commitments"] = _entry(
                required_scope=SCOPE_SELL_COMMITMENT_READ,
                status=(
                    ParityStatus.PASS.value
                    if count > 0
                    else ParityStatus.INCONCLUSIVE.value
                ),
                connectivity_ok=True,
                entitled=True,
                representative_data_available=count > 0,
                record_count=count,
                timing_ms=elapsed,
            )
        except (EbayError, aiohttp.ClientError, TimeoutError) as exc:
            elapsed = (time.monotonic() - t0) * 1000
            st, conn, ent = _probe_exc_status(exc)
            probes["graphql_seller_commitments"] = _entry(
                required_scope=SCOPE_SELL_COMMITMENT_READ,
                status=st,
                connectivity_ok=conn,
                entitled=ent,
                representative_data_available=False,
                record_count=None,
                timing_ms=elapsed,
                error_class=type(exc).__name__,
            )

    # 5. GraphQL Seller Negotiations (Best Offers)
    if not _has_required_scope(granted_scopes, SCOPE_SELL_OFFER_READ):
        probes["graphql_seller_negotiations"] = _entry(
            required_scope=SCOPE_SELL_OFFER_READ,
            status=ParityStatus.EXTERNALLY_BLOCKED.value,
            connectivity_ok=False,
            entitled=False,
            representative_data_available=False,
            record_count=None,
            error_class="missing_scope",
        )
    else:
        t0 = time.monotonic()
        try:
            offer_counts, _ = await client.async_fetch_modern_active_offers()
            elapsed = (time.monotonic() - t0) * 1000
            total_offers = sum(offer_counts.values())
            probes["graphql_seller_negotiations"] = _entry(
                required_scope=SCOPE_SELL_OFFER_READ,
                status=(
                    ParityStatus.PASS.value
                    if total_offers > 0
                    else ParityStatus.INCONCLUSIVE.value
                ),
                connectivity_ok=True,
                entitled=True,
                representative_data_available=total_offers > 0,
                record_count=total_offers,
                timing_ms=elapsed,
            )
        except (EbayError, aiohttp.ClientError, TimeoutError) as exc:
            elapsed = (time.monotonic() - t0) * 1000
            st, conn, ent = _probe_exc_status(exc)
            probes["graphql_seller_negotiations"] = _entry(
                required_scope=SCOPE_SELL_OFFER_READ,
                status=st,
                connectivity_ok=conn,
                entitled=ent,
                representative_data_available=False,
                record_count=None,
                timing_ms=elapsed,
                error_class=type(exc).__name__,
            )

    # 6. REST Identity
    if not _has_required_scope(granted_scopes, SCOPE_IDENTITY_READONLY):
        probes["rest_identity"] = _entry(
            required_scope=SCOPE_IDENTITY_READONLY,
            status=ParityStatus.EXTERNALLY_BLOCKED.value,
            connectivity_ok=False,
            entitled=False,
            representative_data_available=False,
            record_count=None,
            error_class="missing_scope",
        )
    else:
        t0 = time.monotonic()
        ident = rest_identity
        if ident is None:
            ident = await async_verify_modern_account_identity(
                session,
                environment=environment,
                access_token=access_token,
                client_id=client_id,
                site_id=site_id,
            )
        elapsed = (time.monotonic() - t0) * 1000
        if ident.is_verified:
            probes["rest_identity"] = _entry(
                required_scope=SCOPE_IDENTITY_READONLY,
                status=ParityStatus.PASS.value,
                connectivity_ok=True,
                entitled=True,
                representative_data_available=True,
                record_count=1,
                timing_ms=elapsed,
            )
        else:
            blocked = ident.failure_reason == IdentityFailureReason.AUTH_FAILED
            probes["rest_identity"] = _entry(
                required_scope=SCOPE_IDENTITY_READONLY,
                status=(
                    ParityStatus.EXTERNALLY_BLOCKED.value
                    if blocked
                    else ParityStatus.FAIL.value
                ),
                connectivity_ok=blocked,
                entitled=not blocked,
                representative_data_available=False,
                record_count=0,
                timing_ms=elapsed,
                error_class=str(ident.failure_reason),
            )

    # 7. REST Browse (getItem)
    candidate_ids = list(discovered_watched_ids or ()) + selling_ids
    if not _has_required_scope(granted_scopes, CORE_SCOPE):
        probes["rest_browse"] = _entry(
            required_scope=CORE_SCOPE,
            status=ParityStatus.EXTERNALLY_BLOCKED.value,
            connectivity_ok=False,
            entitled=False,
            representative_data_available=False,
            record_count=None,
            error_class="missing_scope",
        )
    elif not candidate_ids:
        probes["rest_browse"] = _entry(
            required_scope=CORE_SCOPE,
            status=ParityStatus.INCONCLUSIVE.value,
            connectivity_ok=True,
            entitled=True,
            representative_data_available=False,
            record_count=0,
            note="no_listing_id_available_for_browse_probe",
        )
    else:
        rest_id_arg = rest_item_id_for_listing(candidate_ids[0], None)
        t0 = time.monotonic()
        try:
            browse_payload = (
                await client.async_fetch_browse_item_summary(rest_id_arg)
                if rest_id_arg
                else None
            )
            elapsed = (time.monotonic() - t0) * 1000
            has_title = isinstance(browse_payload, dict) and bool(
                browse_payload.get("title")
            )
            probes["rest_browse"] = _entry(
                required_scope=CORE_SCOPE,
                status=(
                    ParityStatus.PASS.value
                    if has_title
                    else ParityStatus.INCONCLUSIVE.value
                ),
                connectivity_ok=True,
                entitled=True,
                representative_data_available=has_title,
                record_count=1 if has_title else 0,
                timing_ms=elapsed,
            )
        except (EbayError, aiohttp.ClientError, TimeoutError) as exc:
            elapsed = (time.monotonic() - t0) * 1000
            st, conn, ent = _probe_exc_status(exc)
            probes["rest_browse"] = _entry(
                required_scope=CORE_SCOPE,
                status=st,
                connectivity_ok=conn,
                entitled=ent,
                representative_data_available=False,
                record_count=None,
                timing_ms=elapsed,
                error_class=type(exc).__name__,
            )

    # 8. REST Fulfillment (orders)
    if not _has_required_scope(granted_scopes, SCOPE_FULFILLMENT_READONLY):
        probes["rest_fulfillment"] = _entry(
            required_scope=SCOPE_FULFILLMENT_READONLY,
            status=ParityStatus.EXTERNALLY_BLOCKED.value,
            connectivity_ok=False,
            entitled=False,
            representative_data_available=False,
            record_count=None,
            error_class="missing_scope",
        )
    else:
        t0 = time.monotonic()
        try:
            orders_summary, _ = await client.async_fetch_orders()
            elapsed = (time.monotonic() - t0) * 1000
            count = len((orders_summary or {}).get("by_id") or {})
            probes["rest_fulfillment"] = _entry(
                required_scope=SCOPE_FULFILLMENT_READONLY,
                status=(
                    ParityStatus.PASS.value
                    if count > 0
                    else ParityStatus.INCONCLUSIVE.value
                ),
                connectivity_ok=True,
                entitled=True,
                representative_data_available=count > 0,
                record_count=count,
                timing_ms=elapsed,
            )
        except (EbayError, aiohttp.ClientError, TimeoutError) as exc:
            elapsed = (time.monotonic() - t0) * 1000
            st, conn, ent = _probe_exc_status(exc)
            probes["rest_fulfillment"] = _entry(
                required_scope=SCOPE_FULFILLMENT_READONLY,
                status=st,
                connectivity_ok=conn,
                entitled=ent,
                representative_data_available=False,
                record_count=None,
                timing_ms=elapsed,
                error_class=type(exc).__name__,
            )

    # 9. REST Analytics (traffic_report)
    if not _has_required_scope(granted_scopes, SCOPE_ANALYTICS_READONLY):
        probes["rest_analytics"] = _entry(
            required_scope=SCOPE_ANALYTICS_READONLY,
            status=ParityStatus.EXTERNALLY_BLOCKED.value,
            connectivity_ok=False,
            entitled=False,
            representative_data_available=False,
            record_count=None,
            error_class="missing_scope",
        )
    elif not selling_ids:
        probes["rest_analytics"] = _entry(
            required_scope=SCOPE_ANALYTICS_READONLY,
            status=ParityStatus.INCONCLUSIVE.value,
            connectivity_ok=True,
            entitled=True,
            representative_data_available=False,
            record_count=0,
            note="no_active_selling_listing_id_for_analytics_probe",
        )
    else:
        t0 = time.monotonic()
        try:
            views_map, partial = await client.async_fetch_analytics_views(selling_ids)
            elapsed = (time.monotonic() - t0) * 1000
            count = len(views_map)
            probes["rest_analytics"] = _entry(
                required_scope=SCOPE_ANALYTICS_READONLY,
                status=(
                    ParityStatus.FAIL.value
                    if partial
                    else (
                        ParityStatus.PASS.value
                        if count > 0
                        else ParityStatus.INCONCLUSIVE.value
                    )
                ),
                connectivity_ok=not partial,
                entitled=not partial,
                representative_data_available=count > 0,
                record_count=count,
                timing_ms=elapsed,
            )
        except (EbayError, aiohttp.ClientError, TimeoutError) as exc:
            elapsed = (time.monotonic() - t0) * 1000
            st, conn, ent = _probe_exc_status(exc)
            probes["rest_analytics"] = _entry(
                required_scope=SCOPE_ANALYTICS_READONLY,
                status=st,
                connectivity_ok=conn,
                entitled=ent,
                representative_data_available=False,
                record_count=None,
                timing_ms=elapsed,
                error_class=type(exc).__name__,
            )

    return probes


async def _run_live_parity(config: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """Execute read-only XML vs modern API comparisons using validated credentials."""
    env: str = config["environment"]
    site_id: str = config["site_id"]
    selected_ops: list[str] = config["operations"]
    granted_scopes: set[str] | None = config["granted_scopes"]
    approved_waivers: set[str] = set(config.get("approved_waivers") or ())
    no_browse: bool = bool(config.get("no_browse", False))

    sections: dict[str, Any] = {}
    timings_ms: dict[str, float] = {}
    errors: dict[str, str] = {}
    statuses: dict[str, str] = {
        op: ParityStatus.NOT_TESTED.value for op in ALL_OPERATIONS
    }
    assessments: dict[str, dict[str, Any]] = {}
    individual_api_access: dict[str, dict[str, Any]] | None = None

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
                datetime.now(UTC) + timedelta(hours=2)
            )
        if granted_scopes is not None:
            client._granted_scopes = set(granted_scopes)

        try:
            token = await client.async_get_access_token()
        except EbayError as exc:
            errors["auth"] = type(exc).__name__
            for op in selected_ops:
                statuses[op] = ParityStatus.EXTERNALLY_BLOCKED.value
                assessments[op] = _operation_assessment(
                    status=ParityStatus.EXTERNALLY_BLOCKED.value,
                    api_access_verified=False,
                    schema_compatibility_verified=False,
                    representative_data_available=False,
                    required_field_parity_verified=False,
                    compared_records=0,
                    approved_waivers=sorted(approved_waivers),
                    unmet_retirement_requirements=["oauth_token_unavailable"],
                    externally_blocked=True,
                )
            report = build_sanitized_parity_report(
                environment=env,
                site_id=site_id,
                sections=sections,
                timings_ms=timings_ms,
                errors=errors,
                mode="live",
                overall_status=ParityStatus.EXTERNALLY_BLOCKED.value,
                operation_statuses={op: statuses[op] for op in selected_ops},
                operation_assessments=assessments,
                approved_waivers=sorted(approved_waivers),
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

        has_core = _has_required_scope(granted_scopes, CORE_SCOPE)
        has_id_scope = _has_required_scope(granted_scopes, SCOPE_IDENTITY_READONLY)
        modern_id_verified = bool(
            id_summary["rest_identity_verified"] and id_summary["graphql_user_verified"]
        )
        id_schema_ok = modern_id_verified and not any(
            ident is not None
            and not ident.is_verified
            and ident.failure_reason
            in (
                IdentityFailureReason.MALFORMED_RESPONSE,
                IdentityFailureReason.MISSING_IDENTIFIER,
            )
            for ident in (rest_id, gql_id, xml_id)
        )
        id_unmet: list[str] = []
        id_blocked = False
        same_account_ok = True

        if not has_id_scope:
            id_status = ParityStatus.EXTERNALLY_BLOCKED.value
            id_blocked = True
            same_account_ok = False
            errors["identity_scope"] = "missing_identity_readonly_scope"
            id_unmet.append("missing_identity_readonly_scope")
        elif (
            rest_id is not None
            and not rest_id.is_verified
            and rest_id.failure_reason == IdentityFailureReason.AUTH_FAILED
        ) or (
            gql_id is not None
            and not gql_id.is_verified
            and gql_id.failure_reason == IdentityFailureReason.AUTH_FAILED
        ):
            id_status = ParityStatus.EXTERNALLY_BLOCKED.value
            id_blocked = True
            same_account_ok = False
            id_unmet.append("identity_auth_blocked")
        elif (
            not modern_id_verified
            or id_summary["rest_and_graphql_user_id_match"] is not True
        ):
            id_status = ParityStatus.FAIL.value
            same_account_ok = False
            id_unmet.append("modern_identity_parity_failed")
        elif not has_core:
            id_status = ParityStatus.EXTERNALLY_BLOCKED.value
            id_blocked = True
            errors["identity_xml_scope"] = "missing_core_scope"
            id_unmet.append("missing_core_scope_for_dual_identity_continuity")
        elif not (
            id_summary["xml_verified"]
            and id_summary["dual_verified_durable_continuity"] is True
            and id_summary["username_consistent"] is not False
        ):
            id_status = ParityStatus.FAIL.value
            same_account_ok = False
            id_unmet.append("dual_identity_continuity_failed")
        else:
            id_status = ParityStatus.PASS.value

        statuses["identity"] = id_status
        if "identity" in selected_ops:
            assessments["identity"] = _operation_assessment(
                status=id_status,
                api_access_verified=bool(
                    modern_id_verified and (not has_core or id_summary["xml_verified"])
                ),
                schema_compatibility_verified=id_schema_ok,
                representative_data_available=bool(
                    modern_id_verified or id_summary["xml_verified"]
                ),
                required_field_parity_verified=(
                    id_summary["rest_and_graphql_user_id_match"] is True
                    and (
                        not has_core
                        or (
                            id_summary["dual_verified_durable_continuity"] is True
                            and id_summary["username_consistent"] is not False
                        )
                    )
                ),
                compared_records=1
                if (modern_id_verified and id_summary["xml_verified"])
                else 0,
                approved_waivers=sorted(approved_waivers),
                unmet_retirement_requirements=id_unmet,
                externally_blocked=id_blocked,
            )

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
            for op in selected_ops:
                if op == "identity":
                    continue
                statuses[op] = id_status
                assessments[op] = _operation_assessment(
                    status=id_status,
                    api_access_verified=False,
                    schema_compatibility_verified=False,
                    representative_data_available=False,
                    required_field_parity_verified=False,
                    compared_records=0,
                    approved_waivers=sorted(approved_waivers),
                    unmet_retirement_requirements=["identity_continuity_not_verified"],
                    externally_blocked=(
                        id_status == ParityStatus.EXTERNALLY_BLOCKED.value
                    ),
                )
            report = build_sanitized_parity_report(
                environment=env,
                site_id=site_id,
                sections=sections,
                timings_ms=timings_ms,
                errors=errors,
                mode="live",
                overall_status=id_status,
                operation_statuses={op: statuses[op] for op in selected_ops},
                operation_assessments=assessments,
                approved_waivers=sorted(approved_waivers),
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
        xml_buying_schema_ok = True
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
                except (EbayError, aiohttp.ClientError, TimeoutError) as exc:
                    errors["buying_xml"] = type(exc).__name__
                    xml_buying_status = _classify_error_status(exc)
                    xml_buying_schema_ok = not isinstance(exc, EbayParseError)

        if need_watchlist:
            if not _has_required_scope(granted_scopes, SCOPE_BUY_WATCHLIST_READ):
                statuses["watchlist"] = ParityStatus.EXTERNALLY_BLOCKED.value
                errors["watched_modern"] = "missing_buy_watchlist_read_scope"
                assessments["watchlist"] = _operation_assessment(
                    status=ParityStatus.EXTERNALLY_BLOCKED.value,
                    api_access_verified=(xml_watched is not None),
                    schema_compatibility_verified=False,
                    representative_data_available=False,
                    required_field_parity_verified=False,
                    compared_records=0,
                    approved_waivers=sorted(approved_waivers),
                    unmet_retirement_requirements=["missing_buy_watchlist_read_scope"],
                    externally_blocked=True,
                )
            elif xml_watched is None:
                err_status = xml_buying_status or ParityStatus.FAIL.value
                statuses["watchlist"] = err_status
                assessments["watchlist"] = _operation_assessment(
                    status=err_status,
                    api_access_verified=False,
                    schema_compatibility_verified=xml_buying_schema_ok,
                    representative_data_available=False,
                    required_field_parity_verified=False,
                    compared_records=0,
                    approved_waivers=sorted(approved_waivers),
                    unmet_retirement_requirements=[
                        "buying_xml_blocked"
                        if err_status == ParityStatus.EXTERNALLY_BLOCKED.value
                        else "buying_xml_failed"
                    ],
                    externally_blocked=(
                        err_status == ParityStatus.EXTERNALLY_BLOCKED.value
                    ),
                )
            else:
                try:
                    t0 = time.monotonic()
                    watch_kwargs = {"enrich_browse": False} if no_browse else {}
                    (
                        modern_watched,
                        mod_w_trunc,
                    ) = await client.async_fetch_modern_watchlist(**watch_kwargs)
                    timings_ms["watched_modern"] = (time.monotonic() - t0) * 1000
                    comp = compare_item_collections(
                        "watched",
                        xml_watched,
                        modern_watched,
                        xml_truncated=xml_w_trunc,
                        modern_truncated=mod_w_trunc,
                        approved_waivers=approved_waivers,
                    )
                    sections["watched"] = comp
                    op_status = _item_collection_status(comp)
                    statuses["watchlist"] = op_status
                    assessments["watchlist"] = _assessment_from_item_comparison(
                        comp, op_status
                    )
                except (EbayError, aiohttp.ClientError, TimeoutError) as exc:
                    errors["watched_modern"] = type(exc).__name__
                    err_status = _classify_error_status(exc)
                    statuses["watchlist"] = err_status
                    assessments["watchlist"] = _operation_assessment(
                        status=err_status,
                        api_access_verified=False,
                        schema_compatibility_verified=not isinstance(
                            exc, EbayParseError
                        ),
                        representative_data_available=bool(xml_watched),
                        required_field_parity_verified=False,
                        compared_records=0,
                        approved_waivers=sorted(approved_waivers),
                        unmet_retirement_requirements=["watched_modern_request_failed"],
                        externally_blocked=(
                            err_status == ParityStatus.EXTERNALLY_BLOCKED.value
                        ),
                    )

        if need_bidding:
            if not _has_required_scope(granted_scopes, SCOPE_BUY_AUCTION_READ):
                statuses["bidding"] = ParityStatus.EXTERNALLY_BLOCKED.value
                errors["bidding_modern"] = "missing_buy_auction_read_scope"
                assessments["bidding"] = _operation_assessment(
                    status=ParityStatus.EXTERNALLY_BLOCKED.value,
                    api_access_verified=(xml_bidding is not None),
                    schema_compatibility_verified=False,
                    representative_data_available=False,
                    required_field_parity_verified=False,
                    compared_records=0,
                    approved_waivers=sorted(approved_waivers),
                    unmet_retirement_requirements=["missing_buy_auction_read_scope"],
                    externally_blocked=True,
                )
            elif xml_bidding is None:
                err_status = xml_buying_status or ParityStatus.FAIL.value
                statuses["bidding"] = err_status
                assessments["bidding"] = _operation_assessment(
                    status=err_status,
                    api_access_verified=False,
                    schema_compatibility_verified=xml_buying_schema_ok,
                    representative_data_available=False,
                    required_field_parity_verified=False,
                    compared_records=0,
                    approved_waivers=sorted(approved_waivers),
                    unmet_retirement_requirements=[
                        "buying_xml_blocked"
                        if err_status == ParityStatus.EXTERNALLY_BLOCKED.value
                        else "buying_xml_failed"
                    ],
                    externally_blocked=(
                        err_status == ParityStatus.EXTERNALLY_BLOCKED.value
                    ),
                )
            else:
                try:
                    t0 = time.monotonic()
                    bid_kwargs = {"enrich_browse": False} if no_browse else {}
                    (
                        modern_bidding,
                        mod_b_trunc,
                    ) = await client.async_fetch_modern_bidding(**bid_kwargs)
                    timings_ms["bidding_modern"] = (time.monotonic() - t0) * 1000
                    comp = compare_item_collections(
                        "bidding",
                        xml_bidding,
                        modern_bidding,
                        xml_truncated=xml_b_trunc,
                        modern_truncated=mod_b_trunc,
                        approved_waivers=approved_waivers,
                    )
                    sections["bidding"] = comp
                    op_status = _item_collection_status(comp)
                    statuses["bidding"] = op_status
                    assessments["bidding"] = _assessment_from_item_comparison(
                        comp, op_status
                    )
                except (EbayError, aiohttp.ClientError, TimeoutError) as exc:
                    errors["bidding_modern"] = type(exc).__name__
                    err_status = _classify_error_status(exc)
                    statuses["bidding"] = err_status
                    assessments["bidding"] = _operation_assessment(
                        status=err_status,
                        api_access_verified=False,
                        schema_compatibility_verified=not isinstance(
                            exc, EbayParseError
                        ),
                        representative_data_available=bool(xml_bidding),
                        required_field_parity_verified=False,
                        compared_records=0,
                        approved_waivers=sorted(approved_waivers),
                        unmet_retirement_requirements=["bidding_modern_request_failed"],
                        externally_blocked=(
                            err_status == ParityStatus.EXTERNALLY_BLOCKED.value
                        ),
                    )

        # Selling active listings
        xml_selling: dict[str, dict[str, Any]] | None = None
        xml_s_trunc = False
        if "selling" in selected_ops:
            if not _has_required_scope(granted_scopes, CORE_SCOPE):
                statuses["selling"] = ParityStatus.EXTERNALLY_BLOCKED.value
                errors["selling_xml"] = "missing_core_scope"
                assessments["selling"] = _operation_assessment(
                    status=ParityStatus.EXTERNALLY_BLOCKED.value,
                    api_access_verified=False,
                    schema_compatibility_verified=False,
                    representative_data_available=False,
                    required_field_parity_verified=False,
                    compared_records=0,
                    unsupported_fields=["watchers", "questions"],
                    approved_waivers=sorted(approved_waivers),
                    unmet_retirement_requirements=["missing_core_scope"],
                    externally_blocked=True,
                )
            elif not _has_required_scope(granted_scopes, SCOPE_SELL_LISTING_READ):
                statuses["selling"] = ParityStatus.EXTERNALLY_BLOCKED.value
                errors["selling_modern"] = "missing_sell_listing_read_scope"
                assessments["selling"] = _operation_assessment(
                    status=ParityStatus.EXTERNALLY_BLOCKED.value,
                    api_access_verified=False,
                    schema_compatibility_verified=False,
                    representative_data_available=False,
                    required_field_parity_verified=False,
                    compared_records=0,
                    unsupported_fields=["watchers", "questions"],
                    approved_waivers=sorted(approved_waivers),
                    unmet_retirement_requirements=["missing_sell_listing_read_scope"],
                    externally_blocked=True,
                )
            else:
                xml_selling_err_status: str | None = None
                xml_selling_schema_ok = True
                try:
                    t0 = time.monotonic()
                    xml_selling, xml_s_trunc = await client._fetch_selling_pages()
                    timings_ms["selling_xml"] = (time.monotonic() - t0) * 1000
                except (EbayError, aiohttp.ClientError, TimeoutError) as exc:
                    errors["selling_xml"] = type(exc).__name__
                    xml_selling_err_status = _classify_error_status(exc)
                    xml_selling_schema_ok = not isinstance(exc, EbayParseError)

                if xml_selling is None:
                    err_status = xml_selling_err_status or ParityStatus.FAIL.value
                    statuses["selling"] = err_status
                    assessments["selling"] = _operation_assessment(
                        status=err_status,
                        api_access_verified=False,
                        schema_compatibility_verified=xml_selling_schema_ok,
                        representative_data_available=False,
                        required_field_parity_verified=False,
                        compared_records=0,
                        unsupported_fields=["watchers", "questions"],
                        approved_waivers=sorted(approved_waivers),
                        unmet_retirement_requirements=["selling_xml_request_failed"],
                        externally_blocked=(
                            err_status == ParityStatus.EXTERNALLY_BLOCKED.value
                        ),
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
                            approved_waivers=approved_waivers,
                        )
                        sections["selling"] = comp
                        op_status = _item_collection_status(comp)
                        statuses["selling"] = op_status
                        assessments["selling"] = _assessment_from_item_comparison(
                            comp, op_status
                        )
                    except (EbayError, aiohttp.ClientError, TimeoutError) as exc:
                        errors["selling_modern"] = type(exc).__name__
                        err_status = _classify_error_status(exc)
                        statuses["selling"] = err_status
                        assessments["selling"] = _operation_assessment(
                            status=err_status,
                            api_access_verified=False,
                            schema_compatibility_verified=not isinstance(
                                exc, EbayParseError
                            ),
                            representative_data_available=bool(xml_selling),
                            required_field_parity_verified=False,
                            compared_records=0,
                            unsupported_fields=["watchers", "questions"],
                            approved_waivers=sorted(approved_waivers),
                            unmet_retirement_requirements=[
                                "selling_modern_request_failed"
                            ],
                            externally_blocked=(
                                err_status == ParityStatus.EXTERNALLY_BLOCKED.value
                            ),
                        )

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
                assessments["sold_unsold"] = _operation_assessment(
                    status=ParityStatus.EXTERNALLY_BLOCKED.value,
                    api_access_verified=False,
                    schema_compatibility_verified=False,
                    representative_data_available=False,
                    required_field_parity_verified=False,
                    compared_records=0,
                    approved_waivers=sorted(approved_waivers),
                    unmet_retirement_requirements=["missing_core_scope"],
                    externally_blocked=True,
                )
            elif not (
                _has_required_scope(granted_scopes, SCOPE_SELL_LISTING_READ)
                and has_order_or_commitment
            ):
                statuses["sold_unsold"] = ParityStatus.EXTERNALLY_BLOCKED.value
                errors["sold_unsold_modern"] = "missing_sold_unsold_scopes"
                assessments["sold_unsold"] = _operation_assessment(
                    status=ParityStatus.EXTERNALLY_BLOCKED.value,
                    api_access_verified=False,
                    schema_compatibility_verified=False,
                    representative_data_available=False,
                    required_field_parity_verified=False,
                    compared_records=0,
                    approved_waivers=sorted(approved_waivers),
                    unmet_retirement_requirements=["missing_sold_unsold_scopes"],
                    externally_blocked=True,
                )
            else:
                xml_cls_data: tuple[dict[str, str], int, int, bool] | None = None
                xml_cls_err: str | None = None
                xml_cls_schema_ok = True
                try:
                    t0 = time.monotonic()
                    xml_cls_data = await client.async_fetch_sold_unsold_classification()
                    timings_ms["sold_unsold_xml"] = (time.monotonic() - t0) * 1000
                except (EbayError, aiohttp.ClientError, TimeoutError) as exc:
                    errors["sold_unsold_xml"] = type(exc).__name__
                    xml_cls_err = _classify_error_status(exc)
                    xml_cls_schema_ok = not isinstance(exc, EbayParseError)

                if xml_cls_data is None:
                    err_status = xml_cls_err or ParityStatus.FAIL.value
                    statuses["sold_unsold"] = err_status
                    assessments["sold_unsold"] = _operation_assessment(
                        status=err_status,
                        api_access_verified=False,
                        schema_compatibility_verified=xml_cls_schema_ok,
                        representative_data_available=False,
                        required_field_parity_verified=False,
                        compared_records=0,
                        approved_waivers=sorted(approved_waivers),
                        unmet_retirement_requirements=[
                            "sold_unsold_xml_request_failed"
                        ],
                        externally_blocked=(
                            err_status == ParityStatus.EXTERNALLY_BLOCKED.value
                        ),
                    )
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
                        unmet_cls: list[str] = []
                        if comp["xml_truncated"] or comp["modern_truncated"]:
                            unmet_cls.append("truncated_response")
                        if not comp["sold_count_match"]:
                            unmet_cls.append("sold_count_mismatch")
                        if not comp["unsold_count_match"]:
                            unmet_cls.append("unsold_count_mismatch")
                        if comp["mismatched_status_count"] > 0:
                            unmet_cls.append("classification_status_mismatch")
                        if (
                            comp["only_in_xml_count"] > 0
                            or comp["only_in_modern_count"] > 0
                        ):
                            unmet_cls.append("classification_item_set_mismatch")
                        if comp["modern_unknown_count"] > 0:
                            unmet_cls.append("modern_unknown_classification")
                        if not comp["representative_data_available"]:
                            unmet_cls.append("insufficient_representative_data")

                        if comp["xml_truncated"] or comp["modern_truncated"]:
                            op_status = ParityStatus.INCONCLUSIVE.value
                        elif (
                            not comp["sold_count_match"]
                            or not comp["unsold_count_match"]
                            or comp["mismatched_status_count"] > 0
                            or comp["only_in_xml_count"] > 0
                            or comp["only_in_modern_count"] > 0
                            or comp["modern_unknown_count"] > 0
                        ):
                            op_status = ParityStatus.FAIL.value
                        elif not comp["representative_data_available"]:
                            op_status = ParityStatus.INCONCLUSIVE.value
                        else:
                            op_status = ParityStatus.PASS.value

                        statuses["sold_unsold"] = op_status
                        assessments["sold_unsold"] = _operation_assessment(
                            status=op_status,
                            api_access_verified=True,
                            schema_compatibility_verified=True,
                            representative_data_available=bool(
                                comp["representative_data_available"]
                            ),
                            required_field_parity_verified=(
                                op_status == ParityStatus.PASS.value
                            ),
                            compared_records=int(comp["compared_records"]),
                            approved_waivers=sorted(approved_waivers),
                            unmet_retirement_requirements=unmet_cls,
                        )
                    except (EbayError, aiohttp.ClientError, TimeoutError) as exc:
                        errors["sold_unsold_modern"] = type(exc).__name__
                        err_status = _classify_error_status(exc)
                        statuses["sold_unsold"] = err_status
                        assessments["sold_unsold"] = _operation_assessment(
                            status=err_status,
                            api_access_verified=False,
                            schema_compatibility_verified=not isinstance(
                                exc, EbayParseError
                            ),
                            representative_data_available=bool(xml_cls_data[0]),
                            required_field_parity_verified=False,
                            compared_records=0,
                            approved_waivers=sorted(approved_waivers),
                            unmet_retirement_requirements=[
                                "sold_unsold_modern_request_failed"
                            ],
                            externally_blocked=(
                                err_status == ParityStatus.EXTERNALLY_BLOCKED.value
                            ),
                        )

        # Active Best Offers via actual GetBestOffers vs sellerNegotiationHistory
        if "active_offers" in selected_ops:
            if not _has_required_scope(granted_scopes, CORE_SCOPE):
                statuses["active_offers"] = ParityStatus.EXTERNALLY_BLOCKED.value
                errors["offers_xml"] = "missing_core_scope"
                assessments["active_offers"] = _operation_assessment(
                    status=ParityStatus.EXTERNALLY_BLOCKED.value,
                    api_access_verified=False,
                    schema_compatibility_verified=False,
                    representative_data_available=False,
                    required_field_parity_verified=False,
                    compared_records=0,
                    approved_waivers=sorted(approved_waivers),
                    unmet_retirement_requirements=["missing_core_scope"],
                    externally_blocked=True,
                )
            elif not _has_required_scope(granted_scopes, SCOPE_SELL_OFFER_READ):
                statuses["active_offers"] = ParityStatus.EXTERNALLY_BLOCKED.value
                errors["offers_modern"] = "missing_sell_offer_read_scope"
                assessments["active_offers"] = _operation_assessment(
                    status=ParityStatus.EXTERNALLY_BLOCKED.value,
                    api_access_verified=False,
                    schema_compatibility_verified=False,
                    representative_data_available=False,
                    required_field_parity_verified=False,
                    compared_records=0,
                    approved_waivers=sorted(approved_waivers),
                    unmet_retirement_requirements=["missing_sell_offer_read_scope"],
                    externally_blocked=True,
                )
            else:
                xml_offers: dict[str, int] | None = None
                xml_offers_trunc = False
                xml_offers_err: str | None = None
                xml_offers_schema_ok = True
                try:
                    t0 = time.monotonic()
                    xml_offers, xml_offers_trunc = await _fetch_xml_best_offers(client)
                    timings_ms["offers_xml"] = (time.monotonic() - t0) * 1000
                except (EbayError, aiohttp.ClientError, TimeoutError) as exc:
                    errors["offers_xml"] = type(exc).__name__
                    xml_offers_err = _classify_error_status(exc)
                    xml_offers_schema_ok = not isinstance(exc, EbayParseError)

                if xml_offers is None:
                    err_status = xml_offers_err or ParityStatus.FAIL.value
                    statuses["active_offers"] = err_status
                    assessments["active_offers"] = _operation_assessment(
                        status=err_status,
                        api_access_verified=False,
                        schema_compatibility_verified=xml_offers_schema_ok,
                        representative_data_available=False,
                        required_field_parity_verified=False,
                        compared_records=0,
                        approved_waivers=sorted(approved_waivers),
                        unmet_retirement_requirements=["offers_xml_request_failed"],
                        externally_blocked=(
                            err_status == ParityStatus.EXTERNALLY_BLOCKED.value
                        ),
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
                        unmet_offers: list[str] = []
                        if comp["xml_truncated"] or comp["modern_truncated"]:
                            unmet_offers.append("truncated_response")
                        if comp["mismatched_offer_counts"] > 0:
                            unmet_offers.append("offer_count_mismatch")
                        if not comp["representative_data_available"]:
                            unmet_offers.append("insufficient_representative_data")

                        if comp["xml_truncated"] or comp["modern_truncated"]:
                            op_status = ParityStatus.INCONCLUSIVE.value
                        elif comp["mismatched_offer_counts"] > 0:
                            op_status = ParityStatus.FAIL.value
                        elif not comp["representative_data_available"]:
                            op_status = ParityStatus.INCONCLUSIVE.value
                        else:
                            op_status = ParityStatus.PASS.value

                        statuses["active_offers"] = op_status
                        assessments["active_offers"] = _operation_assessment(
                            status=op_status,
                            api_access_verified=True,
                            schema_compatibility_verified=True,
                            representative_data_available=bool(
                                comp["representative_data_available"]
                            ),
                            required_field_parity_verified=(
                                op_status == ParityStatus.PASS.value
                            ),
                            compared_records=int(comp["compared_records"]),
                            approved_waivers=sorted(approved_waivers),
                            unmet_retirement_requirements=unmet_offers,
                        )
                    except (EbayError, aiohttp.ClientError, TimeoutError) as exc:
                        errors["offers_modern"] = type(exc).__name__
                        err_status = _classify_error_status(exc)
                        statuses["active_offers"] = err_status
                        assessments["active_offers"] = _operation_assessment(
                            status=err_status,
                            api_access_verified=False,
                            schema_compatibility_verified=not isinstance(
                                exc, EbayParseError
                            ),
                            representative_data_available=bool(xml_offers),
                            required_field_parity_verified=False,
                            compared_records=0,
                            approved_waivers=sorted(approved_waivers),
                            unmet_retirement_requirements=[
                                "offers_modern_request_failed"
                            ],
                            externally_blocked=(
                                err_status == ParityStatus.EXTERNALLY_BLOCKED.value
                            ),
                        )

        # Views: GetSellerList lifetime views vs optional 30d Analytics (never equivalent)
        if "views" in selected_ops:
            if not _has_required_scope(granted_scopes, CORE_SCOPE):
                statuses["views"] = ParityStatus.EXTERNALLY_BLOCKED.value
                errors["views_xml"] = "missing_core_scope"
                assessments["views"] = _operation_assessment(
                    status=ParityStatus.EXTERNALLY_BLOCKED.value,
                    api_access_verified=False,
                    schema_compatibility_verified=False,
                    representative_data_available=False,
                    required_field_parity_verified=False,
                    compared_records=0,
                    unsupported_fields=["lifetime_views"],
                    approved_waivers=sorted(approved_waivers),
                    unmet_retirement_requirements=["missing_core_scope"],
                    externally_blocked=True,
                )
            else:
                xml_views: dict[str, int] | None = None
                xml_views_trunc = False
                try:
                    t0 = time.monotonic()
                    xml_views, xml_views_trunc = await client._fetch_seller_list_views()
                    timings_ms["views_xml"] = (time.monotonic() - t0) * 1000
                except (EbayError, aiohttp.ClientError, TimeoutError) as exc:
                    errors["views_xml"] = type(exc).__name__
                    err_status = _classify_error_status(exc)
                    statuses["views"] = err_status
                    assessments["views"] = _operation_assessment(
                        status=err_status,
                        api_access_verified=False,
                        schema_compatibility_verified=not isinstance(
                            exc, EbayParseError
                        ),
                        representative_data_available=False,
                        required_field_parity_verified=False,
                        compared_records=0,
                        unsupported_fields=["lifetime_views"],
                        approved_waivers=sorted(approved_waivers),
                        unmet_retirement_requirements=["views_xml_request_failed"],
                        externally_blocked=(
                            err_status == ParityStatus.EXTERNALLY_BLOCKED.value
                        ),
                    )

                if xml_views is not None:
                    analytics_views: dict[str, int] = {}
                    analytics_partial = False
                    analytics_item_ids = list(xml_views or xml_selling or ())
                    if (
                        _has_required_scope(granted_scopes, SCOPE_ANALYTICS_READONLY)
                        and analytics_item_ids
                    ):
                        try:
                            t0 = time.monotonic()
                            (
                                analytics_views,
                                analytics_partial,
                            ) = await client.async_fetch_analytics_views(
                                analytics_item_ids
                            )
                            timings_ms["views_analytics_30d"] = (
                                time.monotonic() - t0
                            ) * 1000
                        except (EbayError, aiohttp.ClientError, TimeoutError) as exc:
                            errors["views_analytics_30d"] = type(exc).__name__
                            analytics_partial = True
                    comp = compare_views_semantics(
                        xml_views,
                        analytics_views,
                        xml_truncated=xml_views_trunc,
                        analytics_partial=analytics_partial,
                    )
                    sections["views"] = comp
                    views_unmet: list[str] = []
                    views_limitations: list[str] = []
                    if xml_views_trunc or analytics_partial:
                        views_unmet.append("truncated_or_partial_response")
                    if not comp["representative_data_available"]:
                        views_unmet.append("insufficient_representative_data")
                    waived_views = "lifetime_views" in approved_waivers
                    if waived_views:
                        views_limitations.append("views.lifetime_views")
                    else:
                        views_unmet.append("waiver_required:lifetime_views")

                    if (
                        xml_views_trunc
                        or analytics_partial
                        or not comp["representative_data_available"]
                    ):
                        v_status = ParityStatus.INCONCLUSIVE.value
                    elif not waived_views:
                        v_status = ParityStatus.UNSUPPORTED.value
                    else:
                        v_status = ParityStatus.PASS.value

                    statuses["views"] = v_status
                    assessments["views"] = _operation_assessment(
                        status=v_status,
                        api_access_verified=True,
                        schema_compatibility_verified=True,
                        representative_data_available=bool(
                            comp["representative_data_available"]
                        ),
                        required_field_parity_verified=waived_views,
                        compared_records=int(comp["xml_items_with_lifetime_views"]),
                        unsupported_fields=["lifetime_views"],
                        approved_waivers=sorted(approved_waivers),
                        approved_feature_limitations=views_limitations,
                        unmet_retirement_requirements=views_unmet,
                    )

        if config.get("probe_apis"):
            discovered_selling = (
                sorted(xml_selling) if isinstance(xml_selling, dict) else []
            )
            discovered_watched = (
                sorted(xml_watched) if isinstance(xml_watched, dict) else []
            )
            individual_api_access = await _run_individual_api_probes(
                client,
                session,
                environment=env,
                site_id=site_id,
                access_token=token,
                client_id=config["client_id"],
                granted_scopes=granted_scopes,
                rest_identity=rest_id,
                discovered_selling_ids=discovered_selling,
                discovered_watched_ids=discovered_watched,
            )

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
    elif any(s == ParityStatus.UNSUPPORTED.value for s in selected_statuses):
        overall = ParityStatus.UNSUPPORTED.value
        exit_code = EXIT_PARITY_OR_API_FAIL
    elif all(assessments[op]["xml_retirement_ready"] for op in selected_ops):
        overall = ParityStatus.PASS.value
        exit_code = EXIT_PASS
    else:
        overall = ParityStatus.INCONCLUSIVE.value
        exit_code = EXIT_PARITY_OR_API_FAIL

    report = build_sanitized_parity_report(
        environment=env,
        site_id=site_id,
        sections=sections,
        timings_ms=timings_ms,
        errors=errors,
        mode="live",
        overall_status=overall,
        operation_statuses={op: statuses[op] for op in selected_ops},
        operation_assessments={op: assessments[op] for op in selected_ops},
        approved_waivers=sorted(approved_waivers),
        individual_api_access=individual_api_access,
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
        "--approve-waiver",
        action="append",
        default=[],
        help=(
            "Explicitly approve known schema limitation waiver(s) "
            f"({', '.join(sorted(KNOWN_WAIVERS))})."
        ),
    )
    parser.add_argument(
        "--no-browse",
        action="store_true",
        help="Disable REST Browse enrichment when verifying buyer GraphQL operations.",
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
    parser.add_argument(
        "--env-file",
        default=None,
        help="Optional dotenv file containing isolated test credentials (e.g. .env.modern-test).",
    )
    parser.add_argument(
        "--probe-apis",
        action="store_true",
        help="Run individual read-only API access probes (GraphQL & REST) and include sanitized results.",
    )
    args = parser.parse_args(argv)
    try:
        config = _validate_runtime_config(args, dry_run=args.dry_run)
    except ParityConfigError as exc:
        print(
            json.dumps(
                {
                    "status": ParityStatus.NOT_TESTED.value,
                    "live_verification_performed": False,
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
        dry_assessments = {
            op: _operation_assessment(
                status=ParityStatus.NOT_TESTED.value,
                api_access_verified=False,
                schema_compatibility_verified=False,
                representative_data_available=False,
                required_field_parity_verified=False,
                compared_records=0,
                approved_waivers=config["approved_waivers"],
                unmet_retirement_requirements=["live_verification_not_run"],
            )
            for op in config["operations"]
        }
        report = build_sanitized_parity_report(
            environment=config["environment"],
            site_id=config["site_id"],
            sections={
                "dry_run": {
                    "credentials_configured": has_token,
                    "scopes_configured": config["scopes_configured"],
                    "selected_operations": config["operations"],
                    "approved_waivers": config["approved_waivers"],
                    "no_browse": config["no_browse"],
                    "allow_production": config["allow_production"],
                    "live_verification_performed": False,
                }
            },
            timings_ms={},
            errors={},
            mode="dry_run",
            overall_status=ParityStatus.NOT_TESTED.value,
            operation_statuses={
                op: ParityStatus.NOT_TESTED.value for op in config["operations"]
            },
            operation_assessments=dry_assessments,
            approved_waivers=config["approved_waivers"],
        )
        print(json.dumps(report, indent=2))
        return EXIT_PASS

    report, exit_code = asyncio.run(_run_live_parity(config))
    print(json.dumps(report, indent=2))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
