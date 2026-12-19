"""SleepMe custom integration."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, timedelta
from typing import cast

import httpx

try:
    import probatio as vol
except ImportError:  # Home Assistant before 2026.11 validates with voluptuous
    import voluptuous as vol  # type: ignore[no-redef, unused-ignore]
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
)
from homeassistant.exceptions import (
    ConfigEntryNotReady,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from homeassistant.util.json import JsonArrayType

from .const import (
    API_URL,
    ATTR_CONFIG_ENTRY_ID,
    ATTR_DAYS_BACK,
    ATTR_END_DATE,
    ATTR_TIME_ZONE,
    CONF_SCAN_INTERVAL,
    CONF_SLEEP_TARGET_HOURS,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_SLEEP_REPORT_DAYS_BACK,
    DEFAULT_SLEEP_REPORT_SCAN_INTERVAL,
    DEFAULT_SLEEP_TARGET_HOURS,
    DOMAIN,
    MAX_SLEEP_REPORT_DAYS_BACK,
    SERVICE_GET_SLEEP_REPORTS,
    SLEEP_REPORT_BED_EXIT_MAX_RETRIES,
    SLEEP_REPORT_BED_EXIT_REFRESH_DELAY,
    SLEEP_REPORT_BED_EXIT_RETRY_DELAY,
    SLEEP_REPORT_EXIT_MATCH_WINDOW,
    SLEEP_REPORT_HISTORY_DAYS,
)
from .helpers import is_sleep_tracker
from .sleepme import SleepMeClient
from .sleepme_api import SleepMeAPIError
from .update_manager import (
    BedExitReportRefresh,
    SleepMeUpdateManager,
    SleepReportUpdateManager,
)

_LOGGER = logging.getLogger(__name__)

# Entities a Dock has and a Sleep Tracker does not. A Tracker configured before
# v4.3.0 was set up as a Dock, so these linger in the entity registry as
# permanently unavailable entries until removed. Keyed by (platform, unique_id
# suffix).
DOCK_ONLY_ENTITIES: tuple[tuple[str, str], ...] = (
    ("climate", "thermostat"),
    ("binary_sensor", "water_low"),
    ("sensor", "brightness_level"),
    ("sensor", "display_temperature_unit"),
    ("sensor", "time_zone"),
    ("sensor", "water_level"),
)

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

GET_SLEEP_REPORTS_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_CONFIG_ENTRY_ID): cv.string,
        vol.Optional(ATTR_END_DATE): cv.date,
        vol.Optional(ATTR_DAYS_BACK, default=DEFAULT_SLEEP_REPORT_DAYS_BACK): vol.All(
            vol.Coerce(int),
            vol.Range(min=0, max=MAX_SLEEP_REPORT_DAYS_BACK),
        ),
        vol.Optional(ATTR_TIME_ZONE): cv.string,
    }
)

PLATFORMS = ["climate", "binary_sensor", "sensor"]


@dataclass(slots=True)
class SleepMeData:
    """Per-entry runtime state.

    Held on `entry.runtime_data` (HA 2024.11+); HA manages lifetime so we
    don't manually populate / clear hass.data anymore.
    """

    client: SleepMeClient
    coordinator: SleepMeUpdateManager
    report_coordinator: SleepReportUpdateManager | None
    # Resolved once at setup: the stored entry value, else what the device
    # reports. Platforms read this so they cannot disagree about device type.
    model: str | None
    # Raw fields from entry.data; helpers.build_device_info() maps them into
    # HA's DeviceInfo TypedDict shape at platform-setup time.
    device_info: dict
    # Trackers only: refreshes reports shortly after the bed empties.
    bed_exit_refresh: BedExitReportRefresh | None = None


# Typed alias for downstream platforms to use as the ConfigEntry parameter type.
type SleepMeConfigEntry = ConfigEntry[SleepMeData]


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Set up integration-level actions."""

    async def async_get_sleep_reports(call: ServiceCall) -> ServiceResponse:
        """Return the requested raw report window without recorder overhead."""
        entry = hass.config_entries.async_get_entry(call.data[ATTR_CONFIG_ENTRY_ID])
        if entry is None or entry.domain != DOMAIN:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="entry_not_found"
            )
        if entry.state is not ConfigEntryState.LOADED:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="entry_not_loaded"
            )

        sleepme_entry = cast(SleepMeConfigEntry, entry)
        time_zone = call.data.get(ATTR_TIME_ZONE, hass.config.time_zone)
        # The caller supplies this string, so it is rarely cached. The async
        # variant loads tzdata in the executor instead of blocking the loop.
        zone = await dt_util.async_get_time_zone(time_zone)
        if zone is None:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="unknown_time_zone",
                translation_placeholders={"time_zone": str(time_zone)},
            )
        end_date: date = call.data.get(ATTR_END_DATE, dt_util.now(zone).date())

        try:
            reports = await sleepme_entry.runtime_data.client.get_sleep_reports(
                # The transport layer keeps the API's own parameter name.
                start_date=end_date,
                days_back=call.data[ATTR_DAYS_BACK],
                time_zone=time_zone,
            )
        except (SleepMeAPIError, httpx.HTTPError, ValueError) as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="sleep_reports_fetch_failed",
                translation_placeholders={"error": str(err)},
            ) from err

        return {"reports": cast(JsonArrayType, reports)}

    hass.services.async_register(
        DOMAIN,
        SERVICE_GET_SLEEP_REPORTS,
        async_get_sleep_reports,
        schema=GET_SLEEP_REPORTS_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: SleepMeConfigEntry) -> bool:
    """Set up a SleepMe device from a config entry."""
    api_token = entry.data.get("api_token")
    device_id = entry.data.get("device_id")

    if not api_token or not device_id:
        raise ConfigEntryNotReady("API token or device ID missing from entry data")

    scan_interval = entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)

    client = SleepMeClient(hass, API_URL, api_token, device_id)
    coordinator = SleepMeUpdateManager(
        hass, API_URL, api_token, device_id, scan_interval=scan_interval
    )

    # First refresh propagates ConfigEntryAuthFailed (-> reauth flow) and
    # ConfigEntryNotReady (-> HA retries setup) without further plumbing.
    await coordinator.async_config_entry_first_refresh()

    model = entry.data.get("model") or coordinator.data["about"].get("model")
    report_coordinator: SleepReportUpdateManager | None = None
    if is_sleep_tracker(model):
        # Known limitation: /sleep-reports is account-scoped and carries no
        # device id, so two trackers on one token each run this coordinator and
        # see the same sessions. The tracker is sold as a single-sleeper device
        # per account; sharing one coordinator per token would also have to
        # reconcile per-entry sleep targets, so it is left until someone needs it.
        report_coordinator = SleepReportUpdateManager(
            hass,
            API_URL,
            api_token,
            history_days=SLEEP_REPORT_HISTORY_DAYS,
            scan_interval=DEFAULT_SLEEP_REPORT_SCAN_INTERVAL,
            sleep_target_seconds=(
                entry.options.get(CONF_SLEEP_TARGET_HOURS, DEFAULT_SLEEP_TARGET_HOURS)
                * 3600
            ),
        )
        try:
            await report_coordinator.async_config_entry_first_refresh()
        except ConfigEntryNotReady as err:
            # Reports are useful but should not take down live occupancy and
            # environment data. CoordinatorEntity subscriptions will keep
            # retrying; authentication failures still propagate as reauth.
            _LOGGER.warning(
                "Sleep reports unavailable during setup; live Tracker data will "
                "remain available and reports will retry: %s",
                err,
            )

    if is_sleep_tracker(model):
        _remove_dock_only_entities(hass, device_id)

    bed_exit_refresh: BedExitReportRefresh | None = None
    if report_coordinator is not None:
        bed_exit_refresh = BedExitReportRefresh(
            hass,
            coordinator,
            report_coordinator,
            delay=timedelta(seconds=SLEEP_REPORT_BED_EXIT_REFRESH_DELAY),
            retry_delay=timedelta(seconds=SLEEP_REPORT_BED_EXIT_RETRY_DELAY),
            max_retries=SLEEP_REPORT_BED_EXIT_MAX_RETRIES,
            match_window=timedelta(seconds=SLEEP_REPORT_EXIT_MATCH_WINDOW),
        )
        entry.async_on_unload(bed_exit_refresh.start())

    entry.runtime_data = SleepMeData(
        client=client,
        coordinator=coordinator,
        report_coordinator=report_coordinator,
        model=model,
        bed_exit_refresh=bed_exit_refresh,
        device_info={
            "firmware_version": entry.data.get("firmware_version"),
            "mac_address": entry.data.get("mac_address"),
            "model": model,
            "serial_number": entry.data.get("serial_number"),
        },
    )

    # Reload on options change. async_on_unload registers the unsubscribe so
    # it fires automatically during async_unload_entry.
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    _LOGGER.debug(
        "Entry %s set up for device %s (model=%s, fw=%s)",
        entry.entry_id,
        device_id,
        model,
        entry.data.get("firmware_version"),
    )
    return True


def _remove_dock_only_entities(hass: HomeAssistant, device_id: str) -> None:
    """Drop Dock entities left behind when a Tracker was set up as a Dock."""
    registry = er.async_get(hass)
    for platform, suffix in DOCK_ONLY_ENTITIES:
        unique_id = f"{DOMAIN}_{device_id}_{suffix}"
        entity_id = registry.async_get_entity_id(platform, DOMAIN, unique_id)
        if entity_id is None:
            continue
        registry.async_remove(entity_id)
        _LOGGER.info("Removed %s: a Sleep Tracker has no %s entity", entity_id, suffix)


async def _async_options_updated(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the entry when its options change."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Migrate old config entries to the current schema.

    v3 -> v4: drop `api_url` (always equals API_URL) and `name`.
    v4 -> v5: recognize existing ST501NA entries as Sleep Trackers.
    """
    _LOGGER.debug(
        "Migrating SleepMe entry %s from version %s", entry.entry_id, entry.version
    )

    if entry.version < 4:
        new_data = {k: v for k, v in entry.data.items() if k not in ("api_url", "name")}
        hass.config_entries.async_update_entry(entry, data=new_data, version=4)
        _LOGGER.info(
            "Migrated SleepMe entry %s to schema v4 (dropped api_url, name)",
            entry.entry_id,
        )

    if entry.version < 5:
        new_title = entry.title
        if is_sleep_tracker(entry.data.get("model")) and entry.title.startswith(
            "Dock Pro "
        ):
            new_title = f"Sleep Tracker {entry.title.removeprefix('Dock Pro ')}"
        hass.config_entries.async_update_entry(
            entry,
            title=new_title,
            version=5,
        )
        _LOGGER.info("Migrated SleepMe entry %s to schema v5", entry.entry_id)

    return True


async def async_unload_entry(hass: HomeAssistant, entry: SleepMeConfigEntry) -> bool:
    """Unload a config entry."""
    # HA clears entry.runtime_data automatically on successful unload.
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
