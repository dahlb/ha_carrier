"""Centralized constants used throughout the Carrier integration."""

from homeassistant.const import CONF_PASSWORD, CONF_UNIQUE_ID, CONF_USERNAME, Platform

VERSION: str = "3.7.5"

# Configuration Constants
DOMAIN: str = "ha_carrier"

# Integration Setting Constants
CONFIG_FLOW_VERSION: int = 3
# 2: the outdoor unit's compressor speed sensor moved from key outdoor_fan_speed
# to compressor_speed (outdoor_fan_speed now reports the outdoor fan).
CONFIG_FLOW_MINOR_VERSION: int = 2
PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.SENSOR,
    Platform.CLIMATE,
    Platform.SELECT,
]

CONF_INFINITE_HOLDS: str = "infinite_holds"
DEFAULT_INFINITE_HOLDS: bool = True
CONF_FULL_REFRESH_INTERVAL: str = "full_refresh_interval"

FAN_AUTO = "auto"

TO_REDACT: set[str] = {CONF_USERNAME, CONF_PASSWORD, CONF_UNIQUE_ID}
TO_REDACT_MAPPED: set[str] = {
    "serial",
    "indoor_serial",
    "outdoor_serial",
}
TO_REDACT_RAW: set[str] = {
    "pin",
    "serial",
    "indoorSerial",
    "outdoorSerial",
    "routerMac",
    "href",
    "weatherPostalCode",
}
# Entry-level (Smart Thermostat) payloads also carry location and device ids.
TO_REDACT_ENTRY_LEVEL: set[str] = {*TO_REDACT_RAW, "location_id", "deviceId"}
TO_REDACT_DEVICE: set[str] = {"identifiers"}
# Entity unique IDs are built from the system serial.
TO_REDACT_ENTITIES: set[str] = {"unique_id", "previous_unique_id"}

# Carrier accepts heating humidity targets from 0 (humidifier off) to 45 percent,
# in steps of 5 percent; any other value is rejected by the API.
MIN_HUMIDITY: int = 0
MAX_HUMIDITY: int = 45
HUMIDITY_STEP: int = 5

HEAT_SOURCE_IDU_ONLY_LABEL = "gas heat only"
HEAT_SOURCE_ODU_ONLY_LABEL = "heat pump only"
HEAT_SOURCE_SYSTEM_LABEL = "system in control"

DEFAULT_UPDATE_INTERVAL_MINUTES: int = 30
# Force a full refresh at least this often even while the websocket stays
# connected, so websocket-maintained status that silently goes stale (a dropped
# or rebroadcast partial delta) is reconciled against an authoritative full pull.
# Users can lower it: some Carrier systems receive no realtime websocket pushes
# at all (see issue #430), so a full refresh is the only way their status moves.
# The floor keeps request volume well clear of the GraphQL "Rate Exceeded"
# responses Carrier already returns at times.
DEFAULT_FULL_REFRESH_INTERVAL_MINUTES: int = DEFAULT_UPDATE_INTERVAL_MINUTES * 4
MIN_FULL_REFRESH_INTERVAL_MINUTES: int = 5
MAX_FULL_REFRESH_INTERVAL_MINUTES: int = DEFAULT_FULL_REFRESH_INTERVAL_MINUTES * 8
# After an HA write, Carrier's cloud can replay the pre-write snapshot over the
# websocket (a fast bounce within seconds, or a slow revert ~2 min later). For
# this window after a write the coordinator re-asserts any control field (mode /
# set point) the cloud reverts back to the intended value, so HA never shows the
# stale value. The stale replay is forward-timestamped, so it cannot be told
# apart by content — the window is the only reliable discriminator.
POST_WRITE_INTERCEPT_WINDOW_MINUTES: int = 5
UNAUTHORIZED_RETRY_THRESHOLD: int = 3
MAX_WRITE_ATTEMPTS: int = 2

WEBSOCKET_RETRY_INITIAL_DELAY_SECONDS: int = 1
WEBSOCKET_RETRY_MAX_DELAY_SECONDS: int = 30

# Resiliency
TRANSIENT_FAILURE_THRESHOLD: int = 5
RETRY_JITTER_FRACTION: float = 0.25
WRITE_RETRY_BASE_DELAY_SECONDS: float = 1.0
WRITE_RETRY_MAX_DELAY_SECONDS: float = 4.0
REFRESH_RETRY_BASE_DELAY_SECONDS: float = 1.0
REFRESH_RETRY_MAX_DELAY_SECONDS: float = 4.0
MAX_REFRESH_ATTEMPTS: int = 2
# Poll cadence while a refresh is failing below the outage threshold.
FAILED_REFRESH_RETRY_INTERVAL_MINUTES: int = 1
# Poll cadence after each consecutive unauthorized refresh, indexed by failure
# count (the last value repeats). Carrier's password login sometimes refuses a
# correct password for a few minutes, typically when the ~6 hour refresh token
# expires. Spacing the retries out means that with UNAUTHORIZED_RETRY_THRESHOLD
# failures, reauthentication starts about 30 minutes after the first rejection
# instead of 2, while the websocket keeps entities live.
UNAUTHORIZED_RETRY_INTERVALS_MINUTES: tuple[int, ...] = (5, 25)
# Carrier's identity provider throttles token refreshes and logins for a while,
# so retrying every minute only extends the rate-limit window (issue #502).
RATE_LIMIT_RETRY_INTERVAL_MINUTES: int = 5
# A full refresh keeps unit readings that Carrier sends only over the websocket (the gas
# valve and inducer speed, for example) when a message carried them this recently. Gaps of
# 12 minutes between those messages are normal; older readings may be out of date (issue #551).
WEBSOCKET_READING_MAX_AGE_MINUTES: int = 30

# Config flow error keys
ERROR_AUTH: str = "invalid_auth"
ERROR_CANNOT_CONNECT: str = "cannot_connect"
ERROR_UNKNOWN: str = "unknown"

# A program write shows in a full read only after the Carrier cloud has taken it (live:
# the old day right after the write, the new one ~40 s later), so read again after this.
PROGRAM_READBACK_DELAY_S = 45
# Cancelling system Vacation takes minutes to show in a full read (live: still on right
# after the write, off within ~5 minutes), so read again after this.
VACATION_READBACK_DELAY_S = 300
# Carrier reports a zone damper as one of 16 steps, 0 (fully closed) through 15 (fully open),
# not a percentage.
DAMPER_POSITION_MAX_STEP: int = 15
