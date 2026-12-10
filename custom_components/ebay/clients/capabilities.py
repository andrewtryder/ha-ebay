"""Per-client API capability cache and provider selection state."""

from __future__ import annotations

from collections.abc import Iterable

from ..marketplace import marketplace_id_for_site


class ApiCapabilityCache:
    """Track permanent modern-API entitlement denials and active section providers.

    Strictly scoped to one ``EbayApiClient`` instance (single account/environment/app)
    so accounts and applications never share cached capability or entitlement state.
    """

    def __init__(self) -> None:
        self._denied_operations: dict[str, str] = {}
        self.last_provider_by_section: dict[str, str] = {}
        self.fallback_reasons: dict[str, str] = {}

    def _op_key(self, environment: str, site_id: str, operation: str) -> str:
        """Build an isolated capability key scoped to environment and marketplace."""
        return f"{environment}:{site_id}:{operation}"

    def mark_denied(
        self,
        operation: str,
        reason: str = "entitlement_denied",
        *,
        environment: str = "",
        site_id: str = "",
    ) -> None:
        """Record a permanent entitlement/permission denial so it is not re-probed."""
        key = self._op_key(environment, site_id, operation)
        self._denied_operations[key] = reason

    def is_denied(
        self,
        operation: str,
        *,
        environment: str = "",
        site_id: str = "",
    ) -> bool:
        """Return True if the operation previously failed with a permanent denial."""
        key = self._op_key(environment, site_id, operation)
        if key in self._denied_operations:
            return True
        # Also honor unscoped marks when caller omitted env/site_id.
        if (environment or site_id) and self._op_key(
            "", "", operation
        ) in self._denied_operations:
            return True
        return False

    def denied_operations(self) -> dict[str, str]:
        """Return a sanitized copy of permanently denied operations and reasons."""
        result: dict[str, str] = {}
        for key, reason in sorted(self._denied_operations.items()):
            # Strip env/site prefix only if empty; otherwise keep safe operation suffix.
            parts = key.split(":", 2)
            op = parts[2] if len(parts) == 3 and parts[2] else key
            result[op] = reason
        return result

    def clear(self) -> None:
        """Reset cached capability denials and provider telemetry."""
        self._denied_operations.clear()
        self.last_provider_by_section.clear()
        self.fallback_reasons.clear()

    def can_use_modern(
        self,
        operation: str,
        *,
        granted_scopes: set[str],
        site_id: str,
        required_scopes: Iterable[str],
        environment: str = "",
        require_all: bool = True,
    ) -> bool:
        """Return whether a modern operation is eligible given marketplace, scopes, and denials."""
        if marketplace_id_for_site(site_id) is None:
            return False
        if self.is_denied(operation, environment=environment, site_id=site_id):
            return False
        req = tuple(required_scopes)
        if not req:
            return True
        if require_all:
            return all(scope in granted_scopes for scope in req)
        return any(scope in granted_scopes for scope in req)
