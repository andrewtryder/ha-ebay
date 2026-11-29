"""OAuth helpers for the eBay integration."""

from __future__ import annotations

import json
import logging
import time
from http import HTTPStatus
from typing import Any

from aiohttp import ClientError, ClientTimeout
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.config_entry_oauth2_flow import (
    MY_AUTH_CALLBACK_PATH,
    LocalOAuth2Implementation,
    async_get_redirect_uri,
)
from yarl import URL

from .clients.endpoints import endpoints_for
from .clients.http import basic_auth_header as _basic_auth_header
from .clients.scopes import CORE_SCOPE
from .const import (
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_ENVIRONMENT,
    CONF_RUNAME,
    DOMAIN,
)
from .oauth_errors import (
    oauth_token_error,
    oauth_token_request_error,
    oauth_token_transient_error,
    validate_token_payload,
)

_LOGGER = logging.getLogger(__name__)

DEVELOPER_CONSOLE_URL = "https://developer.ebay.com/my/keys"
OAUTH_SETUP_GUIDE_URL = (
    "https://github.com/andrewtryder/ha-ebay/blob/main/docs/oauth-and-accounts.md"
)
PRIVACY_POLICY_URL = "https://github.com/andrewtryder/ha-ebay/blob/main/PRIVACY.md"


def auth_implementation_domain(environment: str, client_id: str) -> str:
    """Return the implementation key stored with config entries."""
    return f"{DOMAIN}:{environment}:{client_id}"


def async_get_ebay_callback_url(hass: HomeAssistant) -> str:
    """Return the Home Assistant OAuth callback URL for setup instructions."""
    try:
        return async_get_redirect_uri(hass)
    except (RuntimeError, TypeError, AttributeError):
        return MY_AUTH_CALLBACK_PATH


class EbayOAuth2Implementation(LocalOAuth2Implementation):
    """eBay OAuth implementation that uses RuName as provider redirect_uri."""

    def __init__(
        self,
        hass: HomeAssistant,
        data: dict[str, Any],
        *,
        scope: str = CORE_SCOPE,
    ) -> None:
        """Initialize the eBay OAuth implementation."""
        environment = data[CONF_ENVIRONMENT]
        endpoints = endpoints_for(environment)
        super().__init__(
            hass,
            auth_implementation_domain(environment, data[CONF_CLIENT_ID]),
            data[CONF_CLIENT_ID],
            data[CONF_CLIENT_SECRET],
            endpoints.authorize,
            endpoints.token,
        )
        self.environment = environment
        self.runame = data[CONF_RUNAME]
        self.scope = scope

    @property
    def name(self) -> str:
        """Name of the implementation."""
        return f"eBay {self.environment}"

    @property
    def redirect_uri(self) -> str:
        """Return Home Assistant's browser callback URI."""
        return async_get_ebay_callback_url(self.hass)

    @property
    def extra_authorize_data(self) -> dict[str, str]:
        """Return eBay OAuth authorize parameters."""
        return {"scope": self.scope}

    async def async_generate_authorize_url(self, flow_id: str) -> str:
        """Generate an eBay authorize URL with HA state and eBay RuName."""
        state_url = URL(await super().async_generate_authorize_url(flow_id))
        state = state_url.query["state"]
        return str(
            URL(self.authorize_url).with_query(
                {
                    "client_id": self.client_id,
                    "redirect_uri": self.runame,
                    "response_type": "code",
                    "scope": self.scope,
                    "state": state,
                }
            )
        )

    async def async_resolve_external_data(self, external_data: Any) -> dict[str, Any]:
        """Exchange callback data for eBay OAuth tokens."""
        return await self._token_request(
            {
                "grant_type": "authorization_code",
                "code": external_data["code"],
                "redirect_uri": self.runame,
            }
        )

    async def _async_refresh_token(self, token: dict[str, Any]) -> dict[str, Any]:
        """Refresh tokens, preserving eBay refresh_token omissions."""
        new_token = await self._token_request(
            {
                "grant_type": "refresh_token",
                "refresh_token": token["refresh_token"],
            }
        )
        return {**token, **new_token}

    async def _token_request(self, data: dict[str, str]) -> dict[str, Any]:
        """Make an authenticated eBay token request."""
        session = async_get_clientsession(self.hass)
        headers = {
            "Authorization": _basic_auth_header(self.client_id, self.client_secret),
            "Content-Type": "application/x-www-form-urlencoded",
        }
        _LOGGER.debug("Sending eBay OAuth token request to %s", self.token_url)
        try:
            resp = await session.post(
                self.token_url,
                headers=headers,
                data=data,
                timeout=ClientTimeout(total=30),
            )
        except (ClientError, TimeoutError) as exc:
            _LOGGER.debug("eBay OAuth token transport failed: %s", type(exc).__name__)
            raise oauth_token_transient_error(
                "eBay OAuth token request failed temporarily",
                token_url=self.token_url,
            ) from exc
        if resp.status >= HTTPStatus.BAD_REQUEST:
            error_code = await _log_oauth_error(resp.status, resp)
            raise oauth_token_error(
                resp.status,
                error_code=error_code,
                token_url=self.token_url,
            )
        try:
            payload = await resp.json(content_type=None)
        except (ClientError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            _LOGGER.debug(
                "Could not parse eBay OAuth token response: %s", type(exc).__name__
            )
            raise oauth_token_request_error(
                "eBay OAuth response was not valid JSON",
                token_url=self.token_url,
            ) from exc
        if not isinstance(payload, dict) or "expires_in" not in payload:
            raise oauth_token_request_error(
                "eBay OAuth response missing expiry or invalid object",
                token_url=self.token_url,
            )
        return validate_token_payload(payload, token_url=self.token_url)


def legacy_token_from_refresh_token(refresh_token: str) -> dict[str, Any]:
    """Return a HA OAuth token dict from a legacy refresh token."""
    return {
        "access_token": "",
        "refresh_token": refresh_token,
        "expires_in": 0,
        "expires_at": 0,
        "token_type": "Bearer",
    }


def normalize_new_token(token: dict[str, Any]) -> dict[str, Any]:
    """Return token data with HA expiry fields populated."""
    normalized = dict(token)
    normalized["expires_in"] = int(normalized["expires_in"])
    normalized["expires_at"] = time.time() + normalized["expires_in"]
    return normalized


async def _log_oauth_error(status: int, resp: Any) -> str | None:
    """Log only safe, recognized OAuth error codes and HTTP status."""
    error_code = None
    try:
        payload = json.loads(await resp.text())
        if isinstance(payload, dict):
            candidate = payload.get("error")
            if isinstance(candidate, str) and candidate in {
                "invalid_request",
                "invalid_client",
                "invalid_grant",
                "unauthorized_client",
                "unsupported_grant_type",
                "invalid_scope",
                "access_denied",
                "server_error",
                "temporarily_unavailable",
                "unsupported_response_type",
            }:
                error_code = candidate
    except (ClientError, TimeoutError, ValueError) as err:
        _LOGGER.debug(
            "Could not read eBay OAuth error response: %s", type(err).__name__
        )
    _LOGGER.debug(
        "eBay OAuth token request failed (%s): %s", status, error_code or "unknown"
    )
    return error_code
