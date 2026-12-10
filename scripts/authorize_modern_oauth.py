#!/usr/bin/env python3
"""Standalone, isolated OAuth helper for modern eBay API verification.

Prepares an OAuth Authorization Code consent URL for the maintainer's own eBay
developer application (without touching Home Assistant storage or mutating
`.env`) and exchanges the returned callback URL into an isolated gitignored
`.env.modern-test` file.

Security invariants:
- OAuth state is cryptographically random (256-bit), time-limited, validated in
  constant time, and strictly single-use (consumed before token exchange).
- Callback origin and redirect path are verified against the configured redirect
  URL before token exchange.
- Callback URLs and authorization codes are accepted only via hidden TTY prompt,
  stdin pipe, or a 0600 local file (never via CLI process arguments).
- Secrets, authorization codes, state tokens, and raw OAuth responses are never
  printed to stdout or stderr.
- State and credential files are verified gitignored when inside the repository
  and created atomically with 0600 permissions.
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timedelta, UTC
import getpass
import hmac
import json
import os
from pathlib import Path
import secrets
import stat
import subprocess
import sys
from typing import Any
import unicodedata
from urllib.parse import parse_qs, urlparse

import aiohttp

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from custom_components.ebay.api import EbayApiClient  # noqa: E402
from custom_components.ebay.clients.endpoints import (  # noqa: E402
    build_consent_url,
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

BUYER_OPTIONAL_SCOPES: tuple[str, ...] = (
    SCOPE_BUY_WATCHLIST_READ,
    SCOPE_BUY_AUCTION_READ,
)
# Backward-compatible alias retained for scripts/tests.
BUYER_PENDING_SCOPES = BUYER_OPTIONAL_SCOPES

DEFAULT_SOURCE_ENV = Path(".env")
DEFAULT_STATE_FILE = Path(".env.modern-test.state")
DEFAULT_CONSENT_FILE = Path(".parity_reports/consent_url.local.txt")
DEFAULT_OUTPUT_ENV = Path(".env.modern-test")
DEFAULT_STATE_TTL_SECONDS = 600
MAX_STATE_TTL_SECONDS = 3600

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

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


def _has_disallowed_identifier_chars(value: str) -> bool:
    for ch in value:
        if ch.isspace():
            return True
        code = ord(ch)
        if code < 32 or (127 <= code <= 159):
            return True
        if unicodedata.category(ch) in {"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp", "Zs"}:
            return True
    return False


def _parse_and_validate_callback_origin(
    url: str, *, environment: str
) -> tuple[str, str]:
    """Validate the configured redirect URL and return ``(origin, normalized_path)``."""
    _ = environment
    text = url.strip()
    if not text:
        raise OAuthHelperConfigError(
            "EBAY_CALLBACK_URL (or --expected-callback-url) is required for callback origin verification"
        )
    if _is_placeholder(text):
        raise OAuthHelperConfigError("Callback URL cannot be a placeholder value")
    parsed = urlparse(text)
    if parsed.username is not None or parsed.password is not None:
        raise OAuthHelperConfigError(
            "Callback URL must not include embedded credentials"
        )
    if parsed.query or parsed.fragment:
        raise OAuthHelperConfigError(
            "Configured callback base URL must not contain query parameters or fragments"
        )
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if not host or not parsed.netloc:
        raise OAuthHelperConfigError(
            "Configured callback URL must include scheme and host"
        )
    if scheme != "https" and not (scheme == "http" and host in _LOOPBACK_HOSTS):
        raise OAuthHelperConfigError(
            "Configured callback URL must use https (http is allowed only for loopback hosts)"
        )
    origin = f"{scheme}://{parsed.netloc.lower()}"
    path = parsed.path.rstrip("/") or "/"
    return origin, path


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
    expected_callback_url: str | None = None,
    require_callback_url: bool = True,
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
    callback_url = (
        expected_callback_url.strip()
        if expected_callback_url is not None
        else _get("EBAY_CALLBACK_URL", "EBAY_REDIRECT_URL")
    )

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
    if (
        "://" in runame
        or "/" in runame
        or _has_disallowed_identifier_chars(runame)
        or runame == client_id
    ):
        raise OAuthHelperConfigError(
            "EBAY_RUNAME must be the eBay-generated RuName, not a callback URL or Client ID"
        )
    if _has_disallowed_identifier_chars(client_id) or "://" in client_id:
        raise OAuthHelperConfigError("EBAY_CLIENT_ID format is invalid")

    callback_origin = ""
    callback_path = "/"
    if require_callback_url or callback_url:
        callback_origin, callback_path = _parse_and_validate_callback_origin(
            callback_url, environment=env
        )

    return {
        "environment": env,
        "site_id": resolved_site,
        "client_id": client_id,
        "client_secret": client_secret,
        "runame": runame,
        "callback_origin": callback_origin,
        "callback_path": callback_path,
    }


def _matches_repo_gitignore_policy(rel_path: Path) -> bool:
    """Fallback ignore check matching the repo `.gitignore` patterns."""
    name = rel_path.name
    if name == ".env" or name.startswith(".env.") or ".local." in name:
        return True
    parts = rel_path.parts
    return ".parity_reports" in parts


def _ensure_gitignored_if_in_repo(path: Path) -> None:
    """Refuse to write secret or state files to a non-ignored path inside the repo."""
    repo_root = Path(_REPO_ROOT).resolve()
    parent_resolved = path.parent.resolve()
    candidate_resolved = parent_resolved / path.name
    if not candidate_resolved.is_relative_to(repo_root):
        return
    rel = candidate_resolved.relative_to(repo_root)
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "check-ignore", "-q", str(rel)],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if proc.returncode == 0:
            return
        if proc.returncode == 1:
            raise OAuthHelperConfigError(
                f"Refusing to write private OAuth file to non-gitignored path: {rel}"
            )
    except OSError:
        pass
    if not _matches_repo_gitignore_policy(rel):
        raise OAuthHelperConfigError(
            f"Refusing to write private OAuth file to non-gitignored path: {rel}"
        )


def _mkdir_private(directory: Path) -> None:
    """Create parent directories, setting 0o700 on newly created leaf directories."""
    if directory.exists():
        if directory.is_symlink() or not directory.is_dir():
            raise OAuthHelperConfigError(
                "Target parent directory is not a regular directory"
            )
        return
    missing_parts: list[Path] = []
    cur = directory
    while not cur.exists():
        missing_parts.append(cur)
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    for part in reversed(missing_parts):
        os.makedirs(part, mode=0o700, exist_ok=True)
        try:
            os.chmod(part, 0o700)
        except OSError:
            pass


def _write_private_file(path: Path, content: str) -> None:
    """Create or atomically overwrite a file with restrictive 0o600 permissions."""
    if path.is_symlink():
        raise OAuthHelperConfigError("Refusing to write to a symbolic link")
    _ensure_gitignored_if_in_repo(path)
    _mkdir_private(path.parent)

    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    tmp_path = path.parent / f".{path.name}.tmp.{secrets.token_hex(8)}"
    fd = os.open(tmp_path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except Exception:
        try:
            os.unlink(tmp_path)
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
    expected_callback_url: str | None = None,
    include_buyer_scopes: bool = False,
    state_ttl_seconds: int = DEFAULT_STATE_TTL_SECONDS,
) -> dict[str, Any]:
    """Generate a cryptographic time-limited state, persist it, and write consent URL."""
    if state_ttl_seconds < 60 or state_ttl_seconds > MAX_STATE_TTL_SECONDS:
        raise OAuthHelperConfigError(
            f"state_ttl_seconds must be between 60 and {MAX_STATE_TTL_SECONDS}"
        )
    creds = _resolve_credentials(
        source_env=source_env,
        environment=environment,
        site_id=site_id,
        expected_callback_url=expected_callback_url,
        require_callback_url=True,
    )
    scopes = requested_scopes_list(include_buyer_scopes=include_buyer_scopes)
    scope_str = join_scopes(scopes)
    state = secrets.token_urlsafe(32)
    consent_url = build_consent_url(
        creds["environment"],
        creds["client_id"],
        creds["runame"],
        state,
        scope=scope_str,
    )
    now = datetime.now(UTC)
    expires_at = now + timedelta(seconds=state_ttl_seconds)
    state_payload = {
        "created_at": now.isoformat(),
        "expires_at": expires_at.isoformat(),
        "used": False,
        "environment": creds["environment"],
        "site_id": creds["site_id"],
        "state": state,
        "requested_scopes": scopes,
        "include_buyer_scopes": include_buyer_scopes,
        "expected_callback_origin": creds["callback_origin"],
        "expected_callback_path": creds["callback_path"],
    }
    _write_private_file(state_file, json.dumps(state_payload, indent=2) + "\n")
    _write_private_file(consent_file, consent_url + "\n")

    excluded = [] if include_buyer_scopes else list(BUYER_PENDING_SCOPES)
    return {
        "status": "prepared",
        "environment": creds["environment"],
        "site_id": creds["site_id"],
        "expected_callback_origin": creds["callback_origin"],
        "expected_callback_path": creds["callback_path"],
        "expires_at": expires_at.isoformat(),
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


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _validate_callback_url(
    raw_value: str,
    *,
    expected_state: str,
    expected_origin: str,
    expected_path: str,
) -> str:
    """Validate callback origin, path, constant-time state, and extract auth code."""
    parsed = urlparse(raw_value.strip())
    if parsed.username is not None or parsed.password is not None:
        raise OAuthHelperConfigError("Callback URL must not include credentials")
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").lower()
    if not scheme or not host or not parsed.netloc:
        raise OAuthHelperConfigError(
            "Full redirected callback URL with origin, state, and code is required"
        )
    actual_origin = f"{scheme}://{parsed.netloc.lower()}"
    actual_path = parsed.path.rstrip("/") or "/"
    if actual_origin != expected_origin or actual_path != expected_path:
        raise OAuthHelperConfigError(
            "OAuth callback origin or redirect path does not match configured redirect URL"
        )

    query = parse_qs(parsed.query, keep_blank_values=False)
    returned_error = (query.get("error") or [None])[0]
    if returned_error:
        safe_err = (
            returned_error.strip()
            if all(c.isalnum() or c in "_-." for c in returned_error.strip())
            else "oauth_error"
        )
        raise OAuthHelperConfigError(f"eBay OAuth callback returned error={safe_err!r}")

    returned_state = (query.get("state") or [None])[0]
    if not isinstance(returned_state, str) or not returned_state:
        raise OAuthHelperConfigError(
            "OAuth callback URL is missing the required state parameter"
        )
    if not hmac.compare_digest(returned_state, expected_state):
        raise OAuthHelperConfigError(
            "OAuth callback state mismatch; aborting token exchange"
        )

    code = (query.get("code") or [None])[0]
    if not isinstance(code, str) or not code.strip():
        raise OAuthHelperConfigError("No authorization code found in callback URL")
    return code.strip()


async def exchange_callback_async(
    callback_url: str,
    *,
    source_env: Path = DEFAULT_SOURCE_ENV,
    state_file: Path = DEFAULT_STATE_FILE,
    output_env: Path = DEFAULT_OUTPUT_ENV,
    consent_file: Path | None = None,
    environment: str | None = None,
    site_id: str | None = None,
) -> dict[str, Any]:
    """Validate callback origin/state (single-use, TTL-checked) and exchange for tokens."""
    raw_value = callback_url.strip()
    if not raw_value:
        raise OAuthHelperConfigError("Callback URL input is empty")

    if state_file.is_symlink() or not state_file.is_file():
        raise OAuthHelperConfigError(
            f"State file {state_file} not found or invalid; run 'prepare' first"
        )
    try:
        state_data = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise OAuthHelperConfigError("Could not read OAuth state file") from exc
    if not isinstance(state_data, dict):
        raise OAuthHelperConfigError("Invalid OAuth state file format")

    if state_data.get("used") is True:
        raise OAuthHelperConfigError(
            "OAuth state has already been used; run 'prepare' again"
        )

    expected_state = str(state_data.get("state") or "")
    if not expected_state:
        raise OAuthHelperConfigError(
            "OAuth state is missing or already consumed; run 'prepare' again"
        )

    now = datetime.now(UTC)
    expires_at = _parse_iso_utc(state_data.get("expires_at"))
    if expires_at is None:
        created_at = _parse_iso_utc(state_data.get("created_at"))
        if created_at is not None:
            expires_at = created_at + timedelta(seconds=DEFAULT_STATE_TTL_SECONDS)
    if expires_at is None or now >= expires_at:
        try:
            state_file.unlink(missing_ok=True)
        except OSError:
            pass
        raise OAuthHelperConfigError("OAuth state has expired; run 'prepare' again")

    expected_origin = str(state_data.get("expected_callback_origin") or "").lower()
    expected_path = str(state_data.get("expected_callback_path") or "/")
    if not expected_origin:
        raise OAuthHelperConfigError(
            "OAuth state is missing expected callback origin; run 'prepare' again"
        )

    env = environment or str(state_data.get("environment") or "") or None
    resolved_site = site_id or str(state_data.get("site_id") or "") or None
    requested_scopes = state_data.get("requested_scopes") or list(
        SELLER_AVAILABLE_SCOPES
    )
    requested_scope_str = join_scopes(requested_scopes)

    code = _validate_callback_url(
        raw_value,
        expected_state=expected_state,
        expected_origin=expected_origin,
        expected_path=expected_path,
    )

    creds = _resolve_credentials(
        source_env=source_env,
        environment=env,
        site_id=resolved_site,
        require_callback_url=False,
    )

    # Consume state atomically BEFORE making the token-exchange HTTP request so a
    # failed or replayed exchange can never reuse the same state token.
    consumed_payload = {
        **state_data,
        "used": True,
        "used_at": now.isoformat(),
        "state": "",
    }
    _write_private_file(state_file, json.dumps(consumed_payload, indent=2) + "\n")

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
    expires_at_token = (datetime.now(UTC) + timedelta(seconds=expires_in)).isoformat()

    lines = [
        "# Isolated modern eBay API test grant (gitignored; do not commit)",
        f"EBAY_ENVIRONMENT={_quote_env_value(creds['environment'])}",
        f"EBAY_SITE_ID={_quote_env_value(creds['site_id'])}",
        f"EBAY_CLIENT_ID={_quote_env_value(creds['client_id'])}",
        f"EBAY_CLIENT_SECRET={_quote_env_value(creds['client_secret'])}",
        f"EBAY_RUNAME={_quote_env_value(creds['runame'])}",
        f"EBAY_ACCESS_TOKEN={_quote_env_value(str(token_payload['access_token']))}",
        f"EBAY_REFRESH_TOKEN={_quote_env_value(str(token_payload['refresh_token']))}",
        f"EBAY_ACCESS_TOKEN_EXPIRES_AT={_quote_env_value(expires_at_token)}",
        f"EBAY_SCOPES={_quote_env_value(granted_str)}",
    ]
    _write_private_file(output_env, "\n".join(lines) + "\n")

    # Remove transient OAuth artifacts once the isolated grant file is written.
    try:
        state_file.unlink(missing_ok=True)
    except OSError:
        pass
    if consent_file is not None and not consent_file.is_symlink():
        try:
            consent_file.unlink(missing_ok=True)
        except OSError:
            pass

    return {
        "status": "exchanged",
        "environment": creds["environment"],
        "site_id": creds["site_id"],
        "output_file": str(output_env),
        "expires_in": expires_in,
        "access_token_expires_at": expires_at_token,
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
    """Read the redirected callback URL without ever accepting CLI process arguments."""
    if args.code_file:
        code_path = Path(args.code_file)
        if code_path.is_symlink() or not code_path.is_file():
            raise OAuthHelperConfigError(
                "Callback input file must be an existing regular file (not a symlink)"
            )
        if os.name == "posix":
            mode = stat.S_IMODE(os.stat(code_path).st_mode)
            if mode & 0o077:
                raise OAuthHelperConfigError(
                    "Callback input file permissions are too permissive; require 0600 (chmod 600)"
                )
        value = code_path.read_text(encoding="utf-8").strip()
        if getattr(args, "delete_code_file", False):
            try:
                code_path.unlink(missing_ok=True)
            except OSError:
                pass
        return value
    if not sys.stdin.isatty():
        return sys.stdin.read().strip()
    return getpass.getpass(
        "Paste redirected eBay callback URL (input hidden): "
    ).strip()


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
    prep.add_argument("--expected-callback-url", default=None)
    prep.add_argument("--state-ttl", type=int, default=DEFAULT_STATE_TTL_SECONDS)
    prep.add_argument(
        "--include-buyer-scopes",
        action="store_true",
        help=(
            "Include optional buy.watchlist.read and buy.auction.read scopes "
            "(off by default; requires an eBay Application Growth Check per keyset)."
        ),
    )

    exch = sub.add_parser(
        "exchange",
        help=(
            "Exchange redirected callback URL (read via hidden TTY prompt, stdin "
            "pipe, or 0600 --code-file) for tokens."
        ),
    )
    exch.add_argument("--source-env", type=Path, default=DEFAULT_SOURCE_ENV)
    exch.add_argument("--state-file", type=Path, default=DEFAULT_STATE_FILE)
    exch.add_argument("--output-env", type=Path, default=DEFAULT_OUTPUT_ENV)
    exch.add_argument("--consent-file", type=Path, default=None)
    exch.add_argument("--environment", default=None)
    exch.add_argument("--site-id", default=None)
    exch.add_argument("--code-file", default=None)
    exch.add_argument(
        "--delete-code-file",
        action="store_true",
        help="Delete --code-file immediately after reading the callback URL.",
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
                expected_callback_url=args.expected_callback_url,
                include_buyer_scopes=bool(args.include_buyer_scopes),
                state_ttl_seconds=int(args.state_ttl),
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
                consent_file=args.consent_file,
                environment=args.environment,
                site_id=args.site_id,
            )
        )
        print(json.dumps(result, indent=2))
        return 0
    except OAuthHelperConfigError as exc:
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
    except (EbayError, OSError) as exc:
        safe_message = (
            "OAuth token exchange failed"
            if isinstance(exc, EbayError)
            else "Local file error while handling OAuth state or credentials"
        )
        print(
            json.dumps(
                {
                    "status": "error",
                    "error_type": type(exc).__name__,
                    "error": safe_message,
                },
                indent=2,
            ),
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
