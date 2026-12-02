"""
Issue short-lived credentials for the Cloudflare TURN relay.
"""

import asyncio
import logging
import re
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

import httpx

from app.utils.logging import LOGGER_NAME

_CLOUDFLARE_ORIGIN = "https://rtc.live.cloudflare.com"
_TURN_URL = "turns:turn.cloudflare.com:443?transport=tcp"
_REQUEST_TIMEOUT_SECONDS = 8
_REVOCATION_TIMEOUT_SECONDS = 4
_REVOCATION_BUDGET_SECONDS = 10
_REVOCATION_RETRY_SECONDS = 0.5
_RETRYABLE_RESPONSE_CODES = {429, 500, 502, 503, 504}
_CREDENTIAL_FIELD = re.compile(r"[A-Za-z0-9_+=./:@-]{1,512}")
_LOGGER = logging.getLogger(LOGGER_NAME)


class TurnUnavailable(Exception):
    """
    Report that Cloudflare did not issue usable TURN credentials.
    """


@dataclass(frozen=True, slots=True)
class TurnCredentials:
    """
    Hold the credentials for one live session.
    """

    username: str = field(repr=False)
    credential: str = field(repr=False)

    def ice_server(self) -> dict[str, str | list[str]]:
        """
        Build the ICE server settings for one WebRTC endpoint.

        :return: TURN over TLS on port 443, using these credentials.
        """
        return {
            "urls": [_TURN_URL],
            "username": self.username,
            "credential": self.credential,
        }


class CloudflareTurn:
    """
    Exchange the persistent server key for temporary live-view credentials.
    """

    def __init__(self, key_id: str, api_token: str) -> None:
        self._path = f"/v1/turn/keys/{quote(key_id, safe='')}/credentials"
        self._api_token = api_token

    async def issue(self, ttl: int) -> TurnCredentials:
        """
        Create a temporary credential for one authorized session.

        :param ttl: Lifetime in seconds.
        :return: A credential for the configured relay.
        :raises TurnUnavailable: If the API does not issue a usable credential.
        """
        try:
            async with asyncio.timeout(_REQUEST_TIMEOUT_SECONDS), self._http() as http:
                response = await http.post(
                    f"{self._path}/generate-ice-servers", json={"ttl": ttl}
                )
                if response.status_code != 201:
                    raise TurnUnavailable
                data: Any = response.json()
            servers = data.get("iceServers") if isinstance(data, dict) else None
            if isinstance(servers, list):
                for server in servers:
                    if (credentials := _parse_turn(server)) is not None:
                        return credentials
        except httpx.HTTPError, TimeoutError, ValueError:
            raise TurnUnavailable from None
        raise TurnUnavailable

    async def revoke(self, credentials: TurnCredentials) -> None:
        """
        Request early revocation after the live session ends.

        :param credentials: The issued credential to revoke.
        """
        username = quote(credentials.username, safe="")
        try:
            async with (
                asyncio.timeout(_REVOCATION_BUDGET_SECONDS),
                self._http() as http,
            ):
                for attempt in range(2):
                    if attempt:
                        await asyncio.sleep(_REVOCATION_RETRY_SECONDS)
                    try:
                        response = await http.post(
                            f"{self._path}/{username}/revoke",
                            timeout=_REVOCATION_TIMEOUT_SECONDS,
                        )
                    except httpx.TransportError:
                        continue
                    if response.status_code == 204:
                        return
                    if response.status_code not in _RETRYABLE_RESPONSE_CODES:
                        break
        except TimeoutError:
            pass
        _LOGGER.warning("Cloudflare TURN credential revocation could not be confirmed.")

    def _http(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            base_url=_CLOUDFLARE_ORIGIN,
            headers={"Authorization": f"Bearer {self._api_token}"},
            timeout=_REQUEST_TIMEOUT_SECONDS,
            trust_env=False,
        )


def _parse_turn(server: object) -> TurnCredentials | None:
    if not isinstance(server, dict):
        return None
    urls = server.get("urls")
    username = server.get("username")
    credential = server.get("credential")
    if (
        isinstance(urls, list)
        and _TURN_URL in urls
        and isinstance(username, str)
        and _CREDENTIAL_FIELD.fullmatch(username)
        and isinstance(credential, str)
        and _CREDENTIAL_FIELD.fullmatch(credential)
    ):
        return TurnCredentials(username, credential)
    return None
