"""Tests for the shared helpers module."""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest
from custom_components.sleepme_thermostat.const import DOMAIN, MAX_TEMP_C, MIN_TEMP_C
from custom_components.sleepme_thermostat.helpers import (
    build_device_info,
    clamp_api_sentinel,
    round_half_up,
)


def test_round_half_up_rounds_to_half_degree():
    assert round_half_up(20.0) == 20.0
    assert round_half_up(20.2) == 20.0
    assert round_half_up(20.3) == 20.5
    assert round_half_up(20.7) == 20.5
    assert round_half_up(20.8) == 21.0
    assert round_half_up(-1.0) == -1.0


def test_clamp_api_sentinel_maps_max_heat():
    assert clamp_api_sentinel(999) == MAX_TEMP_C
    assert clamp_api_sentinel(999.0) == MAX_TEMP_C


def test_clamp_api_sentinel_maps_max_cool():
    assert clamp_api_sentinel(-1) == MIN_TEMP_C
    assert clamp_api_sentinel(-1.0) == MIN_TEMP_C


def test_clamp_api_sentinel_passes_normal_values():
    assert clamp_api_sentinel(22.0) == 22.0
    assert clamp_api_sentinel(13.0) == 13.0
    assert clamp_api_sentinel(48.0) == 48.0


def test_clamp_api_sentinel_none():
    assert clamp_api_sentinel(None) is None


def _field(device_info: Any, name: str) -> Any:
    """Read a DeviceInfo field: a dict before HA 2026.11, a dataclass from then."""
    if dataclasses.is_dataclass(device_info):
        return getattr(device_info, name)
    return device_info[name]


def test_build_device_info_shape():
    info = {
        "model": "Dock Pro",
        "firmware_version": "1.2.3",
        "mac_address": "aa:bb:cc:dd:ee:ff",
        "serial_number": "SN-1",
    }
    # Phase 5: build_device_info now accepts the full display name verbatim
    # (callers pass entry.title), so "Dock Pro Ramon" goes in unchanged.
    out = build_device_info("dev-1", "Dock Pro Ramon", info)
    assert _field(out, "identifiers") == {(DOMAIN, "dev-1")}
    assert _field(out, "name") == "Dock Pro Ramon"
    assert _field(out, "manufacturer") == "SleepMe"
    assert _field(out, "model") == "Dock Pro"
    assert _field(out, "sw_version") == "1.2.3"
    assert _field(out, "serial_number") == "SN-1"
    # connections uses the CONNECTION_NETWORK_MAC constant
    conn_set = _field(out, "connections")
    assert len(conn_set) == 1
    conn_type, conn_value = next(iter(conn_set))
    assert conn_type == "mac"
    assert conn_value == "aa:bb:cc:dd:ee:ff"


def test_build_device_info_handles_missing_keys():
    """Missing keys flow through as None — HA tolerates this."""
    out = build_device_info("dev-2", "Dock Pro Chiva", {})
    assert _field(out, "model") is None
    assert _field(out, "sw_version") is None
    assert _field(out, "serial_number") is None


@pytest.mark.parametrize("info", [{}, {"mac_address": None}, {"mac_address": ""}])
def test_build_device_info_skips_connection_without_mac(info):
    """No usable MAC means no connection (never (mac, None) or (mac, ""))."""
    out = build_device_info("dev-3", "Dock Pro Nomac", info)
    assert _field(out, "connections") == set()
