"""Tests for modern REST Identity, GraphQL User, dual-identity continuity, and modern-only onboarding."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.ebay import async_setup_entry
from custom_components.ebay.account_identity import (
    AccountBindingState,
    AccountEquivalence,
    AccountIdentifierType,
    AccountIdentity,
    AccountIdentityProvenance,
    IdentityFailureReason,
    async_verify_authenticated_account,
    async_verify_graphql_account_identity,
    async_verify_modern_account_identity,
    compare_account_identities,
    compute_account_unique_id,
)
from custom_components.ebay.clients.scopes import (
    CORE_SCOPE,
    SCOPE_BUY_WATCHLIST_READ,
    SCOPE_IDENTITY_READONLY,
    SCOPE_SELL_LISTING_READ,
    has_any_supported_core_scope,
    has_modern_core_scopes,
    join_scopes,
    missing_scopes_for_options,
    scopes_for_options,
)
from custom_components.ebay.config_flow import EbayConfigFlow
from custom_components.ebay.const import (
    CONF_BUYING_ENABLED,
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_ENVIRONMENT,
    CONF_MODERN_API_ENABLED,
    CONF_OAUTH_SCOPES,
    CONF_RUNAME,
    CONF_SELLING_ENABLED,
    CONF_SITE_ID,
    EBAY_XML_NS,
)
from custom_components.ebay.options_flow import EbayOptionsFlow


def _json_response(payload: Any, status: int = 200) -> MagicMock:
    resp = MagicMock(status=status)
    resp.json = AsyncMock(return_value=payload)
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=resp)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return ctx


def _xml_response(xml_bytes: bytes, status: int = 200) -> MagicMock:
    resp = MagicMock(status=status)
    resp.read = AsyncMock(return_value=xml_bytes)
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=resp)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return ctx


def test_modern_rest_identity_excludes_pii_and_verifies_user_id() -> None:
    session = MagicMock()
    session.get.return_value = _json_response(
        {
            "userId": "u-modern-001",
            "username": "seller_handle",
            "accountType": "BUSINESS",
            "businessAccount": {
                "email": "secret@example.com",
                "primaryPhone": {"number": "555-0199"},
            },
            "address": {"addressLine1": "123 Private Way"},
        }
    )
    identity = asyncio.run(
        async_verify_modern_account_identity(
            session,
            environment="production",
            access_token="tok",
            client_id="app-1",
            site_id="0",
        )
    )
    assert identity.is_verified is True
    assert identity.account_id == "u-modern-001"
    assert identity.identifier_type == AccountIdentifierType.MODERN_USER_ID
    assert identity.provenance == AccountIdentityProvenance.AUTHENTICATED_REST_IDENTITY
    assert identity.username == "seller_handle"
    assert identity.effective_modern_user_id == "u-modern-001"
    assert "secret@example.com" not in str(identity.to_config_entry_dict())
    assert "555-0199" not in str(identity.to_diagnostic_dict())
    assert "u-modern-001" not in str(identity.to_diagnostic_dict())


def test_modern_rest_identity_failures_fail_closed() -> None:
    session = MagicMock()
    session.get.return_value = _json_response({}, status=401)
    res_401 = asyncio.run(
        async_verify_modern_account_identity(
            session, environment="production", access_token="tok"
        )
    )
    assert not res_401.is_verified
    assert res_401.failure_reason == IdentityFailureReason.AUTH_FAILED

    session.get.return_value = _json_response({"username": "no_id"}, status=200)
    res_missing = asyncio.run(
        async_verify_modern_account_identity(
            session, environment="production", access_token="tok"
        )
    )
    assert not res_missing.is_verified
    assert res_missing.failure_reason == IdentityFailureReason.MISSING_IDENTIFIER

    # Empty token, 500, timeout, malformed JSON, non-dict payload
    res_empty = asyncio.run(
        async_verify_modern_account_identity(
            session, environment="production", access_token=" "
        )
    )
    assert res_empty.failure_reason == IdentityFailureReason.AUTH_FAILED

    session.get.return_value = _json_response({}, status=500)
    assert (
        asyncio.run(
            async_verify_modern_account_identity(
                session, environment="production", access_token="tok", site_id="2"
            )
        ).failure_reason
        == IdentityFailureReason.NETWORK_ERROR
    )

    session.get.side_effect = TimeoutError()
    assert (
        asyncio.run(
            async_verify_modern_account_identity(
                session, environment="production", access_token="tok"
            )
        ).failure_reason
        == IdentityFailureReason.TIMEOUT
    )

    session.get.side_effect = None
    session.get.return_value = _json_response(["not-a-dict"], status=200)
    assert (
        asyncio.run(
            async_verify_modern_account_identity(
                session, environment="production", access_token="tok"
            )
        ).failure_reason
        == IdentityFailureReason.MALFORMED_RESPONSE
    )

    session.get.side_effect = ValueError("decode")
    # ValueError is not caught unless json/ClientError -> test aiohttp.ClientError
    import aiohttp

    session.get.side_effect = aiohttp.ClientError("net")
    assert (
        asyncio.run(
            async_verify_modern_account_identity(
                session, environment="production", access_token="tok"
            )
        ).failure_reason
        == IdentityFailureReason.MALFORMED_RESPONSE
    )


def test_graphql_identity_verification_and_failures() -> None:
    import aiohttp

    session = MagicMock()
    session.post.return_value = _json_response(
        {"data": {"user": {"userId": "gql-user-42", "username": "gql_name"}}}
    )
    identity = asyncio.run(
        async_verify_graphql_account_identity(
            session, environment="production", access_token="tok"
        )
    )
    assert identity.is_verified is True
    assert identity.account_id == "gql-user-42"
    assert identity.identifier_type == AccountIdentifierType.MODERN_USER_ID
    assert identity.provenance == AccountIdentityProvenance.AUTHENTICATED_GRAPHQL_USER
    assert identity.is_durable_identifier is True
    assert identity.modern_user_id_pseudonym.startswith("modern_user_")

    assert (
        asyncio.run(
            async_verify_graphql_account_identity(
                session, environment="production", access_token=""
            )
        ).failure_reason
        == IdentityFailureReason.AUTH_FAILED
    )
    session.post.return_value = _json_response({}, status=403)
    assert (
        asyncio.run(
            async_verify_graphql_account_identity(
                session, environment="production", access_token="tok"
            )
        ).failure_reason
        == IdentityFailureReason.AUTH_FAILED
    )
    session.post.return_value = _json_response({}, status=502)
    assert (
        asyncio.run(
            async_verify_graphql_account_identity(
                session, environment="production", access_token="tok"
            )
        ).failure_reason
        == IdentityFailureReason.NETWORK_ERROR
    )
    session.post.side_effect = TimeoutError()
    assert (
        asyncio.run(
            async_verify_graphql_account_identity(
                session, environment="production", access_token="tok"
            )
        ).failure_reason
        == IdentityFailureReason.TIMEOUT
    )
    session.post.side_effect = aiohttp.ClientError("boom")
    assert (
        asyncio.run(
            async_verify_graphql_account_identity(
                session, environment="production", access_token="tok"
            )
        ).failure_reason
        == IdentityFailureReason.MALFORMED_RESPONSE
    )
    session.post.side_effect = None
    session.post.return_value = _json_response({"errors": [{"message": "err"}]})
    assert (
        asyncio.run(
            async_verify_graphql_account_identity(
                session, environment="production", access_token="tok"
            )
        ).failure_reason
        == IdentityFailureReason.MALFORMED_RESPONSE
    )
    session.post.return_value = _json_response({"data": {"user": None}})
    assert (
        asyncio.run(
            async_verify_graphql_account_identity(
                session, environment="production", access_token="tok"
            )
        ).failure_reason
        == IdentityFailureReason.MISSING_IDENTIFIER
    )
    session.post.return_value = _json_response({"data": {"user": {"userId": "  "}}})
    assert (
        asyncio.run(
            async_verify_graphql_account_identity(
                session, environment="production", access_token="tok"
            )
        ).failure_reason
        == IdentityFailureReason.MISSING_IDENTIFIER
    )


def test_modern_only_verification_graphql_fallback_and_dual_fallback() -> None:
    session = MagicMock()
    # REST fails 500, GraphQL succeeds when CORE_SCOPE absent
    session.get.return_value = _json_response({}, status=500)
    session.post.return_value = _json_response(
        {"data": {"user": {"userId": "gql-fb-1", "username": "fb_user"}}}
    )
    ident = asyncio.run(
        async_verify_authenticated_account(
            session,
            environment="production",
            access_token="tok",
            granted_scopes=SCOPE_IDENTITY_READONLY,
        )
    )
    assert ident.is_verified is True
    assert ident.account_id == "gql-fb-1"
    assert ident.provenance == AccountIdentityProvenance.AUTHENTICATED_GRAPHQL_USER

    # When both REST and GraphQL fail in modern-only mode -> fails closed
    session.post.return_value = _json_response({}, status=401)
    failed = asyncio.run(
        async_verify_authenticated_account(
            session,
            environment="production",
            access_token="tok",
            granted_scopes=SCOPE_IDENTITY_READONLY,
        )
    )
    assert not failed.is_verified

    # Dual mode: REST Identity fails 500 while Trading GetUser succeeds -> returns Trading EIAS
    xml = (
        f'<?xml version="1.0" encoding="utf-8"?>'
        f'<GetUserResponse xmlns="{EBAY_XML_NS}">'
        f"<Ack>Success</Ack>"
        f"<User><UserID>legacy_user</UserID><EIASToken>EIAS-ONLY</EIASToken></User>"
        f"</GetUserResponse>"
    ).encode("utf-8")
    session.get.return_value = _json_response({}, status=500)
    session.post.return_value = _xml_response(xml)
    dual_fb = asyncio.run(
        async_verify_authenticated_account(
            session,
            environment="production",
            access_token="tok",
            granted_scopes=join_scopes((CORE_SCOPE, SCOPE_IDENTITY_READONLY)),
        )
    )
    assert dual_fb.is_verified is True
    assert dual_fb.account_id == "EIAS-ONLY"
    assert dual_fb.provenance == AccountIdentityProvenance.AUTHENTICATED_GET_USER


def test_dual_identity_verification_links_eias_and_modern_user_id() -> None:
    session = MagicMock()
    session.get.return_value = _json_response(
        {"userId": "mod-id-1", "username": "renamed_user"}
    )
    xml = (
        f'<?xml version="1.0" encoding="utf-8"?>'
        f'<GetUserResponse xmlns="{EBAY_XML_NS}">'
        f"<Ack>Success</Ack>"
        f"<User><UserID>old_user</UserID><EIASToken>EIAS-XYZ</EIASToken></User>"
        f"</GetUserResponse>"
    ).encode("utf-8")
    session.post.return_value = _xml_response(xml)

    identity = asyncio.run(
        async_verify_authenticated_account(
            session,
            environment="production",
            access_token="tok",
            client_id="app-1",
            granted_scopes=join_scopes((CORE_SCOPE, SCOPE_IDENTITY_READONLY)),
        )
    )
    assert identity.is_verified is True
    assert identity.account_id == "EIAS-XYZ"
    assert identity.identifier_type == AccountIdentifierType.EIASTOKEN
    assert identity.eias_token == "EIAS-XYZ"
    assert identity.modern_user_id == "mod-id-1"
    assert identity.username == "renamed_user"
    assert identity.provenance == AccountIdentityProvenance.DUAL_VERIFIED

    # Roundtrip preserves both durable IDs
    restored = AccountIdentity.from_config_entry_dict(identity.to_config_entry_dict())
    assert restored.effective_eias_token == "EIAS-XYZ"
    assert restored.effective_modern_user_id == "mod-id-1"


def test_modern_only_verification_uses_zero_xml_calls() -> None:
    session = MagicMock()
    session.get.return_value = _json_response(
        {"userId": "mod-only-7", "username": "modern_user"}
    )
    identity = asyncio.run(
        async_verify_authenticated_account(
            session,
            environment="production",
            access_token="tok",
            client_id="app-1",
            granted_scopes=join_scopes(
                (SCOPE_IDENTITY_READONLY, SCOPE_BUY_WATCHLIST_READ)
            ),
        )
    )
    session.post.assert_not_called()
    assert identity.is_verified is True
    assert identity.identifier_type == AccountIdentifierType.MODERN_USER_ID
    assert identity.account_id == "mod-only-7"


def test_identity_comparison_never_equates_bare_eias_to_modern_user_id() -> None:
    eias_id = AccountIdentity(
        environment="production",
        account_id="EIAS-1",
        identifier_type=AccountIdentifierType.EIASTOKEN,
        binding_state=AccountBindingState.VERIFIED,
        verified_at=datetime.now(timezone.utc),
    )
    modern_id = AccountIdentity(
        environment="production",
        account_id="MOD-1",
        identifier_type=AccountIdentifierType.MODERN_USER_ID,
        binding_state=AccountBindingState.VERIFIED,
        verified_at=datetime.now(timezone.utc),
    )
    assert compare_account_identities(eias_id, modern_id) == AccountEquivalence.UNKNOWN

    # Dual-verified identity DOES link matching EIAS and modern_user_id across username change
    dual_id = AccountIdentity(
        environment="production",
        account_id="EIAS-1",
        identifier_type=AccountIdentifierType.EIASTOKEN,
        username="new_handle",
        binding_state=AccountBindingState.VERIFIED,
        provenance=AccountIdentityProvenance.DUAL_VERIFIED,
        verified_at=datetime.now(timezone.utc),
        eias_token="EIAS-1",
        modern_user_id="MOD-1",
    )
    assert compare_account_identities(eias_id, dual_id) == AccountEquivalence.SAME
    assert compare_account_identities(modern_id, dual_id) == AccountEquivalence.SAME

    # Conflicting modern_user_id on same EIAS fails closed as DIFFERENT
    conflicting_dual = AccountIdentity(
        environment="production",
        account_id="EIAS-1",
        identifier_type=AccountIdentifierType.EIASTOKEN,
        binding_state=AccountBindingState.VERIFIED,
        verified_at=datetime.now(timezone.utc),
        eias_token="EIAS-1",
        modern_user_id="MOD-OTHER",
    )
    assert (
        compare_account_identities(dual_id, conflicting_dual)
        == AccountEquivalence.DIFFERENT
    )


def test_compute_account_unique_id_separates_modern_namespace() -> None:
    assert (
        compute_account_unique_id(
            "production",
            "abc",
            identifier_type=AccountIdentifierType.EIASTOKEN,
        )
        == "production:abc"
    )
    assert (
        compute_account_unique_id(
            "production",
            "abc",
            identifier_type=AccountIdentifierType.MODERN_USER_ID,
        )
        == "production:modern:abc"
    )


def test_modern_scopes_and_options_upgrade_helpers() -> None:
    assert not has_modern_core_scopes(CORE_SCOPE)
    modern_grant = join_scopes((SCOPE_IDENTITY_READONLY, SCOPE_BUY_WATCHLIST_READ))
    assert has_modern_core_scopes(modern_grant)
    assert has_any_supported_core_scope(modern_grant)
    assert has_any_supported_core_scope(CORE_SCOPE)
    assert not has_any_supported_core_scope(
        "https://api.ebay.com/oauth/api_scope/commerce.feedback"
    )

    # Default scopes_for_options unchanged unless CONF_MODERN_API_ENABLED is set
    assert scopes_for_options({CONF_BUYING_ENABLED: True}) == CORE_SCOPE
    upgraded = scopes_for_options(
        {
            CONF_BUYING_ENABLED: True,
            CONF_SELLING_ENABLED: False,
            CONF_MODERN_API_ENABLED: True,
        }
    )
    assert SCOPE_IDENTITY_READONLY in upgraded
    assert SCOPE_BUY_WATCHLIST_READ in upgraded
    assert SCOPE_SELL_LISTING_READ not in upgraded

    missing = missing_scopes_for_options(
        CORE_SCOPE,
        {
            CONF_MODERN_API_ENABLED: True,
            CONF_BUYING_ENABLED: True,
            CONF_SELLING_ENABLED: False,
        },
    )
    assert CONF_MODERN_API_ENABLED in missing


def test_modern_only_config_flow_onboarding_and_setup_entry(hass: Any) -> None:
    """Modern-only account (without CORE_SCOPE) completes onboarding and setup_entry."""
    flow = EbayConfigFlow()
    flow.hass = hass
    flow.context = {"source": "user"}
    flow._data = {
        CONF_ENVIRONMENT: "production",
        CONF_CLIENT_ID: "app-1",
        CONF_CLIENT_SECRET: "sec-1",
        CONF_RUNAME: "runame-1",
        CONF_SITE_ID: "0",
    }
    flow._requested_scopes = CORE_SCOPE
    modern_scopes = join_scopes((SCOPE_IDENTITY_READONLY, SCOPE_BUY_WATCHLIST_READ))
    modern_identity = AccountIdentity(
        environment="production",
        client_id="app-1",
        account_id="mod-u-99",
        identifier_type=AccountIdentifierType.MODERN_USER_ID,
        username="modern_buyer",
        binding_state=AccountBindingState.VERIFIED,
        provenance=AccountIdentityProvenance.AUTHENTICATED_REST_IDENTITY,
        verified_at=datetime.now(timezone.utc),
        modern_user_id="mod-u-99",
    )

    with patch(
        "custom_components.ebay.config_flow.async_verify_authenticated_account",
        AsyncMock(return_value=modern_identity),
    ):
        result = asyncio.run(
            flow.async_oauth_create_entry(
                {
                    "auth_implementation": "ebay:production:app-1",
                    "token": {
                        "access_token": "acc",
                        "refresh_token": "ref",
                        "expires_in": 7200,
                        "scope": modern_scopes,
                    },
                }
            )
        )
    assert result["type"] == "create_entry"
    assert result["title"] == "eBay (modern_buyer)"
    assert set(result["data"][CONF_OAUTH_SCOPES].split()) == {
        SCOPE_IDENTITY_READONLY,
        SCOPE_BUY_WATCHLIST_READ,
    }

    # Also verify async_setup_entry accepts modern-only scopes without CORE_SCOPE
    entry = MockConfigEntry(
        domain="ebay",
        entry_id="entry-mod-1",
        data=dict(result["data"]),
        options={},
    )
    entry.add_to_hass(hass)
    with (
        patch(
            "custom_components.ebay.coordinator.EbayDataUpdateCoordinator.async_config_entry_first_refresh",
            AsyncMock(),
        ),
        patch.object(hass.config_entries, "async_forward_entry_setups", AsyncMock()),
    ):
        assert asyncio.run(async_setup_entry(hass, entry)) is True


def test_options_flow_modern_toggle_triggers_reauth_when_scopes_missing(
    hass: Any,
) -> None:
    entry = MockConfigEntry(
        domain="ebay",
        entry_id="entry-1",
        data={CONF_OAUTH_SCOPES: CORE_SCOPE},
        options={},
    )
    entry.add_to_hass(hass)
    flow = EbayOptionsFlow(entry)
    flow.hass = hass
    asyncio.run(
        flow.async_step_general({"poll_interval": 30, CONF_MODERN_API_ENABLED: True})
    )
    with patch.object(hass.config_entries.flow, "async_init", AsyncMock()):
        res = asyncio.run(flow.async_step_save())
    assert res["type"] == "create_entry"
    assert (
        CONF_MODERN_API_ENABLED not in res["data"]
    )  # live options preserved until reauth
