"""Coordinator error-translation tests."""

from __future__ import annotations

from datetime import date, timedelta
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from custom_components.sleepme_thermostat.const import (
    API_URL,
    DOMAIN,
    SLEEP_REPORT_BACKFILL_INTERVAL,
)
from custom_components.sleepme_thermostat.sleep_reports import (
    summarize_sleep_history,
)
from custom_components.sleepme_thermostat.sleepme_api import (
    SleepMeAuthError,
    SleepMeConnectionError,
    SleepMeRateLimited,
    SleepMeSlotReserved,
)
from custom_components.sleepme_thermostat.update_manager import (
    BedExitReportRefresh,
    SleepMeUpdateManager,
    SleepReportUpdateManager,
    _report_windows,
)
from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import ConfigEntryAuthFailed, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import UpdateFailed

from tests.common import MockConfigEntry, async_fire_time_changed
from tests.const import MOCK_API_TOKEN, MOCK_DEVICE_ID, MOCK_NAME


def _entry() -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        entry_id="entry_coord_test",
        version=3,
        unique_id=MOCK_DEVICE_ID,
        title=f"Dock Pro {MOCK_NAME}",
        data={
            "api_url": API_URL,
            "api_token": MOCK_API_TOKEN,
            "device_id": MOCK_DEVICE_ID,
            "name": MOCK_NAME,
            "firmware_version": "0.0.0-test",
            "mac_address": "aa:bb:cc:dd:ee:ff",
            "model": "Dock Pro",
            "serial_number": "TEST-SERIAL",
        },
    )


def test_report_windows_cover_thirty_days_without_overlap() -> None:
    """The API's seven-date cap is paged into one exact 30-day range."""
    assert _report_windows(date(2026, 7, 13), 30) == [
        (date(2026, 7, 13), 6),
        (date(2026, 7, 6), 6),
        (date(2026, 6, 29), 6),
        (date(2026, 6, 22), 6),
        (date(2026, 6, 15), 1),
    ]


@pytest.fixture
def mock_failing_client():
    """Patch SleepMeClient at both import sites and return the get_device_status mock."""
    with (
        patch(
            "custom_components.sleepme_thermostat.SleepMeClient", autospec=True
        ) as mock_init_cls,
        patch(
            "custom_components.sleepme_thermostat.update_manager.SleepMeClient",
            autospec=True,
        ) as mock_um_cls,
    ):
        get_status = AsyncMock()
        for cls in (mock_init_cls, mock_um_cls):
            cls.return_value.get_device_status = get_status
            cls.return_value.get_claimed_devices = AsyncMock(return_value=[])
        yield get_status


async def test_auth_failed_triggers_reauth(
    hass: HomeAssistant, mock_failing_client: AsyncMock
) -> None:
    """SleepMeAuthError from the client surfaces as SETUP_ERROR and starts a reauth flow."""
    mock_failing_client.side_effect = SleepMeAuthError("401 from test")

    entry = _entry()
    entry.add_to_hass(hass)

    # First refresh raises ConfigEntryAuthFailed -> setup fails -> reauth starts.
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert any(f["context"].get("source") == "reauth" for f in flows)


async def test_transient_failure_raises_update_failed(
    hass: HomeAssistant, mock_failing_client: AsyncMock
) -> None:
    """A timeout from the client maps to UpdateFailed; entry doesn't load."""
    mock_failing_client.side_effect = SleepMeConnectionError("timeout")

    entry = _entry()
    entry.add_to_hass(hass)

    # async_config_entry_first_refresh raises ConfigEntryNotReady on UpdateFailed.
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_rate_limited_raises_update_failed(
    hass: HomeAssistant, mock_failing_client: AsyncMock
) -> None:
    """SleepMeRateLimited from the client maps to UpdateFailed."""
    mock_failing_client.side_effect = SleepMeRateLimited("at capacity")

    entry = _entry()
    entry.add_to_hass(hass)

    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_http_status_error_maps_to_update_failed(
    hass: HomeAssistant, mock_failing_client: AsyncMock
) -> None:
    """Unhandled HTTPStatusError (e.g. 500 after retries) maps to UpdateFailed."""
    response = httpx.Response(500, request=httpx.Request("GET", "https://x/y"))
    mock_failing_client.side_effect = httpx.HTTPStatusError(
        "500", request=response.request, response=response
    )

    entry = _entry()
    entry.add_to_hass(hass)

    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_update_failed_is_subclass_of_update_failed():
    """Sanity: the coordinator import surface is what tests expect."""
    from custom_components.sleepme_thermostat.update_manager import (
        SleepMeUpdateManager,  # noqa: F401
    )

    assert UpdateFailed is UpdateFailed  # sentinel — just ensures import worked


async def test_async_update_data_happy_path(
    hass: HomeAssistant, mock_sleepme_client: AsyncMock
) -> None:
    """Happy path: _async_update_data returns the three-key dict."""
    entry = _entry()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    coord = entry.runtime_data.coordinator
    assert coord.last_update_success is True
    assert set(coord.data.keys()) == {"status", "control", "about"}
    assert coord.data["status"]["water_temperature_c"] == 22.0


async def test_value_error_maps_to_update_failed(
    hass: HomeAssistant, mock_failing_client: AsyncMock
) -> None:
    """ValueError from the client (unexpected response shape) -> SETUP_RETRY."""
    mock_failing_client.side_effect = ValueError("unexpected response: 'foo'")
    entry = _entry()
    entry.add_to_hass(hass)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_RETRY


# ---------- sleep report coordinator: the shared request budget ----------------

REPORT_SCAN_INTERVAL = 1800
HISTORY_DAYS = 30


def _one_report_per_requested_date(*, start_date: date, days_back: int, **_: object):
    """Mimic the live API: one report for every date in the requested window."""
    return [
        {
            "date": (start_date - timedelta(days=offset)).isoformat(),
            "sessions": [{"total_sleep_duration": 420}],
            "sleep_score_percent": 80,
        }
        for offset in range(days_back, -1, -1)
    ]


def _report_coordinator(hass: HomeAssistant) -> SleepReportUpdateManager:
    return SleepReportUpdateManager(
        hass,
        API_URL,
        MOCK_API_TOKEN,
        history_days=HISTORY_DAYS,
        scan_interval=REPORT_SCAN_INTERVAL,
        sleep_target_seconds=8 * 3600,
    )


async def test_report_refresh_never_spends_more_than_two_requests(
    hass: HomeAssistant,
    mock_sleepme_client: AsyncMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Two requests per tick while catching up, then one per tick for good.

    The per-account limiter allows nine requests a minute, shared with every
    device poll and every user command. Five back-to-back report requests used
    to take all the headroom.
    """
    freezer.move_to("2026-07-13 12:00:00+00:00")
    mock_sleepme_client.get_sleep_reports.side_effect = _one_report_per_requested_date
    coordinator = _report_coordinator(hass)

    requests_per_tick = []
    for _ in range(7):
        before = mock_sleepme_client.get_sleep_reports.await_count
        await coordinator.async_refresh()
        assert coordinator.last_update_success is True
        requests_per_tick.append(
            mock_sleepme_client.get_sleep_reports.await_count - before
        )

    assert requests_per_tick == [2, 2, 2, 2, 1, 1, 1]
    assert coordinator.pending_backfill_windows == 0
    assert coordinator.update_interval == timedelta(seconds=REPORT_SCAN_INTERVAL)
    assert len(coordinator.data) == HISTORY_DAYS
    assert coordinator.data[0]["date"] == "2026-06-14"
    assert coordinator.data[-1]["date"] == "2026-07-13"


async def test_report_coordinator_ticks_fast_only_while_backfilling(
    hass: HomeAssistant,
    mock_sleepme_client: AsyncMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The short interval is temporary, so history loads in minutes, not hours."""
    freezer.move_to("2026-07-13 12:00:00+00:00")
    mock_sleepme_client.get_sleep_reports.side_effect = _one_report_per_requested_date
    coordinator = _report_coordinator(hass)

    await coordinator.async_refresh()

    assert coordinator.pending_backfill_windows == 3
    assert coordinator.update_interval == timedelta(
        seconds=SLEEP_REPORT_BACKFILL_INTERVAL
    )
    # The newest week is usable from the very first tick.
    assert [report["date"] for report in coordinator.data][-7:] == [
        f"2026-07-{day:02d}" for day in range(7, 14)
    ]


async def test_failed_history_window_is_retried_without_failing_the_refresh(
    hass: HomeAssistant,
    mock_sleepme_client: AsyncMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """One bad older window must not blank the sensors or discard good data."""
    freezer.move_to("2026-07-13 12:00:00+00:00")
    newest_end = date(2026, 7, 13)
    failures = {"left": 1}

    def flaky_history(*, start_date: date, days_back: int, **kwargs: object):
        if start_date != newest_end and failures["left"]:
            failures["left"] -= 1
            raise SleepMeRateLimited("local rate-limiter at capacity")
        return _one_report_per_requested_date(
            start_date=start_date, days_back=days_back
        )

    mock_sleepme_client.get_sleep_reports.side_effect = flaky_history
    coordinator = _report_coordinator(hass)

    await coordinator.async_refresh()

    assert coordinator.last_update_success is True
    assert len(coordinator.data) == 7
    assert coordinator.pending_backfill_windows == 4

    await coordinator.async_refresh()

    assert len(coordinator.data) == 14
    assert coordinator.pending_backfill_windows == 3


async def test_newest_window_failure_fails_the_refresh(
    hass: HomeAssistant,
    mock_sleepme_client: AsyncMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to("2026-07-13 12:00:00+00:00")
    mock_sleepme_client.get_sleep_reports.side_effect = SleepMeConnectionError("down")
    coordinator = _report_coordinator(hass)

    await coordinator.async_refresh()

    assert coordinator.last_update_success is False
    # Nothing was fetched after the newest window failed.
    assert mock_sleepme_client.get_sleep_reports.await_count == 1


async def test_auth_failure_during_backfill_still_reaches_reauth(
    hass: HomeAssistant,
    mock_sleepme_client: AsyncMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Backfill failures are tolerated, but a revoked token never is."""
    freezer.move_to("2026-07-13 12:00:00+00:00")
    newest_end = date(2026, 7, 13)

    def revoked_for_history(*, start_date: date, days_back: int, **kwargs: object):
        if start_date != newest_end:
            raise SleepMeAuthError("401")
        return _one_report_per_requested_date(
            start_date=start_date, days_back=days_back
        )

    mock_sleepme_client.get_sleep_reports.side_effect = revoked_for_history
    coordinator = _report_coordinator(hass)

    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()


async def test_cache_follows_the_calendar_and_stays_bounded(
    hass: HomeAssistant,
    mock_sleepme_client: AsyncMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Days that fall out of the history range are evicted; new ones arrive."""
    freezer.move_to("2026-07-13 12:00:00+00:00")
    mock_sleepme_client.get_sleep_reports.side_effect = _one_report_per_requested_date
    coordinator = _report_coordinator(hass)
    for _ in range(4):
        await coordinator.async_refresh()
    assert len(coordinator.data) == HISTORY_DAYS

    freezer.move_to("2026-07-16 12:00:00+00:00")
    before = mock_sleepme_client.get_sleep_reports.await_count
    await coordinator.async_refresh()

    assert mock_sleepme_client.get_sleep_reports.await_count - before == 1
    assert len(coordinator.data) == HISTORY_DAYS
    assert coordinator.data[0]["date"] == "2026-06-17"
    assert coordinator.data[-1]["date"] == "2026-07-16"


async def test_reports_without_a_valid_date_are_ignored(
    hass: HomeAssistant,
    mock_sleepme_client: AsyncMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    freezer.move_to("2026-07-13 12:00:00+00:00")
    mock_sleepme_client.get_sleep_reports.return_value = [
        {"date": "2026-07-13", "sessions": []},
        {"date": "not-a-date", "sessions": []},
        {"sessions": []},
    ]
    coordinator = _report_coordinator(hass)

    await coordinator.async_refresh()

    assert [report["date"] for report in coordinator.data] == ["2026-07-13"]


async def test_summaries_are_derived_once_per_refresh_not_per_sensor(
    hass: HomeAssistant,
    mock_sleepme_client: AsyncMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """53 sensors read two dicts; none of them re-aggregates the history."""
    freezer.move_to("2026-07-13 12:00:00+00:00")
    mock_sleepme_client.get_sleep_reports.side_effect = _one_report_per_requested_date
    coordinator = _report_coordinator(hass)

    with patch(
        "custom_components.sleepme_thermostat.update_manager.summarize_sleep_history",
        wraps=summarize_sleep_history,
    ) as history_spy:
        await coordinator.async_refresh()

    assert history_spy.call_count == 1
    assert coordinator.latest_summary["date"] == date(2026, 7, 13)
    assert coordinator.latest_summary["total_sleep_duration"] == 420 * 60
    assert coordinator.history_summary["tracked_nights_7d"] == 7


# ---------- a poll skipped by our own limiter is not an outage -----------------


async def test_poll_skipped_by_local_limiter_keeps_entities_available(
    hass: HomeAssistant, mock_sleepme_client: AsyncMock
) -> None:
    """The server was never asked, so the last data stays in place."""
    entry = _entry()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data.coordinator
    data_before = coordinator.data
    # The coordinator owns its own client instance, separate from the entry's.
    poll = coordinator.client.get_device_status
    polls_before = poll.await_count

    poll.side_effect = SleepMeRateLimited("full")
    await coordinator.async_refresh()

    assert poll.await_count == polls_before + 1
    assert coordinator.last_update_success is True
    assert coordinator.data == data_before


async def test_repeated_skipped_polls_eventually_surface_as_a_failure(
    hass: HomeAssistant, mock_sleepme_client: AsyncMock
) -> None:
    """Data older than two skipped intervals is not presented as current."""
    entry = _entry()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data.coordinator
    poll = coordinator.client.get_device_status

    poll.side_effect = SleepMeRateLimited("full")
    outcomes = []
    for _ in range(3):
        await coordinator.async_refresh()
        outcomes.append(coordinator.last_update_success)
    assert outcomes == [True, True, False]

    # One good poll resets the allowance.
    poll.side_effect = None
    await coordinator.async_refresh()
    assert coordinator.last_update_success is True
    poll.side_effect = SleepMeRateLimited("full")
    await coordinator.async_refresh()
    assert coordinator.last_update_success is True


async def test_polls_held_for_a_command_never_make_entities_unavailable(
    hass: HomeAssistant, mock_sleepme_client: AsyncMock
) -> None:
    """A slot reserved for a waiting command frees within a minute.

    Those skips do not use up the allowance for genuine limiter refusals.
    """
    entry = _entry()
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    coordinator = entry.runtime_data.coordinator
    poll = coordinator.client.get_device_status

    poll.side_effect = SleepMeSlotReserved("held for a command")
    for _ in range(4):
        await coordinator.async_refresh()
        assert coordinator.last_update_success is True

    poll.side_effect = SleepMeRateLimited("full")
    outcomes = []
    for _ in range(3):
        await coordinator.async_refresh()
        outcomes.append(coordinator.last_update_success)
    assert outcomes == [True, True, False]


async def test_report_refresh_refused_locally_keeps_the_last_reports(
    hass: HomeAssistant,
    mock_sleepme_client: AsyncMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """53 report sensors must not go unavailable for a request never sent."""
    freezer.move_to("2026-07-13 12:00:00+00:00")
    mock_sleepme_client.get_sleep_reports.side_effect = _one_report_per_requested_date
    coordinator = _report_coordinator(hass)
    await coordinator.async_refresh()
    data_before = coordinator.data

    mock_sleepme_client.get_sleep_reports.side_effect = SleepMeSlotReserved("held")
    await coordinator.async_refresh()

    assert coordinator.last_update_success is True
    assert coordinator.data == data_before
    assert coordinator.latest_summary["total_sleep_duration"] == 420 * 60


async def test_first_report_refresh_refused_locally_still_fails(
    hass: HomeAssistant,
    mock_sleepme_client: AsyncMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """With nothing to keep, a refusal is reported like any failed fetch."""
    freezer.move_to("2026-07-13 12:00:00+00:00")
    mock_sleepme_client.get_sleep_reports.side_effect = SleepMeRateLimited("full")
    coordinator = _report_coordinator(hass)
    await coordinator.async_refresh()
    assert coordinator.last_update_success is False


# ---------- a reopened session keeps the finalized report ---------------------


def _night(report_date: str, exit_time: str, minutes: int = 420) -> dict:
    return {
        "date": report_date,
        "sleep_score_percent": 74,
        "sessions": [
            {
                "enter_bed_time": f"{report_date}T00:00:00+00:00",
                "exit_bed_time": exit_time,
                "total_sleep_duration": minutes,
            }
        ],
    }


@pytest.mark.parametrize(
    "reopened_sessions",
    [[], None, [{"total_sleep_duration": 300, "exit_bed_time": None}]],
    ids=["no-sessions", "null-sessions", "session-without-exit"],
)
async def test_reopened_session_keeps_the_finalized_report(
    hass: HomeAssistant,
    mock_sleepme_client: AsyncMock,
    freezer: FrozenDateTimeFactory,
    reopened_sessions: list | None,
) -> None:
    """Back in bed after the report landed: the morning's numbers stay put."""
    freezer.move_to("2026-07-13 15:00:00+00:00")
    yesterday = _night("2026-07-12", "2026-07-12T13:00:00+00:00", minutes=480)
    finalized = _night("2026-07-13", "2026-07-13T13:00:00+00:00")
    mock_sleepme_client.get_sleep_reports.return_value = [yesterday, finalized]
    coordinator = _report_coordinator(hass)
    await coordinator.async_refresh()
    assert coordinator.latest_summary["date"] == date(2026, 7, 13)

    reopened = {"date": "2026-07-13", "sessions": reopened_sessions}
    mock_sleepme_client.get_sleep_reports.return_value = [yesterday, reopened]
    await coordinator.async_refresh()

    assert coordinator.last_update_success is True
    assert coordinator.latest_summary["date"] == date(2026, 7, 13)
    assert coordinator.latest_summary["total_sleep_duration"] == 420 * 60
    assert coordinator.held_report_dates == [date(2026, 7, 13)]
    assert coordinator.history_summary["tracked_nights_7d"] == 2

    merged = _night("2026-07-13", "2026-07-13T14:30:00+00:00", minutes=470)
    mock_sleepme_client.get_sleep_reports.return_value = [yesterday, merged]
    await coordinator.async_refresh()

    assert coordinator.latest_summary["total_sleep_duration"] == 470 * 60
    assert coordinator.held_report_dates == []


async def test_older_emptied_report_is_not_held(
    hass: HomeAssistant,
    mock_sleepme_client: AsyncMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Only the last two dates can be a reopened session; older ones follow Sleepme."""
    freezer.move_to("2026-07-13 15:00:00+00:00")
    older = _night("2026-07-10", "2026-07-10T13:00:00+00:00")
    mock_sleepme_client.get_sleep_reports.return_value = [older]
    coordinator = _report_coordinator(hass)
    await coordinator.async_refresh()
    assert coordinator.latest_summary["date"] == date(2026, 7, 10)

    mock_sleepme_client.get_sleep_reports.return_value = [
        {"date": "2026-07-10", "sessions": []}
    ]
    await coordinator.async_refresh()

    assert coordinator.held_report_dates == []
    assert coordinator.latest_summary == {}


async def test_emptied_nap_on_a_two_session_report_is_not_held(
    hass: HomeAssistant,
    mock_sleepme_client: AsyncMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A report that still has a finished session is Sleepme's current word."""
    freezer.move_to("2026-07-13 15:00:00+00:00")
    two_sessions = _night("2026-07-13", "2026-07-13T06:00:00+00:00")
    two_sessions["sessions"].append(
        {
            "enter_bed_time": "2026-07-13T12:00:00+00:00",
            "exit_bed_time": "2026-07-13T12:30:00+00:00",
            "total_sleep_duration": 25,
        }
    )
    mock_sleepme_client.get_sleep_reports.return_value = [two_sessions]
    coordinator = _report_coordinator(hass)
    await coordinator.async_refresh()
    assert coordinator.latest_summary["total_sleep_duration"] == 445 * 60

    one_session = _night("2026-07-13", "2026-07-13T06:00:00+00:00")
    mock_sleepme_client.get_sleep_reports.return_value = [one_session]
    await coordinator.async_refresh()

    assert coordinator.held_report_dates == []
    assert coordinator.latest_summary["total_sleep_duration"] == 420 * 60


# ---------- a lasting bed exit refreshes the reports early ---------------------

BED_EXIT_DELAY = timedelta(minutes=20)
BED_EXIT_RETRY_DELAY = timedelta(minutes=15)
BED_EXIT_MAX_RETRIES = 2
BED_EXIT_MATCH_WINDOW = timedelta(minutes=60)


async def _tracker_pair(
    hass: HomeAssistant, mock_sleepme_client: AsyncMock, tracker_status: dict
) -> tuple[SleepMeUpdateManager, SleepReportUpdateManager, BedExitReportRefresh]:
    tracker_status["status"]["user_detected"] = True
    mock_sleepme_client.get_device_status.return_value = tracker_status
    live = SleepMeUpdateManager(hass, API_URL, MOCK_API_TOKEN, "tracker", 30)
    await live.async_refresh()
    reports = _report_coordinator(hass)
    await reports.async_refresh()
    refresher = BedExitReportRefresh(
        hass,
        live,
        reports,
        delay=BED_EXIT_DELAY,
        retry_delay=BED_EXIT_RETRY_DELAY,
        max_retries=BED_EXIT_MAX_RETRIES,
        match_window=BED_EXIT_MATCH_WINDOW,
    )
    return live, reports, refresher


async def _set_in_bed(
    live: SleepMeUpdateManager, tracker_status: dict, in_bed: bool
) -> None:
    tracker_status["status"]["user_detected"] = in_bed
    await live.async_refresh()


def _with_new_night(
    sleep_reports: list[dict], exit_time: str = "2026-07-13T07:10:00+00:00"
) -> list[dict]:
    """Return the fixture reports plus a 2026-07-13 report ending at exit_time.

    The tests leave the bed at 07:00 UTC; Sleepme's exit usually trails that.
    """
    newest = {
        "date": "2026-07-13",
        "sleep_score_percent": 80,
        "sessions": [
            {
                "enter_bed_time": "2026-07-12T23:00:00+00:00",
                "exit_bed_time": exit_time,
                "total_sleep_duration": 420,
            }
        ],
    }
    return [r for r in sleep_reports if r["date"] != "2026-07-13"] + [newest]


async def _advance(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, delta: timedelta
) -> None:
    freezer.tick(delta)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


async def test_lasting_bed_exit_refreshes_reports_after_the_delay(
    hass: HomeAssistant,
    mock_sleepme_client: AsyncMock,
    tracker_status: dict,
    sleep_reports: list[dict],
    freezer: FrozenDateTimeFactory,
) -> None:
    """Out of bed and still out 20 minutes later: one refresh, no retry."""
    freezer.move_to("2026-07-13 07:00:00+00:00")
    live, reports, refresher = await _tracker_pair(
        hass, mock_sleepme_client, tracker_status
    )
    stop = refresher.start()

    with patch.object(
        reports, "async_request_refresh", wraps=reports.async_request_refresh
    ) as request_refresh:
        await _set_in_bed(live, tracker_status, False)
        assert refresher.pending is True
        # Still out of bed on later polls: no second timer, no early request.
        await live.async_refresh()
        assert request_refresh.call_count == 0

        mock_sleepme_client.get_sleep_reports.return_value = _with_new_night(
            sleep_reports
        )
        await _advance(hass, freezer, BED_EXIT_DELAY + timedelta(seconds=1))

        assert request_refresh.call_count == 1
        assert reports.latest_summary["date"] == date(2026, 7, 13)
        assert refresher.pending is False

        await _advance(hass, freezer, BED_EXIT_RETRY_DELAY * 3)
        assert request_refresh.call_count == 1
    stop()
    # Let the coordinator's request debouncer finish its cooldown.
    await _advance(hass, freezer, timedelta(seconds=11))


async def test_bed_exit_refresh_retries_until_the_report_appears(
    hass: HomeAssistant,
    mock_sleepme_client: AsyncMock,
    tracker_status: dict,
    sleep_reports: list[dict],
    freezer: FrozenDateTimeFactory,
) -> None:
    """SleepMe finalized late: the first refresh finds nothing, a retry does."""
    freezer.move_to("2026-07-13 07:00:00+00:00")
    live, reports, refresher = await _tracker_pair(
        hass, mock_sleepme_client, tracker_status
    )
    stop = refresher.start()

    with patch.object(
        reports, "async_request_refresh", wraps=reports.async_request_refresh
    ) as request_refresh:
        await _set_in_bed(live, tracker_status, False)
        await _advance(hass, freezer, BED_EXIT_DELAY + timedelta(seconds=1))
        assert request_refresh.call_count == 1
        assert refresher.pending is True

        mock_sleepme_client.get_sleep_reports.return_value = _with_new_night(
            sleep_reports
        )
        await _advance(hass, freezer, BED_EXIT_RETRY_DELAY)

        assert request_refresh.call_count == 2
        assert reports.latest_summary["date"] == date(2026, 7, 13)
        assert refresher.pending is False
    stop()
    # Let the coordinator's request debouncer finish its cooldown.
    await _advance(hass, freezer, timedelta(seconds=11))


async def test_bed_exit_refresh_gives_up_after_its_retries(
    hass: HomeAssistant,
    mock_sleepme_client: AsyncMock,
    tracker_status: dict,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A daytime exit never produces a report: three refreshes, then none."""
    freezer.move_to("2026-07-13 15:00:00+00:00")
    live, reports, refresher = await _tracker_pair(
        hass, mock_sleepme_client, tracker_status
    )
    stop = refresher.start()

    with patch.object(
        reports, "async_request_refresh", wraps=reports.async_request_refresh
    ) as request_refresh:
        await _set_in_bed(live, tracker_status, False)
        await _advance(hass, freezer, BED_EXIT_DELAY + timedelta(seconds=1))
        for _ in range(BED_EXIT_MAX_RETRIES):
            await _advance(hass, freezer, BED_EXIT_RETRY_DELAY)

        assert request_refresh.call_count == 1 + BED_EXIT_MAX_RETRIES
        assert refresher.pending is False

        await _advance(hass, freezer, BED_EXIT_RETRY_DELAY * 3)
        assert request_refresh.call_count == 1 + BED_EXIT_MAX_RETRIES
    stop()
    # Let the coordinator's request debouncer finish its cooldown.
    await _advance(hass, freezer, timedelta(seconds=11))


async def test_bed_exit_retry_skips_the_request_once_a_tick_found_the_report(
    hass: HomeAssistant,
    mock_sleepme_client: AsyncMock,
    tracker_status: dict,
    sleep_reports: list[dict],
    freezer: FrozenDateTimeFactory,
) -> None:
    """The regular tick brought the report in first: the retry spends nothing."""
    freezer.move_to("2026-07-13 07:00:00+00:00")
    live, reports, refresher = await _tracker_pair(
        hass, mock_sleepme_client, tracker_status
    )
    stop = refresher.start()

    with patch.object(
        reports, "async_request_refresh", wraps=reports.async_request_refresh
    ) as request_refresh:
        await _set_in_bed(live, tracker_status, False)
        await _advance(hass, freezer, BED_EXIT_DELAY + timedelta(seconds=1))
        assert refresher.pending is True

        mock_sleepme_client.get_sleep_reports.return_value = _with_new_night(
            sleep_reports
        )
        await reports.async_refresh()
        await _advance(hass, freezer, BED_EXIT_RETRY_DELAY)

        assert request_refresh.call_count == 1
        assert refresher.pending is False
    stop()
    # Let the coordinator's request debouncer finish its cooldown.
    await _advance(hass, freezer, timedelta(seconds=11))


async def test_back_in_bed_cancels_a_pending_retry(
    hass: HomeAssistant,
    mock_sleepme_client: AsyncMock,
    tracker_status: dict,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Back in bed after the first refresh: the retries are dropped."""
    freezer.move_to("2026-07-13 03:00:00+00:00")
    live, reports, refresher = await _tracker_pair(
        hass, mock_sleepme_client, tracker_status
    )
    stop = refresher.start()

    with patch.object(
        reports, "async_request_refresh", wraps=reports.async_request_refresh
    ) as request_refresh:
        await _set_in_bed(live, tracker_status, False)
        await _advance(hass, freezer, BED_EXIT_DELAY + timedelta(seconds=1))
        assert refresher.pending is True

        await _set_in_bed(live, tracker_status, True)
        assert refresher.pending is False
        await _advance(hass, freezer, BED_EXIT_RETRY_DELAY * 3)
        assert request_refresh.call_count == 1
    stop()
    # Let the coordinator's request debouncer finish its cooldown.
    await _advance(hass, freezer, timedelta(seconds=11))


async def _count_refreshes_after_exit(
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
    live: SleepMeUpdateManager,
    reports: SleepReportUpdateManager,
    refresher: BedExitReportRefresh,
    tracker_status: dict,
) -> int:
    """Leave the bed, let every refresh and retry run, return how many ran."""
    stop = refresher.start()
    with patch.object(
        reports, "async_request_refresh", wraps=reports.async_request_refresh
    ) as request_refresh:
        await _set_in_bed(live, tracker_status, False)
        await _advance(hass, freezer, BED_EXIT_DELAY + timedelta(seconds=1))
        for _ in range(BED_EXIT_MAX_RETRIES + 1):
            await _advance(hass, freezer, BED_EXIT_RETRY_DELAY)
        count = request_refresh.call_count
    stop()
    await _advance(hass, freezer, timedelta(seconds=11))
    return count


async def test_report_ending_long_before_the_exit_is_not_the_exit_report(
    hass: HomeAssistant,
    mock_sleepme_client: AsyncMock,
    tracker_status: dict,
    sleep_reports: list[dict],
    freezer: FrozenDateTimeFactory,
) -> None:
    """A report whose exit is more than the window before ours keeps retrying."""
    freezer.move_to("2026-07-13 07:00:00+00:00")
    live, reports, refresher = await _tracker_pair(
        hass, mock_sleepme_client, tracker_status
    )
    mock_sleepme_client.get_sleep_reports.return_value = _with_new_night(
        sleep_reports, exit_time="2026-07-13T05:55:00+00:00"
    )
    count = await _count_refreshes_after_exit(
        hass, freezer, live, reports, refresher, tracker_status
    )
    assert count == 1 + BED_EXIT_MAX_RETRIES


async def test_report_ending_inside_the_window_before_the_exit_counts(
    hass: HomeAssistant,
    mock_sleepme_client: AsyncMock,
    tracker_status: dict,
    sleep_reports: list[dict],
    freezer: FrozenDateTimeFactory,
) -> None:
    """Sleepme can drop a short return to bed, so its exit may precede ours."""
    freezer.move_to("2026-07-13 07:00:00+00:00")
    live, reports, refresher = await _tracker_pair(
        hass, mock_sleepme_client, tracker_status
    )
    mock_sleepme_client.get_sleep_reports.return_value = _with_new_night(
        sleep_reports, exit_time="2026-07-13T06:31:00+00:00"
    )
    count = await _count_refreshes_after_exit(
        hass, freezer, live, reports, refresher, tracker_status
    )
    assert count == 1


async def test_history_loaded_after_a_failed_start_is_not_the_exit_report(
    hass: HomeAssistant,
    mock_sleepme_client: AsyncMock,
    tracker_status: dict,
    sleep_reports: list[dict],
    freezer: FrozenDateTimeFactory,
) -> None:
    """The first report fetch failed, so nothing was known at the exit.

    Loading the older nights afterwards must not end the retries.
    """
    freezer.move_to("2026-07-13 07:00:00+00:00")
    mock_sleepme_client.get_sleep_reports.side_effect = SleepMeConnectionError("down")
    live, reports, refresher = await _tracker_pair(
        hass, mock_sleepme_client, tracker_status
    )
    assert reports.latest_summary == {}
    mock_sleepme_client.get_sleep_reports.side_effect = None
    mock_sleepme_client.get_sleep_reports.return_value = sleep_reports

    count = await _count_refreshes_after_exit(
        hass, freezer, live, reports, refresher, tracker_status
    )
    assert count == 1 + BED_EXIT_MAX_RETRIES


async def test_nap_on_the_same_date_is_recognised(
    hass: HomeAssistant,
    mock_sleepme_client: AsyncMock,
    tracker_status: dict,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The date does not change for an afternoon nap; its exit time does."""
    freezer.move_to("2026-07-13 15:00:00+00:00")
    morning = _night("2026-07-13", "2026-07-13T06:30:00+00:00")
    mock_sleepme_client.get_sleep_reports.return_value = [morning]
    live, reports, refresher = await _tracker_pair(
        hass, mock_sleepme_client, tracker_status
    )
    with_nap = _night("2026-07-13", "2026-07-13T06:30:00+00:00")
    with_nap["sessions"].append(
        {
            "enter_bed_time": "2026-07-13T14:00:00+00:00",
            "exit_bed_time": "2026-07-13T15:05:00+00:00",
            "total_sleep_duration": 50,
        }
    )
    mock_sleepme_client.get_sleep_reports.return_value = [with_nap]

    count = await _count_refreshes_after_exit(
        hass, freezer, live, reports, refresher, tracker_status
    )
    assert count == 1


async def test_reopened_morning_stops_on_the_merged_report(
    hass: HomeAssistant,
    mock_sleepme_client: AsyncMock,
    tracker_status: dict,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Back in bed after the report landed, then up again.

    The held report is the baseline; only the merged session ends the retries.
    """
    freezer.move_to("2026-07-13 07:00:00+00:00")
    first_exit = _night("2026-07-13", "2026-07-13T06:00:00+00:00")
    mock_sleepme_client.get_sleep_reports.return_value = [first_exit]
    live, reports, refresher = await _tracker_pair(
        hass, mock_sleepme_client, tracker_status
    )
    mock_sleepme_client.get_sleep_reports.return_value = [
        {"date": "2026-07-13", "sessions": []}
    ]
    await reports.async_refresh()
    assert reports.held_report_dates == [date(2026, 7, 13)]

    stop = refresher.start()
    with patch.object(
        reports, "async_request_refresh", wraps=reports.async_request_refresh
    ) as request_refresh:
        await _set_in_bed(live, tracker_status, False)
        await _advance(hass, freezer, BED_EXIT_DELAY + timedelta(seconds=1))
        assert refresher.pending is True

        merged = _night("2026-07-13", "2026-07-13T06:55:00+00:00", minutes=470)
        mock_sleepme_client.get_sleep_reports.return_value = [merged]
        await _advance(hass, freezer, BED_EXIT_RETRY_DELAY)

        assert request_refresh.call_count == 2
        assert refresher.pending is False
        assert reports.latest_summary["total_sleep_duration"] == 470 * 60
    stop()
    await _advance(hass, freezer, timedelta(seconds=11))


@pytest.mark.parametrize(
    ("back_in_bed_for", "first_refresh_waits"),
    [(timedelta(minutes=15), True), (timedelta(seconds=90), False)],
    ids=["counted-return", "dropped-return"],
)
async def test_report_from_before_a_return_to_bed_is_not_the_exit_report(
    hass: HomeAssistant,
    mock_sleepme_client: AsyncMock,
    tracker_status: dict,
    freezer: FrozenDateTimeFactory,
    back_in_bed_for: timedelta,
    first_refresh_waits: bool,
) -> None:
    """Replay of 2026-12-17: up at 06:00, back in bed, up for good later.

    Sleepme has finalized the 06:00 exit by the time the refresh runs. After a
    return it counts, that report is stale and the refresh keeps trying until
    the merged one lands. A return Sleepme drops leaves 06:00 as the real exit.
    """
    freezer.move_to("2026-07-13 06:00:00+00:00")
    mock_sleepme_client.get_sleep_reports.return_value = [
        _night("2026-07-13", "2026-07-13T05:00:00+00:00")
    ]
    live, reports, refresher = await _tracker_pair(
        hass, mock_sleepme_client, tracker_status
    )
    stop = refresher.start()
    with patch.object(
        reports, "async_request_refresh", wraps=reports.async_request_refresh
    ) as request_refresh:
        await _set_in_bed(live, tracker_status, False)
        await _advance(hass, freezer, timedelta(minutes=20) - back_in_bed_for)
        await _set_in_bed(live, tracker_status, True)
        await _advance(hass, freezer, back_in_bed_for)
        await _set_in_bed(live, tracker_status, False)
        assert request_refresh.call_count == 0

        mock_sleepme_client.get_sleep_reports.return_value = [
            _night("2026-07-13", "2026-07-13T06:00:00+00:00")
        ]
        await _advance(hass, freezer, BED_EXIT_DELAY + timedelta(seconds=1))
        assert request_refresh.call_count == 1
        assert refresher.pending is first_refresh_waits

        mock_sleepme_client.get_sleep_reports.return_value = [
            _night("2026-07-13", "2026-07-13T06:21:00+00:00", minutes=440)
        ]
        await _advance(hass, freezer, BED_EXIT_RETRY_DELAY)
        assert request_refresh.call_count == (2 if first_refresh_waits else 1)
        assert refresher.pending is False
    stop()
    await _advance(hass, freezer, timedelta(seconds=11))


async def test_report_time_without_an_offset_is_ignored(
    hass: HomeAssistant,
    mock_sleepme_client: AsyncMock,
    tracker_status: dict,
    sleep_reports: list[dict],
    freezer: FrozenDateTimeFactory,
) -> None:
    """A naive timestamp cannot be compared with our clock; it must not raise."""
    freezer.move_to("2026-07-13 07:00:00+00:00")
    live, reports, refresher = await _tracker_pair(
        hass, mock_sleepme_client, tracker_status
    )
    mock_sleepme_client.get_sleep_reports.return_value = _with_new_night(
        sleep_reports, exit_time="2026-07-13T07:10:00"
    )
    count = await _count_refreshes_after_exit(
        hass, freezer, live, reports, refresher, tracker_status
    )
    assert count == 1 + BED_EXIT_MAX_RETRIES


async def test_short_bed_exit_costs_no_request(
    hass: HomeAssistant,
    mock_sleepme_client: AsyncMock,
    tracker_status: dict,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Back in bed before the delay elapses: the refresh is cancelled."""
    freezer.move_to("2026-07-13 03:00:00+00:00")
    live, reports, refresher = await _tracker_pair(
        hass, mock_sleepme_client, tracker_status
    )
    stop = refresher.start()
    before = mock_sleepme_client.get_sleep_reports.await_count

    await _set_in_bed(live, tracker_status, False)
    freezer.tick(timedelta(minutes=5))
    await _set_in_bed(live, tracker_status, True)
    assert refresher.pending is False

    freezer.tick(BED_EXIT_DELAY)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    assert mock_sleepme_client.get_sleep_reports.await_count == before
    stop()


async def test_stopping_the_watcher_cancels_a_pending_refresh(
    hass: HomeAssistant,
    mock_sleepme_client: AsyncMock,
    tracker_status: dict,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Unloading the entry must not leave a timer that fires into nothing."""
    freezer.move_to("2026-07-13 07:00:00+00:00")
    live, reports, refresher = await _tracker_pair(
        hass, mock_sleepme_client, tracker_status
    )
    stop = refresher.start()
    before = mock_sleepme_client.get_sleep_reports.await_count

    await _set_in_bed(live, tracker_status, False)
    assert refresher.pending is True
    stop()
    assert refresher.pending is False

    freezer.tick(BED_EXIT_DELAY + timedelta(seconds=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    # The listener is gone too: later transitions schedule nothing.
    await _set_in_bed(live, tracker_status, True)
    await _set_in_bed(live, tracker_status, False)
    assert refresher.pending is False
    assert mock_sleepme_client.get_sleep_reports.await_count == before


async def test_unknown_occupancy_never_schedules_a_refresh(
    hass: HomeAssistant,
    mock_sleepme_client: AsyncMock,
    tracker_status: dict,
) -> None:
    """A payload without user_detected is not a bed exit."""
    live, reports, refresher = await _tracker_pair(
        hass, mock_sleepme_client, tracker_status
    )
    stop = refresher.start()
    del tracker_status["status"]["user_detected"]
    await live.async_refresh()
    assert refresher.pending is False
    stop()
