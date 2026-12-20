"""Utility helpers shared across Carrier integration modules."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
import logging
from typing import Any, overload

from carrier_api import (
    ApiConnectionGraphql,
    CarrierApiAuthError,
    CarrierApiConnectionError,
    CarrierApiError,
    CarrierApiGraphqlError,
    CarrierApiRateLimitError,
    Config,
    System,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .exceptions import CarrierUnauthorizedError

_LOGGER: logging.Logger = logging.getLogger(__name__)
REDACTED = "**REDACTED**"


def set_raw_config_value(config: Config, path: str, value: Any) -> None:
    """Record a successfully written setting in the cached raw configuration.

    Entities update the parsed ``Config`` right after a write so Home Assistant
    shows the new value at once. carrier_api's websocket updater, however,
    rebuilds ``Config`` from ``config.raw`` for every ``InfinityConfig`` message
    (a zone hold, a set point change), and Carrier doesn't always send one for
    the setting that was written (a ``humidityHome`` change produced none in a
    live test). Without the raw value, the next unrelated config message brings
    back the old setting until the next full refresh. If Carrier does send the
    new value, merging it writes the same value.

    Args:
        config: Cached configuration of the system that was written.
        path: Dot-separated raw field, such as ``heatsource`` or
            ``humidityHome.ventspdhtg``. Missing (or non-object) parents are
            created.
        value: The value Carrier accepted, in its raw form.
    """
    *parents, field = path.split(".")
    target: dict[str, Any] = config.raw
    for key in parents:
        child = target.get(key)
        if not isinstance(child, dict):
            child = {}
            target[key] = child
        target = child
    target[field] = value


def indoor_burner_firing(carrier_system: System) -> bool:
    """Return whether the system's gas furnace reports its burner firing.

    Some modulating furnaces report ``idu.opstat`` as ``off`` for a whole heat
    cycle (see dahlb/ha_carrier#524), so their gas valve or inducer readings
    are the only sign that they are heating.

    Args:
        carrier_system: Carrier system to read.

    Returns:
        True only when the indoor unit's burner readings show it firing.
    """
    indoor_unit = carrier_system.status.indoor_unit
    return indoor_unit is not None and indoor_unit.burner_firing is True


def async_create_api_connection(
    hass: HomeAssistant, username: str, password: str
) -> ApiConnectionGraphql:
    """Create a Carrier API connection on Home Assistant's shared aiohttp session.

    Never call ``cleanup()`` on the returned connection: carrier_api closes
    whatever session it holds, and this one is Home Assistant's shared session.
    Home Assistant closes it at shutdown.

    Args:
        hass: Home Assistant instance whose shared session is injected.
        username: Carrier account username.
        password: Carrier account password.

    Returns:
        ApiConnectionGraphql: Connection using the shared session for token
            refresh and the websocket.
    """
    return ApiConnectionGraphql(
        username=username,
        password=password,
        client_session=async_get_clientsession(hass),
    )


TIMESTAMP_TYPES: tuple[str, ...] = ("all_data", "websocket", "energy")

# Transport-layer exceptions that should retry with backoff.
# CarrierApiTokenRefreshError and CarrierApiWebsocketError subclass
# CarrierApiConnectionError, so they are covered too.
TRANSIENT_TRANSPORT_EXCEPTIONS: tuple[type[BaseException], ...] = (CarrierApiConnectionError,)

# Application-layer Carrier errors worth retrying before the caller gives up.
# A GraphQL operation failure is usually a short-lived server-side rejection
# rather than a permanent contract break, so it deserves the same bounded retry
# as a transport failure even though it is not a transport error.
TRANSIENT_API_EXCEPTIONS: tuple[type[BaseException], ...] = (CarrierApiGraphqlError,)

# Every failure the shared retry helper should retry with backoff.
RETRYABLE_EXCEPTIONS: tuple[type[BaseException], ...] = (
    *TRANSIENT_TRANSPORT_EXCEPTIONS,
    *TRANSIENT_API_EXCEPTIONS,
)

# Exceptions a coordinator refresh may recover from on a later interval.
# CarrierApiError is the base of every carrier_api error (auth, transport and
# GraphQL), so any Carrier-side failure is treated as recoverable; anything
# else is a bug and propagates.
RECOVERABLE_REFRESH_EXCEPTIONS: tuple[type[BaseException], ...] = (CarrierApiError,)

# Transport exceptions a write should report as communication failures.
RECOVERABLE_WRITE_COMMUNICATION_EXCEPTIONS: tuple[type[BaseException], ...] = (
    *TRANSIENT_TRANSPORT_EXCEPTIONS,
)

# Exceptions the websocket reconnect loop should treat as recoverable.
WEBSOCKET_RECOVERABLE_EXCEPTIONS: tuple[type[BaseException], ...] = (
    CarrierUnauthorizedError,
    CarrierApiAuthError,
    *TRANSIENT_TRANSPORT_EXCEPTIONS,
)

# Carrier websocket payload/data-shape errors that should trigger reconciliation.
WEBSOCKET_DATA_UPDATE_EXCEPTIONS: tuple[type[BaseException], ...] = (
    KeyError,
    TypeError,
    ValueError,
)


async def async_get_carrier_identity_id(api_connection: ApiConnectionGraphql) -> str | None:
    """Return the Carrier identity ID for an authenticated API connection.

    ``async_get_carrier_identity_id`` calls ``api_connection.load_data`` and
    ``api_connection.get_user_info`` on the supplied client. ``None`` is only
    returned when the response payload is missing or has an unexpected shape;
    transport and authentication failures raised by those calls propagate to
    the caller.

    Args:
        api_connection: Connected Carrier API client to query.

    Returns:
        str | None: Non-empty Carrier ``identityId`` when the response shape is
            valid, otherwise ``None``.

    Raises:
        CarrierApiAuthError: Credentials were rejected by the Carrier API.
        CarrierApiError: The Carrier API client reported a non-auth error.
    """
    await api_connection.load_data()
    user_info = await api_connection.get_user_info()
    if not isinstance(user_info, dict) or not user_info:
        return None

    user_details = user_info.get("user")
    if not isinstance(user_details, dict) or not user_details:
        return None

    identity_id = user_details.get("identityId")
    if not isinstance(identity_id, str) or not identity_id:
        return None

    return identity_id


@overload
def async_redact_data(data: list[Any], to_redact: Iterable[Any]) -> list[Any]: ...


@overload
def async_redact_data(data: Mapping[Any, Any], to_redact: Iterable[Any]) -> dict[Any, Any]: ...


@overload
def async_redact_data[T](data: T, to_redact: Iterable[Any]) -> T: ...


@callback
def async_redact_data(data: Any, to_redact: Iterable[Any]) -> Any:
    """Recursively redact selected keys from mapping and list structures.

    Args:
        data: Original value that may contain nested mappings or lists.
        to_redact: Iterable of keys that should be replaced with a redaction marker.

    Returns:
        Any: Copy of the original data with sensitive values redacted.
    """
    if not isinstance(data, Mapping | list):
        return data

    if isinstance(data, list):
        return [async_redact_data(val, to_redact) for val in data]

    redacted = {**data}

    for key, value in redacted.items():
        if value is None:
            continue
        if isinstance(value, str) and not value:
            continue
        if key in to_redact:
            redacted[key] = REDACTED
        elif isinstance(value, Mapping):
            redacted[key] = async_redact_data(value, to_redact)
        elif isinstance(value, list):
            redacted[key] = [async_redact_data(item, to_redact) for item in value]

    return redacted


def _iter_exception_chain(error: BaseException) -> Iterable[BaseException]:
    """Yield the exception followed by its __cause__ and __context__ chains.

    A ``__context__`` is followed only when it is not suppressed, matching how
    Python itself reports the chain. ``raise ... from ...`` suppresses the
    context, so an error that was handled before an unrelated one was raised
    (for example an earlier 401) does not change how the new error is classified.

    Args:
        error: Exception to walk.

    Yields:
        BaseException: Each exception in the chain, deduplicated.
    """
    seen: set[int] = set()
    stack: list[BaseException] = [error]
    while stack:
        current = stack.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        if current.__context__ is not None and not current.__suppress_context__:
            stack.append(current.__context__)
        if current.__cause__ is not None:
            stack.append(current.__cause__)


def is_unauthorized_error(error: BaseException) -> bool:
    """Return True if any exception in the chain represents a 401-style failure.

    Args:
        error: Exception raised by the Carrier client or transport.

    Returns:
        bool: True when the error or one of its causes is a 401.
    """
    for current in _iter_exception_chain(error):
        if isinstance(current, CarrierUnauthorizedError | CarrierApiAuthError):
            return True
    return False


def is_retryable_error(error: BaseException) -> bool:
    """Return True if any exception in the chain should be retried with backoff.

    Covers transport failures and the application-layer Carrier errors that are
    usually short-lived. `is_transient_transport_error` remains the narrower
    transport-only test for callers that must distinguish a connection problem
    from a rejected operation.

    Args:
        error: Exception raised by the Carrier client or transport.

    Returns:
        bool: True when the error or one of its causes is worth retrying.
    """
    return any(
        isinstance(current, RETRYABLE_EXCEPTIONS) for current in _iter_exception_chain(error)
    )


def is_rate_limit_error(error: BaseException) -> bool:
    """Return True if any exception in the chain reports Carrier rate limiting.

    Args:
        error: Exception raised by the Carrier client or transport.

    Returns:
        bool: True when the error or one of its causes is a rate limit.
    """
    return any(
        isinstance(current, CarrierApiRateLimitError) for current in _iter_exception_chain(error)
    )


def is_transient_transport_error(error: BaseException) -> bool:
    """Return True if any exception in the chain is a transient transport error.

    Args:
        error: Exception raised by the Carrier client or transport.

    Returns:
        bool: True when the error or one of its causes is transient.
    """
    return any(
        isinstance(current, TRANSIENT_TRANSPORT_EXCEPTIONS)
        for current in _iter_exception_chain(error)
    )
