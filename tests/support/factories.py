"""Reusable mock clients and HTTP response builders for unit tests."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

from custom_components.ebay.api import EbayApiClient
from custom_components.ebay.clients.resilience import BoundedRetryPolicy


def ebay_api_client(
    session: Any | None = None,
    *,
    environment: str = "production",
    site_id: str = "0",
    client_id: str = "client",
    client_secret: str = "client-secret",
    runame: str = "runame",
    refresh_token: str = "refresh-token",
    access_token: str = "access-token",
    fresh_token: str = "fresh-token",
    buyer_provider: Any | None = None,
) -> EbayApiClient:
    """Construct an ``EbayApiClient`` with token mocks for isolated unit tests."""
    client = EbayApiClient(
        session or MagicMock(),
        environment=environment,
        client_id=client_id,
        client_secret=client_secret,
        runame=runame,
        refresh_token=refresh_token,
        site_id=site_id,
        retry_policy=BoundedRetryPolicy(base_delay=0),
        buyer_provider=buyer_provider,
    )
    client.async_get_access_token = AsyncMock(return_value=access_token)
    client.async_refresh_access_token = AsyncMock(return_value=fresh_token)
    return client


def aiohttp_json_response(
    payload: Any, status: int = 200, headers: dict[str, str] | None = None
) -> MagicMock:
    """Return an aiohttp response context manager that serves JSON."""
    response = MagicMock(status=status, headers=headers or {})
    response.json = AsyncMock(return_value=payload)
    response.read = AsyncMock(return_value=b"")
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=response)
    context.__aexit__ = AsyncMock(return_value=False)
    return context


def aiohttp_bytes_response(data: bytes, status: int = 200) -> MagicMock:
    """Return an aiohttp response context manager that serves raw bytes."""
    response = MagicMock(status=status)
    response.read = AsyncMock(return_value=data)
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=response)
    context.__aexit__ = AsyncMock(return_value=False)
    return context
