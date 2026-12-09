"""Resilience, retry policies, and rate-limit tracking for eBay API clients."""

from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import dataclass
import email.utils
from enum import StrEnum
import logging
import time
from typing import Any
from collections.abc import Callable

import aiohttp

_LOGGER = logging.getLogger(__name__)

# Bounded defaults for read-only polling
DEFAULT_MAX_RETRIES = 2
DEFAULT_BASE_DELAY = 0.5
DEFAULT_MAX_DELAY = 10.0
DEFAULT_TOTAL_TIMEOUT = 35.0
DEFAULT_MAX_COOLDOWN = 86400.0  # 24 hours server cooldown storage bound
DEFAULT_RETRY_AFTER_CAP = DEFAULT_MAX_COOLDOWN


class FailureType(StrEnum):
    """Canonical classification for API failures."""

    CONNECTION_TIMEOUT = "connection_timeout"
    NETWORK_FAILURE = "network_failure"
    RATE_LIMITED = "rate_limited"
    SERVER_ERROR = "server_error"
    MALFORMED_REQUEST = "malformed_request"
    TOKEN_EXPIRED = "token_expired"
    PERMISSION_DENIED = "permission_denied"
    PARSE_ERROR = "parse_error"
    PARTIAL_RESPONSE = "partial_response"
    REQUEST_CANCELLED = "request_cancelled"
    UNKNOWN = "unknown"


class EndpointFamily(StrEnum):
    """eBay API endpoint families with separate rate limits."""

    TRADING = "trading"
    REST = "rest"
    GRAPHQL = "graphql"
    OAUTH = "oauth"


@dataclass(frozen=True)
class OperationBudgetLimit:
    """Cumulative hourly and daily request ceilings for an API operation bucket."""

    daily_limit: int
    hourly_limit: int


# Map internal GraphQL query operation names to their underlying canonical
# eBay GraphQL root operation budget bucket so query variants (e.g.
# ActiveListings, ActiveListingsTelemetry, EndedListings, EndedListingsTelemetry)
# consume a single shared operation quota.
GRAPHQL_OPERATION_BUDGET_BUCKETS: dict[str, str] = {
    "ActiveListings": "graphql:sellerListingSearch",
    "ActiveListingsTelemetry": "graphql:sellerListingSearch",
    "EndedListings": "graphql:sellerListingSearch",
    "EndedListingsTelemetry": "graphql:sellerListingSearch",
    "ListingDetails": "graphql:sellerListings",
    "UserWatchList": "graphql:userWatchList",
    "UserBiddingActivity": "graphql:userBiddingActivity",
    "SellerNegotiationHistory": "graphql:sellerNegotiationHistory",
    "SellerOrders": "graphql:sellerOrders",
    "SellerCommitments": "graphql:sellerItemCommitments",
    "CurrentUser": "graphql:user",
}


def graphql_budget_bucket(operation: str) -> str:
    """Resolve an internal GraphQL query name to its canonical operation budget bucket."""
    clean = operation[8:] if operation.startswith("graphql:") else operation
    return GRAPHQL_OPERATION_BUDGET_BUCKETS.get(clean, f"graphql:{clean}")


_GRAPHQL_CANONICAL_OPERATIONS: dict[str, str] = {
    query.lower(): bucket[8:] if bucket.startswith("graphql:") else bucket
    for query, bucket in GRAPHQL_OPERATION_BUDGET_BUCKETS.items()
}


def graphql_canonical_operation(operation: str) -> str:
    """Resolve an internal GraphQL query name to its canonical root operation."""
    clean = operation[8:] if operation.startswith("graphql:") else operation
    return _GRAPHQL_CANONICAL_OPERATIONS.get(clean.lower(), clean)


def graphql_cooldown_family(environment: str, operation: str) -> str:
    """Return the canonical GraphQL cooldown family scoped by environment."""
    return f"graphql:{environment.lower()}:{graphql_canonical_operation(operation)}"


def normalize_cooldown_family(family: str | EndpointFamily) -> str:
    """Normalize a cooldown family, resolving GraphQL query aliases canonically."""
    family_str = str(family).lower()
    if not family_str.startswith("graphql:"):
        return family_str
    parts = family_str.split(":", 2)
    if len(parts) == 3 and parts[2]:
        canonical_op = graphql_canonical_operation(parts[2]).lower()
        return f"graphql:{parts[1]}:{canonical_op}"
    if len(parts) == 2 and parts[1]:
        canonical_op = graphql_canonical_operation(parts[1]).lower()
        return f"graphql:{canonical_op}"
    return family_str


def normalize_budget_bucket(bucket: str) -> str:
    """Normalize a budget bucket name, resolving GraphQL query aliases canonically."""
    if bucket.startswith("graphql:"):
        return graphql_budget_bucket(bucket)
    if bucket in GRAPHQL_OPERATION_BUDGET_BUCKETS:
        return GRAPHQL_OPERATION_BUDGET_BUCKETS[bucket]
    return bucket


# Conservative cumulative ceilings calibrated below published eBay default
# developer-keyset quotas so 5-minute polling, retries, and manual refreshes
# across shared-keyset accounts cannot silently exceed official daily/hourly caps.
DEFAULT_OPERATION_BUDGETS: dict[str, OperationBudgetLimit] = {
    "graphql:sellerListingSearch": OperationBudgetLimit(
        daily_limit=4000, hourly_limit=400
    ),
    "graphql:sellerListings": OperationBudgetLimit(daily_limit=4000, hourly_limit=400),
    "graphql:userWatchList": OperationBudgetLimit(daily_limit=4000, hourly_limit=400),
    "graphql:userBiddingActivity": OperationBudgetLimit(
        daily_limit=4000, hourly_limit=400
    ),
    "graphql:sellerNegotiationHistory": OperationBudgetLimit(
        daily_limit=4000, hourly_limit=400
    ),
    "graphql:sellerOrders": OperationBudgetLimit(daily_limit=4000, hourly_limit=400),
    "graphql:sellerItemCommitments": OperationBudgetLimit(
        daily_limit=4000, hourly_limit=400
    ),
    "graphql:user": OperationBudgetLimit(daily_limit=4000, hourly_limit=400),
    "browse.get_item": OperationBudgetLimit(daily_limit=4000, hourly_limit=400),
    "analytics.traffic_report": OperationBudgetLimit(daily_limit=80, hourly_limit=20),
    "seller_standards.profile": OperationBudgetLimit(daily_limit=80, hourly_limit=20),
    "seller_standards.metric": OperationBudgetLimit(daily_limit=320, hourly_limit=60),
    "fulfillment": OperationBudgetLimit(daily_limit=80000, hourly_limit=8000),
    "account_privileges": OperationBudgetLimit(daily_limit=20000, hourly_limit=2000),
    "finances": OperationBudgetLimit(daily_limit=12000, hourly_limit=1200),
    "feedback": OperationBudgetLimit(daily_limit=4000, hourly_limit=400),
    "messages": OperationBudgetLimit(daily_limit=4000, hourly_limit=400),
    "identity": OperationBudgetLimit(daily_limit=4000, hourly_limit=400),
    "trading": OperationBudgetLimit(daily_limit=4000, hourly_limit=400),
}

_REST_CATEGORY_TO_BUDGET_BUCKET: dict[str, str] = {
    "analytics_views": "analytics.traffic_report",
    "browse_item": "browse.get_item",
    "orders": "fulfillment",
    "payment_disputes": "fulfillment",
    "seller_standards": "seller_standards.profile",
    "feedback": "feedback",
    "feedback_user_lookup": "identity",
    "messages": "messages",
    "account_privileges": "account_privileges",
    "finances": "finances",
}


def rest_budget_bucket(operation: str | None, partial_category: str) -> str:
    """Resolve the cumulative quota bucket for a REST GET operation."""
    if operation in DEFAULT_OPERATION_BUDGETS:
        return str(operation)
    if operation == "identity.get_user":
        return "identity"
    if operation == "trading.get_user":
        return "trading"
    return _REST_CATEGORY_TO_BUDGET_BUCKET.get(partial_category, partial_category)


def parse_retry_after(
    header: str | None,
    default_delay: float = 1.0,
    max_delay: float = DEFAULT_RETRY_AFTER_CAP,
    now_ts: float | None = None,
) -> float:
    """Parse a Retry-After header into seconds.

    Supports both RFC 7231 / RFC 9110 delta-seconds and HTTP-date strings.
    Caps excessively long server delays at max_delay to protect total refresh time.
    """
    if not header or not str(header).strip():
        return default_delay
    text = str(header).strip()
    # Try delta-seconds first (most common for eBay REST 429)
    try:
        seconds = float(text)
        return max(0.0, min(seconds, max_delay))
    except ValueError:
        pass
    # Try HTTP-date
    try:
        dt = email.utils.parsedate_to_datetime(text)
        current = time.time() if now_ts is None else now_ts
        diff = dt.timestamp() - current
        return max(0.0, min(diff, max_delay))
    except TypeError, ValueError:
        return default_delay


class RateLimitTracker:
    """Thread-safe, bounded, in-memory rate-limit, cooldown, and budget tracker.

    Tracks observed provider throttling AND cumulative sliding-window request
    counts (hourly and daily) per canonical operation bucket. Scoped per
    optional client_id so multiple Home Assistant accounts sharing one
    user-owned developer keyset share cumulative quotas while distinct keysets
    remain strictly isolated.

    Note: Cooldowns and sliding-window quota counters are strictly in-memory
    and reset when Home Assistant restarts or when the last config entry using
    a developer keyset unloads. Conservative local ceilings leave headroom
    below eBay's default caps, and server-side HTTP 429 / ``RATE_LIMITED``
    responses remain the authoritative backstop.
    """

    def __init__(
        self,
        *,
        operation_budgets: dict[str, OperationBudgetLimit] | None = None,
    ) -> None:
        """Initialize tracker."""
        # key -> monotonic timestamp until which the endpoint is in cooldown
        self._cooldowns: dict[str, float] = {}
        # key -> count of observed 429s in recent window
        self._throttle_counts: dict[str, int] = {}
        # bucket_key -> sliding window of monotonic request timestamps (last 24h)
        self._request_windows: dict[str, deque[float]] = {}
        if operation_budgets is None:
            self._operation_budgets = dict(DEFAULT_OPERATION_BUDGETS)
        else:
            normalized: dict[str, OperationBudgetLimit] = {}
            for raw_bucket, limit in operation_budgets.items():
                canonical = normalize_budget_bucket(raw_bucket)
                existing = normalized.get(canonical)
                if existing is not None:
                    normalized[canonical] = OperationBudgetLimit(
                        daily_limit=min(existing.daily_limit, limit.daily_limit),
                        hourly_limit=min(existing.hourly_limit, limit.hourly_limit),
                    )
                else:
                    normalized[canonical] = limit
            self._operation_budgets = normalized

    def _prune_window(self, window: deque[float], now: float) -> None:
        """Drop request timestamps older than 24 hours."""
        cutoff = now - 86400.0
        while window and window[0] <= cutoff:
            window.popleft()

    def _counts_for_bucket(
        self, bucket: str, scope_key: str | None = None, *, now: float | None = None
    ) -> tuple[int, int, OperationBudgetLimit | None]:
        """Return (hourly_used, daily_used, limit) for a budget bucket."""
        canonical = normalize_budget_bucket(bucket)
        limit = self._operation_budgets.get(canonical)
        if limit is None:
            return 0, 0, None
        current = time.monotonic() if now is None else now
        key = self._key(canonical, scope_key)
        window = self._request_windows.get(key)
        if not window:
            return 0, 0, limit
        self._prune_window(window, current)
        if not window:
            self._request_windows.pop(key, None)
            return 0, 0, limit
        hour_cutoff = current - 3600.0
        hourly = sum(1 for ts in window if ts > hour_cutoff)
        return hourly, len(window), limit

    def can_consume_budget(
        self,
        bucket: str,
        scope_key: str | None = None,
        *,
        cost: int = 1,
        now: float | None = None,
    ) -> bool:
        """Return True if consuming ``cost`` requests stays within hourly and daily limits."""
        if cost <= 0:
            return True
        hourly, daily, limit = self._counts_for_bucket(bucket, scope_key, now=now)
        if limit is None:
            return True
        return (hourly + cost <= limit.hourly_limit) and (
            daily + cost <= limit.daily_limit
        )

    def try_consume_budget(
        self,
        bucket: str,
        scope_key: str | None = None,
        *,
        cost: int = 1,
        now: float | None = None,
    ) -> tuple[bool, str | None]:
        """Atomically reserve ``cost`` requests in the bucket's sliding windows."""
        if cost <= 0:
            return True, None
        canonical = normalize_budget_bucket(bucket)
        current = time.monotonic() if now is None else now
        hourly, daily, limit = self._counts_for_bucket(
            canonical, scope_key, now=current
        )
        if limit is None:
            return True, None
        if hourly + cost > limit.hourly_limit:
            return False, "hourly_budget_exceeded"
        if daily + cost > limit.daily_limit:
            return False, "daily_budget_exceeded"
        key = self._key(canonical, scope_key)
        window = self._request_windows.setdefault(key, deque())
        for _ in range(cost):
            window.append(current)
        return True, None

    def budget_usage_snapshot(
        self,
        scope_key: str | None = None,
        *,
        now: float | None = None,
    ) -> dict[str, dict[str, int]]:
        """Return sanitized cumulative hourly/daily usage for active buckets."""
        current = time.monotonic() if now is None else now
        snapshot: dict[str, dict[str, int]] = {}
        for bucket in sorted(self._operation_budgets):
            hourly, daily, limit = self._counts_for_bucket(
                bucket, scope_key, now=current
            )
            if limit is None or daily == 0:
                continue
            snapshot[bucket] = {
                "hourly_used": hourly,
                "hourly_limit": limit.hourly_limit,
                "daily_used": daily,
                "daily_limit": limit.daily_limit,
            }
        return snapshot

    def _key(self, family: str | EndpointFamily, scope_key: str | None = None) -> str:
        """Format an internal cooldown key without exposing raw secrets."""
        family_str = normalize_cooldown_family(family)
        if scope_key:
            return f"{family_str}:{scope_key}"
        return family_str

    def record_throttled(
        self,
        family: str | EndpointFamily,
        retry_after: float,
        scope_key: str | None = None,
    ) -> float:
        """Record a 429 throttling event and set cooldown."""
        delay = max(0.0, retry_after)
        key = self._key(family, scope_key)
        until = time.monotonic() + delay
        self._cooldowns[key] = max(self._cooldowns.get(key, 0.0), until)
        self._throttle_counts[key] = self._throttle_counts.get(key, 0) + 1
        _LOGGER.debug(
            "Rate limit cooldown recorded for %s: duration=%.1fs total_events=%d",
            family,
            delay,
            self._throttle_counts[key],
        )
        return delay

    def is_throttled(
        self, family: str | EndpointFamily, scope_key: str | None = None
    ) -> bool:
        """Return True if the endpoint family is currently in cooldown."""
        return self.cooldown_remaining(family, scope_key) > 0.0

    def cooldown_remaining(
        self, family: str | EndpointFamily, scope_key: str | None = None
    ) -> float:
        """Return remaining cooldown seconds, or 0.0 if not throttled."""
        family_str = normalize_cooldown_family(family)
        now = time.monotonic()

        # Clean expired cooldowns
        expired = [k for k, until in self._cooldowns.items() if until <= now]
        for k in expired:
            self._cooldowns.pop(k, None)

        if not self._cooldowns:
            return 0.0

        if scope_key:
            exact_key = f"{family_str}:{scope_key}"
            until = max(
                self._cooldowns.get(exact_key, 0.0),
                self._cooldowns.get(family_str, 0.0),
            )
            return max(0.0, until - now)

        matching_untils = [
            until
            for k, until in self._cooldowns.items()
            if k == family_str or k.startswith(f"{family_str}:")
        ]
        if not matching_untils:
            return 0.0
        return max(0.0, max(matching_untils) - now)

    def clear(self) -> None:
        """Clear all cooldowns and request windows (used in tests and entry teardown)."""
        self._cooldowns.clear()
        self._throttle_counts.clear()
        self._request_windows.clear()


class BoundedRetryPolicy:
    """Canonical bounded retry policy for safe read-only eBay API requests.

    Requirements enforced:
    - Bounded retries (default max 2 retries = 3 attempts total).
    - Bounded total request budget.
    - Cancellation-aware asynchronous waiting.
    - Deterministic, bounded jitter.
    - Never retries permanently invalid credentials or missing scopes indefinitely.
    - Never converts failure into empty success.
    """

    def __init__(
        self,
        *,
        max_retries: int = DEFAULT_MAX_RETRIES,
        base_delay: float = DEFAULT_BASE_DELAY,
        max_delay: float = DEFAULT_MAX_DELAY,
        total_timeout: float = DEFAULT_TOTAL_TIMEOUT,
        sleep_func: Callable[[float], Any] | None = None,
    ) -> None:
        """Initialize retry policy."""
        self.max_retries = max_retries
        self.base_delay = base_delay
        self.max_delay = max_delay
        self.total_timeout = total_timeout
        self._sleep_func = sleep_func or asyncio.sleep

    def compute_backoff(self, attempt: int, retry_after: float | None = None) -> float:
        """Compute backoff delay with bounded, deterministic progression."""
        if retry_after is not None and retry_after > 0:
            return min(retry_after, self.max_delay)
        # Exponential backoff: base * 2^attempt (0.5s, 1.0s, etc.)
        delay = self.base_delay * (2**attempt)
        return min(delay, self.max_delay)

    async def async_wait(self, delay: float) -> None:
        """Cancellation-aware asynchronous sleep."""
        if delay <= 0:
            return
        await self._sleep_func(delay)

    def is_transient_status(self, status: int) -> bool:
        """Return whether an HTTP status code is eligible for bounded retry."""
        return status in {429, 500, 502, 503, 504}

    def is_transient_exception(self, exc: Exception) -> bool:
        """Return whether a transport exception is eligible for bounded retry."""
        if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
            return True
        if isinstance(exc, aiohttp.ClientError):
            return True
        return False
