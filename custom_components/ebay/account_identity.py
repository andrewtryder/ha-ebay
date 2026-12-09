"""Canonical eBay Account Identity and Multi-Account Isolation Models.

Establishes typed, verified account identity bindings for multiple eBay accounts
under one Home Assistant installation, ensuring complete token, entity, and state
isolation across accounts using the same or different developer applications.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import unicodedata
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from typing import Any

import aiohttp
from homeassistant.config_entries import ConfigEntry

from .clients.endpoints import endpoints_for
from .clients.http import basic_auth_header as _basic_auth_header
from .clients.scopes import CORE_SCOPE, SCOPE_IDENTITY_READONLY, parse_scope_set
from .clients.trading import COMPATIBILITY_LEVEL
from .marketplace import accept_language_for_site, marketplace_id_for_site
from .const import (
    AUTH_MODE_MODERN_ONLY,
    CONF_ACCOUNT_IDENTITY,
    CONF_AUTH_MODE,
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_ENVIRONMENT,
    CONF_OAUTH_SCOPES,
    CONF_REAUTH_GENERATION,
    CONF_SITE_ID,
    EBAY_XML_NS,
)
from .parsers.trading_builders import build_get_user_xml

_LOGGER = logging.getLogger(__name__)

# Timeout for user-initiated account identity verification
DEFAULT_IDENTITY_VERIFICATION_TIMEOUT = 15.0


def _is_valid_durable_id(value: Any) -> bool:
    """Return True when value is a clean, non-empty, printable durable identifier."""
    if not isinstance(value, str):
        return False
    clean = value.strip()
    if not clean or len(clean) > 256:
        return False
    for ch in clean:
        if ch.isspace():
            return False
        code = ord(ch)
        if code < 32 or (127 <= code <= 159):
            return False
        if unicodedata.category(ch) in ("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp", "Zs"):
            return False
    return True


def pseudonymize_identifier(val: str | None, prefix: str = "user") -> str:
    """Return a deterministic, privacy-preserving 12-char SHA-256 pseudonym."""
    if not val:
        return ""
    digest = hashlib.sha256(
        f"ebay_parity_salt:{val.strip()}".encode("utf-8")
    ).hexdigest()[:12]
    return f"{prefix}_{digest}"


class AccountIdentifierType(StrEnum):
    """Classification of the underlying eBay account identifier."""

    EIASTOKEN = "eias_token"  # Immutable encrypted account token from Trading XML
    MODERN_USER_ID = "modern_user_id"  # Immutable userId from Identity / GraphQL User
    USER_ID = "user_id"  # Trading XML UserID (mutable display handle)
    LEGACY_APP_ENVIRONMENT = "legacy_app_environment"  # Legacy environment:client_id
    UNKNOWN = "unknown"


class AccountIdentityProvenance(StrEnum):
    """Source of account identity evidence."""

    AUTHENTICATED_GET_USER = "authenticated_get_user"  # Live authenticated XML GetUser
    AUTHENTICATED_REST_IDENTITY = "authenticated_rest_identity"  # REST Identity getUser
    AUTHENTICATED_GRAPHQL_USER = "authenticated_graphql_user"  # GraphQL CurrentUser
    DUAL_VERIFIED = "dual_verified"  # Both EIASToken and modern userId verified
    LEGACY_MIGRATION = "legacy_migration"  # Preserved from pre-M9 ConfigEntry
    UNVERIFIED_OFFLINE = "unverified_offline"  # Offline fixture or synthetic mock


class AccountBindingState(StrEnum):
    """Binding lifecycle state for an account config entry."""

    VERIFIED = "verified"  # Positively bound to an authenticated eBay account
    LEGACY_COMPATIBLE = "legacy_compatible"  # Preserved pre-M9 legacy entry
    UNVERIFIED = "unverified"  # Unverified or pending identification
    CONFLICT = "conflict"  # Conflicting account binding detected (e.g. at reauth)
    FAILED = "failed"  # Verification attempt failed


class IdentityFailureReason(StrEnum):
    """Safe symbolic reason codes for account verification failures."""

    NONE = "none"
    NETWORK_ERROR = "network_error"
    TIMEOUT = "timeout"
    AUTH_FAILED = "auth_failed"
    MALFORMED_RESPONSE = "malformed_response"
    MISSING_IDENTIFIER = "missing_identifier"
    ACCOUNT_MISMATCH = "account_mismatch"
    DUPLICATE_ACCOUNT = "duplicate_account"
    UNKNOWN = "unknown"


class AccountEquivalence(StrEnum):
    """Result of comparing two eBay account identities."""

    SAME = "same"  # Proven matching durable authenticated account identifier
    DIFFERENT = "different"  # Proven conflicting durable identifiers within verified environment
    UNKNOWN = (
        "unknown"  # Missing, incompatible, mutable, or insufficient identity evidence
    )


@dataclass(frozen=True)
class AccountIdentity:
    """Canonical representation of an authenticated eBay account binding."""

    entry_id: str | None = None
    environment: str = "production"
    client_id: str = ""
    account_id: str | None = (
        None  # Primary durable identifier: EIASToken or modern userId
    )
    identifier_type: AccountIdentifierType = AccountIdentifierType.UNKNOWN
    username: str | None = None  # Observed public display username
    binding_state: AccountBindingState = AccountBindingState.UNVERIFIED
    provenance: AccountIdentityProvenance = AccountIdentityProvenance.UNVERIFIED_OFFLINE
    verified_at: datetime | None = None
    failure_reason: IdentityFailureReason = IdentityFailureReason.NONE
    reauth_generation: int = 0
    eias_token: str | None = None
    modern_user_id: str | None = None

    @property
    def is_verified(self) -> bool:
        """Return True if account binding is actively verified and internally consistent."""
        if self.binding_state != AccountBindingState.VERIFIED:
            return False
        if not _is_valid_durable_id(self.account_id):
            return False
        if self.identifier_type == AccountIdentifierType.UNKNOWN:
            return False
        clean_id = str(self.account_id).strip()
        if (
            self.identifier_type == AccountIdentifierType.EIASTOKEN
            and self.eias_token is not None
            and self.eias_token.strip() != clean_id
        ):
            return False
        if (
            self.identifier_type == AccountIdentifierType.MODERN_USER_ID
            and self.modern_user_id is not None
            and self.modern_user_id.strip() != clean_id
        ):
            return False
        return True

    @property
    def effective_eias_token(self) -> str | None:
        """Return the durable EIASToken when available."""
        if self.eias_token and self.eias_token.strip():
            return self.eias_token.strip()
        if (
            self.identifier_type == AccountIdentifierType.EIASTOKEN
            and self.account_id
            and self.account_id.strip()
        ):
            return self.account_id.strip()
        return None

    @property
    def effective_modern_user_id(self) -> str | None:
        """Return the durable modern userId when available."""
        if self.modern_user_id and self.modern_user_id.strip():
            return self.modern_user_id.strip()
        if (
            self.identifier_type == AccountIdentifierType.MODERN_USER_ID
            and self.account_id
            and self.account_id.strip()
        ):
            return self.account_id.strip()
        return None

    @property
    def is_durable_identifier(self) -> bool:
        """Return True when the primary identifier is an immutable eBay ID."""
        return self.identifier_type in (
            AccountIdentifierType.EIASTOKEN,
            AccountIdentifierType.MODERN_USER_ID,
        ) and bool(self.account_id)

    @property
    def account_id_pseudonym(self) -> str:
        """Return privacy-preserving SHA-256 pseudonym for the stable account ID."""
        return pseudonymize_identifier(self.account_id, prefix="account")

    @property
    def modern_user_id_pseudonym(self) -> str:
        """Return privacy-preserving SHA-256 pseudonym for the modern userId."""
        return pseudonymize_identifier(
            self.effective_modern_user_id, prefix="modern_user"
        )

    @property
    def username_pseudonym(self) -> str:
        """Return privacy-preserving SHA-256 pseudonym for display username."""
        return pseudonymize_identifier(self.username, prefix="user")

    def to_config_entry_dict(self) -> dict[str, Any]:
        """Serialize into a JSON-compatible dictionary for ConfigEntry.data storage."""
        payload: dict[str, Any] = {
            "entry_id": self.entry_id,
            "environment": self.environment,
            "client_id": self.client_id,
            "account_id": self.account_id,
            "identifier_type": str(self.identifier_type),
            "username": self.username,
            "binding_state": str(self.binding_state),
            "provenance": str(self.provenance),
            "verified_at": self.verified_at.isoformat() if self.verified_at else None,
            "failure_reason": str(self.failure_reason),
            "reauth_generation": self.reauth_generation,
        }
        if self.eias_token is not None:
            payload["eias_token"] = self.eias_token
        if self.modern_user_id is not None:
            payload["modern_user_id"] = self.modern_user_id
        return payload

    def to_diagnostic_dict(self) -> dict[str, Any]:
        """Return a privacy-safe diagnostic summary with pseudonyms (no raw credentials)."""
        return {
            "environment": self.environment,
            "account_id_pseudonym": self.account_id_pseudonym,
            "modern_user_id_pseudonym": self.modern_user_id_pseudonym,
            "username_pseudonym": self.username_pseudonym,
            "identifier_type": str(self.identifier_type),
            "binding_state": str(self.binding_state),
            "provenance": str(self.provenance),
            "is_verified": self.is_verified,
            "verified_at": self.verified_at.isoformat() if self.verified_at else None,
            "failure_reason": str(self.failure_reason),
            "reauth_generation": self.reauth_generation,
        }

    @classmethod
    def from_config_entry_dict(
        cls,
        data: dict[str, Any] | None,
        *,
        fallback_entry_id: str | None = None,
        fallback_environment: str = "production",
        fallback_client_id: str = "",
        fallback_reauth_generation: int = 0,
    ) -> AccountIdentity:
        """Deserialize from stored ConfigEntry.data dictionary with safe fallback."""
        if not isinstance(data, dict):
            return cls(
                entry_id=fallback_entry_id,
                environment=fallback_environment,
                client_id=fallback_client_id,
                binding_state=AccountBindingState.LEGACY_COMPATIBLE,
                provenance=AccountIdentityProvenance.LEGACY_MIGRATION,
                reauth_generation=fallback_reauth_generation,
            )

        verified_at: datetime | None = None
        raw_verified_at = data.get("verified_at")
        if isinstance(raw_verified_at, str) and raw_verified_at.strip():
            try:
                verified_at = datetime.fromisoformat(raw_verified_at)
            except ValueError:
                pass

        try:
            id_type = AccountIdentifierType(
                str(data.get("identifier_type", AccountIdentifierType.UNKNOWN))
            )
        except ValueError:
            id_type = AccountIdentifierType.UNKNOWN

        try:
            b_state = AccountBindingState(
                str(data.get("binding_state", AccountBindingState.UNVERIFIED))
            )
        except ValueError:
            b_state = AccountBindingState.UNVERIFIED

        try:
            prov = AccountIdentityProvenance(
                str(
                    data.get("provenance", AccountIdentityProvenance.UNVERIFIED_OFFLINE)
                )
            )
        except ValueError:
            prov = AccountIdentityProvenance.UNVERIFIED_OFFLINE

        try:
            fail_reason = IdentityFailureReason(
                str(data.get("failure_reason", IdentityFailureReason.NONE))
            )
        except ValueError:
            fail_reason = IdentityFailureReason.NONE

        return cls(
            entry_id=data.get("entry_id") or fallback_entry_id,
            environment=data.get("environment") or fallback_environment,
            client_id=data.get("client_id") or fallback_client_id,
            account_id=data.get("account_id"),
            identifier_type=id_type,
            username=data.get("username"),
            binding_state=b_state,
            provenance=prov,
            verified_at=verified_at,
            failure_reason=fail_reason,
            reauth_generation=int(
                data.get("reauth_generation", fallback_reauth_generation)
            ),
            eias_token=data.get("eias_token"),
            modern_user_id=data.get("modern_user_id"),
        )


def compute_account_unique_id(
    environment: str,
    account_id: str,
    *,
    identifier_type: AccountIdentifierType = AccountIdentifierType.EIASTOKEN,
) -> str:
    """Return the canonical ConfigEntry unique ID for a verified eBay account.

    Format:
    - Legacy/dual EIASToken: ``<environment>:<account_id>`` (preserved unchanged)
    - Modern-only userId: ``<environment>:modern:<user_id>``
    """
    clean_env = (environment or "production").strip().lower()
    clean_id = (account_id or "").strip()
    if identifier_type == AccountIdentifierType.MODERN_USER_ID:
        return f"{clean_env}:modern:{clean_id}"
    return f"{clean_env}:{clean_id}"


def get_entry_account_identity(entry: ConfigEntry) -> AccountIdentity:
    """Extract or construct the canonical AccountIdentity for a ConfigEntry."""
    entry_data = getattr(entry, "data", {}) or {}
    stored_data = entry_data.get(CONF_ACCOUNT_IDENTITY)
    raw_gen = entry_data.get(CONF_REAUTH_GENERATION, 0)
    reauth_gen = (
        raw_gen if isinstance(raw_gen, int) and not isinstance(raw_gen, bool) else 0
    )

    entry_id = getattr(entry, "entry_id", None)
    if isinstance(stored_data, dict):
        return AccountIdentity.from_config_entry_dict(
            stored_data,
            fallback_entry_id=entry_id,
            fallback_environment=entry_data.get(CONF_ENVIRONMENT, "production"),
            fallback_client_id=entry_data.get(CONF_CLIENT_ID, ""),
            fallback_reauth_generation=reauth_gen,
        )

    # Legacy pre-M9 entry fallback
    return AccountIdentity(
        entry_id=entry_id,
        environment=entry_data.get(CONF_ENVIRONMENT, "production"),
        client_id=entry_data.get(CONF_CLIENT_ID, ""),
        account_id=None,
        identifier_type=AccountIdentifierType.LEGACY_APP_ENVIRONMENT,
        username=None,
        binding_state=AccountBindingState.LEGACY_COMPATIBLE,
        provenance=AccountIdentityProvenance.LEGACY_MIGRATION,
        verified_at=None,
        failure_reason=IdentityFailureReason.NONE,
        reauth_generation=reauth_gen,
    )


def is_displayable_username(username: str | None) -> bool:
    """Return True if username is a legitimate human-readable display handle.

    Rejects None, empty, excessively long strings (>32 chars), opaque hexadecimal
    hashes (e.g. 32-character or 64-character hex digests), strings containing
    pipe/delimiter characters, and identifiers with known opaque prefixes.
    """
    if not username or not isinstance(username, str):
        return False
    clean = username.strip()
    if len(clean) < 1 or len(clean) > 32:
        return False
    # Reject opaque hex hashes (e.g. 32-hex MD5/UUID hash or 64-hex SHA)
    if len(clean) in (32, 64) and all(c in "0123456789abcdefABCDEF" for c in clean):
        return False
    # Reject strings containing delimiter markers used in opaque tokens/UUIDs
    if any(c in clean for c in "|;/#&%=?"):
        return False
    # Valid eBay username characters: alphanumeric, dots, underscores, hyphens
    return all(c.isalnum() or c in "._-" for c in clean)


def compare_account_identities(
    identity_a: AccountIdentity | None,
    identity_b: AccountIdentity | None,
) -> AccountEquivalence:
    """Evaluate account identity equivalence with explicit three-state semantics.

    Distinguishes:
    - SAME: Proven matching durable authenticated account identifier
      (EIASToken or modern userId, or dual-verified matching pair).
    - DIFFERENT: Proven conflicting durable identifiers within the same verified environment.
    - UNKNOWN: Missing, incompatible, mutable, or insufficient identity evidence.

    Fails closed:
    - Never compares EIASToken directly against modern userId unless one identity
      holds dual-verified continuity for both identifier spaces.
    - Rejects mutable UserID comparisons as UNKNOWN (usernames can change or be reassigned).
    - Rejects unverified, failed, or None identities as UNKNOWN.
    - Requires matching environment. Different environments are DIFFERENT.
    """
    if identity_a is None or identity_b is None:
        return AccountEquivalence.UNKNOWN

    if not identity_a.is_verified or not identity_b.is_verified:
        return AccountEquivalence.UNKNOWN

    if identity_a.environment.strip().lower() != identity_b.environment.strip().lower():
        return AccountEquivalence.DIFFERENT

    eias_a = identity_a.effective_eias_token
    eias_b = identity_b.effective_eias_token
    modern_a = identity_a.effective_modern_user_id
    modern_b = identity_b.effective_modern_user_id

    if eias_a and eias_b:
        if eias_a != eias_b:
            return AccountEquivalence.DIFFERENT
        if modern_a and modern_b and modern_a != modern_b:
            return AccountEquivalence.DIFFERENT
        return AccountEquivalence.SAME

    if modern_a and modern_b:
        return (
            AccountEquivalence.SAME
            if modern_a == modern_b
            else AccountEquivalence.DIFFERENT
        )

    # Heterogeneous (EIASToken-only vs modern userId-only without dual link) or
    # mutable USER_ID / LEGACY_APP_ENVIRONMENT cannot establish equality or inequality.
    return AccountEquivalence.UNKNOWN


def is_same_account(
    identity_a: AccountIdentity | None,
    identity_b: AccountIdentity | None,
) -> bool:
    """Evaluate whether two account identities represent proven same account."""
    return compare_account_identities(identity_a, identity_b) == AccountEquivalence.SAME


def merge_verified_reauth_identity(
    existing: AccountIdentity,
    fresh: AccountIdentity,
) -> AccountIdentity:
    """Merge a newly verified reauth identity onto an existing verified identity.

    Preserves the existing durable primary identifier and entity continuity while
    retaining or upgrading dual-verified ``eias_token`` / ``modern_user_id`` links.
    """
    if compare_account_identities(existing, fresh) != AccountEquivalence.SAME:
        raise ValueError("Cannot merge non-equivalent account identities")

    eias_token = existing.effective_eias_token or fresh.effective_eias_token
    modern_user_id = existing.effective_modern_user_id or fresh.effective_modern_user_id

    if existing.is_durable_identifier:
        account_id = existing.account_id
        identifier_type = existing.identifier_type
    else:
        account_id = fresh.account_id
        identifier_type = fresh.identifier_type

    if eias_token and modern_user_id:
        provenance = AccountIdentityProvenance.DUAL_VERIFIED
    elif existing.provenance == AccountIdentityProvenance.DUAL_VERIFIED:
        provenance = AccountIdentityProvenance.DUAL_VERIFIED
    else:
        provenance = fresh.provenance

    return AccountIdentity(
        entry_id=existing.entry_id or fresh.entry_id,
        environment=existing.environment,
        client_id=fresh.client_id or existing.client_id,
        account_id=account_id,
        identifier_type=identifier_type,
        username=fresh.username or existing.username,
        binding_state=AccountBindingState.VERIFIED,
        provenance=provenance,
        verified_at=fresh.verified_at or datetime.now(timezone.utc),
        failure_reason=IdentityFailureReason.NONE,
        reauth_generation=existing.reauth_generation,
        eias_token=eias_token,
        modern_user_id=modern_user_id,
    )


async def async_verify_modern_account_identity(
    session: aiohttp.ClientSession,
    *,
    environment: str,
    access_token: str,
    client_id: str = "",
    site_id: str = "0",
    timeout_seconds: float = DEFAULT_IDENTITY_VERIFICATION_TIMEOUT,
) -> AccountIdentity:
    """Verify authenticated eBay account identity via REST Identity ``getUser``.

    Extracts only the immutable ``userId`` and current ``username`` without
    retaining any PII fields (email, phone, address, legal name).
    """
    if not access_token or not access_token.strip():
        return AccountIdentity(
            environment=environment,
            client_id=client_id,
            binding_state=AccountBindingState.FAILED,
            failure_reason=IdentityFailureReason.AUTH_FAILED,
        )

    endpoints = endpoints_for(environment)
    headers = {
        "Authorization": f"Bearer {access_token.strip()}",
        "Accept": "application/json",
    }
    accept_lang = accept_language_for_site(str(site_id))
    if accept_lang:
        headers["Accept-Language"] = accept_lang

    try:
        async with session.get(
            endpoints.identity,
            headers=headers,
            timeout=aiohttp.ClientTimeout(total=timeout_seconds),
            allow_redirects=False,
        ) as resp:
            if resp.status in (401, 403):
                return AccountIdentity(
                    environment=environment,
                    client_id=client_id,
                    binding_state=AccountBindingState.FAILED,
                    failure_reason=IdentityFailureReason.AUTH_FAILED,
                )
            if resp.status != 200:
                return AccountIdentity(
                    environment=environment,
                    client_id=client_id,
                    binding_state=AccountBindingState.FAILED,
                    failure_reason=IdentityFailureReason.NETWORK_ERROR,
                )
            payload = await resp.json(content_type=None)
    except (TimeoutError, asyncio.TimeoutError):
        return AccountIdentity(
            environment=environment,
            client_id=client_id,
            binding_state=AccountBindingState.FAILED,
            failure_reason=IdentityFailureReason.TIMEOUT,
        )
    except (aiohttp.ClientError, json.JSONDecodeError, UnicodeDecodeError):
        return AccountIdentity(
            environment=environment,
            client_id=client_id,
            binding_state=AccountBindingState.FAILED,
            failure_reason=IdentityFailureReason.MALFORMED_RESPONSE,
        )

    if not isinstance(payload, dict):
        return AccountIdentity(
            environment=environment,
            client_id=client_id,
            binding_state=AccountBindingState.FAILED,
            failure_reason=IdentityFailureReason.MALFORMED_RESPONSE,
        )

    raw_user_id = payload.get("userId")
    if not isinstance(raw_user_id, str) or not raw_user_id.strip():
        return AccountIdentity(
            environment=environment,
            client_id=client_id,
            binding_state=AccountBindingState.FAILED,
            failure_reason=IdentityFailureReason.MISSING_IDENTIFIER,
        )
    if not _is_valid_durable_id(raw_user_id):
        return AccountIdentity(
            environment=environment,
            client_id=client_id,
            binding_state=AccountBindingState.FAILED,
            failure_reason=IdentityFailureReason.MALFORMED_RESPONSE,
        )
    modern_user_id = raw_user_id.strip()
    raw_username = payload.get("username")
    username = (
        raw_username.strip()
        if isinstance(raw_username, str) and raw_username.strip()
        else None
    )
    return AccountIdentity(
        environment=environment,
        client_id=client_id,
        account_id=modern_user_id,
        identifier_type=AccountIdentifierType.MODERN_USER_ID,
        username=username,
        binding_state=AccountBindingState.VERIFIED,
        provenance=AccountIdentityProvenance.AUTHENTICATED_REST_IDENTITY,
        verified_at=datetime.now(timezone.utc),
        failure_reason=IdentityFailureReason.NONE,
        modern_user_id=modern_user_id,
    )


async def async_verify_graphql_account_identity(
    session: aiohttp.ClientSession,
    *,
    environment: str,
    access_token: str,
    client_id: str = "",
    site_id: str = "0",
    timeout_seconds: float = DEFAULT_IDENTITY_VERIFICATION_TIMEOUT,
) -> AccountIdentity:
    """Verify authenticated eBay account identity via GraphQL ``user`` query."""
    if not access_token or not access_token.strip():
        return AccountIdentity(
            environment=environment,
            client_id=client_id,
            binding_state=AccountBindingState.FAILED,
            failure_reason=IdentityFailureReason.AUTH_FAILED,
        )
    marketplace = marketplace_id_for_site(str(site_id)) or "EBAY_US"
    endpoints = endpoints_for(environment)
    headers = {
        "Authorization": f"Bearer {access_token.strip()}",
        "X-EBAY-C-MARKETPLACE-ID": marketplace,
        "Content-Type": "application/json",
    }
    body = {
        "query": "query CurrentUser { user { userId username } }",
        "operationName": "CurrentUser",
        "variables": {},
    }
    try:
        async with session.post(
            endpoints.graphql,
            headers=headers,
            json=body,
            timeout=aiohttp.ClientTimeout(total=timeout_seconds),
            allow_redirects=False,
        ) as resp:
            if resp.status in (401, 403):
                return AccountIdentity(
                    environment=environment,
                    client_id=client_id,
                    binding_state=AccountBindingState.FAILED,
                    failure_reason=IdentityFailureReason.AUTH_FAILED,
                )
            if resp.status != 200:
                return AccountIdentity(
                    environment=environment,
                    client_id=client_id,
                    binding_state=AccountBindingState.FAILED,
                    failure_reason=IdentityFailureReason.NETWORK_ERROR,
                )
            payload = await resp.json(content_type=None)
    except (TimeoutError, asyncio.TimeoutError):
        return AccountIdentity(
            environment=environment,
            client_id=client_id,
            binding_state=AccountBindingState.FAILED,
            failure_reason=IdentityFailureReason.TIMEOUT,
        )
    except (aiohttp.ClientError, json.JSONDecodeError, UnicodeDecodeError):
        return AccountIdentity(
            environment=environment,
            client_id=client_id,
            binding_state=AccountBindingState.FAILED,
            failure_reason=IdentityFailureReason.MALFORMED_RESPONSE,
        )

    if not isinstance(payload, dict):
        return AccountIdentity(
            environment=environment,
            client_id=client_id,
            binding_state=AccountBindingState.FAILED,
            failure_reason=IdentityFailureReason.MALFORMED_RESPONSE,
        )
    errors = payload.get("errors")
    if errors:
        auth_codes = {
            "UNAUTHENTICATED",
            "INVALID_TOKEN",
            "TOKEN_EXPIRED",
            "EXPIRED_TOKEN",
            "FORBIDDEN",
            "PERMISSION_DENIED",
            "ACCESS_DENIED",
            "INSUFFICIENT_SCOPE",
            "UNAUTHORIZED_SCOPE",
            "UNAUTHORIZED",
        }
        is_auth_err = False
        if isinstance(errors, list):
            for err in errors:
                if not isinstance(err, dict):
                    continue
                ext = err.get("extensions") or {}
                if not isinstance(ext, dict):
                    ext = {}
                if ext.get("httpStatus") in (401, 403) or ext.get("status") in (
                    401,
                    403,
                ):
                    is_auth_err = True
                    break
                for key in ("code", "classification", "errorCode"):
                    val = ext.get(key) or err.get(key)
                    if isinstance(val, str) and val.strip().upper() in auth_codes:
                        is_auth_err = True
                        break
        return AccountIdentity(
            environment=environment,
            client_id=client_id,
            binding_state=AccountBindingState.FAILED,
            failure_reason=(
                IdentityFailureReason.AUTH_FAILED
                if is_auth_err
                else IdentityFailureReason.MALFORMED_RESPONSE
            ),
        )
    data = payload.get("data")
    user = data.get("user") if isinstance(data, dict) else None
    if not isinstance(user, dict):
        return AccountIdentity(
            environment=environment,
            client_id=client_id,
            binding_state=AccountBindingState.FAILED,
            failure_reason=IdentityFailureReason.MISSING_IDENTIFIER,
        )
    raw_user_id = user.get("userId")
    if not isinstance(raw_user_id, str) or not raw_user_id.strip():
        return AccountIdentity(
            environment=environment,
            client_id=client_id,
            binding_state=AccountBindingState.FAILED,
            failure_reason=IdentityFailureReason.MISSING_IDENTIFIER,
        )
    if not _is_valid_durable_id(raw_user_id):
        return AccountIdentity(
            environment=environment,
            client_id=client_id,
            binding_state=AccountBindingState.FAILED,
            failure_reason=IdentityFailureReason.MALFORMED_RESPONSE,
        )
    modern_user_id = raw_user_id.strip()
    raw_username = user.get("username")
    username = (
        raw_username.strip()
        if isinstance(raw_username, str) and raw_username.strip()
        else None
    )
    return AccountIdentity(
        environment=environment,
        client_id=client_id,
        account_id=modern_user_id,
        identifier_type=AccountIdentifierType.MODERN_USER_ID,
        username=username,
        binding_state=AccountBindingState.VERIFIED,
        provenance=AccountIdentityProvenance.AUTHENTICATED_GRAPHQL_USER,
        verified_at=datetime.now(timezone.utc),
        failure_reason=IdentityFailureReason.NONE,
        modern_user_id=modern_user_id,
    )


async def async_verify_authenticated_account(
    session: aiohttp.ClientSession,
    *,
    environment: str,
    access_token: str,
    client_id: str = "",
    site_id: str = "0",
    timeout_seconds: float = DEFAULT_IDENTITY_VERIFICATION_TIMEOUT,
    granted_scopes: str | set[str] | None = None,
    allow_trading_xml: bool = True,
) -> AccountIdentity:
    """Verify authenticated eBay account identity using authorized modern or XML APIs.

    - When ``allow_trading_xml=False`` (zero-XML runtime policy), never invokes
      Trading ``GetUser`` even if ``CORE_SCOPE`` is present (e.g. retained for
      REST Browse enrichment), verifying via REST Identity ``getUser`` with
      GraphQL ``user`` fallback.
    - Without ``commerce.identity.readonly``, uses Trading ``GetUser`` (preserving
      existing ``EIASToken`` verification) when Trading XML is allowed.
    - With both ``commerce.identity.readonly`` and ``CORE_SCOPE`` (and XML allowed),
      performs transitional dual-identity verification linking ``EIASToken`` and
      modern ``userId`` for the same authenticated token.
    - With ``commerce.identity.readonly`` only (no ``CORE_SCOPE``), uses REST
      Identity ``getUser`` (with GraphQL ``user`` fallback) and zero XML calls.
    """
    if not allow_trading_xml:
        if granted_scopes is not None:
            scope_set = (
                granted_scopes
                if isinstance(granted_scopes, set)
                else parse_scope_set(granted_scopes)
            )
            if SCOPE_IDENTITY_READONLY not in scope_set:
                return AccountIdentity(
                    environment=environment,
                    client_id=client_id,
                    binding_state=AccountBindingState.FAILED,
                    failure_reason=IdentityFailureReason.AUTH_FAILED,
                )
        modern_identity = await async_verify_modern_account_identity(
            session,
            environment=environment,
            access_token=access_token,
            client_id=client_id,
            site_id=site_id,
            timeout_seconds=timeout_seconds,
        )
        if modern_identity.is_verified:
            return modern_identity
        gql_identity = await async_verify_graphql_account_identity(
            session,
            environment=environment,
            access_token=access_token,
            client_id=client_id,
            site_id=site_id,
            timeout_seconds=timeout_seconds,
        )
        if gql_identity.is_verified:
            return gql_identity
        return modern_identity

    if granted_scopes is None:
        return await _async_verify_trading_get_user(
            session,
            environment=environment,
            access_token=access_token,
            client_id=client_id,
            site_id=site_id,
            timeout_seconds=timeout_seconds,
        )

    scope_set = (
        granted_scopes
        if isinstance(granted_scopes, set)
        else parse_scope_set(granted_scopes)
    )
    has_identity_scope = SCOPE_IDENTITY_READONLY in scope_set
    has_legacy_core = CORE_SCOPE in scope_set

    if not has_identity_scope and not has_legacy_core:
        return AccountIdentity(
            environment=environment,
            client_id=client_id,
            binding_state=AccountBindingState.FAILED,
            failure_reason=IdentityFailureReason.AUTH_FAILED,
        )

    if not has_identity_scope:
        return await _async_verify_trading_get_user(
            session,
            environment=environment,
            access_token=access_token,
            client_id=client_id,
            site_id=site_id,
            timeout_seconds=timeout_seconds,
        )

    modern_identity = await async_verify_modern_account_identity(
        session,
        environment=environment,
        access_token=access_token,
        client_id=client_id,
        site_id=site_id,
        timeout_seconds=timeout_seconds,
    )
    if not modern_identity.is_verified and not has_legacy_core:
        gql_identity = await async_verify_graphql_account_identity(
            session,
            environment=environment,
            access_token=access_token,
            client_id=client_id,
            site_id=site_id,
            timeout_seconds=timeout_seconds,
        )
        if gql_identity.is_verified:
            return gql_identity
        return modern_identity

    if not has_legacy_core:
        return modern_identity

    # Dual-verification: link Trading EIASToken + modern userId with the same token.
    trading_identity = await _async_verify_trading_get_user(
        session,
        environment=environment,
        access_token=access_token,
        client_id=client_id,
        site_id=site_id,
        timeout_seconds=timeout_seconds,
    )
    if (
        trading_identity.is_verified
        and trading_identity.identifier_type == AccountIdentifierType.EIASTOKEN
    ):
        if modern_identity.is_verified and modern_identity.modern_user_id:
            return AccountIdentity(
                environment=environment,
                client_id=client_id,
                account_id=trading_identity.account_id,
                identifier_type=AccountIdentifierType.EIASTOKEN,
                username=modern_identity.username or trading_identity.username,
                binding_state=AccountBindingState.VERIFIED,
                provenance=AccountIdentityProvenance.DUAL_VERIFIED,
                verified_at=datetime.now(timezone.utc),
                failure_reason=IdentityFailureReason.NONE,
                eias_token=trading_identity.account_id,
                modern_user_id=modern_identity.modern_user_id,
            )
        return trading_identity
    if modern_identity.is_verified:
        return modern_identity
    return trading_identity


async def _async_verify_trading_get_user(
    session: aiohttp.ClientSession,
    *,
    environment: str,
    access_token: str,
    client_id: str = "",
    site_id: str = "0",
    timeout_seconds: float = DEFAULT_IDENTITY_VERIFICATION_TIMEOUT,
) -> AccountIdentity:
    """Verify authenticated eBay account identity via an explicit, read-only GetUser call."""
    if not access_token or not access_token.strip():
        return AccountIdentity(
            environment=environment,
            client_id=client_id,
            binding_state=AccountBindingState.FAILED,
            failure_reason=IdentityFailureReason.AUTH_FAILED,
        )

    endpoints = endpoints_for(environment)
    xml_request = build_get_user_xml()
    headers = {
        "Content-Type": "text/xml;charset=UTF-8",
        "X-EBAY-API-COMPATIBILITY-LEVEL": COMPATIBILITY_LEVEL,
        "X-EBAY-API-CALL-NAME": "GetUser",
        "X-EBAY-API-SITEID": str(site_id),
        "X-EBAY-API-IAF-TOKEN": access_token.strip(),
    }

    try:
        async with session.post(
            endpoints.trading,
            headers=headers,
            data=xml_request.encode("utf-8"),
            timeout=aiohttp.ClientTimeout(total=timeout_seconds),
            allow_redirects=False,
        ) as resp:
            if resp.status in (401, 403):
                return AccountIdentity(
                    environment=environment,
                    client_id=client_id,
                    binding_state=AccountBindingState.FAILED,
                    failure_reason=IdentityFailureReason.AUTH_FAILED,
                )
            if resp.status != 200:
                return AccountIdentity(
                    environment=environment,
                    client_id=client_id,
                    binding_state=AccountBindingState.FAILED,
                    failure_reason=IdentityFailureReason.NETWORK_ERROR,
                )
            content = await resp.read()
    except (TimeoutError, asyncio.TimeoutError):
        _LOGGER.warning("Account identity verification timed out")
        return AccountIdentity(
            environment=environment,
            client_id=client_id,
            binding_state=AccountBindingState.FAILED,
            failure_reason=IdentityFailureReason.TIMEOUT,
        )
    except aiohttp.ClientError as err:
        _LOGGER.warning(
            "Account identity verification network error: %s", type(err).__name__
        )
        return AccountIdentity(
            environment=environment,
            client_id=client_id,
            binding_state=AccountBindingState.FAILED,
            failure_reason=IdentityFailureReason.NETWORK_ERROR,
        )

    # Parse and validate response structure fail-closed
    try:
        root = ET.fromstring(content)
    except ET.ParseError:
        return AccountIdentity(
            environment=environment,
            client_id=client_id,
            binding_state=AccountBindingState.FAILED,
            failure_reason=IdentityFailureReason.MALFORMED_RESPONSE,
        )

    # Qualified root check
    expected_root = f"{{{EBAY_XML_NS}}}GetUserResponse"
    if root.tag != expected_root:
        return AccountIdentity(
            environment=environment,
            client_id=client_id,
            binding_state=AccountBindingState.FAILED,
            failure_reason=IdentityFailureReason.MALFORMED_RESPONSE,
        )

    # Ack status check in expected namespace
    ack_elem = root.find(f"{{{EBAY_XML_NS}}}Ack")
    if ack_elem is None or not ack_elem.text:
        return AccountIdentity(
            environment=environment,
            client_id=client_id,
            binding_state=AccountBindingState.FAILED,
            failure_reason=IdentityFailureReason.MALFORMED_RESPONSE,
        )
    ack = ack_elem.text.strip()
    if ack not in ("Success", "Warning"):
        return AccountIdentity(
            environment=environment,
            client_id=client_id,
            binding_state=AccountBindingState.FAILED,
            failure_reason=IdentityFailureReason.MALFORMED_RESPONSE,
        )

    # Fatal errors check even alongside Ack=Success/Warning
    errors_elems = [
        e for e in root.iter() if e.tag in (f"{{{EBAY_XML_NS}}}Errors", "Errors")
    ]
    for err_container in errors_elems:
        sev_elem = err_container.find(f"{{{EBAY_XML_NS}}}SeverityCode")
        if sev_elem is None:
            sev_elem = err_container.find("SeverityCode")
        severity = (
            (sev_elem.text or "").strip().lower()
            if sev_elem is not None and sev_elem.text
            else ""
        )
        if severity == "error":
            return AccountIdentity(
                environment=environment,
                client_id=client_id,
                binding_state=AccountBindingState.FAILED,
                failure_reason=IdentityFailureReason.AUTH_FAILED,
            )

    # Locate direct User element (namespaced or local)
    direct_users = root.findall(f"{{{EBAY_XML_NS}}}User")
    if not direct_users:
        direct_users = root.findall("User")
    if len(direct_users) != 1:
        return AccountIdentity(
            environment=environment,
            client_id=client_id,
            binding_state=AccountBindingState.FAILED,
            failure_reason=IdentityFailureReason.MISSING_IDENTIFIER
            if len(direct_users) == 0
            else IdentityFailureReason.MALFORMED_RESPONSE,
        )
    user_elem = direct_users[0]

    # Reject structurally inconsistent XML with nested or impostor User elements anywhere.
    # Match the exact local name "User" (namespaced or not). A suffix match would
    # wrongly count legitimate GetUser children such as <NewUser>.
    all_users = [e for e in root.iter() if e.tag in (f"{{{EBAY_XML_NS}}}User", "User")]
    if len(all_users) != 1:
        return AccountIdentity(
            environment=environment,
            client_id=client_id,
            binding_state=AccountBindingState.FAILED,
            failure_reason=IdentityFailureReason.MALFORMED_RESPONSE,
        )

    # UserID is required and must be non-empty direct child in expected namespace
    userid_elem = user_elem.find(f"{{{EBAY_XML_NS}}}UserID")
    if userid_elem is None:
        userid_elem = user_elem.find("UserID")
    if userid_elem is None or not userid_elem.text or not userid_elem.text.strip():
        return AccountIdentity(
            environment=environment,
            client_id=client_id,
            binding_state=AccountBindingState.FAILED,
            failure_reason=IdentityFailureReason.MISSING_IDENTIFIER,
        )
    username = userid_elem.text.strip()

    # Prefer stable EIASToken if present in User element; fall back to UserID
    eias_elem = user_elem.find(f"{{{EBAY_XML_NS}}}EIASToken")
    if eias_elem is None:
        eias_elem = user_elem.find("EIASToken")
    raw_eias = (
        eias_elem.text.strip() if eias_elem is not None and eias_elem.text else ""
    )
    if eias_elem is not None and eias_elem.text and not _is_valid_durable_id(raw_eias):
        return AccountIdentity(
            environment=environment,
            client_id=client_id,
            binding_state=AccountBindingState.FAILED,
            failure_reason=IdentityFailureReason.MALFORMED_RESPONSE,
        )
    if raw_eias:
        account_id = raw_eias
        id_type = AccountIdentifierType.EIASTOKEN
    else:
        account_id = username
        id_type = AccountIdentifierType.USER_ID

    return AccountIdentity(
        environment=environment,
        client_id=client_id,
        account_id=account_id,
        identifier_type=id_type,
        username=username,
        binding_state=AccountBindingState.VERIFIED,
        provenance=AccountIdentityProvenance.AUTHENTICATED_GET_USER,
        verified_at=datetime.now(timezone.utc),
        failure_reason=IdentityFailureReason.NONE,
        eias_token=raw_eias or None,
    )


async def async_verify_entry_existing_identity(
    session: aiohttp.ClientSession,
    entry: ConfigEntry,
    *,
    timeout_seconds: float = DEFAULT_IDENTITY_VERIFICATION_TIMEOUT,
) -> AccountIdentity:
    """Attempt read-only verification of an existing entry's authenticated identity.

    Uses stored access_token, falling back to a token refresh if the access token
    has expired. Fails closed with an unverified AccountIdentity if verification fails.
    """
    entry_data = getattr(entry, "data", {}) or {}
    token = entry_data.get("token")
    environment = entry_data.get(CONF_ENVIRONMENT, "production")
    client_id = entry_data.get(CONF_CLIENT_ID, "")
    site_id = entry_data.get(CONF_SITE_ID, "0")

    if not isinstance(token, dict):
        return AccountIdentity(
            entry_id=getattr(entry, "entry_id", None),
            environment=environment,
            client_id=client_id,
            binding_state=AccountBindingState.FAILED,
            failure_reason=IdentityFailureReason.MISSING_IDENTIFIER,
        )

    access_token = token.get("access_token")
    entry_scopes = entry_data.get(CONF_OAUTH_SCOPES)
    entry_options = getattr(entry, "options", {}) or {}
    entry_auth_mode = entry_options.get(CONF_AUTH_MODE) or entry_data.get(
        CONF_AUTH_MODE
    )
    allow_trading_xml = entry_auth_mode != AUTH_MODE_MODERN_ONLY
    entry_options = getattr(entry, "options", {}) or {}
    entry_auth_mode = entry_options.get(CONF_AUTH_MODE) or entry_data.get(
        CONF_AUTH_MODE
    )
    allow_trading_xml = entry_auth_mode != AUTH_MODE_MODERN_ONLY
    if access_token and isinstance(access_token, str) and access_token.strip():
        kwargs: dict[str, Any] = {
            "environment": environment,
            "access_token": access_token,
            "client_id": client_id,
            "site_id": site_id,
            "timeout_seconds": timeout_seconds,
            "allow_trading_xml": allow_trading_xml,
        }
        if entry_scopes is not None:
            kwargs["granted_scopes"] = entry_scopes
        identity = await async_verify_authenticated_account(session, **kwargs)
        if identity.is_verified:
            return identity

    # If access token was expired/rejected, attempt token refresh if credentials are present
    refresh_token = token.get("refresh_token")
    client_secret = entry_data.get(CONF_CLIENT_SECRET)

    if (
        refresh_token
        and isinstance(refresh_token, str)
        and refresh_token.strip()
        and client_id
        and client_secret
    ):
        endpoints = endpoints_for(environment)
        headers = {
            "Authorization": _basic_auth_header(client_id, client_secret),
            "Content-Type": "application/x-www-form-urlencoded",
        }
        data = {
            "grant_type": "refresh_token",
            "refresh_token": refresh_token.strip(),
        }
        new_access_token = None
        try:
            async with session.post(
                endpoints.token,
                headers=headers,
                data=data,
                timeout=aiohttp.ClientTimeout(total=timeout_seconds),
                allow_redirects=False,
            ) as resp:
                if resp.status != 200:
                    _LOGGER.debug(
                        "Account identity token refresh rejected: HTTP %s",
                        resp.status,
                    )
                else:
                    payload = await resp.json(content_type=None)
                    if isinstance(payload, dict):
                        new_access_token = payload.get("access_token")
                    if (
                        not isinstance(new_access_token, str)
                        or not new_access_token.strip()
                    ):
                        _LOGGER.debug(
                            "Account identity token refresh returned no usable access token"
                        )
                        new_access_token = None
        except (
            aiohttp.ClientError,
            TimeoutError,
            json.JSONDecodeError,
            UnicodeDecodeError,
        ) as err:
            _LOGGER.debug(
                "Account identity token refresh failed: %s", type(err).__name__
            )
            new_access_token = None

        if new_access_token is not None:
            kwargs_refresh: dict[str, Any] = {
                "environment": environment,
                "access_token": new_access_token,
                "client_id": client_id,
                "site_id": site_id,
                "timeout_seconds": timeout_seconds,
                "allow_trading_xml": allow_trading_xml,
            }
            if entry_scopes is not None:
                kwargs_refresh["granted_scopes"] = entry_scopes
            refreshed_identity = await async_verify_authenticated_account(
                session, **kwargs_refresh
            )
            if refreshed_identity.is_verified:
                return refreshed_identity
            _LOGGER.debug(
                "Account identity verification after token refresh failed: reason=%s",
                refreshed_identity.failure_reason,
            )

    return AccountIdentity(
        entry_id=getattr(entry, "entry_id", None),
        environment=environment,
        client_id=client_id,
        binding_state=AccountBindingState.FAILED,
        failure_reason=IdentityFailureReason.AUTH_FAILED,
    )
