"""The schema library Home Assistant validates with.

Home Assistant moved from voluptuous to probatio in 2026.9. Picking by the
running version, not by which package imports, keeps forms and services on
the library Home Assistant serializes: an older install can have probatio too.
"""

from __future__ import annotations

from homeassistant.const import MAJOR_VERSION, MINOR_VERSION

if (MAJOR_VERSION, MINOR_VERSION) >= (2026, 9):
    import probatio as vol
else:
    import voluptuous as vol  # type: ignore[no-redef, unused-ignore]

__all__ = ["vol"]
