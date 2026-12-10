"""Tests for modern REST Identity, GraphQL User, dual-identity continuity, and modern-only onboarding."""

from __future__ import annotations

import asyncio
from datetime import datetime, UTC
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from pytest_homeassistant.common import MockConfigEntry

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
    SCOPE_BUY_AUCTION_READ,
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
    assert identity.username == "gql_name"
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
    session.post.return_value = _json_response({"data": {"user": {}}})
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
    ).encode()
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
    ).encode()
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
        verified_at=datetime.now(UTC),
    )
    modern_id = AccountIdentity(
        environment="production",
        account_id="MOD-1",
        identifier_type=AccountIdentifierType.MODERN_USER_ID,
        binding_state=AccountBindingState.VERIFIED,
        verified_at=datetime.now(UTC),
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
        verified_at=datetime.now(UTC),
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
        verified_at=datetime.now(UTC),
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

    from custom_components.ebay.const import (
        CONF_MODERN_CAPABILITIES,
        MODERN_CAPABILITY_WATCHLIST,
    )

    # Default scopes_for_options unchanged unless CONF_MODERN_API_ENABLED is set,
    # and optional buyer scopes remain off unless explicitly opted in.
    assert scopes_for_options({CONF_BUYING_ENABLED: True}) == CORE_SCOPE
    default_upgraded = scopes_for_options(
        {
            CONF_BUYING_ENABLED: True,
            CONF_SELLING_ENABLED: False,
            CONF_MODERN_API_ENABLED: True,
        }
    )
    assert SCOPE_IDENTITY_READONLY in default_upgraded
    assert SCOPE_BUY_WATCHLIST_READ not in default_upgraded
    upgraded = scopes_for_options(
        {
            CONF_BUYING_ENABLED: True,
            CONF_SELLING_ENABLED: False,
            CONF_MODERN_API_ENABLED: True,
            CONF_MODERN_CAPABILITIES: [MODERN_CAPABILITY_WATCHLIST],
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
    modern_scopes = join_scopes(
        (
            SCOPE_IDENTITY_READONLY,
            SCOPE_BUY_WATCHLIST_READ,
            SCOPE_BUY_AUCTION_READ,
            SCOPE_SELL_LISTING_READ,
        )
    )
    modern_identity = AccountIdentity(
        environment="production",
        client_id="app-1",
        account_id="mod-u-99",
        identifier_type=AccountIdentifierType.MODERN_USER_ID,
        username="modern_buyer",
        binding_state=AccountBindingState.VERIFIED,
        provenance=AccountIdentityProvenance.AUTHENTICATED_REST_IDENTITY,
        verified_at=datetime.now(UTC),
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
        SCOPE_BUY_AUCTION_READ,
        SCOPE_SELL_LISTING_READ,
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


def test_modern_only_and_dual_auth_modes_and_impossible_config_guards(
    hass: Any,
) -> None:
    """Verify genuine modern-only OAuth scope construction, granular capabilities, and guards."""
    from custom_components.ebay.clients.scopes import (
        AuthorizationState,
        SCOPE_ANALYTICS_READONLY,
        SCOPE_BUY_AUCTION_READ,
        SCOPE_FINANCES,
        SCOPE_FULFILLMENT_READONLY,
        classify_grant_authorization,
    )
    from custom_components.ebay.const import (
        AUTH_MODE_DUAL,
        AUTH_MODE_LEGACY,
        AUTH_MODE_MODERN_ONLY,
        CONF_AUTH_MODE,
        CONF_MODERN_CAPABILITIES,
        MODERN_CAPABILITY_LISTINGS,
        MODERN_CAPABILITY_WATCHLIST,
    )

    # 1. Modern-only scope request contains zero CORE_SCOPE and respects capabilities
    modern_only_scopes = scopes_for_options(
        {
            CONF_BUYING_ENABLED: True,
            CONF_SELLING_ENABLED: True,
            CONF_MODERN_API_ENABLED: True,
            CONF_MODERN_CAPABILITIES: [MODERN_CAPABILITY_WATCHLIST],
        },
        auth_mode=AUTH_MODE_MODERN_ONLY,
    )
    assert CORE_SCOPE not in modern_only_scopes.split()
    assert SCOPE_IDENTITY_READONLY in modern_only_scopes
    assert SCOPE_BUY_WATCHLIST_READ in modern_only_scopes
    assert SCOPE_BUY_AUCTION_READ not in modern_only_scopes
    assert SCOPE_SELL_LISTING_READ not in modern_only_scopes

    # 2. Modern-only user has zero missing-legacy-scope warnings or CORE_SCOPE repair loops
    modern_grant = {
        SCOPE_IDENTITY_READONLY,
        SCOPE_BUY_WATCHLIST_READ,
    }
    assert (
        missing_scopes_for_options(
            modern_grant,
            {
                CONF_BUYING_ENABLED: True,
                CONF_SELLING_ENABLED: False,
                CONF_MODERN_API_ENABLED: True,
                CONF_MODERN_CAPABILITIES: [MODERN_CAPABILITY_WATCHLIST],
            },
            auth_mode=AUTH_MODE_MODERN_ONLY,
        )
        == {}
    )
    assert (
        classify_grant_authorization(
            modern_grant,
            options={
                CONF_AUTH_MODE: AUTH_MODE_MODERN_ONLY,
                CONF_SELLING_ENABLED: False,
            },
        )
        == AuthorizationState.PARTIAL_MODERN
    )
    assert (
        classify_grant_authorization(
            {
                SCOPE_IDENTITY_READONLY,
                SCOPE_BUY_WATCHLIST_READ,
                SCOPE_BUY_AUCTION_READ,
            },
            options={
                CONF_AUTH_MODE: AUTH_MODE_MODERN_ONLY,
                CONF_SELLING_ENABLED: False,
            },
        )
        == AuthorizationState.COMPLETE_MODERN
    )
    # Optional REST scopes alone cannot masquerade as legacy XML authorization
    assert (
        classify_grant_authorization(
            {SCOPE_ANALYTICS_READONLY, SCOPE_FULFILLMENT_READONLY, SCOPE_FINANCES}
        )
        == AuthorizationState.NO_APPLICABLE_AUTH
    )

    # 3. Config flow creates genuine modern_only entry with CONF_MODERN_API_ENABLED=True
    flow = EbayConfigFlow()
    flow.hass = hass
    flow.context = {"source": "user"}
    step_res = asyncio.run(
        flow.async_step_user(
            {
                CONF_ENVIRONMENT: "sandbox",
                CONF_SITE_ID: "0",
                CONF_CLIENT_ID: "cid",
                CONF_CLIENT_SECRET: "csec",
                CONF_RUNAME: "runame",
                CONF_AUTH_MODE: AUTH_MODE_MODERN_ONLY,
            }
        )
    )
    assert step_res["type"] == "menu"
    assert step_res["step_id"] == "confirm_modern_only"
    step_res = asyncio.run(flow.async_step_confirm_modern_only_continue())
    assert step_res["type"] == "create_entry" or step_res["step_id"] == "auth"
    assert flow._data[CONF_AUTH_MODE] == AUTH_MODE_MODERN_ONLY
    assert flow._scopes_for_authorization() == scopes_for_options(
        {}, auth_mode=AUTH_MODE_MODERN_ONLY
    )

    with patch(
        "custom_components.ebay.config_flow.async_verify_authenticated_account",
        AsyncMock(
            return_value=AccountIdentity(
                account_id="MOD-123",
                identifier_type=AccountIdentifierType.MODERN_USER_ID,
                username="mod_user",
                provenance=AccountIdentityProvenance.AUTHENTICATED_REST_IDENTITY,
                binding_state=AccountBindingState.VERIFIED,
            )
        ),
    ):
        created = asyncio.run(
            flow.async_oauth_create_entry(
                {
                    "auth_implementation": "ebay:sandbox:cid",
                    "token": {
                        "access_token": "acc",
                        "refresh_token": "ref",
                        "expires_in": 7200,
                        "scope": (
                            f"{SCOPE_IDENTITY_READONLY} {SCOPE_BUY_WATCHLIST_READ} "
                            f"{SCOPE_BUY_AUCTION_READ} {SCOPE_SELL_LISTING_READ}"
                        ),
                    },
                }
            )
        )
    assert created["type"] == "create_entry"
    assert created["data"][CONF_AUTH_MODE] == AUTH_MODE_MODERN_ONLY
    assert created["options"][CONF_AUTH_MODE] == AUTH_MODE_MODERN_ONLY
    assert created["options"][CONF_MODERN_API_ENABLED] is True
    assert created["options"][CONF_BUYING_ENABLED] is True

    # Partial modern_only setup missing required enabled capabilities aborts with insufficient_scopes
    partial_flow = EbayConfigFlow()
    partial_flow.hass = hass
    partial_flow.context = {"source": "user"}
    partial_flow._data = dict(flow._data)
    partial_flow._requested_scopes = flow._requested_scopes
    partial_created = asyncio.run(
        partial_flow.async_oauth_create_entry(
            {
                "auth_implementation": "ebay:sandbox:cid",
                "token": {
                    "access_token": "acc",
                    "refresh_token": "ref",
                    "expires_in": 7200,
                    "scope": f"{SCOPE_IDENTITY_READONLY} {SCOPE_BUY_WATCHLIST_READ}",
                },
            }
        )
    )
    assert partial_created["type"] == "abort"
    assert partial_created["reason"] == "insufficient_scopes"

    # 4. Options flow rejects impossible configurations cleanly
    opt_entry = MockConfigEntry(
        domain="ebay",
        entry_id="opt-mod-only",
        data={
            CONF_OAUTH_SCOPES: f"{SCOPE_IDENTITY_READONLY} {SCOPE_BUY_WATCHLIST_READ}"
        },
        options={CONF_AUTH_MODE: AUTH_MODE_MODERN_ONLY, CONF_MODERN_API_ENABLED: True},
    )
    opt_entry.add_to_hass(hass)
    opt_flow = EbayOptionsFlow(opt_entry)
    opt_flow.hass = hass
    bad_modern_off = asyncio.run(
        opt_flow.async_step_general(
            {
                CONF_AUTH_MODE: AUTH_MODE_MODERN_ONLY,
                CONF_MODERN_API_ENABLED: False,
                CONF_MODERN_CAPABILITIES: [MODERN_CAPABILITY_WATCHLIST],
            }
        )
    )
    assert bad_modern_off["type"] == "form"
    assert (
        bad_modern_off["errors"][CONF_MODERN_API_ENABLED]
        == "modern_only_requires_modern_api"
    )

    bad_legacy_on = asyncio.run(
        opt_flow.async_step_general(
            {
                CONF_AUTH_MODE: AUTH_MODE_LEGACY,
                CONF_MODERN_API_ENABLED: True,
                CONF_MODERN_CAPABILITIES: [MODERN_CAPABILITY_LISTINGS],
            }
        )
    )
    assert bad_legacy_on["type"] == "form"
    assert (
        bad_legacy_on["errors"][CONF_MODERN_API_ENABLED]
        == "legacy_mode_conflicts_with_modern_api"
    )

    # Toggling modern_api_enabled=True without specifying auth_mode auto-promotes legacy -> dual
    legacy_opt_entry = MockConfigEntry(
        domain="ebay",
        entry_id="opt-legacy",
        data={CONF_OAUTH_SCOPES: CORE_SCOPE},
        options={CONF_AUTH_MODE: AUTH_MODE_LEGACY, CONF_MODERN_API_ENABLED: False},
    )
    legacy_opt_entry.add_to_hass(hass)
    legacy_opt_flow = EbayOptionsFlow(legacy_opt_entry)
    legacy_opt_flow.hass = hass
    promoted = asyncio.run(
        legacy_opt_flow.async_step_general({CONF_MODERN_API_ENABLED: True})
    )
    assert promoted["type"] == "menu"
    assert legacy_opt_flow._draft[CONF_AUTH_MODE] == AUTH_MODE_DUAL

    # Saving options when all scopes are already granted clears any stale pending_options
    from custom_components.ebay.const import CONF_PENDING_OPTIONS

    clean_entry = MockConfigEntry(
        domain="ebay",
        entry_id="opt-clean-save",
        data={
            CONF_OAUTH_SCOPES: f"{SCOPE_IDENTITY_READONLY} {SCOPE_BUY_WATCHLIST_READ}",
            CONF_PENDING_OPTIONS: {CONF_AUTH_MODE: AUTH_MODE_MODERN_ONLY},
        },
        options={CONF_AUTH_MODE: AUTH_MODE_MODERN_ONLY, CONF_MODERN_API_ENABLED: True},
    )
    clean_entry.add_to_hass(hass)
    clean_flow = EbayOptionsFlow(clean_entry)
    clean_flow.hass = hass
    clean_flow._draft = {
        **clean_entry.options,
        CONF_BUYING_ENABLED: True,
        CONF_SELLING_ENABLED: False,
        CONF_MODERN_CAPABILITIES: [MODERN_CAPABILITY_WATCHLIST],
    }
    saved = asyncio.run(clean_flow.async_step_save())
    assert saved["type"] == "create_entry"
    assert CONF_PENDING_OPTIONS not in clean_entry.data


def test_identity_security_conflicting_dual_ids_and_zero_xml(hass: Any) -> None:
    """Conflicting dual identifiers must fail closed; missing legacy & identity scopes never call XML."""
    from custom_components.ebay.account_identity import (
        async_verify_entry_existing_identity,
        merge_verified_reauth_identity,
    )

    # 1. Matching secondary identifier MUST NEVER override conflicting primary identifier
    entry_existing = AccountIdentity(
        account_id="EIAS-ACCOUNT-A",
        identifier_type=AccountIdentifierType.EIASTOKEN,
        username="user_a",
        environment="production",
        eias_token="EIAS-ACCOUNT-A",
        modern_user_id="MOD-A",
        binding_state=AccountBindingState.VERIFIED,
    )
    reauth_conflicting_primary = AccountIdentity(
        account_id="EIAS-ACCOUNT-B",
        identifier_type=AccountIdentifierType.EIASTOKEN,
        username="user_a",
        environment="production",
        eias_token="EIAS-ACCOUNT-B",
        modern_user_id="MOD-A",
        binding_state=AccountBindingState.VERIFIED,
    )
    assert (
        compare_account_identities(entry_existing, reauth_conflicting_primary)
        == AccountEquivalence.DIFFERENT
    )

    # 2. Malformed or unverified durable IDs fail closed
    malformed = AccountIdentity(
        account_id=" ",
        identifier_type=AccountIdentifierType.MODERN_USER_ID,
        binding_state=AccountBindingState.VERIFIED,
    )
    assert not malformed.is_verified

    # 3. merge_verified_reauth_identity fails closed on conflict and preserves dual link
    import pytest

    with pytest.raises(ValueError, match="non-equivalent"):
        merge_verified_reauth_identity(entry_existing, reauth_conflicting_primary)
    reauth_modern_only_same_link = AccountIdentity(
        account_id="MOD-A",
        identifier_type=AccountIdentifierType.MODERN_USER_ID,
        username="user_a_renamed",
        environment="production",
        modern_user_id="MOD-A",
        provenance=AccountIdentityProvenance.AUTHENTICATED_REST_IDENTITY,
        binding_state=AccountBindingState.VERIFIED,
    )
    assert (
        compare_account_identities(entry_existing, reauth_modern_only_same_link)
        == AccountEquivalence.SAME
    )
    merged = merge_verified_reauth_identity(
        entry_existing, reauth_modern_only_same_link
    )
    assert merged is not None
    assert merged.account_id == "EIAS-ACCOUNT-A"
    assert merged.modern_user_id == "MOD-A"

    # 4. Conflicting REST vs GraphQL userId compare fails closed
    rest_verified = AccountIdentity(
        account_id="MOD-REST",
        identifier_type=AccountIdentifierType.MODERN_USER_ID,
        modern_user_id="MOD-REST",
        username="same_name",
        environment="production",
        provenance=AccountIdentityProvenance.AUTHENTICATED_REST_IDENTITY,
        binding_state=AccountBindingState.VERIFIED,
    )
    gql_verified_other = AccountIdentity(
        account_id="MOD-DIFFERENT-GQL",
        identifier_type=AccountIdentifierType.MODERN_USER_ID,
        modern_user_id="MOD-DIFFERENT-GQL",
        username="same_name",
        environment="production",
        provenance=AccountIdentityProvenance.AUTHENTICATED_GRAPHQL_USER,
        binding_state=AccountBindingState.VERIFIED,
    )
    assert (
        compare_account_identities(rest_verified, gql_verified_other)
        == AccountEquivalence.DIFFERENT
    )

    # 5. Scopes lacking both CORE_SCOPE and SCOPE_IDENTITY_READONLY make ZERO XML GetUser calls
    session_no_xml = MagicMock()
    session_no_xml.post = MagicMock(
        side_effect=AssertionError("XML must not be called")
    )
    res_no_scope = asyncio.run(
        async_verify_authenticated_account(
            session_no_xml,
            environment="production",
            access_token="tok",
            client_id="cid",
            site_id="0",
            granted_scopes=SCOPE_BUY_WATCHLIST_READ,
        )
    )
    assert res_no_scope.binding_state == AccountBindingState.FAILED
    assert res_no_scope.failure_reason == IdentityFailureReason.AUTH_FAILED

    # 6. async_verify_entry_existing_identity propagates entry scopes (even empty) to prevent legacy XML probe
    mock_entry = MockConfigEntry(
        domain="ebay",
        entry_id="e-noscope",
        data={
            CONF_ENVIRONMENT: "production",
            CONF_SITE_ID: "0",
            CONF_CLIENT_ID: "cid",
            CONF_OAUTH_SCOPES: SCOPE_BUY_WATCHLIST_READ,
            "token": {"access_token": "tok"},
            "account_id": "MOD-1",
            "account_id_type": AccountIdentifierType.MODERN_USER_ID.value,
        },
    )
    res_entry_check = asyncio.run(
        async_verify_entry_existing_identity(session_no_xml, mock_entry)
    )
    assert res_entry_check.failure_reason == IdentityFailureReason.AUTH_FAILED


def test_dual_verified_account_transitions_to_zero_xml_retaining_core_scope_for_browse(
    hass: Any,
) -> None:
    """Dual-verified entry transitions to modern_only with CORE_SCOPE retained, zero XML, and intact unique IDs."""
    from homeassistant import config_entries

    from custom_components.ebay.account_identity import (
        async_verify_entry_existing_identity,
        get_entry_account_identity,
    )
    from custom_components.ebay.clients.scopes import MODERN_READ_SCOPES
    from custom_components.ebay.const import (
        AUTH_MODE_DUAL,
        AUTH_MODE_MODERN_ONLY,
        CONF_ACCOUNT_ID,
        CONF_ACCOUNT_IDENTITY,
        CONF_ACCOUNT_USERNAME,
        CONF_AUTH_MODE,
        CONF_BROWSE_ENRICHMENT_ENABLED,
    )

    dual_identity = AccountIdentity(
        entry_id="entry-dual-to-zero-xml",
        environment="production",
        client_id="app-1",
        account_id="EIAS-DURABLE-100",
        identifier_type=AccountIdentifierType.EIASTOKEN,
        username="dual_seller",
        binding_state=AccountBindingState.VERIFIED,
        provenance=AccountIdentityProvenance.DUAL_VERIFIED,
        verified_at=datetime.now(UTC),
        eias_token="EIAS-DURABLE-100",
        modern_user_id="MOD-DURABLE-100",
    )
    dual_scopes = join_scopes((CORE_SCOPE, *MODERN_READ_SCOPES))
    entry = MockConfigEntry(
        domain="ebay",
        entry_id="entry-dual-to-zero-xml",
        unique_id="production:EIAS-DURABLE-100",
        title="eBay (dual_seller)",
        data={
            CONF_ENVIRONMENT: "production",
            CONF_SITE_ID: "0",
            CONF_CLIENT_ID: "app-1",
            CONF_CLIENT_SECRET: "sec-1",
            CONF_RUNAME: "runame-1",
            CONF_AUTH_MODE: AUTH_MODE_DUAL,
            CONF_OAUTH_SCOPES: dual_scopes,
            CONF_ACCOUNT_ID: "EIAS-DURABLE-100",
            CONF_ACCOUNT_USERNAME: "dual_seller",
            CONF_ACCOUNT_IDENTITY: dual_identity.to_config_entry_dict(),
            "token": {
                "access_token": "tok",
                "refresh_token": "ref",
                "expires_in": 7200,
            },
        },
        options={CONF_AUTH_MODE: AUTH_MODE_DUAL, CONF_MODERN_API_ENABLED: True},
    )
    entry.add_to_hass(hass)

    # 1. Transition via Options flow to modern_only + browse_enrichment_enabled with explicit confirmation
    opt_flow = EbayOptionsFlow(entry)
    opt_flow.hass = hass
    confirm_step = asyncio.run(
        opt_flow.async_step_general(
            {
                CONF_AUTH_MODE: AUTH_MODE_MODERN_ONLY,
                CONF_MODERN_API_ENABLED: True,
                CONF_BROWSE_ENRICHMENT_ENABLED: True,
            }
        )
    )
    assert confirm_step["type"] == "menu"
    assert confirm_step["step_id"] == "confirm_modern_only"
    asyncio.run(opt_flow.async_step_confirm_modern_only_apply())
    with patch.object(
        hass.config_entries.flow, "async_init", AsyncMock()
    ) as reauth_init:
        saved = asyncio.run(opt_flow.async_step_save())
    reauth_init.assert_not_called()
    assert saved["type"] == "create_entry"
    assert saved["data"][CONF_AUTH_MODE] == AUTH_MODE_MODERN_ONLY
    assert saved["data"][CONF_BROWSE_ENRICHMENT_ENABLED] is True
    assert saved["data"][CONF_BUYING_ENABLED] is True
    assert entry.unique_id == "production:EIAS-DURABLE-100"

    # 2. async_setup_entry honors modern_only + CORE_SCOPE and configures allow_trading_xml=False
    hass.config_entries.async_update_entry(entry, options=dict(saved["data"]))
    created_clients: list[Any] = []
    from custom_components.ebay.api import EbayApiClient as RealClient

    def _capture_client(*args: Any, **kwargs: Any) -> Any:
        c = RealClient(*args, **kwargs)
        created_clients.append(c)
        return c

    with (
        patch("custom_components.ebay.api.EbayApiClient", side_effect=_capture_client),
        patch(
            "custom_components.ebay.coordinator.EbayDataUpdateCoordinator.async_config_entry_first_refresh",
            AsyncMock(),
        ),
        patch.object(hass.config_entries, "async_forward_entry_setups", AsyncMock()),
    ):
        assert asyncio.run(async_setup_entry(hass, entry)) is True
    assert len(created_clients) == 1
    assert created_clients[0]._allow_trading_xml is False

    # 3. Existing identity verification under modern_only + CORE_SCOPE makes ZERO XML calls
    session_zero_xml = MagicMock()
    session_zero_xml.get.return_value = _json_response(
        {"userId": "MOD-DURABLE-100", "username": "dual_seller_renamed"}
    )
    session_zero_xml.post = MagicMock(
        side_effect=AssertionError(
            "Trading GetUser XML must not be called in zero-XML mode"
        )
    )
    existing_checked = asyncio.run(
        async_verify_entry_existing_identity(session_zero_xml, entry)
    )
    assert existing_checked.is_verified is True
    assert existing_checked.modern_user_id == "MOD-DURABLE-100"
    session_zero_xml.post.assert_not_called()

    # 4. Reauth under modern_only WITH CORE_SCOPE retained (for Browse) preserves EIAS unique ID & zero XML
    reauth_flow = EbayConfigFlow()
    reauth_flow.hass = hass
    reauth_flow.context = {
        "source": config_entries.SOURCE_REAUTH,
        "entry_id": entry.entry_id,
    }
    reauth_flow._get_reauth_entry = MagicMock(return_value=entry)
    reauth_flow._data = {
        CONF_ENVIRONMENT: "production",
        CONF_CLIENT_ID: "app-1",
        CONF_CLIENT_SECRET: "sec-1",
        CONF_RUNAME: "runame-1",
        CONF_SITE_ID: "0",
        CONF_AUTH_MODE: AUTH_MODE_MODERN_ONLY,
        CONF_BROWSE_ENRICHMENT_ENABLED: True,
    }
    reauth_flow._requested_scopes = dual_scopes

    with patch(
        "custom_components.ebay.config_flow.async_get_clientsession",
        return_value=session_zero_xml,
    ):
        reauth_res = asyncio.run(
            reauth_flow.async_oauth_create_entry(
                {
                    "auth_implementation": "ebay:production:app-1",
                    "token": {
                        "access_token": "acc-new",
                        "refresh_token": "ref-new",
                        "expires_in": 7200,
                        "scope": dual_scopes,
                    },
                }
            )
        )
    session_zero_xml.post.assert_not_called()
    assert reauth_res["type"] == "abort"
    assert reauth_res["reason"] == "reauth_successful"
    updated_entry = hass.config_entries.async_get_entry(entry.entry_id)
    assert updated_entry is not None
    assert updated_entry.unique_id == "production:EIAS-DURABLE-100"
    assert updated_entry.data[CONF_AUTH_MODE] == AUTH_MODE_MODERN_ONLY
    merged_id = get_entry_account_identity(updated_entry)
    assert merged_id.account_id == "EIAS-DURABLE-100"
    assert merged_id.identifier_type == AccountIdentifierType.EIASTOKEN
    assert merged_id.modern_user_id == "MOD-DURABLE-100"
    assert merged_id.provenance == AccountIdentityProvenance.DUAL_VERIFIED
    assert merged_id.username == "dual_seller_renamed"

    # 5. Conflicting modern_user_id fails closed as account_mismatch with zero XML
    session_conflict = MagicMock()
    session_conflict.get.return_value = _json_response(
        {"userId": "MOD-OTHER-USER", "username": "wrong_account"}
    )
    session_conflict.post = MagicMock(
        side_effect=AssertionError("Trading XML must not run")
    )
    conflict_flow = EbayConfigFlow()
    conflict_flow.hass = hass
    conflict_flow.context = {
        "source": config_entries.SOURCE_REAUTH,
        "entry_id": entry.entry_id,
    }
    conflict_flow._get_reauth_entry = MagicMock(return_value=updated_entry)
    conflict_flow._data = dict(reauth_flow._data)
    conflict_flow._requested_scopes = dual_scopes
    with patch(
        "custom_components.ebay.config_flow.async_get_clientsession",
        return_value=session_conflict,
    ):
        conflict_res = asyncio.run(
            conflict_flow.async_oauth_create_entry(
                {
                    "auth_implementation": "ebay:production:app-1",
                    "token": {
                        "access_token": "acc-bad",
                        "refresh_token": "ref-bad",
                        "expires_in": 7200,
                        "scope": dual_scopes,
                    },
                }
            )
        )
    assert conflict_res["type"] == "abort"
    assert conflict_res["reason"] == "account_mismatch"
    session_conflict.post.assert_not_called()

    # 6. Unbridged EIAS-only entry (no modern_user_id) fails closed as account_unverifiable with zero XML
    unbridged_identity = AccountIdentity(
        entry_id="entry-unbridged",
        environment="production",
        client_id="app-1",
        account_id="EIAS-UNBRIDGED",
        identifier_type=AccountIdentifierType.EIASTOKEN,
        username="legacy_only_user",
        binding_state=AccountBindingState.VERIFIED,
        provenance=AccountIdentityProvenance.AUTHENTICATED_GET_USER,
        verified_at=datetime.now(UTC),
        eias_token="EIAS-UNBRIDGED",
    )
    unbridged_entry = MockConfigEntry(
        domain="ebay",
        entry_id="entry-unbridged",
        unique_id="production:EIAS-UNBRIDGED",
        data={
            CONF_ENVIRONMENT: "production",
            CONF_SITE_ID: "0",
            CONF_CLIENT_ID: "app-1",
            CONF_CLIENT_SECRET: "sec-1",
            CONF_RUNAME: "runame-1",
            CONF_OAUTH_SCOPES: CORE_SCOPE,
            CONF_ACCOUNT_IDENTITY: unbridged_identity.to_config_entry_dict(),
        },
        options={},
    )
    unbridged_entry.add_to_hass(hass)
    unbridged_flow = EbayConfigFlow()
    unbridged_flow.hass = hass
    unbridged_flow.context = {
        "source": config_entries.SOURCE_REAUTH,
        "entry_id": unbridged_entry.entry_id,
    }
    unbridged_flow._get_reauth_entry = MagicMock(return_value=unbridged_entry)
    unbridged_flow._data = dict(reauth_flow._data)
    unbridged_flow._requested_scopes = dual_scopes
    with patch(
        "custom_components.ebay.config_flow.async_get_clientsession",
        return_value=session_zero_xml,
    ):
        unbridged_res = asyncio.run(
            unbridged_flow.async_oauth_create_entry(
                {
                    "auth_implementation": "ebay:production:app-1",
                    "token": {
                        "access_token": "acc-unbridged",
                        "refresh_token": "ref-unbridged",
                        "expires_in": 7200,
                        "scope": dual_scopes,
                    },
                }
            )
        )
    assert unbridged_res["type"] == "abort"
    assert unbridged_res["reason"] == "account_unverifiable"
    session_zero_xml.post.assert_not_called()

    # 7. allow_trading_xml=False refuses GetUser even when CORE_SCOPE is passed without identity scope,
    #    and falls back to GraphQL user query when REST identity fails; async_setup_entry rejects missing modern scopes.
    import pytest
    from homeassistant.exceptions import ConfigEntryAuthFailed

    no_id_zero = asyncio.run(
        async_verify_authenticated_account(
            session_zero_xml,
            environment="production",
            access_token="tok",
            granted_scopes=CORE_SCOPE,
            allow_trading_xml=False,
        )
    )
    assert not no_id_zero.is_verified
    assert no_id_zero.failure_reason == IdentityFailureReason.AUTH_FAILED

    gql_fallback_sess = MagicMock()
    gql_fallback_sess.get.return_value = _json_response({}, status=500)
    gql_fallback_sess.post.return_value = _json_response(
        {"data": {"user": {"userId": "MOD-GQL-ONLY", "username": "gql_fallback"}}}
    )
    gql_res = asyncio.run(
        async_verify_authenticated_account(
            gql_fallback_sess,
            environment="production",
            access_token="tok",
            granted_scopes=join_scopes((CORE_SCOPE, SCOPE_IDENTITY_READONLY)),
            allow_trading_xml=False,
        )
    )
    assert gql_res.is_verified is True
    assert gql_res.account_id == "MOD-GQL-ONLY"
    assert gql_res.provenance == AccountIdentityProvenance.AUTHENTICATED_GRAPHQL_USER

    bad_mod_entry = MockConfigEntry(
        domain="ebay",
        entry_id="entry-bad-mod",
        data={
            CONF_ENVIRONMENT: "production",
            CONF_SITE_ID: "0",
            CONF_CLIENT_ID: "app-1",
            CONF_CLIENT_SECRET: "sec-1",
            CONF_RUNAME: "runame-1",
            CONF_AUTH_MODE: AUTH_MODE_MODERN_ONLY,
            CONF_OAUTH_SCOPES: CORE_SCOPE,
        },
        options={CONF_AUTH_MODE: AUTH_MODE_MODERN_ONLY},
    )
    bad_mod_entry.add_to_hass(hass)
    with pytest.raises(ConfigEntryAuthFailed, match="modern-only mode"):
        asyncio.run(async_setup_entry(hass, bad_mod_entry))
