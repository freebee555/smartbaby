from __future__ import annotations

import hmac
import ipaddress
import logging

from fastapi import HTTPException, Request, status

from mac_server.config import MacServerSettings

logger = logging.getLogger(__name__)


class RequestGuard:
    """Enforces client IP/CIDR allowlist and constant-time Bearer Token verification."""

    def __init__(self, settings: MacServerSettings) -> None:
        self._api_token = settings.api_token.strip()
        self._networks = settings.parsed_allowed_networks()
        if not self._api_token or self._api_token == "change-me-to-a-strong-random-token":
            logger.warning(
                "MAC_SERVER_API_TOKEN is empty or still set to the default placeholder. "
                "Generate a strong token in .env before exposing on LAN."
            )

    def _is_ip_allowed(self, client_host: str | None) -> bool:
        if not self._networks:
            return True
        if not client_host:
            return False
        try:
            addr = ipaddress.ip_address(client_host)
        except ValueError:
            return False
        # Normalize IPv4-mapped IPv6 addresses (e.g. ::ffff:192.0.2.5)
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        return any(addr in net for net in self._networks)

    def verify(self, request: Request) -> None:
        client_host = request.client.host if request.client else None
        if not self._is_ip_allowed(client_host):
            logger.warning("Blocked request from unauthorized IP: %s", client_host)
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Client IP not in allowlist",
            )

        if self._api_token:
            auth_header = request.headers.get("Authorization", "")
            prefix = "Bearer "
            if not auth_header.startswith(prefix):
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Missing Bearer token",
                )
            provided = auth_header[len(prefix) :].strip()
            if not hmac.compare_digest(provided, self._api_token):
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Invalid Bearer token",
                )
