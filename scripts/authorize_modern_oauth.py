#!/usr/bin/env python3
"""Standalone, isolated OAuth helper for modern eBay API verification.

Prepares an OAuth Authorization Code consent URL for the maintainer's own eBay
developer application (without touching Home Assistant storage or mutating
`.env`) and exchanges the returned authorization code / callback URL into an
isolated gitignored `.env.modern-test` file.

Never prints client secrets, client IDs, RuNames, authorization codes,
access tokens, or refresh tokens to stdout.
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import secrets
import sys
from typing import Any

import aiohttp

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from custom_components.ebay.api import EbayApiClient  # noqa: E402
from custom_components.ebay.clients.endpoints import (  # noqa: E402
    build_consent_url,
    extract_authorization_code,
    extract_oauth_callback_params,
)
from custom_components.ebay.clients.errors import EbayError  # noqa: E402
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
    join_scopes,
    parse_scope_set,
    resolve_granted_scopes,
)
from custom_components.ebay.const import ENVIRONMENTS  # noqa: E402
from custom_components.ebay.marketplace import (  # noqa: E402
    is_known_site_id,
    marketplace_id_for_site,
)

SELLER_AVAILABLE_SCOPES: tuple[str, ...] = (
    CORE_SCOPE,
    SCOPE_IDENTITY_READONLY,
    SCOPE_SELL_LISTING_READ,
    SCOPE_SELL_OFFER_READ,
    SCOPE_SELL_ORDER_READ,
    SCOPE_SELL_COMMITMENT_READ,
    SCOPE_FULFILLMENT_READONLY,
    SCOPE_ANALYTICS_READONLY,
)

BUYER_PENDING_SCOPES: tuple[str, ...] = (
    SCOPE_BUY_WATCHLIST_READ,
    SCOPE_BUY_AUCTION_READ,
)

DEFAULT_SOURCE_ENV = Path(".env")
DEFAULT_STATE_FILE = Path(".env.modern-test.state")
DEFAULT_CONSENT_FILE = Path(".parity_reports/consent_url.local.txt")
DEFAULT_OUTPUT_ENV = Path(".env.modern-test")

_PLACEHOLDER_MARKERS = frozenset(
    {
        "placeholder",
        "changeme",
        "replace-me",
        "your-client-id",
        "your-client-secret",
        "your-app-id",
        "your-cert-id",
        "your-runame",
        "dummy",
        "example",
    }
)


class OAuthHelperConfigError(ValueError):
    """Raised when OAuth helper configuration or state validation fails."""


def _is_placeholder(value: str) -> bool:
    clean = value.strip().lower()
    return not clean or clean in _PLACEHOLDER_MARKERS or clean.startswith("your_")


def load_env_file(path: Path) -> dict[str, str]:
    """Parse a dotenv file without mutating os.environ."""
    if not path.is_file():
        return {}
    values: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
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


def _resolve_credentials(
    *,
    source_env: Path,
    environment: str | None = None,
    site_id: str | None = None,
) -> dict[str, str]:
    """Resolve app credentials from environment or source dotenv file."""
    file_env = load_env_file(source_env)

    def _get(*keys: str) -> str:
        for key in keys:
            val = os.environ.get(key)
            if val is not None and val.strip():
                return val.strip()
        for key in keys:
            val = file_env.get(key)
            if val is not None and val.strip():
                return val.strip()
        return ""

    env = (environment or _get("EBAY_ENVIRONMENT", "EBAY_ENV") or "production").lower()
    if env not in ENVIRONMENTS:
        raise OAuthHelperConfigError(
            f"Unsupported environment {env!r}; expected 'production' or 'sandbox'"
        )
    resolved_site = site_id or _get("EBAY_SITE_ID") or "0"
    if (
        not is_known_site_id(resolved_site)
        or marketplace_id_for_site(resolved_site) is None
    ):
        raise OAuthHelperConfigError(f"Unsupported site_id {resolved_site!r}")

    client_id = _get("EBAY_CLIENT_ID", "EBAY_APP_ID")
    client_secret = _get("EBAY_CLIENT_SECRET", "EBAY_CERT_ID")
    runame = _get("EBAY_RUNAME")

    missing = [
        name
        for name, val in (
            ("EBAY_CLIENT_ID / EBAY_APP_ID", client_id),
            ("EBAY_CLIENT_SECRET / EBAY_CERT_ID", client_secret),
            ("EBAY_RUNAME", runame),
        )
        if _is_placeholder(val)
    ]
    if missing:
        raise OAuthHelperConfigError(
            "Missing or placeholder application credentials: " + ", ".join(missing)
        )
    if "://" in runame or "/" in runame:
        raise OAuthHelperConfigError(
            "EBAY_RUNAME must be the eBay-generated RuName, not a callback URL"
        )
    return {
        "environment": env,
        "site_id": resolved_site,
        "client_id": client_id,
        "client_secret": client_secret,
        "runame": runame,
    }


def _write_private_file(path: Path, content: str) -> None:
    """Create or overwrite a file with restrictive 0o600 permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def requested_scopes_list(*, include_buyer_scopes: bool = False) -> list[str]:
    """Return the requested OAuth scope list for the consent step."""
    scopes = list(SELLER_AVAILABLE_SCOPES)
    if include_buyer_scopes:
        scopes.extend(BUYER_PENDING_SCOPES)
    return scopes


def prepare_consent(
    *,
    source_env: Path = DEFAULT_SOURCE_ENV,
    state_file: Path = DEFAULT_STATE_FILE,
    consent_file: Path = DEFAULT_CONSENT_FILE,
    environment: str | None = None,
    site_id: str | None = None,
    include_buyer_scopes: bool = False,
) -> dict[str, Any]:
    """Generate a CSRF state nonce, persist state, and write the consent URL locally."""
    creds = _resolve_credentials(
        source_env=source_env,
        environment=environment,
        site_id=site_id,
    )
    scopes = requested_scopes_list(include_buyer_scopes=include_buyer_scopes)
    scope_str = join_scopes(scopes)
    state = secrets.token_urlsafe(24)
    consent_url = build_consent_url(
        creds["environment"],
        creds["client_id"],
        creds["runame"],
        state,
        scope=scope_str,
    )
    state_payload = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "environment": creds["environment"],
        "site_id": creds["site_id"],
        "state": state,
        "requested_scopes": scopes,
        "include_buyer_scopes": include_buyer_scopes,
    }
    _write_private_file(state_file, json.dumps(state_payload, indent=2) + "\n")
    _write_private_file(consent_file, consent_url + "\n")

    excluded = [] if include_buyer_scopes else list(BUYER_PENDING_SCOPES)
    return {
        "status": "prepared",
        "environment": creds["environment"],
        "site_id": creds["site_id"],
        "requested_scopes": scopes,
        "excluded_scopes": excluded,
        "state_file": str(state_file),
        "consent_url_file": str(consent_file),
        "browser_consent_required": True,
    }


def _quote_env_value(value: str) -> str:
    """Format a dotenv scalar safely."""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


async def exchange_callback_async(
    callback_or_code: str,
    *,
    source_env: Path = DEFAULT_SOURCE_ENV,
    state_file: Path = DEFAULT_STATE_FILE,
    output_env: Path = DEFAULT_OUTPUT_ENV,
    environment: str | None = None,
    site_id: str | None = None,
    skip_state_check: bool = False,
) -> dict[str, Any]:
    """Exchange an OAuth callback URL or code and write isolated test credentials."""
    raw_value = callback_or_code.strip()
    if not raw_value:
        raise OAuthHelperConfigError("Callback URL or authorization code is empty")

    if not state_file.is_file():
        raise OAuthHelperConfigError(
            f"State file {state_file} not found; run 'prepare' first"
        )
    try:
        state_data = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise OAuthHelperConfigError("Could not read OAuth state file") from exc

    expected_state = str(state_data.get("state") or "")
    env = environment or str(state_data.get("environment") or "") or None
    resolved_site = site_id or str(state_data.get("site_id") or "") or None
    requested_scopes = state_data.get("requested_scopes") or list(
        SELLER_AVAILABLE_SCOPES
    )
    requested_scope_str = join_scopes(requested_scopes)

    params = extract_oauth_callback_params(raw_value)
    if params:
        returned_error = (params.get("error") or [None])[0]
        if returned_error:
            raise OAuthHelperConfigError(
                f"eBay OAuth callback returned error={returned_error!r}"
            )
        returned_state = (params.get("state") or [None])[0]
        if not skip_state_check and returned_state != expected_state:
            raise OAuthHelperConfigError(
                "OAuth callback state mismatch; aborting token exchange"
            )
    elif not skip_state_check and "://" in raw_value:
        raise OAuthHelperConfigError(
            "Callback URL did not contain a valid authorization code"
        )

    code = extract_authorization_code(raw_value)
    if not code:
        raise OAuthHelperConfigError("No authorization code found in input")

    creds = _resolve_credentials(
        source_env=source_env,
        environment=env,
        site_id=resolved_site,
    )

    async with aiohttp.ClientSession() as session:
        client = EbayApiClient(
            session,
            environment=creds["environment"],
            client_id=creds["client_id"],
            client_secret=creds["client_secret"],
            runame=creds["runame"],
            refresh_token=None,
            site_id=creds["site_id"],
        )
        token_payload = await client.async_exchange_authorization_code(code)

    granted_str = resolve_granted_scopes(requested_scope_str, token_payload)
    granted_set = parse_scope_set(granted_str)
    missing_requested = [s for s in requested_scopes if s not in granted_set]
    expires_in = int(token_payload.get("expires_in", 7200))
    expires_at = (
        datetime.now(timezone.utc) + timedelta(seconds=expires_in)
    ).isoformat()

    lines = [
        "# Isolated modern eBay API test grant (gitignored; do not commit)",
        f"EBAY_ENVIRONMENT={_quote_env_value(creds['environment'])}",
        f"EBAY_SITE_ID={_quote_env_value(creds['site_id'])}",
        f"EBAY_CLIENT_ID={_quote_env_value(creds['client_id'])}",
        f"EBAY_CLIENT_SECRET={_quote_env_value(creds['client_secret'])}",
        f"EBAY_RUNAME={_quote_env_value(creds['runame'])}",
        f"EBAY_ACCESS_TOKEN={_quote_env_value(str(token_payload['access_token']))}",
        f"EBAY_REFRESH_TOKEN={_quote_env_value(str(token_payload['refresh_token']))}",
        f"EBAY_ACCESS_TOKEN_EXPIRES_AT={_quote_env_value(expires_at)}",
        f"EBAY_SCOPES={_quote_env_value(granted_str)}",
    ]
    _write_private_file(output_env, "\n".join(lines) + "\n")

    return {
        "status": "exchanged",
        "environment": creds["environment"],
        "site_id": creds["site_id"],
        "output_file": str(output_env),
        "expires_in": expires_in,
        "access_token_expires_at": expires_at,
        "has_refresh_token": bool(token_payload.get("refresh_token")),
        "granted_scopes": sorted(granted_set),
        "missing_requested_scopes": missing_requested,
        "scope_source": (
            "ebay_token_response"
            if isinstance(token_payload.get("scope"), str)
            and token_payload["scope"].strip()
            else "requested_fallback"
        ),
    }


def _read_callback_input(args: argparse.Namespace) -> str:
    if args.callback_url:
        return args.callback_url
    if args.code_file:
        return Path(args.code_file).read_text(encoding="utf-8").strip()
    if not sys.stdin.isatty():
        return sys.stdin.read().strip()
    raise OAuthHelperConfigError(
        "Provide --callback-url, --code-file, or pipe the callback URL via stdin"
    )


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for standalone modern OAuth preparation and code exchange."""
    parser = argparse.ArgumentParser(
        description=(
            "Prepare an isolated modern eBay OAuth consent URL and exchange the "
            "callback into a gitignored test env file."
        )
    )
    sub = parser.add_subparsers(dest="command", required=True)

    prep = sub.add_parser("prepare", help="Generate consent URL and CSRF state.")
    prep.add_argument("--source-env", type=Path, default=DEFAULT_SOURCE_ENV)
    prep.add_argument("--state-file", type=Path, default=DEFAULT_STATE_FILE)
    prep.add_argument("--consent-file", type=Path, default=DEFAULT_CONSENT_FILE)
    prep.add_argument("--environment", default=None)
    prep.add_argument("--site-id", default=None)
    prep.add_argument(
        "--include-buyer-scopes",
        action="store_true",
        help="Include buy.watchlist.read and buy.auction.read (only after eBay approval).",
    )

    exch = sub.add_parser("exchange", help="Exchange callback URL or code for tokens.")
    exch.add_argument("--source-env", type=Path, default=DEFAULT_SOURCE_ENV)
    exch.add_argument("--state-file", type=Path, default=DEFAULT_STATE_FILE)
    exch.add_argument("--output-env", type=Path, default=DEFAULT_OUTPUT_ENV)
    exch.add_argument("--environment", default=None)
    exch.add_argument("--site-id", default=None)
    exch.add_argument("--callback-url", default=None)
    exch.add_argument("--code-file", default=None)
    exch.add_argument(
        "--skip-state-check",
        action="store_true",
        help="Allow raw authorization code input without callback query state.",
    )

    args = parser.parse_args(argv)
    try:
        if args.command == "prepare":
            result = prepare_consent(
                source_env=args.source_env,
                state_file=args.state_file,
                consent_file=args.consent_file,
                environment=args.environment,
                site_id=args.site_id,
                include_buyer_scopes=bool(args.include_buyer_scopes),
            )
            print(json.dumps(result, indent=2))
            return 0

        raw_input = _read_callback_input(args)
        result = asyncio.run(
            exchange_callback_async(
                raw_input,
                source_env=args.source_env,
                state_file=args.state_file,
                output_env=args.output_env,
                environment=args.environment,
                site_id=args.site_id,
                skip_state_check=bool(args.skip_state_check),
            )
        )
        print(json.dumps(result, indent=2))
        return 0
    except (OAuthHelperConfigError, EbayError, OSError) as exc:
        print(
            json.dumps(
                {
                    "status": "error",
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                },
                indent=2,
            ),
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
