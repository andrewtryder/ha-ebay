"""Config flow for the eBay integration."""

from __future__ import annotations

from collections.abc import Mapping
import logging
import secrets
import unicodedata
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers import config_entry_oauth2_flow, selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .account_identity import (
    AccountEquivalence,
    AccountIdentifierType,
    async_verify_authenticated_account,
    async_verify_entry_existing_identity,
    compare_account_identities,
    compute_account_unique_id,
    get_entry_account_identity,
    is_displayable_username,
    merge_verified_reauth_identity,
)
from .options_flow import (
    EbayOptionsFlow,
    _AUTH_MODE_LABELS,
    _auth_mode_select_options,
    _modern_capability_select_options,
)
from .api import EbayApiClient, EbayAuthError
from .clients.endpoints import (
    build_consent_url,
    extract_authorization_code,
    extract_oauth_callback_params,
)
from .clients.scopes import (
    BUYER_MODERN_READ_SCOPES,
    CORE_SCOPE,
    MODERN_CAPABILITY_SCOPES,
    MODERN_READ_SCOPES,
    default_modern_capabilities_for_grant,
    format_modern_only_loss_summary,
    has_buyer_modern_scopes,
    has_core_scope,
    has_modern_core_scopes,
    infer_auth_mode,
    lost_enabled_rest_module_scopes,
    missing_required_modern_capabilities,
    modern_only_lost_functionality,
    module_scopes,
    normalize_modern_capabilities,
    parse_scope_set,
    resolve_effective_granted_scopes,
    resolve_granted_scopes,
    scopes_for_options,
)
from .const import (
    AUTH_MODE_DUAL,
    AUTH_MODE_LEGACY,
    AUTH_MODE_MODERN_ONLY,
    AUTH_MODES,
    CONF_ACCOUNT_ID,
    CONF_ACCOUNT_IDENTITY,
    CONF_ACCOUNT_USERNAME,
    CONF_ANALYTICS_ENABLED,
    CONF_AUTH_MODE,
    CONF_BROWSE_ENRICHMENT_ENABLED,
    CONF_BUYING_ENABLED,
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_ENVIRONMENT,
    CONF_MODERN_API_ENABLED,
    CONF_MODERN_CAPABILITIES,
    CONF_OAUTH_SCOPES,
    CONF_PENDING_OPTIONS,
    CONF_REAUTH_GENERATION,
    CONF_RUNAME,
    CONF_SELLING_ENABLED,
    CONF_SITE_ID,
    DEFAULT_MODERN_CAPABILITIES,
    DEFAULT_OPTIONS,
    DEFAULT_SITE_ID,
    DOMAIN,
    ENVIRONMENTS,
    MODERN_CAPABILITY_BIDDING,
    MODERN_CAPABILITY_WATCHLIST,
    OAUTH_MODE_CALLBACK,
    OAUTH_MODE_MANUAL,
)
from .marketplace import MARKETPLACE_NAMES, is_known_site_id
from .oauth2 import (
    DEVELOPER_CONSOLE_URL,
    OAUTH_SETUP_GUIDE_URL,
    PRIVACY_POLICY_URL,
    EbayOAuth2Implementation,
    async_get_ebay_callback_url,
    normalize_new_token,
)

_LOGGER = logging.getLogger(__name__)


class EbayConfigFlow(config_entry_oauth2_flow.AbstractOAuth2FlowHandler, domain=DOMAIN):
    """Handle an eBay config flow."""

    DOMAIN = DOMAIN
    VERSION = 5

    def __init__(self) -> None:
        """Initialize the flow."""
        super().__init__()
        self._data: dict[str, Any] = {}
        self._state = secrets.token_urlsafe(24)
        self._consent_url: str | None = None
        self._oauth_mode = OAUTH_MODE_CALLBACK
        self._requested_scopes = CORE_SCOPE
        self._retry_error: str | None = None
        self._pending_reauth_commit: dict[str, Any] | None = None
        self._modern_only_confirmed: bool = False
        self._modern_only_disable_buying_confirmed: bool = False
        self._pending_modern_only_step: dict[str, Any] | None = None

    @property
    def logger(self) -> logging.Logger:
        """Return logger."""
        return _LOGGER

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Start the guided setup flow."""
        self._oauth_mode = OAUTH_MODE_CALLBACK
        if user_input is not None:
            if CONF_CLIENT_ID in user_input or CONF_ENVIRONMENT in user_input:
                return await self.async_step_credentials(user_input)
        return self.async_show_menu(
            step_id="user",
            menu_options=["redirect_guidance", "credentials"],
            description_placeholders=self._setup_description_placeholders(),
        )

    async def async_step_redirect_guidance(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Display exact callback URLs and RuName setup instructions."""
        if user_input is not None:
            return await self.async_step_credentials()
        return self.async_show_menu(
            step_id="redirect_guidance",
            menu_options=["credentials"],
            description_placeholders=self._setup_description_placeholders(),
        )

    async def async_step_authorization_method(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Backward-compatible alias for the initial credentials step."""
        return await self.async_step_user(user_input)

    async def async_step_automatic(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Use Home Assistant's native OAuth callback directly."""
        self._oauth_mode = OAUTH_MODE_CALLBACK
        return await self.async_step_credentials(user_input)

    async def async_step_prepare_application(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Backward-compatible alias for the redirect configuration step."""
        return await self.async_step_redirect_guidance(user_input)

    async def async_step_credentials(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Collect eBay app settings."""
        if user_input is not None:
            self._data, errors = _normalize_credentials(user_input)
            if user_input.get("manual_authorization") is not None:
                self._oauth_mode = (
                    OAUTH_MODE_MANUAL
                    if user_input["manual_authorization"]
                    else OAUTH_MODE_CALLBACK
                )
            if errors:
                clean_defaults = {
                    k: v for k, v in self._data.items() if k != CONF_CLIENT_SECRET
                }
                return self.async_show_form(
                    step_id="credentials",
                    data_schema=self._credentials_schema(clean_defaults),
                    errors=errors,
                    description_placeholders=self._setup_description_placeholders(),
                )
            if self._data[CONF_AUTH_MODE] == AUTH_MODE_MODERN_ONLY and (
                not self._modern_only_confirmed
            ):
                if self.source == config_entries.SOURCE_REAUTH:
                    entry, opts, prev_mode = self._reauth_target_context()
                    granted = (
                        resolve_effective_granted_scopes(
                            entry.data.get(CONF_OAUTH_SCOPES),
                            entry.data.get("token"),
                        )
                        if entry is not None
                        else None
                    )
                    caps = normalize_modern_capabilities(
                        opts.get(CONF_MODERN_CAPABILITIES)
                    ) or default_modern_capabilities_for_grant(granted)
                else:
                    opts = dict(DEFAULT_OPTIONS)
                    granted = None
                    prev_mode = None
                    caps = list(DEFAULT_MODERN_CAPABILITIES)
                losses = modern_only_lost_functionality(
                    opts,
                    caps,
                    granted_scopes=granted,
                    previous_auth_mode=prev_mode,
                )
                if losses:
                    self._pending_modern_only_step = {
                        "origin": "credentials",
                        "losses": losses,
                    }
                    return await self.async_step_confirm_modern_only()
            elif self._data[CONF_AUTH_MODE] != AUTH_MODE_MODERN_ONLY:
                self._modern_only_confirmed = False
                self._modern_only_disable_buying_confirmed = False
            return await self._async_start_oauth_from_credentials()

        defaults = self._reauth_defaults()
        return self.async_show_form(
            step_id="credentials",
            data_schema=self._credentials_schema(defaults),
            description_placeholders=self._setup_description_placeholders(),
        )

    async def _async_start_oauth_from_credentials(
        self,
    ) -> config_entries.ConfigFlowResult:
        """Finalize credential validation and launch browser or manual OAuth."""
        if self.source == config_entries.SOURCE_REAUTH:
            entry = self._get_reauth_entry()
            entry_unique_id = getattr(entry, "unique_id", None)
            if entry_unique_id:
                await self.async_set_unique_id(entry_unique_id)
                self._abort_if_unique_id_mismatch(reason="wrong_account")

        self._requested_scopes = self._scopes_for_authorization()
        self.flow_impl = EbayOAuth2Implementation(
            self.hass, self._data, scope=self._requested_scopes
        )
        if self._oauth_mode == OAUTH_MODE_MANUAL:
            self._consent_url = build_consent_url(
                self._data[CONF_ENVIRONMENT],
                self._data[CONF_CLIENT_ID],
                self._data[CONF_RUNAME],
                self._state,
                scope=self._requested_scopes,
            )
            return await self.async_step_manual()
        return await self.async_step_auth()

    async def async_step_auth(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Handle OAuth authorization step, catching scope denials for safe retry."""
        if isinstance(user_input, dict):
            error = str(user_input.get("error") or "").strip().lower()
            requested_set = parse_scope_set(self._requested_scopes)
            if error in {
                "invalid_scope",
                "unauthorized_scope",
                "access_denied",
                "invalid_request",
            } and bool(requested_set & set(MODERN_READ_SCOPES)):
                self._retry_error = "unsupported_scope_retry"
                return await self.async_step_adjust_capabilities()
        return await super().async_step_auth(user_input)

    async def async_oauth_create_entry(
        self, data: dict[str, Any]
    ) -> config_entries.ConfigFlowResult:
        """Create or update an eBay entry after OAuth completes (native or manual)."""
        token = normalize_new_token(data["token"])
        entry_data = {
            **self._data,
            "auth_implementation": data["auth_implementation"],
            "token": token,
            CONF_OAUTH_SCOPES: resolve_granted_scopes(self._requested_scopes, token),
        }

        # Authenticate and verify account identity with the freshly obtained access token
        access_token = token.get("access_token", "")
        granted_scopes_str = entry_data[CONF_OAUTH_SCOPES]
        granted_set = parse_scope_set(granted_scopes_str)
        granted_legacy = has_core_scope(granted_scopes_str)
        granted_modern = has_modern_core_scopes(granted_scopes_str)
        requested_mode = self._data.get(CONF_AUTH_MODE)
        target_opts: dict[str, Any] = dict(DEFAULT_OPTIONS)
        existing_opts: dict[str, Any] = dict(DEFAULT_OPTIONS)
        if self.source == config_entries.SOURCE_REAUTH:
            reauth_entry = self._get_reauth_entry()
            raw_existing_opts = getattr(reauth_entry, "options", None)
            if isinstance(raw_existing_opts, Mapping):
                existing_opts.update(raw_existing_opts)
            pending_opts = reauth_entry.data.get(CONF_PENDING_OPTIONS)
            if isinstance(pending_opts, Mapping):
                target_opts.update(pending_opts)
            else:
                target_opts.update(existing_opts)
            if requested_mode is None:
                if (
                    isinstance(pending_opts, Mapping)
                    and pending_opts.get(CONF_AUTH_MODE) in AUTH_MODES
                ):
                    requested_mode = pending_opts.get(CONF_AUTH_MODE)
                else:
                    requested_mode = (
                        raw_existing_opts.get(CONF_AUTH_MODE)
                        if isinstance(raw_existing_opts, Mapping)
                        else None
                    ) or reauth_entry.data.get(CONF_AUTH_MODE)
        if CONF_BROWSE_ENRICHMENT_ENABLED in self._data:
            target_opts[CONF_BROWSE_ENRICHMENT_ENABLED] = bool(
                self._data[CONF_BROWSE_ENRICHMENT_ENABLED]
            )
        if CONF_MODERN_CAPABILITIES in self._data:
            target_opts[CONF_MODERN_CAPABILITIES] = self._data[CONF_MODERN_CAPABILITIES]

        requested_scope_set = parse_scope_set(self._requested_scopes)
        requested_buyer_scopes = bool(
            requested_scope_set & set(BUYER_MODERN_READ_SCOPES)
        )
        granted_caps = [
            cap
            for cap, scope in MODERN_CAPABILITY_SCOPES.items()
            if scope in granted_set
        ]
        if (
            self.source != config_entries.SOURCE_REAUTH
            and requested_mode == AUTH_MODE_MODERN_ONLY
            and self._modern_only_disable_buying_confirmed
            and not has_buyer_modern_scopes(granted_set)
        ):
            target_opts[CONF_BUYING_ENABLED] = False
        missing_req_modern = missing_required_modern_capabilities(
            target_opts, granted_caps
        )
        if (
            requested_mode == AUTH_MODE_MODERN_ONLY
            and (
                requested_buyer_scopes
                or bool(target_opts.get(CONF_BUYING_ENABLED, True))
            )
            and not has_buyer_modern_scopes(granted_set)
        ):
            for cap in (MODERN_CAPABILITY_WATCHLIST, MODERN_CAPABILITY_BIDDING):
                if cap not in granted_caps and cap not in missing_req_modern:
                    missing_req_modern.append(cap)
        downgraded_from_modern_only = False

        if not granted_legacy and not granted_modern:
            self._clear_pending_options_on_reauth_entry()
            return self.async_abort(reason="insufficient_scopes")

        if requested_mode == AUTH_MODE_MODERN_ONLY:
            if not granted_modern:
                self._clear_pending_options_on_reauth_entry()
                return self.async_abort(reason="insufficient_scopes")
            if missing_req_modern:
                if self.source != config_entries.SOURCE_REAUTH:
                    return self.async_abort(reason="insufficient_scopes")
                if not granted_legacy:
                    self._clear_pending_options_on_reauth_entry()
                    return self.async_abort(reason="insufficient_scopes")
                downgraded_from_modern_only = True
                effective_auth_mode = AUTH_MODE_DUAL
            else:
                effective_auth_mode = AUTH_MODE_MODERN_ONLY
        elif requested_mode == AUTH_MODE_LEGACY:
            if not granted_legacy:
                self._clear_pending_options_on_reauth_entry()
                return self.async_abort(reason="insufficient_scopes")
            effective_auth_mode = AUTH_MODE_LEGACY
        elif requested_mode == AUTH_MODE_DUAL:
            if granted_legacy and granted_modern:
                effective_auth_mode = AUTH_MODE_DUAL
            elif granted_legacy:
                effective_auth_mode = AUTH_MODE_LEGACY
            elif not missing_req_modern and (
                not bool(target_opts.get(CONF_BUYING_ENABLED, True))
                or has_buyer_modern_scopes(granted_set)
            ):
                effective_auth_mode = AUTH_MODE_MODERN_ONLY
            else:
                self._clear_pending_options_on_reauth_entry()
                return self.async_abort(reason="insufficient_scopes")
        elif granted_legacy:
            # Never auto-activate production-unverified modern providers when not requested.
            effective_auth_mode = AUTH_MODE_LEGACY
        elif (
            granted_modern
            and not missing_req_modern
            and (
                not bool(target_opts.get(CONF_BUYING_ENABLED, True))
                or has_buyer_modern_scopes(granted_set)
            )
        ):
            effective_auth_mode = AUTH_MODE_MODERN_ONLY
        else:
            self._clear_pending_options_on_reauth_entry()
            return self.async_abort(reason="insufficient_scopes")

        if CONF_AUTH_MODE in self._data or effective_auth_mode != AUTH_MODE_LEGACY:
            entry_data[CONF_AUTH_MODE] = effective_auth_mode
        else:
            entry_data.pop(CONF_AUTH_MODE, None)

        session = async_get_clientsession(self.hass)
        account_identity = await async_verify_authenticated_account(
            session,
            environment=self._data[CONF_ENVIRONMENT],
            access_token=access_token,
            client_id=self._data.get(CONF_CLIENT_ID, ""),
            site_id=self._data.get(CONF_SITE_ID, "0"),
            granted_scopes=granted_scopes_str,
            allow_trading_xml=(effective_auth_mode != AUTH_MODE_MODERN_ONLY),
        )

        if self.source == config_entries.SOURCE_REAUTH:
            entry = self._get_reauth_entry()
            entry_id = getattr(entry, "entry_id", None)
            # If identity verification fails during reauth, fail closed
            if not account_identity.is_verified or not account_identity.account_id:
                _LOGGER.warning(
                    "Reauthorization aborted: newly authenticated account verification failed (reason=%s) for entry_id=%s",
                    account_identity.failure_reason,
                    entry_id,
                )
                self._clear_pending_options_on_reauth_entry()
                return self.async_abort(reason="cannot_connect")

            if account_identity.identifier_type not in (
                AccountIdentifierType.EIASTOKEN,
                AccountIdentifierType.MODERN_USER_ID,
            ):
                _LOGGER.warning(
                    "Reauthorization aborted: newly authenticated account lacks durable identifier for entry_id=%s",
                    entry_id,
                )
                self._clear_pending_options_on_reauth_entry()
                return self.async_abort(reason="account_unverifiable")

            existing_identity = get_entry_account_identity(entry)
            if not existing_identity.is_verified or not existing_identity.account_id:
                existing_identity = await async_verify_entry_existing_identity(
                    session, entry
                )

            equiv = compare_account_identities(existing_identity, account_identity)
            if equiv == AccountEquivalence.DIFFERENT:
                _LOGGER.warning(
                    "Reauthorization aborted: account mismatch detected for entry_id=%s",
                    entry_id,
                )
                self._clear_pending_options_on_reauth_entry()
                return self.async_abort(reason="account_mismatch")

            if equiv != AccountEquivalence.SAME:
                _LOGGER.warning(
                    "Reauthorization aborted: cannot verify identity continuity for entry_id=%s (equivalence=%s)",
                    entry_id,
                    equiv,
                )
                self._clear_pending_options_on_reauth_entry()
                return self.async_abort(reason="account_unverifiable")

            merged_identity = merge_verified_reauth_identity(
                existing_identity, account_identity
            )
            # Update entry data with verified identity
            entry_data[CONF_ACCOUNT_IDENTITY] = merged_identity.to_config_entry_dict()
            if merged_identity.username:
                entry_data[CONF_ACCOUNT_USERNAME] = merged_identity.username
            if merged_identity.account_id:
                entry_data[CONF_ACCOUNT_ID] = merged_identity.account_id

            # Legitimate rename: stage title update if username is a valid display name
            new_title = (
                f"eBay ({merged_identity.username})"
                if is_displayable_username(merged_identity.username)
                else None
            )

            # A partial grant must never silently drop permissions required by
            # existing enabled optional REST modules.
            lost_rest = lost_enabled_rest_module_scopes(
                existing_opts, entry.data.get(CONF_OAUTH_SCOPES), granted_set
            )
            if lost_rest:
                _LOGGER.warning(
                    "Reauthorization aborted: partial grant dropped existing optional REST permissions (%s) for entry_id=%s",
                    ", ".join(sorted(lost_rest)),
                    entry_id,
                )
                self._clear_pending_options_on_reauth_entry()
                return self.async_abort(reason="missing_existing_permissions")

            requested_scope_set = parse_scope_set(self._requested_scopes)
            requested_caps = [
                cap
                for cap, scope in MODERN_CAPABILITY_SCOPES.items()
                if scope in requested_scope_set
            ]
            if not requested_caps and (
                requested_mode in (AUTH_MODE_DUAL, AUTH_MODE_MODERN_ONLY)
                or effective_auth_mode in (AUTH_MODE_DUAL, AUTH_MODE_MODERN_ONLY)
            ):
                opt_caps = normalize_modern_capabilities(
                    target_opts.get(CONF_MODERN_CAPABILITIES)
                )
                if opt_caps is not None:
                    requested_caps = opt_caps
                else:
                    requested_caps = [
                        cap
                        for cap in DEFAULT_MODERN_CAPABILITIES
                        if bool(target_opts.get(CONF_SELLING_ENABLED, True))
                    ]

            unavailable_caps = [
                cap for cap in requested_caps if cap not in granted_caps
            ]
            browse_unavailable = (
                bool(target_opts.get(CONF_BROWSE_ENRICHMENT_ENABLED))
                and CORE_SCOPE not in granted_set
            )
            unavailable_new_modules = [
                opt_key
                for opt_key, req_scopes in module_scopes().items()
                if not (
                    opt_key == CONF_ANALYTICS_ENABLED
                    and not target_opts.get(CONF_SELLING_ENABLED, True)
                )
                and bool(target_opts.get(opt_key))
                and not bool(existing_opts.get(opt_key))
                and all(scope in requested_scope_set for scope in req_scopes)
                and any(scope not in granted_set for scope in req_scopes)
            ]

            if (
                downgraded_from_modern_only
                or unavailable_caps
                or browse_unavailable
                or unavailable_new_modules
            ):
                self._pending_reauth_commit = {
                    "entry_data": entry_data,
                    "title": new_title,
                    "effective_auth_mode": effective_auth_mode,
                    "downgraded_from_modern_only": downgraded_from_modern_only,
                    "unavailable_caps": unavailable_caps,
                    "missing_req_modern": missing_req_modern,
                    "browse_unavailable": browse_unavailable,
                    "unavailable_new_modules": unavailable_new_modules,
                }
                return await self.async_step_reauth_partial_grant()

            return self._finish_reauth(
                entry_data,
                title=new_title,
                effective_auth_mode=effective_auth_mode,
            )

        # New configuration flow:
        if not account_identity.is_verified or not account_identity.account_id:
            _LOGGER.warning(
                "Setup aborted: account identity verification failed (reason=%s)",
                account_identity.failure_reason,
            )
            return self.async_abort(reason="account_unverifiable")

        # Require durable EIASToken or modern userId for multi-account onboarding
        if account_identity.identifier_type not in (
            AccountIdentifierType.EIASTOKEN,
            AccountIdentifierType.MODERN_USER_ID,
        ):
            _LOGGER.warning(
                "Setup aborted: authenticated account lacks durable identifier"
            )
            return self.async_abort(reason="account_unverifiable")

        account_unique_id = compute_account_unique_id(
            self._data[CONF_ENVIRONMENT],
            account_identity.account_id,
            identifier_type=account_identity.identifier_type,
        )

        # Duplicate detection across all existing entries
        for existing_entry in self._async_current_entries():
            if getattr(existing_entry, "unique_id", None) == account_unique_id:
                return self.async_abort(reason="already_configured")

            existing_id = get_entry_account_identity(existing_entry)
            if not existing_id.is_verified or not existing_id.account_id:
                existing_id = await async_verify_entry_existing_identity(
                    session, existing_entry
                )

            equiv = compare_account_identities(existing_id, account_identity)
            if equiv == AccountEquivalence.SAME:
                _LOGGER.warning(
                    "Setup aborted: matching durable account identity already configured in entry_id=%s",
                    getattr(existing_entry, "entry_id", None),
                )
                return self.async_abort(reason="already_configured")

            if equiv == AccountEquivalence.UNKNOWN:
                _LOGGER.warning(
                    "Setup aborted: cannot verify whether candidate account is distinct from existing entry_id=%s (equivalence=UNKNOWN)",
                    getattr(existing_entry, "entry_id", None),
                )
                return self.async_abort(reason="account_ambiguous")

        await self.async_set_unique_id(account_unique_id)
        self._abort_if_unique_id_configured()

        entry_data[CONF_ACCOUNT_IDENTITY] = account_identity.to_config_entry_dict()
        entry_data[CONF_ACCOUNT_USERNAME] = account_identity.username
        entry_data[CONF_ACCOUNT_ID] = account_identity.account_id

        title = (
            f"eBay ({account_identity.username})"
            if is_displayable_username(account_identity.username)
            else "eBay"
        )
        initial_options = dict(DEFAULT_OPTIONS)
        if effective_auth_mode in (AUTH_MODE_DUAL, AUTH_MODE_MODERN_ONLY):
            initial_options[CONF_MODERN_API_ENABLED] = True
            initial_options[CONF_AUTH_MODE] = effective_auth_mode
            if (
                effective_auth_mode == AUTH_MODE_MODERN_ONLY
                and self._modern_only_disable_buying_confirmed
                and not has_buyer_modern_scopes(granted_set)
            ):
                initial_options[CONF_BUYING_ENABLED] = False
        if CONF_BROWSE_ENRICHMENT_ENABLED in self._data:
            initial_options[CONF_BROWSE_ENRICHMENT_ENABLED] = bool(
                self._data[CONF_BROWSE_ENRICHMENT_ENABLED]
            )
        if CONF_MODERN_CAPABILITIES in self._data:
            caps = normalize_modern_capabilities(self._data[CONF_MODERN_CAPABILITIES])
            if caps is not None:
                initial_options[CONF_MODERN_CAPABILITIES] = caps
        elif effective_auth_mode == AUTH_MODE_MODERN_ONLY and granted_caps:
            initial_options[CONF_MODERN_CAPABILITIES] = granted_caps
        return self.async_create_entry(
            title=title,
            data=entry_data,
            options=initial_options,
        )

    def _clear_pending_options_on_reauth_entry(self) -> None:
        """Discard pending options from the reauth entry without touching credentials."""
        if self.source != config_entries.SOURCE_REAUTH:
            return
        try:
            entry = self._get_reauth_entry()
        except config_entries.UnknownEntry:
            return
        if CONF_PENDING_OPTIONS not in entry.data:
            return
        data = {
            key: value
            for key, value in entry.data.items()
            if key != CONF_PENDING_OPTIONS
        }
        self.hass.config_entries.async_update_entry(entry, data=data)

    def async_remove(self) -> None:
        """Discard pending options when reauth is cancelled or fails."""
        self._clear_pending_options_on_reauth_entry()

    def _finish_reauth(
        self,
        entry_data: dict[str, Any],
        title: str | None = None,
        *,
        effective_auth_mode: str | None = None,
        unavailable_new_modules: list[str] | None = None,
    ) -> config_entries.ConfigFlowResult:
        """Update the reauth entry, committing pending options and reconciling partial grants."""
        entry = self._get_reauth_entry()
        pending = entry.data.get(CONF_PENDING_OPTIONS)
        cleaned = {
            key: value
            for key, value in entry_data.items()
            if key
            not in (
                CONF_PENDING_OPTIONS,
                "manual_authorization",
                CONF_BROWSE_ENRICHMENT_ENABLED,
                CONF_MODERN_CAPABILITIES,
            )
        }
        raw_generation = entry.data.get(CONF_REAUTH_GENERATION)
        previous_generation = (
            raw_generation
            if isinstance(raw_generation, int) and not isinstance(raw_generation, bool)
            else 0
        )
        cleaned[CONF_REAUTH_GENERATION] = previous_generation + 1
        kwargs: dict[str, Any] = {"data": cleaned}
        if title is not None and title != getattr(entry, "title", None):
            kwargs["title"] = title

        granted_set = parse_scope_set(entry_data.get(CONF_OAUTH_SCOPES))
        granted_caps = [
            cap
            for cap, scope in MODERN_CAPABILITY_SCOPES.items()
            if scope in granted_set
        ]
        raw_entry_opts = getattr(entry, "options", None)
        existing_opts = (
            dict(raw_entry_opts) if isinstance(raw_entry_opts, Mapping) else {}
        )
        committed: dict[str, Any] | None = (
            dict(pending) if isinstance(pending, Mapping) else None
        )
        if committed is None and (
            effective_auth_mode in (AUTH_MODE_DUAL, AUTH_MODE_MODERN_ONLY)
            or CONF_BROWSE_ENRICHMENT_ENABLED in self._data
            or CONF_MODERN_CAPABILITIES in self._data
        ):
            committed = dict(existing_opts)

        if committed is not None:
            for opt_key in unavailable_new_modules or ():
                committed[opt_key] = False
            if CONF_BROWSE_ENRICHMENT_ENABLED in self._data:
                committed[CONF_BROWSE_ENRICHMENT_ENABLED] = bool(
                    self._data[CONF_BROWSE_ENRICHMENT_ENABLED]
                )
            if CONF_MODERN_CAPABILITIES in self._data:
                adjusted_caps = normalize_modern_capabilities(
                    self._data[CONF_MODERN_CAPABILITIES]
                )
                if adjusted_caps is not None:
                    committed[CONF_MODERN_CAPABILITIES] = adjusted_caps
            if effective_auth_mode in (AUTH_MODE_DUAL, AUTH_MODE_MODERN_ONLY):
                committed[CONF_MODERN_API_ENABLED] = True
                committed[CONF_AUTH_MODE] = effective_auth_mode
                if granted_caps:
                    req_caps = normalize_modern_capabilities(
                        committed.get(CONF_MODERN_CAPABILITIES)
                    )
                    if req_caps is not None:
                        reconciled = [c for c in req_caps if c in granted_caps]
                        committed[CONF_MODERN_CAPABILITIES] = (
                            reconciled if reconciled else granted_caps
                        )
                    else:
                        committed[CONF_MODERN_CAPABILITIES] = granted_caps
                if (
                    effective_auth_mode == AUTH_MODE_MODERN_ONLY
                    and CORE_SCOPE not in granted_set
                ):
                    committed[CONF_BROWSE_ENRICHMENT_ENABLED] = False
            elif effective_auth_mode == AUTH_MODE_LEGACY and (
                CONF_AUTH_MODE in committed or CONF_MODERN_API_ENABLED in committed
            ):
                committed[CONF_AUTH_MODE] = AUTH_MODE_LEGACY
                committed[CONF_MODERN_API_ENABLED] = False
            kwargs["options"] = committed
        return self.async_update_and_abort(entry, **kwargs)

    async def async_step_reauth_partial_grant(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Present limitations of a partial OAuth grant before committing reauth."""
        _ = user_input
        commit = self._pending_reauth_commit
        if commit is None:
            self._clear_pending_options_on_reauth_entry()
            return self.async_abort(reason="cannot_connect")

        effective_mode = str(commit["effective_auth_mode"])
        unavailable_caps = list(commit.get("unavailable_caps") or [])
        missing_req = list(commit.get("missing_req_modern") or [])
        downgraded = bool(commit.get("downgraded_from_modern_only"))
        browse_unavail = bool(commit.get("browse_unavailable"))
        unavail_modules = list(commit.get("unavailable_new_modules") or [])

        limitation_notes: list[str] = []
        if downgraded:
            req_text = ", ".join(missing_req) or "required modern capabilities"
            limitation_notes.append(
                f"Modern-only mode was not activated because required enabled capabilities ({req_text}) were not granted; falling back to {_AUTH_MODE_LABELS.get(effective_mode, effective_mode)}."
            )
        if unavailable_caps:
            limitation_notes.append(
                "Unavailable modern capabilities: " + ", ".join(unavailable_caps) + "."
            )
        if browse_unavail:
            limitation_notes.append(
                "REST Browse buyer enrichment is unavailable without api_scope."
            )
        if unavail_modules:
            limitation_notes.append(
                "Newly enabled optional modules lacking granted scopes will stay disabled: "
                + ", ".join(unavail_modules)
                + "."
            )

        return self.async_show_menu(
            step_id="reauth_partial_grant",
            menu_options=[
                "reauth_confirm_partial_grant",
                "reauth_cancel_partial_grant",
            ],
            description_placeholders={
                "target_mode": _AUTH_MODE_LABELS.get(effective_mode, effective_mode),
                "unavailable_capabilities": ", ".join(unavailable_caps) or "None",
                "limitations_summary": " ".join(limitation_notes)
                or "Some requested scopes were not granted.",
            },
        )

    async def async_step_reauth_confirm_partial_grant(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Commit the verified partial-grant upgrade after user confirmation."""
        _ = user_input
        commit = self._pending_reauth_commit
        self._pending_reauth_commit = None
        if commit is None:
            self._clear_pending_options_on_reauth_entry()
            return self.async_abort(reason="cannot_connect")
        return self._finish_reauth(
            commit["entry_data"],
            title=commit["title"],
            effective_auth_mode=commit["effective_auth_mode"],
            unavailable_new_modules=commit.get("unavailable_new_modules"),
        )

    async def async_step_reauth_cancel_partial_grant(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Abort partial-grant upgrade, leaving existing setup untouched."""
        _ = user_input
        self._pending_reauth_commit = None
        self._clear_pending_options_on_reauth_entry()
        return self.async_abort(reason="partial_grant_cancelled")

    async def async_step_reauth(
        self, entry_data: dict[str, Any]
    ) -> config_entries.ConfigFlowResult:
        """Start reauthorization after token refresh fails."""
        return await self.async_step_reauth_confirm()

    def _reauth_target_context(
        self,
    ) -> tuple[config_entries.ConfigEntry | None, dict[str, Any], str]:
        """Return (entry, target_options, target_mode) for reauth prompts."""
        try:
            entry = self._get_reauth_entry()
        except config_entries.UnknownEntry:
            return None, dict(DEFAULT_OPTIONS), AUTH_MODE_LEGACY
        pending = entry.data.get(CONF_PENDING_OPTIONS)
        opts = (
            {**DEFAULT_OPTIONS, **pending}
            if isinstance(pending, Mapping)
            else {**DEFAULT_OPTIONS, **dict(getattr(entry, "options", {}) or {})}
        )
        for key in (
            CONF_AUTH_MODE,
            CONF_MODERN_CAPABILITIES,
            CONF_BROWSE_ENRICHMENT_ENABLED,
        ):
            if key in self._data:
                opts[key] = self._data[key]
        target_mode = self._data.get(CONF_AUTH_MODE) or infer_auth_mode(
            resolve_effective_granted_scopes(
                entry.data.get(CONF_OAUTH_SCOPES), entry.data.get("token")
            ),
            opts,
        )
        return entry, opts, str(target_mode)

    def _reauth_confirm_placeholders(self) -> dict[str, str]:
        """Return non-secret placeholders describing what reauth will authorize."""
        entry, opts, target_mode = self._reauth_target_context()
        scopes = scopes_for_options(opts, auth_mode=target_mode)
        short_scopes = [
            "api_scope" if s == CORE_SCOPE else s.rsplit("/", 1)[-1]
            for s in scopes.split()
        ]
        return {
            "target_mode": _AUTH_MODE_LABELS.get(target_mode, target_mode),
            "requested_scopes_summary": ", ".join(short_scopes) or "api_scope",
            "environment": str(
                (entry.data.get(CONF_ENVIRONMENT) if entry else None) or "production"
            ),
        }

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Confirm before reauthorizing, offering existing credential reuse."""
        if user_input is not None:
            self._oauth_mode = OAUTH_MODE_CALLBACK
            return await self.async_step_credentials()
        entry, _, _ = self._reauth_target_context()
        if entry is not None and _has_reusable_reauth_credentials(entry):
            menu_options = [
                "reauth_reuse_credentials",
                "adjust_capabilities",
                "credentials",
            ]
        else:
            menu_options = ["credentials"]
        return self.async_show_menu(
            step_id="reauth_confirm",
            menu_options=menu_options,
            description_placeholders=self._reauth_confirm_placeholders(),
        )

    async def async_step_reauth_reuse_credentials(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Reauthorize immediately reusing stored app credentials from entry.data."""
        entry, opts, target_mode = self._reauth_target_context()
        if entry is None or not _has_reusable_reauth_credentials(entry):
            return await self.async_step_credentials()

        reusable_input = {
            CONF_ENVIRONMENT: entry.data[CONF_ENVIRONMENT],
            CONF_CLIENT_ID: entry.data[CONF_CLIENT_ID],
            CONF_CLIENT_SECRET: entry.data[CONF_CLIENT_SECRET],
            CONF_RUNAME: entry.data[CONF_RUNAME],
            CONF_SITE_ID: entry.data[CONF_SITE_ID],
            CONF_AUTH_MODE: target_mode,
            CONF_BROWSE_ENRICHMENT_ENABLED: bool(
                opts.get(CONF_BROWSE_ENRICHMENT_ENABLED, False)
            ),
        }
        normalized, errors = _normalize_credentials(reusable_input)
        if errors:
            return await self.async_step_credentials()
        if CONF_MODERN_CAPABILITIES in self._data:
            normalized[CONF_MODERN_CAPABILITIES] = self._data[CONF_MODERN_CAPABILITIES]
        elif CONF_MODERN_CAPABILITIES in opts:
            normalized[CONF_MODERN_CAPABILITIES] = opts[CONF_MODERN_CAPABILITIES]
        self._data = normalized

        entry_unique_id = getattr(entry, "unique_id", None)
        if entry_unique_id:
            await self.async_set_unique_id(entry_unique_id)
            self._abort_if_unique_id_mismatch(reason="wrong_account")

        self._requested_scopes = self._scopes_for_authorization()
        self.flow_impl = EbayOAuth2Implementation(
            self.hass, self._data, scope=self._requested_scopes
        )
        if self._oauth_mode == OAUTH_MODE_MANUAL:
            self._consent_url = build_consent_url(
                self._data[CONF_ENVIRONMENT],
                self._data[CONF_CLIENT_ID],
                self._data[CONF_RUNAME],
                self._state,
                scope=self._requested_scopes,
            )
            return await self.async_step_manual()
        return await self.async_step_auth()

    async def async_step_adjust_capabilities(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Allow choosing or narrowing modern capabilities for safe consent retry."""
        entry, opts, target_mode = self._reauth_target_context()
        granted = (
            resolve_effective_granted_scopes(
                entry.data.get(CONF_OAUTH_SCOPES), entry.data.get("token")
            )
            if entry is not None
            else None
        )
        default_caps = default_modern_capabilities_for_grant(granted)
        errors: dict[str, str] = {}
        if self._retry_error:
            errors["base"] = self._retry_error

        if user_input is not None:
            errors = {}
            self._retry_error = None
            raw_mode = (
                str(user_input.get(CONF_AUTH_MODE) or target_mode or AUTH_MODE_LEGACY)
                .strip()
                .lower()
            )
            caps = normalize_modern_capabilities(
                user_input.get(CONF_MODERN_CAPABILITIES)
            )
            if caps is None:
                caps = list(default_caps)
            browse_enabled = bool(
                user_input.get(
                    CONF_BROWSE_ENRICHMENT_ENABLED,
                    opts.get(CONF_BROWSE_ENRICHMENT_ENABLED, False),
                )
            )
            if user_input.get("manual_authorization") is not None:
                self._oauth_mode = (
                    OAUTH_MODE_MANUAL
                    if user_input["manual_authorization"]
                    else OAUTH_MODE_CALLBACK
                )
            if raw_mode not in AUTH_MODES:
                errors[CONF_AUTH_MODE] = "invalid_auth_mode"
            elif raw_mode == AUTH_MODE_MODERN_ONLY:
                if not caps and (
                    bool(opts.get(CONF_BUYING_ENABLED, True))
                    or bool(opts.get(CONF_SELLING_ENABLED, True))
                ):
                    errors[CONF_MODERN_CAPABILITIES] = "modern_capabilities_required"
                elif missing_required_modern_capabilities(opts, caps):
                    errors[CONF_MODERN_CAPABILITIES] = (
                        "modern_only_missing_required_capabilities"
                    )

            if not errors:
                if raw_mode == AUTH_MODE_MODERN_ONLY:
                    losses = modern_only_lost_functionality(
                        opts,
                        caps,
                        granted_scopes=granted,
                        previous_auth_mode=target_mode,
                    )
                    if losses:
                        self._pending_modern_only_step = {
                            "origin": "adjust_capabilities",
                            "losses": losses,
                            "raw_mode": raw_mode,
                            "caps": caps,
                            "browse_enabled": browse_enabled,
                        }
                        return await self.async_step_confirm_modern_only()
                return await self._async_apply_adjusted_capabilities(
                    raw_mode, caps, browse_enabled, disable_buying=False
                )
            form_mode = raw_mode
            form_caps = caps
            form_browse = browse_enabled
        else:
            form_mode = target_mode if target_mode in AUTH_MODES else AUTH_MODE_DUAL
            caps = normalize_modern_capabilities(opts.get(CONF_MODERN_CAPABILITIES))
            form_caps = caps if caps is not None else list(default_caps)
            form_browse = bool(opts.get(CONF_BROWSE_ENRICHMENT_ENABLED, False))

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_AUTH_MODE, default=form_mode
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=_auth_mode_select_options(),
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional(
                    CONF_MODERN_CAPABILITIES, default=form_caps
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=_modern_capability_select_options(),
                        multiple=True,
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional(CONF_BROWSE_ENRICHMENT_ENABLED, default=form_browse): bool,
                vol.Optional(
                    "manual_authorization",
                    default=self._oauth_mode == OAUTH_MODE_MANUAL,
                ): bool,
            }
        )
        return self.async_show_form(
            step_id="adjust_capabilities",
            data_schema=schema,
            errors=errors,
            description_placeholders=self._reauth_confirm_placeholders(),
        )

    async def _async_apply_adjusted_capabilities(
        self,
        raw_mode: str,
        caps: list[str],
        browse_enabled: bool,
        *,
        disable_buying: bool = False,
    ) -> config_entries.ConfigFlowResult:
        """Apply adjusted auth mode and capabilities and continue OAuth."""
        entry, opts, _ = self._reauth_target_context()
        if raw_mode != AUTH_MODE_MODERN_ONLY:
            self._modern_only_confirmed = False
            self._modern_only_disable_buying_confirmed = False
        self._data[CONF_AUTH_MODE] = raw_mode
        self._data[CONF_MODERN_CAPABILITIES] = caps
        self._data[CONF_BROWSE_ENRICHMENT_ENABLED] = browse_enabled
        if self.source == config_entries.SOURCE_REAUTH and entry is not None:
            pending = dict(
                entry.data.get(CONF_PENDING_OPTIONS)
                if isinstance(entry.data.get(CONF_PENDING_OPTIONS), Mapping)
                else opts
            )
            pending[CONF_AUTH_MODE] = raw_mode
            pending[CONF_MODERN_API_ENABLED] = raw_mode != AUTH_MODE_LEGACY
            pending[CONF_MODERN_CAPABILITIES] = caps
            pending[CONF_BROWSE_ENRICHMENT_ENABLED] = browse_enabled
            if raw_mode == AUTH_MODE_MODERN_ONLY and disable_buying:
                pending[CONF_BUYING_ENABLED] = False
            updated_data = dict(entry.data)
            updated_data[CONF_PENDING_OPTIONS] = pending
            self.hass.config_entries.async_update_entry(entry, data=updated_data)
            if _has_reusable_reauth_credentials(entry):
                return await self.async_step_reauth_reuse_credentials()
        if all(
            self._data.get(k)
            for k in (
                CONF_ENVIRONMENT,
                CONF_CLIENT_ID,
                CONF_CLIENT_SECRET,
                CONF_RUNAME,
            )
        ):
            self._requested_scopes = self._scopes_for_authorization()
            self.flow_impl = EbayOAuth2Implementation(
                self.hass, self._data, scope=self._requested_scopes
            )
            if self._oauth_mode == OAUTH_MODE_MANUAL:
                self._consent_url = build_consent_url(
                    self._data[CONF_ENVIRONMENT],
                    self._data[CONF_CLIENT_ID],
                    self._data[CONF_RUNAME],
                    self._state,
                    scope=self._requested_scopes,
                )
                return await self.async_step_manual()
            return await self.async_step_auth()
        return await self.async_step_credentials()

    async def async_step_confirm_modern_only(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Require explicit confirmation before entering modern-only mode with feature loss."""
        _ = user_input
        pending = self._pending_modern_only_step
        if pending is None:
            return await self.async_step_credentials()
        return self.async_show_menu(
            step_id="confirm_modern_only",
            menu_options=[
                "confirm_modern_only_use_dual",
                "confirm_modern_only_continue",
                "confirm_modern_only_back",
            ],
            description_placeholders={
                "lost_functionality_summary": format_modern_only_loss_summary(
                    pending["losses"]
                ),
            },
        )

    async def async_step_confirm_modern_only_continue(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Proceed with modern-only authorization after explicit user confirmation."""
        _ = user_input
        pending = self._pending_modern_only_step
        self._pending_modern_only_step = None
        if pending is None:
            return await self.async_step_credentials()
        losses = list(pending["losses"])
        disable_buying = "buying" in losses
        self._modern_only_confirmed = True
        self._modern_only_disable_buying_confirmed = disable_buying
        if pending["origin"] == "adjust_capabilities":
            return await self._async_apply_adjusted_capabilities(
                pending["raw_mode"],
                list(pending["caps"]),
                bool(pending["browse_enabled"]),
                disable_buying=disable_buying,
            )
        if self.source == config_entries.SOURCE_REAUTH and disable_buying:
            entry, opts, _ = self._reauth_target_context()
            if entry is not None:
                staged = dict(
                    entry.data.get(CONF_PENDING_OPTIONS)
                    if isinstance(entry.data.get(CONF_PENDING_OPTIONS), Mapping)
                    else opts
                )
                staged[CONF_AUTH_MODE] = AUTH_MODE_MODERN_ONLY
                staged[CONF_MODERN_API_ENABLED] = True
                staged[CONF_BUYING_ENABLED] = False
                updated_data = dict(entry.data)
                updated_data[CONF_PENDING_OPTIONS] = staged
                self.hass.config_entries.async_update_entry(entry, data=updated_data)
        return await self._async_start_oauth_from_credentials()

    async def async_step_confirm_modern_only_use_dual(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Switch to the recommended Modern API upgrade (dual) mode instead."""
        _ = user_input
        pending = self._pending_modern_only_step
        self._pending_modern_only_step = None
        self._modern_only_confirmed = False
        self._modern_only_disable_buying_confirmed = False
        if pending is None:
            return await self.async_step_credentials()
        if pending["origin"] == "adjust_capabilities":
            return await self._async_apply_adjusted_capabilities(
                AUTH_MODE_DUAL,
                list(pending["caps"]),
                bool(pending["browse_enabled"]),
                disable_buying=False,
            )
        self._data[CONF_AUTH_MODE] = AUTH_MODE_DUAL
        return await self._async_start_oauth_from_credentials()

    async def async_step_confirm_modern_only_back(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Return to the previous form without applying modern-only changes."""
        _ = user_input
        pending = self._pending_modern_only_step
        self._pending_modern_only_step = None
        if pending is not None and pending.get("origin") == "adjust_capabilities":
            return await self.async_step_adjust_capabilities()
        return await self.async_step_credentials()

    async def async_step_manual(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Choose or complete manual OAuth authorization."""
        if user_input is None and not self._data:
            self._oauth_mode = OAUTH_MODE_MANUAL
            return await self.async_step_credentials()

        errors: dict[str, str] = {}
        if user_input is not None:
            authorization_value = user_input["authorization_code"]
            callback_params = extract_oauth_callback_params(authorization_value)
            state = callback_params.get("state", [None])[0]
            if callback_params and state != self._state:
                errors["base"] = "invalid_state"
                return self._manual_form(errors)
            try:
                code = extract_authorization_code(authorization_value)
                client = EbayApiClient(
                    async_get_clientsession(self.hass),
                    environment=self._data[CONF_ENVIRONMENT],
                    client_id=self._data[CONF_CLIENT_ID],
                    client_secret=self._data[CONF_CLIENT_SECRET],
                    runame=self._data[CONF_RUNAME],
                    refresh_token=None,
                    site_id=self._data[CONF_SITE_ID],
                )
                payload = await client.async_exchange_authorization_code(code)
            except EbayAuthError:
                errors["base"] = "cannot_connect"
            else:
                return await self.async_oauth_create_entry(
                    {
                        "auth_implementation": self.flow_impl.domain,
                        "token": payload,
                    }
                )

        return self._manual_form(errors)

    async def async_step_oauth(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Backward-compatible alias for in-progress legacy manual flows."""
        return await self.async_step_manual(user_input)

    def _manual_form(self, errors: dict[str, str]) -> config_entries.ConfigFlowResult:
        """Return the manual OAuth fallback form."""
        placeholders = self._setup_description_placeholders()
        placeholders["consent_url"] = self._consent_url or ""
        return self.async_show_form(
            step_id="manual",
            description_placeholders=placeholders,
            data_schema=vol.Schema({vol.Required("authorization_code"): str}),
            errors=errors,
        )

    def _credentials_schema(self, defaults: dict[str, Any]) -> vol.Schema:
        """Return the eBay application credential schema."""
        current_site_id = str(defaults.get(CONF_SITE_ID, DEFAULT_SITE_ID))
        options = [
            selector.SelectOptionDict(value=site_id, label=name)
            for site_id, name in MARKETPLACE_NAMES.items()
        ]
        if current_site_id and current_site_id not in MARKETPLACE_NAMES:
            options.append(
                selector.SelectOptionDict(
                    value=current_site_id, label=f"Site ID {current_site_id}"
                )
            )

        default_auth_mode = str(defaults.get(CONF_AUTH_MODE) or AUTH_MODE_DUAL)
        if default_auth_mode not in AUTH_MODES:
            default_auth_mode = AUTH_MODE_DUAL

        return vol.Schema(
            {
                vol.Required(
                    CONF_ENVIRONMENT,
                    default=defaults.get(CONF_ENVIRONMENT, "production"),
                ): vol.In(ENVIRONMENTS),
                vol.Required(
                    CONF_CLIENT_ID,
                    default=defaults.get(CONF_CLIENT_ID, ""),
                ): str,
                vol.Required(CONF_CLIENT_SECRET): selector.TextSelector(
                    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
                ),
                vol.Required(
                    CONF_RUNAME,
                    default=defaults.get(CONF_RUNAME, ""),
                ): str,
                vol.Required(
                    CONF_SITE_ID,
                    default=current_site_id,
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=options,
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional(
                    CONF_AUTH_MODE,
                    default=default_auth_mode,
                ): selector.SelectSelector(
                    selector.SelectSelectorConfig(
                        options=_auth_mode_select_options(),
                        mode=selector.SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional(
                    CONF_BROWSE_ENRICHMENT_ENABLED,
                    default=bool(defaults.get(CONF_BROWSE_ENRICHMENT_ENABLED, False)),
                ): bool,
                vol.Optional(
                    "manual_authorization",
                    default=defaults.get(
                        "manual_authorization", self._oauth_mode == OAUTH_MODE_MANUAL
                    ),
                ): bool,
            }
        )

    def _setup_description_placeholders(self) -> dict[str, str]:
        """Return setup instruction URLs for translation placeholders."""
        return {
            "callback_url": async_get_ebay_callback_url(self.hass),
            "developer_console_url": DEVELOPER_CONSOLE_URL,
            "oauth_setup_guide_url": OAUTH_SETUP_GUIDE_URL,
            "privacy_policy_url": PRIVACY_POLICY_URL,
        }

    def _reauth_defaults(self) -> dict[str, Any]:
        """Return safe non-secret defaults from the existing entry during reauth."""
        if self.source != config_entries.SOURCE_REAUTH:
            return {}
        entry = self._get_reauth_entry()
        defaults = {k: v for k, v in entry.data.items() if k != CONF_CLIENT_SECRET}
        pending = entry.data.get(CONF_PENDING_OPTIONS)
        opts = (
            {**DEFAULT_OPTIONS, **pending}
            if isinstance(pending, Mapping)
            else {**DEFAULT_OPTIONS, **dict(getattr(entry, "options", {}) or {})}
        )
        defaults[CONF_AUTH_MODE] = infer_auth_mode(
            entry.data.get(CONF_OAUTH_SCOPES), opts
        )
        defaults[CONF_BROWSE_ENRICHMENT_ENABLED] = bool(
            opts.get(CONF_BROWSE_ENRICHMENT_ENABLED, False)
        )
        return defaults

    def _scopes_for_authorization(self) -> str:
        """Return scopes for the current authorize/reauth attempt."""
        requested_mode = self._data.get(CONF_AUTH_MODE)
        if self.source != config_entries.SOURCE_REAUTH:
            mode = requested_mode or AUTH_MODE_LEGACY
            options = {**DEFAULT_OPTIONS, CONF_AUTH_MODE: mode}
            if CONF_BROWSE_ENRICHMENT_ENABLED in self._data:
                options[CONF_BROWSE_ENRICHMENT_ENABLED] = bool(
                    self._data[CONF_BROWSE_ENRICHMENT_ENABLED]
                )
            if CONF_MODERN_CAPABILITIES in self._data:
                options[CONF_MODERN_CAPABILITIES] = self._data[CONF_MODERN_CAPABILITIES]
            return scopes_for_options(options, auth_mode=mode)
        entry = self._get_reauth_entry()
        pending = entry.data.get(CONF_PENDING_OPTIONS)
        if isinstance(pending, Mapping):
            options = {**DEFAULT_OPTIONS, **pending}
        else:
            options = {**DEFAULT_OPTIONS, **dict(getattr(entry, "options", {}) or {})}
        if CONF_BROWSE_ENRICHMENT_ENABLED in self._data:
            options[CONF_BROWSE_ENRICHMENT_ENABLED] = bool(
                self._data[CONF_BROWSE_ENRICHMENT_ENABLED]
            )
        if CONF_MODERN_CAPABILITIES in self._data:
            options[CONF_MODERN_CAPABILITIES] = self._data[CONF_MODERN_CAPABILITIES]
        mode = requested_mode or infer_auth_mode(
            entry.data.get(CONF_OAUTH_SCOPES), options
        )
        return scopes_for_options(options, auth_mode=mode)

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        """Return options flow."""
        return EbayOptionsFlow()


def _has_reusable_reauth_credentials(entry: Any) -> bool:
    """Return True when entry.data holds complete valid app credentials for reauth."""
    data = getattr(entry, "data", None)
    if not isinstance(data, Mapping):
        return False
    _, errors = _normalize_credentials(
        {
            CONF_ENVIRONMENT: data.get(CONF_ENVIRONMENT),
            CONF_CLIENT_ID: data.get(CONF_CLIENT_ID),
            CONF_CLIENT_SECRET: data.get(CONF_CLIENT_SECRET),
            CONF_RUNAME: data.get(CONF_RUNAME),
            CONF_SITE_ID: data.get(CONF_SITE_ID),
        }
    )
    return not errors


def _has_disallowed_identifier_chars(val: str) -> bool:
    """Check if an identifier contains whitespace, control characters, or non-printable chars."""
    for c in val:
        if c.isspace():
            return True
        code = ord(c)
        if code < 32 or (127 <= code <= 159):
            return True
        cat = unicodedata.category(c)
        if cat in ("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp", "Zs"):
            return True
    return False


def _normalize_credentials(
    user_input: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, str]]:
    """Normalize credential form input, trim whitespace, and validate formats."""
    data = dict(user_input)
    data.pop("manual_authorization", None)
    errors: dict[str, str] = {}

    # Auth mode validation (default legacy; fail closed on invalid value)
    if CONF_AUTH_MODE in user_input and user_input[CONF_AUTH_MODE] is not None:
        raw_mode = str(user_input[CONF_AUTH_MODE]).strip().lower()
        if raw_mode in AUTH_MODES:
            data[CONF_AUTH_MODE] = raw_mode
        else:
            data[CONF_AUTH_MODE] = raw_mode
            errors[CONF_AUTH_MODE] = "invalid_auth_mode"
    else:
        data[CONF_AUTH_MODE] = AUTH_MODE_LEGACY

    if (
        CONF_BROWSE_ENRICHMENT_ENABLED in user_input
        and user_input[CONF_BROWSE_ENRICHMENT_ENABLED] is not None
    ):
        data[CONF_BROWSE_ENRICHMENT_ENABLED] = bool(
            user_input[CONF_BROWSE_ENRICHMENT_ENABLED]
        )

    # Environment validation (fail-closed)
    if CONF_ENVIRONMENT in user_input and user_input[CONF_ENVIRONMENT] is not None:
        raw_env = str(user_input[CONF_ENVIRONMENT]).strip()
        if raw_env in ENVIRONMENTS:
            data[CONF_ENVIRONMENT] = raw_env
        elif raw_env.lower() in ENVIRONMENTS:
            data[CONF_ENVIRONMENT] = raw_env.lower()
        else:
            data[CONF_ENVIRONMENT] = raw_env
            errors[CONF_ENVIRONMENT] = "invalid_environment"
    else:
        data[CONF_ENVIRONMENT] = "production"

    for field in (
        CONF_CLIENT_ID,
        CONF_CLIENT_SECRET,
        CONF_RUNAME,
        CONF_SITE_ID,
    ):
        raw_value = data.get(field)
        value = "" if raw_value is None else str(raw_value).strip()
        data[field] = value
        if not value:
            errors[field] = "required"

    client_id = data.get(CONF_CLIENT_ID, "")
    runame = data.get(CONF_RUNAME, "")

    # Validate RuName format: must not be a URL, Display Title, or contain whitespace/control chars
    if CONF_RUNAME not in errors:
        if (
            "://" in runame
            or runame.startswith("http:")
            or runame.startswith("https:")
            or "/" in runame
        ):
            errors[CONF_RUNAME] = "invalid_runame_url"
        elif " " in runame or runame.lower() in (
            "home assistant",
            "homeassistant",
            "home-assistant",
            "display title",
        ):
            errors[CONF_RUNAME] = "invalid_runame_title"
        elif _has_disallowed_identifier_chars(runame):
            errors[CONF_RUNAME] = "invalid_runame"

    # Validate Client ID format: must not be a URL, an RuName, or contain whitespace/control chars
    if CONF_CLIENT_ID not in errors:
        if (
            "://" in client_id
            or client_id.startswith("http:")
            or client_id.startswith("https:")
            or "/" in client_id
        ):
            errors[CONF_CLIENT_ID] = "invalid_client_id_url"
        elif runame and client_id == runame:
            errors[CONF_CLIENT_ID] = "invalid_client_id_runame"
        elif _has_disallowed_identifier_chars(client_id):
            errors[CONF_CLIENT_ID] = "invalid_client_id"

    if (
        CONF_SITE_ID in data
        and data[CONF_SITE_ID]
        and not is_known_site_id(data[CONF_SITE_ID])
    ):
        errors[CONF_SITE_ID] = "invalid_site_id"
    return data, errors
