"""HTTP transport for the SleepMe developer API.

Responsibilities:
- Authorize requests with bearer token.
- Rate-limit locally (sliding window, concurrency-safe via instance lock).
- Retry on 429 + 5xx with monotonically increasing backoff, honoring Retry-After.
- Surface auth failures (401/403) and connection failures as typed exceptions.

Local rate limiting treats reads and commands differently:
- A read (GET) that finds the window full is refused with SleepMeRateLimited,
  apart from a short edge grace. A skipped poll costs nothing; the coordinator
  keeps its last data and polls again next interval.
- A command (any other method) is a person or an automation asking for a
  change, so it waits for the next free slot, up to COMMAND_MAX_WAIT, instead
  of failing with an error toast. Waiting commands are served in arrival
  order, and while any command waits, reads are refused so a poll cannot take
  the slot it is waiting for.

Does NOT:
- Manage its own httpx client lifecycle. The client is HA's shared instance,
  obtained via get_async_client(hass).

If the server asks us to wait (Retry-After), we honor that inside api_request.
While that sleep is in progress the local deque is not cleared, so a concurrent
caller can still trip SleepMeRateLimited — which is the desired behavior:
the server is asking us to back off, so we should locally back off too.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Mapping
from email.utils import parsedate_to_datetime
from typing import Any
from weakref import WeakValueDictionary

import httpx
from homeassistant.core import HomeAssistant
from homeassistant.helpers.httpx_client import get_async_client

_LOGGER = logging.getLogger(__name__)

MAX_REQUESTS_PER_MINUTE = 9
RATE_LIMIT_WINDOW = 60  # seconds
# Edge grace: when the deque is at capacity but the oldest entry is within this
# many seconds of expiring, absorb the wait in-call instead of raising. Prevents
# benign timing skew at the window boundary from cascading into UpdateFailed +
# entity-flap when an install sits at the per-account ceiling (e.g. 3 devices
# polling at 20s = 9 req/min exactly).
RATE_LIMIT_EDGE_GRACE = 5.0  # seconds
# How long a command may wait for a free slot. Reads are held back while a
# command waits, so every entry in the window expires within one window and
# the k-th waiting command (k <= MAX_REQUESTS_PER_MINUTE) gets a slot in time.
COMMAND_MAX_WAIT = float(RATE_LIMIT_WINDOW)  # seconds
DEFAULT_RETRIES = 3
BACKOFF_BASE_429 = 30  # seconds
BACKOFF_BASE_5XX = 10  # seconds
BACKOFF_BASE_TIMEOUT = 10  # seconds
BACKOFF_CEILING = (
    600  # seconds (10 min); Retry-After may exceed this and we honor it anyway.
)


class SleepMeAPIError(Exception):
    """Base for typed transport errors."""


class SleepMeAuthError(SleepMeAPIError):
    """401/403 from the API. Coordinator should raise ConfigEntryAuthFailed."""


class SleepMeRateLimited(SleepMeAPIError):
    """Local rate-limiter would have blocked the request. Caller decides retry."""


class SleepMeSlotReserved(SleepMeRateLimited):
    """A read was refused because a command is waiting for the next slot."""


class SleepMeConnectionError(SleepMeAPIError):
    """Network-level failure (DNS, refused, timeout). Coordinator should raise UpdateFailed."""


class SleepMeAPI:
    """Per-(api_url, token) transport instance.

    The class-level `_instances` cache dedupes SleepMeAPI objects by (api_url,
    token). All SleepMeClient instances using the same token share one deque
    and one lock — so the local rate limiter actually maps to the per-account
    server-side budget instead of multiplying by N config entries.

    `_instances` is a WeakValueDictionary: as soon as the last SleepMeClient
    referencing a given transport is GC'd (e.g. all entries with that token
    are unloaded), the cached entry disappears.
    """

    _instances: WeakValueDictionary[tuple[str, str], SleepMeAPI] = WeakValueDictionary()

    @classmethod
    def get_or_create(
        cls,
        hass: HomeAssistant,
        api_url: str,
        token: str,
        max_requests_per_minute: int = MAX_REQUESTS_PER_MINUTE,
    ) -> SleepMeAPI:
        """Return the shared transport for this (api_url, token) pair."""
        key = (api_url, token)
        existing = cls._instances.get(key)
        if existing is not None:
            return existing
        new = cls(hass, api_url, token, max_requests_per_minute)
        cls._instances[key] = new
        return new

    def __init__(
        self,
        hass: HomeAssistant,
        api_url: str,
        token: str,
        max_requests_per_minute: int = MAX_REQUESTS_PER_MINUTE,
    ) -> None:
        self.api_url = api_url
        self.token = token
        self.client = get_async_client(hass)
        self._request_times: deque[float] = deque(maxlen=max_requests_per_minute)
        # Commands waiting for a slot, oldest first. Guarded by _lock.
        self._waiting_commands: deque[object] = deque()
        self._lock = asyncio.Lock()

    # No close() — the httpx client is HA's shared instance and we must not close it.

    async def api_request(
        self,
        method: str,
        endpoint: str,
        *,
        data: dict | None = None,
        params: Mapping[str, str | int] | None = None,
        retries: int = DEFAULT_RETRIES,
    ) -> Any:
        """Send one request with retry-on-transient-error.

        Raises:
            SleepMeAuthError: on 401/403.
            SleepMeRateLimited: if local rate limiter would block (no queueing).
            SleepMeConnectionError: on network failure or timeout exhaustion.
            httpx.HTTPStatusError: on non-retriable HTTP errors after retries exhausted.
        """
        attempt = 1
        while True:
            await self._enforce_local_rate_limit(method, endpoint)
            try:
                return await self._perform_request(
                    method, endpoint, data=data, params=params
                )
            except httpx.HTTPStatusError as err:
                status = err.response.status_code
                if status in (401, 403):
                    raise SleepMeAuthError(f"{status} from {endpoint}") from err
                if status == 429 and attempt <= retries:
                    backoff = self._compute_backoff(
                        BACKOFF_BASE_429, attempt, err.response
                    )
                    _LOGGER.warning(
                        "429 on %s %s; attempt %d/%d, sleeping %.1fs",
                        method,
                        endpoint,
                        attempt,
                        retries,
                        backoff,
                    )
                    await asyncio.sleep(backoff)
                    attempt += 1
                    continue
                if status in (500, 502, 503, 504) and attempt <= retries:
                    backoff = self._compute_backoff(
                        BACKOFF_BASE_5XX, attempt, err.response
                    )
                    _LOGGER.warning(
                        "HTTP %d on %s %s; attempt %d/%d, sleeping %.1fs",
                        status,
                        method,
                        endpoint,
                        attempt,
                        retries,
                        backoff,
                    )
                    await asyncio.sleep(backoff)
                    attempt += 1
                    continue
                # Non-retriable / out of retries: re-raise.
                raise
            except httpx.TimeoutException as err:
                if attempt > retries:
                    raise SleepMeConnectionError(f"timeout on {endpoint}") from err
                backoff = min(
                    BACKOFF_BASE_TIMEOUT * (2 ** (attempt - 1)), BACKOFF_CEILING
                )
                _LOGGER.warning(
                    "Timeout on %s %s; attempt %d/%d, sleeping %.1fs",
                    method,
                    endpoint,
                    attempt,
                    retries,
                    backoff,
                )
                await asyncio.sleep(backoff)
                attempt += 1
            except httpx.RequestError as err:
                # DNS, connection refused, etc. Not worth retrying in-call;
                # coordinator's next poll will retry.
                raise SleepMeConnectionError(
                    f"request error on {endpoint}: {err}"
                ) from err

    async def _enforce_local_rate_limit(self, method: str, endpoint: str) -> None:
        """Record the request, wait for a slot, or raise.

        Sliding window: drop entries older than RATE_LIMIT_WINDOW, then check
        capacity.

        A read never takes a slot a command is waiting for: with a command in
        line it is refused at once (SleepMeSlotReserved), which the caller
        treats as a skipped poll. Otherwise a read at capacity may wait up to
        RATE_LIMIT_EDGE_GRACE, because multi-device installs at the ceiling
        routinely tip a few ms past the edge.

        A command at capacity joins the line and waits up to COMMAND_MAX_WAIT.
        Commands are served in arrival order: one takes a free slot only once
        every command ahead of it has one. Waiting happens outside the lock,
        so each wake-up re-checks capacity.
        """
        is_command = method.upper() != "GET"
        max_wait = COMMAND_MAX_WAIT if is_command else RATE_LIMIT_EDGE_GRACE
        deadline = time.monotonic() + max_wait
        ticket: object | None = None

        try:
            while True:
                async with self._lock:
                    now = time.monotonic()
                    self._drop_expired_requests(now)
                    maxlen = self._request_times.maxlen
                    if maxlen is None:
                        self._request_times.append(now)
                        return
                    free = maxlen - len(self._request_times)
                    if is_command:
                        ahead = (
                            self._waiting_commands.index(ticket)
                            if ticket is not None
                            else len(self._waiting_commands)
                        )
                    else:
                        ahead = len(self._waiting_commands)
                    if free > ahead:
                        self._request_times.append(now)
                        return
                    if not is_command and self._waiting_commands:
                        _LOGGER.debug(
                            "Local rate limit: %s %s refused; the next slot is "
                            "reserved for a waiting command",
                            method,
                            endpoint,
                        )
                        raise SleepMeSlotReserved(
                            f"{method} {endpoint}: slot reserved for a command"
                        )

                    # Entries expire oldest first. This request needs the
                    # (ahead - free + 1)-th expiry, at the earliest.
                    needed = ahead - free
                    if needed < len(self._request_times):
                        earliest = RATE_LIMIT_WINDOW - (
                            now - self._request_times[needed]
                        )
                    else:
                        earliest = float(RATE_LIMIT_WINDOW)
                    if now + earliest > deadline:
                        # A refused read is routine: the coordinator keeps its
                        # last data and says so if it has to give up. A refused
                        # command is worth a warning: the user's request is lost.
                        _LOGGER.log(
                            logging.WARNING if is_command else logging.DEBUG,
                            "Local rate limit hit on %s %s; would need %.1fs. "
                            "Rejecting.",
                            method,
                            endpoint,
                            earliest,
                        )
                        raise SleepMeRateLimited(
                            f"{method} {endpoint}: local rate-limiter at capacity"
                        )
                    if is_command and ticket is None:
                        ticket = object()
                        self._waiting_commands.append(ticket)
                    wait = RATE_LIMIT_WINDOW - (now - self._request_times[0])

                _LOGGER.debug(
                    "Local rate limit full on %s %s; waiting %.3fs for a slot",
                    method,
                    endpoint,
                    wait,
                )
                await asyncio.sleep(max(wait, 0.0))
        finally:
            if ticket is not None:
                self._waiting_commands.remove(ticket)

    def _drop_expired_requests(self, now: float) -> None:
        while self._request_times and now - self._request_times[0] >= RATE_LIMIT_WINDOW:
            self._request_times.popleft()

    async def _perform_request(
        self,
        method: str,
        endpoint: str,
        *,
        data: dict | None,
        params: Mapping[str, str | int] | None,
    ) -> Any:
        headers = {"Authorization": f"Bearer {self.token}"}
        _LOGGER.debug("%s %s/%s data=%s", method, self.api_url, endpoint, data)
        response = await self.client.request(
            method,
            f"{self.api_url}/{endpoint}",
            headers=headers,
            json=data,
            params=params,
        )
        response.raise_for_status()
        return response.json()

    @staticmethod
    def _compute_backoff(base: int, attempt: int, response: httpx.Response) -> float:
        """Resolve backoff seconds.

        Honors Retry-After (integer seconds or HTTP-date), capped at
        BACKOFF_CEILING to bound worst-case downtime when the server returns
        an extreme value. Falls back to base * 2**(attempt-1), also capped.
        """

        def _cap(v: float) -> float:
            if v > BACKOFF_CEILING:
                _LOGGER.warning(
                    "Capping Retry-After %.0fs to ceiling %ds", v, BACKOFF_CEILING
                )
            return min(v, float(BACKOFF_CEILING))

        fallback = float(min(base * (2 ** (attempt - 1)), BACKOFF_CEILING))
        ra = response.headers.get("Retry-After")
        if not ra:
            return fallback

        try:
            seconds = int(ra)
        except ValueError:
            try:
                target = parsedate_to_datetime(ra).timestamp()
            except (TypeError, ValueError):
                _LOGGER.debug("Unparsable Retry-After: %r", ra)
                return fallback
            return _cap(max(0.0, target - time.time()))

        if seconds < 0:
            # Retry-After is a non-negative integer by definition. A negative
            # one would mean retrying at once against a server that is asking
            # us to slow down, so it is treated like a missing header.
            _LOGGER.debug("Ignoring negative Retry-After: %r", ra)
            return fallback
        return _cap(float(seconds))
