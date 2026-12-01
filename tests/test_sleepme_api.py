"""Transport-layer tests: backoff, Retry-After, rate-limit-raises."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from custom_components.sleepme_thermostat.sleepme_api import (
    BACKOFF_BASE_429,
    MAX_REQUESTS_PER_MINUTE,
    RATE_LIMIT_WINDOW,
    SleepMeAPI,
    SleepMeAuthError,
    SleepMeRateLimited,
    SleepMeSlotReserved,
)
from homeassistant.core import HomeAssistant


@pytest.fixture
def api(hass: HomeAssistant) -> SleepMeAPI:
    """Return a SleepMeAPI instance with a mocked httpx client."""
    inst = SleepMeAPI(hass, "https://api.test/v1", "tok")
    inst.client = MagicMock()
    inst.client.request = AsyncMock()
    return inst


class _ScriptedClock:
    """Deterministic clock for the limiter: sleeping advances time.

    The limiter reads the clock more than once, so tests script every read
    through this object instead of mocking sleep alone. `hooks` run after each
    sleep, which lets a test act as another caller taking a slot meanwhile.
    """

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start
        self.slept: list[float] = []
        self.hooks: list = []

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(round(seconds, 3))
        self.now += seconds
        if self.hooks:
            self.hooks.pop(0)()


def _scripted(clock: _ScriptedClock):
    return (
        patch(
            "custom_components.sleepme_thermostat.sleepme_api.time.monotonic",
            clock.monotonic,
        ),
        patch(
            "custom_components.sleepme_thermostat.sleepme_api.asyncio.sleep",
            clock.sleep,
        ),
    )


def _ok_response() -> MagicMock:
    ok = MagicMock()
    ok.raise_for_status = MagicMock()
    ok.json = MagicMock(return_value={"ok": True})
    return ok


def _http_response(status: int, headers: dict | None = None) -> httpx.Response:
    return httpx.Response(
        status,
        headers=headers or {},
        request=httpx.Request("GET", "https://api.test/v1/devices"),
    )


async def test_backoff_progression_monotonically_increases(
    api: SleepMeAPI,
) -> None:
    """429 with no Retry-After: backoff is 30, 60, 120 across three attempts."""
    responses = [
        _http_response(429),
        _http_response(429),
        _http_response(429),
        _http_response(200),
    ]
    api.client.request.side_effect = [
        (
            httpx.HTTPStatusError("429", request=r.request, response=r)
            if r.status_code == 429
            else r
        )
        for r in responses
    ]
    # Last response needs raise_for_status to be a no-op and json() to return something.
    # Easier path: short-circuit via mock the last call to return a real 200.
    final_ok = MagicMock()
    final_ok.raise_for_status = MagicMock()
    final_ok.json = MagicMock(return_value={"ok": True})
    api.client.request.side_effect = [
        httpx.HTTPStatusError(
            "429", request=responses[0].request, response=responses[0]
        ),
        httpx.HTTPStatusError(
            "429", request=responses[1].request, response=responses[1]
        ),
        httpx.HTTPStatusError(
            "429", request=responses[2].request, response=responses[2]
        ),
        final_ok,
    ]

    with patch(
        "custom_components.sleepme_thermostat.sleepme_api.asyncio.sleep",
        new_callable=AsyncMock,
    ) as mock_sleep:
        result = await api.api_request("GET", "devices", retries=3)

    assert result == {"ok": True}
    waited = [c.args[0] for c in mock_sleep.call_args_list]
    assert waited == [
        BACKOFF_BASE_429 * 1,  # 30
        BACKOFF_BASE_429 * 2,  # 60
        BACKOFF_BASE_429 * 4,  # 120
    ]


async def test_honors_retry_after_integer(api: SleepMeAPI) -> None:
    """Retry-After: 7 overrides the computed backoff."""
    final_ok = MagicMock()
    final_ok.raise_for_status = MagicMock()
    final_ok.json = MagicMock(return_value={"ok": True})
    resp_429 = _http_response(429, headers={"Retry-After": "7"})
    api.client.request.side_effect = [
        httpx.HTTPStatusError("429", request=resp_429.request, response=resp_429),
        final_ok,
    ]

    with patch(
        "custom_components.sleepme_thermostat.sleepme_api.asyncio.sleep",
        new_callable=AsyncMock,
    ) as mock_sleep:
        await api.api_request("GET", "devices", retries=3)

    assert mock_sleep.await_args_list[0].args[0] == 7.0


async def test_get_under_rate_limit_raises(api: SleepMeAPI) -> None:
    """Filling the deque manually triggers SleepMeRateLimited on next call."""
    now = time.monotonic()
    for _ in range(MAX_REQUESTS_PER_MINUTE):
        api._request_times.append(now)

    with pytest.raises(SleepMeRateLimited):
        await api.api_request("GET", "devices", retries=0)


async def test_window_edge_waits_briefly_instead_of_raising(
    api: SleepMeAPI,
) -> None:
    """Deque at capacity but oldest within RATE_LIMIT_EDGE_GRACE: sleep, proceed.

    Models the steady-state for a 3-device install at 20s polling: cumulative
    9 req/min sits exactly at the per-account ceiling, so the next call lands
    a few ms past the window edge. v4.1.1 absorbs that in-call.
    """
    clock = _ScriptedClock()
    # Oldest entry is 59s old -> wait would be ~1s, within the 5s grace.
    for _ in range(MAX_REQUESTS_PER_MINUTE):
        api._request_times.append(clock.now - (RATE_LIMIT_WINDOW - 1.0))
    api.client.request.return_value = _ok_response()

    with _scripted(clock)[0], _scripted(clock)[1]:
        result = await api.api_request("GET", "devices", retries=0)

    assert result == {"ok": True}
    assert clock.slept == [1.0]


async def test_wait_above_grace_still_raises(api: SleepMeAPI) -> None:
    """Deque at capacity with oldest well inside window still raises."""
    # Oldest entry is 30s old -> wait ~30s, far above the grace.
    base = time.monotonic() - 30.0
    for _ in range(MAX_REQUESTS_PER_MINUTE):
        api._request_times.append(base)

    with pytest.raises(SleepMeRateLimited):
        await api.api_request("GET", "devices", retries=0)


async def test_401_raises_auth_error_immediately(api: SleepMeAPI) -> None:
    """401 is non-retriable; no sleeps; SleepMeAuthError raised."""
    resp = _http_response(401)
    api.client.request.side_effect = httpx.HTTPStatusError(
        "401", request=resp.request, response=resp
    )

    with patch(
        "custom_components.sleepme_thermostat.sleepme_api.asyncio.sleep",
        new_callable=AsyncMock,
    ) as mock_sleep:
        with pytest.raises(SleepMeAuthError):
            await api.api_request("GET", "devices", retries=3)

    assert mock_sleep.await_count == 0


async def test_query_parameters_are_passed_to_httpx(api: SleepMeAPI) -> None:
    """The transport passes sleep-report query parameters separately from URLs."""
    response = MagicMock()
    response.raise_for_status = MagicMock()
    response.json = MagicMock(return_value={"reports": []})
    api.client.request.return_value = response

    params = {
        "start_date": "2026-07-13",
        "days_back": 6,
        "time_zone": "Europe/Budapest",
    }
    await api.api_request("GET", "sleep-reports", params=params, retries=0)

    assert api.client.request.await_args.kwargs["params"] == params


async def test_compute_backoff_falls_back_when_no_retry_after() -> None:
    """Static computation: base * 2**(attempt-1)."""
    resp = _http_response(429)
    assert SleepMeAPI._compute_backoff(30, 1, resp) == 30
    assert SleepMeAPI._compute_backoff(30, 2, resp) == 60
    assert SleepMeAPI._compute_backoff(30, 3, resp) == 120


async def test_compute_backoff_caps_at_ceiling() -> None:
    """Backoff cannot exceed BACKOFF_CEILING without a Retry-After."""
    resp = _http_response(429)
    # 30 * 2**10 = 30720, which should clamp to BACKOFF_CEILING (600).
    assert SleepMeAPI._compute_backoff(30, 11, resp) == 600


async def test_compute_backoff_caps_huge_retry_after(hass: HomeAssistant) -> None:
    """Server Retry-After is bounded by BACKOFF_CEILING (no 24h parking)."""
    resp = _http_response(429, headers={"Retry-After": "86400"})  # 1 day
    assert SleepMeAPI._compute_backoff(30, 1, resp) == 600


async def test_get_or_create_returns_shared_instance(hass: HomeAssistant) -> None:
    """Same (api_url, token) returns the same SleepMeAPI; different token does not."""
    a = SleepMeAPI.get_or_create(hass, "https://api.test/v1", "token-A")
    b = SleepMeAPI.get_or_create(hass, "https://api.test/v1", "token-A")
    c = SleepMeAPI.get_or_create(hass, "https://api.test/v1", "token-B")
    assert a is b
    assert a is not c


# ---- Hypothesis property tests ---------------------------------------------

from hypothesis import example, given  # noqa: E402
from hypothesis import strategies as st  # noqa: E402


@given(
    retry_after=st.text(
        alphabet=st.characters(min_codepoint=32, max_codepoint=126),
        max_size=64,
    )
)
@example(retry_after="-1")
def test_compute_backoff_handles_arbitrary_retry_after(retry_after: str) -> None:
    """No printable-ASCII Retry-After string crashes _compute_backoff."""
    resp = httpx.Response(
        429,
        headers={"Retry-After": retry_after},
        request=httpx.Request("GET", "https://x"),
    )
    result = SleepMeAPI._compute_backoff(30, 1, resp)
    assert isinstance(result, float)
    assert result >= 0


@given(attempt=st.integers(min_value=1, max_value=20))
def test_compute_backoff_no_retry_after_is_monotonic(attempt: int) -> None:
    """Without Retry-After, backoff is non-decreasing across attempts."""
    resp = httpx.Response(429, request=httpx.Request("GET", "https://x"))
    prev = SleepMeAPI._compute_backoff(30, max(1, attempt - 1), resp)
    curr = SleepMeAPI._compute_backoff(30, attempt, resp)
    assert curr >= prev


# ---------- commands wait for a slot; reads are refused ------------------------


async def test_command_waits_for_a_slot_instead_of_raising(api: SleepMeAPI) -> None:
    """A PATCH that finds the window full waits for the oldest entry to expire."""
    clock = _ScriptedClock()
    for _ in range(MAX_REQUESTS_PER_MINUTE):
        api._request_times.append(clock.now - 40.0)  # a slot frees in 20 s
    api.client.request.return_value = _ok_response()

    with _scripted(clock)[0], _scripted(clock)[1]:
        result = await api.api_request("PATCH", "devices/x", data={}, retries=0)

    assert result == {"ok": True}
    assert clock.slept == [20.0]
    assert len(api._request_times) == 1


async def test_read_with_the_same_wait_is_still_refused(api: SleepMeAPI) -> None:
    """A skipped poll costs nothing, so a GET does not queue."""
    clock = _ScriptedClock()
    for _ in range(MAX_REQUESTS_PER_MINUTE):
        api._request_times.append(clock.now - 40.0)

    with _scripted(clock)[0], _scripted(clock)[1]:
        with pytest.raises(SleepMeRateLimited):
            await api.api_request("GET", "devices/x", retries=0)

    assert clock.slept == []


async def test_command_waits_up_to_a_full_window(api: SleepMeAPI) -> None:
    """Every entry expires within one window, so a lone command always gets in."""
    clock = _ScriptedClock()
    for _ in range(MAX_REQUESTS_PER_MINUTE):
        api._request_times.append(clock.now - 5.0)  # a slot frees in 55 s
    api.client.request.return_value = _ok_response()

    with _scripted(clock)[0], _scripted(clock)[1]:
        result = await api.api_request("PATCH", "devices/x", data={}, retries=0)

    assert result == {"ok": True}
    assert clock.slept == [55.0]


def test_negative_retry_after_falls_back_to_computed_backoff() -> None:
    """A negative header must never become an immediate retry."""
    resp = httpx.Response(
        429,
        headers={"Retry-After": "-1"},
        request=httpx.Request("GET", "https://x"),
    )

    assert SleepMeAPI._compute_backoff(30, 1, resp) == 30.0
    assert SleepMeAPI._compute_backoff(30, 2, resp) == 60.0


async def test_waiter_rechecks_capacity_when_another_caller_took_the_slot(
    api: SleepMeAPI,
) -> None:
    """Sleeping outside the lock owns nothing: re-check, then wait again.

    While the command sleeps, nine other requests fill the window. The
    command must not append blindly (the bounded deque would silently drop
    an entry and the account budget would be exceeded). It re-checks, finds
    one slot opening before its deadline, waits for that, and then sends.
    """
    clock = _ScriptedClock()
    start = clock.now
    for _ in range(MAX_REQUESTS_PER_MINUTE):
        api._request_times.append(start - 40.0)  # all expire at start + 20

    def other_callers_fill_the_window() -> None:
        api._request_times.clear()
        api._request_times.append(start - 33.0)  # expires at start + 27
        for _ in range(MAX_REQUESTS_PER_MINUTE - 1):
            api._request_times.append(clock.now)  # start + 20

    clock.hooks = [other_callers_fill_the_window]
    api.client.request.return_value = _ok_response()

    with _scripted(clock)[0], _scripted(clock)[1]:
        result = await api.api_request("PATCH", "devices/x", data={}, retries=0)

    assert result == {"ok": True}
    assert clock.slept == [20.0, 7.0]
    assert len(api._request_times) == MAX_REQUESTS_PER_MINUTE


async def test_waiter_gives_up_at_its_deadline_after_a_recheck(
    api: SleepMeAPI,
) -> None:
    """The deadline is fixed when the command arrives; re-checks do not extend it."""
    clock = _ScriptedClock()
    start = clock.now
    for _ in range(MAX_REQUESTS_PER_MINUTE):
        api._request_times.append(start - 40.0)

    def other_callers_fill_the_window() -> None:
        api._request_times.clear()
        for _ in range(MAX_REQUESTS_PER_MINUTE):
            api._request_times.append(clock.now)  # next slot at start + 80

    clock.hooks = [other_callers_fill_the_window]

    with _scripted(clock)[0], _scripted(clock)[1]:
        with pytest.raises(SleepMeRateLimited):
            await api.api_request("PATCH", "devices/x", data={}, retries=0)

    assert clock.slept == [20.0]
    assert len(api._request_times) == MAX_REQUESTS_PER_MINUTE
    api.client.request.assert_not_called()


# ---------- waiting commands go first, in arrival order ------------------------


class _EventClock:
    """A fake clock whose sleep really suspends, so callers run concurrently.

    Only the transport module sees it; the test's own asyncio.sleep stays real.
    """

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start
        self._sleepers: list[tuple[float, asyncio.Future[None]]] = []

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._sleepers.append((self.now + max(seconds, 0.0), future))
        await future

    async def run_until(self, until: float, *, wake_at_until: bool = True) -> None:
        """Advance to `until`, waking each sleeper at its own time, in order.

        With wake_at_until=False, sleepers due exactly at `until` stay asleep,
        so a caller arriving at that instant goes first. That is how a poll
        timer, scheduled 30 s earlier, beats a command that went to sleep later
        for the same moment.
        """
        while True:
            await _settle()
            due = [
                wake
                for wake, future in self._sleepers
                if wake < until or (wake_at_until and wake == until)
            ]
            if not due:
                self.now = until
                await _settle()
                return
            self.now = min(due)
            for item in [x for x in self._sleepers if x[0] == self.now]:
                self._sleepers.remove(item)
                if not item[1].done():
                    item[1].set_result(None)

    def patches(self):
        return (
            patch(
                "custom_components.sleepme_thermostat.sleepme_api.time",
                SimpleNamespace(monotonic=self.monotonic),
            ),
            patch(
                "custom_components.sleepme_thermostat.sleepme_api.asyncio",
                SimpleNamespace(sleep=self.sleep, Lock=asyncio.Lock),
            ),
        )


async def _settle() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


async def test_read_is_refused_while_a_command_waits(api: SleepMeAPI) -> None:
    """The slot that frees next belongs to the command, not to a poll."""
    clock = _EventClock()
    for _ in range(MAX_REQUESTS_PER_MINUTE):
        api._request_times.append(clock.now - 50.0)  # all free in 10 s
    api.client.request.return_value = _ok_response()

    time_patch, asyncio_patch = clock.patches()
    with time_patch, asyncio_patch:
        command = asyncio.create_task(
            api.api_request("PATCH", "devices/x", data={}, retries=0)
        )
        await _settle()
        with pytest.raises(SleepMeSlotReserved):
            await api.api_request("GET", "devices/x", retries=0)
        await clock.run_until(clock.now + 10.0)
        assert await command == {"ok": True}

    api._request_times.clear()
    api._request_times.append(clock.now)
    assert not api._waiting_commands


async def test_waiting_commands_are_served_in_arrival_order(
    api: SleepMeAPI,
) -> None:
    clock = _EventClock()
    start = clock.now
    for offset in range(MAX_REQUESTS_PER_MINUTE):
        api._request_times.append(start - 59.0 + offset)  # one frees per second
    order: list[str] = []

    async def send(name: str) -> None:
        await api.api_request("PATCH", f"devices/{name}", data={}, retries=0)
        order.append(name)

    api.client.request.return_value = _ok_response()
    time_patch, asyncio_patch = clock.patches()
    with time_patch, asyncio_patch:
        tasks = []
        for name in ("first", "second", "third"):
            tasks.append(asyncio.create_task(send(name)))
            await _settle()
        await clock.run_until(start + 5.0)
        await asyncio.gather(*tasks)

    assert order == ["first", "second", "third"]
    assert not api._waiting_commands


async def test_cancelled_command_gives_its_place_back(api: SleepMeAPI) -> None:
    clock = _EventClock()
    for _ in range(MAX_REQUESTS_PER_MINUTE):
        api._request_times.append(clock.now - 50.0)

    time_patch, asyncio_patch = clock.patches()
    with time_patch, asyncio_patch:
        command = asyncio.create_task(
            api.api_request("PATCH", "devices/x", data={}, retries=0)
        )
        await _settle()
        assert len(api._waiting_commands) == 1
        command.cancel()
        with pytest.raises(asyncio.CancelledError):
            await command

    assert not api._waiting_commands


async def test_two_docks_at_bedtime_never_lose_a_command(api: SleepMeAPI) -> None:
    """Replay of 2026-11-18 19:12, when Chiva's temperature was rejected.

    After a restart the three coordinators poll together every 30 s, so each
    poll arrives exactly when its own entry from a minute ago expires, and its
    timer fires before a command waiting for that same moment. Both Docks'
    bedtime automations fire together: set the mode, wait 5 s, set the
    temperature (1.5 s climate debounce). Every command must land within a
    window, and no device may skip three polls in a row (that would make its
    entities unavailable).
    """
    clock = _EventClock()
    start = clock.now
    api.client.request.return_value = _ok_response()
    devices = ("ramon", "chiva", "tracker")
    for poll_ago in (59.5, 29.5):
        for _ in devices:
            api._request_times.append(start - poll_ago)
    sent: dict[str, float] = {}
    skipped: dict[str, list[bool]] = {device: [] for device in devices}

    async def command(name: str) -> None:
        issued = clock.now
        await api.api_request("PATCH", f"devices/{name}", data={}, retries=0)
        sent[name] = clock.now - issued

    async def poll(device: str) -> None:
        try:
            await api.api_request("GET", f"devices/{device}", retries=0)
        except SleepMeRateLimited:
            skipped[device].append(True)
        else:
            skipped[device].append(False)

    events: list[tuple[float, str, str]] = [
        (0.0, "command", "ramon-mode"),
        (0.0, "command", "chiva-mode"),
        (6.5, "command", "ramon-temperature"),
        (6.6, "command", "chiva-temperature"),
    ]
    for tick in range(0, 180, 30):
        events.extend((tick + 0.5, "poll", device) for device in devices)
    events.sort()

    time_patch, asyncio_patch = clock.patches()
    with time_patch, asyncio_patch:
        tasks = []
        for at, kind, name in events:
            await clock.run_until(start + at, wake_at_until=False)
            job = command(name) if kind == "command" else poll(name)
            tasks.append(asyncio.create_task(job))
            await _settle()
        await clock.run_until(start + 240.0)
        await asyncio.gather(*tasks)

    assert set(sent) == {
        "ramon-mode",
        "chiva-mode",
        "ramon-temperature",
        "chiva-temperature",
    }
    assert max(sent.values()) <= 60.0
    for device, history in skipped.items():
        longest = run = 0
        for was_skipped in history:
            run = run + 1 if was_skipped else 0
            longest = max(longest, run)
        assert longest < 3, device
