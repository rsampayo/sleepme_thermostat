API_URL = "https://api.developer.sleep.me/v1"

DOMAIN = "sleepme_thermostat"

MODEL_SLEEP_TRACKER = "ST501NA"

SERVICE_GET_SLEEP_REPORTS = "get_sleep_reports"
ATTR_CONFIG_ENTRY_ID = "config_entry_id"
# The API calls this parameter start_date, but it is the LAST date of the
# window (confirmed against the live API). The HA-facing field says so.
ATTR_END_DATE = "end_date"
ATTR_DAYS_BACK = "days_back"
ATTR_TIME_ZONE = "time_zone"

# The public API accepts the requested date plus at most six preceding days.
# Sleep reports are finalized after the sleeper has been out of bed for roughly
# 15 minutes, so a separate 30-minute coordinator is responsive without spending
# the scarce per-account request budget on every live-device poll.
MAX_SLEEP_REPORT_DAYS_BACK = 6
DEFAULT_SLEEP_REPORT_DAYS_BACK = 6
DEFAULT_SLEEP_REPORT_SCAN_INTERVAL = 30 * 60

PRESET_MAX_COOL = "Max Cool"
PRESET_MAX_HEAT = "Max Heat"

# Sentinel values documented by the SleepMe API:
#   set_temperature_c == -1.0  -> MAX COLD
#   set_temperature_c == 999.0 -> MAX HEAT
PRESET_TEMPERATURES = {PRESET_MAX_COOL: -1, PRESET_MAX_HEAT: 999}

# Documented temperature range for set_temperature_c (half-degree increments).
MIN_TEMP_C = 13.0
MAX_TEMP_C = 48.0

# Options flow
CONF_SCAN_INTERVAL = "scan_interval"
CONF_SLEEP_TARGET_HOURS = "sleep_target_hours"
# 30s default keeps 3-device installs comfortably under the 9 req/min
# per-account ceiling (3 * 60/30 = 6 req/min). v4.1.0 release notes asked
# multi-device users to bump this manually; v4.1.1 makes it the default.
DEFAULT_SCAN_INTERVAL = 30
MIN_SCAN_INTERVAL = 10
MAX_SCAN_INTERVAL = 300

# Used only for HA-derived goal/debt sensors. Sleepme does not prescribe this
# value and users can change it in the integration options.
DEFAULT_SLEEP_TARGET_HOURS = 8.0
MIN_SLEEP_TARGET_HOURS = 4.0
MAX_SLEEP_TARGET_HOURS = 12.0

# The endpoint returns at most seven dates per call, so a month of history is
# five windows. Only the newest window can still change, so it is the only one
# refreshed every 30 minutes. The four older windows are fetched once each, one
# per tick on this shorter interval, so the report coordinator never spends
# more than two requests of the shared per-account budget at a time.
SLEEP_REPORT_HISTORY_DAYS = 30
SLEEP_REPORT_BACKFILL_INTERVAL = 2 * 60

# SleepMe finalizes a report about 15 minutes after the bed empties. When the
# Tracker stops detecting the sleeper and does not see them again for this
# long, the report coordinator refreshes instead of waiting for its next
# 30-minute tick.
SLEEP_REPORT_BED_EXIT_REFRESH_DELAY = 20 * 60
# SleepMe's own exit time often trails the Tracker's by 6 to 19 minutes, so
# the first refresh can arrive before the report exists. While no newer report
# has appeared, try again this much later, at most this many times. At most
# three requests per bed exit that lasts.
SLEEP_REPORT_BED_EXIT_RETRY_DELAY = 15 * 60
SLEEP_REPORT_BED_EXIT_MAX_RETRIES = 2
# A report belongs to a bed exit when its own exit time is within this much of
# the Tracker's. On 2026-11-27 Sleepme's exit came 29 minutes before the one
# the refresh was waiting on, because a 90-second return to bed was not counted.
SLEEP_REPORT_EXIT_MATCH_WINDOW = 60 * 60
# Sleepme drops a return to bed this short (90 s on 2026-11-27, 2 min on
# 2026-12-16) but counts one of 4 minutes (2026-12-09, 2026-12-17). After a
# counted return, a report ending before it cannot be this exit's report.
SLEEP_REPORT_COUNTED_RETURN = 3 * 60
