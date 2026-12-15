"""Minimal, read-only Discord REST client: just enough to refresh attachment URLs.

Discord CDN attachment links are signed and expire (`?ex=...&hm=...`), so a URL stored when
the clip was posted may no longer download. Fetching the message returns fresh links.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx

log = logging.getLogger(__name__)

API_BASE = "https://discord.com/api/v10"
MAX_RATE_LIMIT_WAIT = 60.0  # a longer rate limit than this is an outage, not a pause
USER_AGENT = "DiscordBot (https://github.com/avehlies/pyks-smart-bot, 1.0) yks-clip-worker"


class DiscordError(Exception):
    """The API refused the request, for a reason that belongs to this clip (missing access...)."""


class DiscordUnavailable(DiscordError):
    """Discord, or our token, isn't working for any clip: a 5xx, a 401, a network failure or a
    rate limit that won't clear soon. Not the clip's fault, so it shouldn't cost it an attempt."""

    def __init__(self, message: str, *, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after  # seconds Discord asked us to wait, if it did


def retry_after_of(response: httpx.Response) -> float:
    """How long a 429 says to wait: its JSON body, else the Retry-After header, else 1s."""
    try:
        return float(response.json()["retry_after"])
    except (ValueError, KeyError, TypeError):  # not JSON, or no such field
        pass
    try:
        return float(response.headers["Retry-After"])
    except (KeyError, ValueError):
        return 1.0


class DiscordAPI:
    def __init__(self, token: str, http: httpx.AsyncClient | None = None) -> None:
        self._http = http or httpx.AsyncClient(timeout=20.0)
        self._headers = {"Authorization": f"Bot {token}", "User-Agent": USER_AGENT}

    async def aclose(self) -> None:
        await self._http.aclose()

    async def check(self) -> None:
        """Raise DiscordUnavailable unless Discord answers and accepts the token."""
        try:
            response = await self._http.get(f"{API_BASE}/users/@me", headers=self._headers)
        except httpx.TransportError as exc:
            raise DiscordUnavailable(f"Can't reach Discord: {exc!r}") from exc
        if response.status_code == 429:
            raise DiscordUnavailable(
                "Discord is rate limiting us", retry_after=retry_after_of(response)
            )
        if response.status_code != 200:
            raise DiscordUnavailable(
                f"Discord check failed: HTTP {response.status_code} {response.text[:200]}"
            )

    async def fetch_message(self, channel_id: int, message_id: int) -> dict[str, Any] | None:
        """The message JSON, or None if it (or the channel) no longer exists."""
        url = f"{API_BASE}/channels/{channel_id}/messages/{message_id}"
        for _ in range(5):
            try:
                response = await self._http.get(url, headers=self._headers)
            except httpx.TransportError as exc:
                raise DiscordUnavailable(f"Can't reach Discord: {exc!r}") from exc
            if response.status_code == 429:
                retry_after = retry_after_of(response)
                if retry_after > MAX_RATE_LIMIT_WAIT:
                    raise DiscordUnavailable(
                        f"Discord rate limit: retry after {retry_after:.0f}s",
                        retry_after=retry_after,
                    )
                log.info("Discord rate limit; waiting %.1fs", retry_after)
                await asyncio.sleep(retry_after)
                continue
            if response.status_code == 404:
                return None
            if response.status_code == 401 or response.status_code >= 500:
                raise DiscordUnavailable(
                    f"GET message {message_id} failed: HTTP {response.status_code} "
                    f"{response.text[:200]}"
                )
            if response.status_code >= 400:
                # Discord's body says why, e.g. {"code": 50001, "message": "Missing Access"}.
                raise DiscordError(
                    f"GET message {message_id} in channel {channel_id} failed: "
                    f"HTTP {response.status_code} {response.text[:200]}"
                )
            return response.json()
        raise DiscordUnavailable("Rate limited repeatedly")

    async def fresh_attachment_url(
        self, channel_id: int, message_id: int, attachment_id: int
    ) -> str | None:
        """A current download URL for one attachment, or None if it's gone."""
        message = await self.fetch_message(channel_id, message_id)
        if message is None:
            return None
        for attachment in message.get("attachments", []):
            if int(attachment["id"]) == attachment_id:
                return attachment["url"]
        return None
