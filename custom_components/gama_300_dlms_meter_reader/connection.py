"""Normalized connection settings of a config entry, for TCP and serial."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .const import (
    CONF_BAUD_RATE,
    CONF_DATA_BITS,
    CONF_HOST,
    CONF_PARITY,
    CONF_PORT,
    CONF_SERIAL_PORT,
    CONF_STOP_BITS,
    CONF_TRANSPORT,
    DEFAULT_BAUD_RATE,
    DEFAULT_DATA_BITS,
    DEFAULT_PARITY,
    DEFAULT_STOP_BITS,
    SERIAL_BAUD_RATES,
    SERIAL_DATA_BITS,
    SERIAL_PARITIES,
    SERIAL_STOP_BITS,
    TRANSPORT_SERIAL,
    TRANSPORT_TCP,
)

CONNECTION_KEYS: frozenset[str] = frozenset(
    {
        CONF_TRANSPORT,
        CONF_HOST,
        CONF_PORT,
        CONF_SERIAL_PORT,
        CONF_BAUD_RATE,
        CONF_DATA_BITS,
        CONF_PARITY,
        CONF_STOP_BITS,
    }
)


class InvalidConnectionSettings(ValueError):
    """Connection data that cannot be used.

    field is the entry.data key at fault, reason a stable machine-readable code.
    """

    def __init__(self, field: str, reason: str) -> None:
        super().__init__(f"invalid connection setting {field!r}: {reason}")
        self.field = field
        self.reason = reason


@dataclass(frozen=True)
class ConnectionSettings:
    """How to reach the meter. Only the fields of the active transport matter."""

    transport: str
    host: str | None = None
    port: int | None = None
    serial_port: str | None = None
    baud_rate: int = DEFAULT_BAUD_RATE
    data_bits: int = DEFAULT_DATA_BITS
    parity: str = DEFAULT_PARITY
    stop_bits: int = DEFAULT_STOP_BITS

    @property
    def endpoint_label(self) -> str:
        if self.transport == TRANSPORT_SERIAL:
            return str(self.serial_port)
        return f"{self.host}:{self.port}"

    def fingerprint(self) -> tuple:
        """Everything whose change needs a new session."""
        return tuple(self.to_entry_data().values())

    def to_entry_data(self) -> dict[str, Any]:
        """entry.data keys of this transport."""
        if self.transport == TRANSPORT_SERIAL:
            return {
                CONF_TRANSPORT: self.transport,
                CONF_SERIAL_PORT: self.serial_port,
                CONF_BAUD_RATE: self.baud_rate,
                CONF_DATA_BITS: self.data_bits,
                CONF_PARITY: self.parity,
                CONF_STOP_BITS: self.stop_bits,
            }
        return {
            CONF_TRANSPORT: self.transport,
            CONF_HOST: self.host,
            CONF_PORT: self.port,
        }


def parse_connection(data: Mapping[str, Any]) -> ConnectionSettings:
    """Build settings from entry.data or equivalent user input."""
    transport = data.get(CONF_TRANSPORT, TRANSPORT_TCP)
    if transport == TRANSPORT_TCP:
        return _parse_tcp(data)
    if transport == TRANSPORT_SERIAL:
        return _parse_serial(data)
    raise InvalidConnectionSettings(CONF_TRANSPORT, "unknown_transport")


def display_base(
    connection: ConnectionSettings, meter_serial: Any, stored: str | None = None
) -> str:
    """Address part of the device name. A stored label wins, so nothing is renamed."""
    if stored:
        return stored
    if connection.transport == TRANSPORT_SERIAL:
        # A device path is too long and may change, so it is not used in the name.
        return str(meter_serial)
    return str(connection.host)


def _required(data: Mapping[str, Any], key: str) -> Any:
    if key not in data:
        raise InvalidConnectionSettings(key, "missing")
    return data[key]


def _parse_tcp(data: Mapping[str, Any]) -> ConnectionSettings:
    # No stricter than what existing entries already load with; a bad value
    # shows up as a failed connection.
    host = _required(data, CONF_HOST)
    if not isinstance(host, str):
        raise InvalidConnectionSettings(CONF_HOST, "invalid_type")
    raw_port = _required(data, CONF_PORT)
    try:
        port = int(raw_port)
    except (TypeError, ValueError, OverflowError) as err:
        raise InvalidConnectionSettings(CONF_PORT, "invalid_type") from err
    return ConnectionSettings(TRANSPORT_TCP, host=host, port=port)


def _serial_path(data: Mapping[str, Any]) -> str:
    path = _required(data, CONF_SERIAL_PORT)
    if not isinstance(path, str):
        reason = "invalid_type"
    elif not path:
        reason = "empty"
    elif "\0" in path:
        reason = "invalid_character"
    elif path != path.strip():
        reason = "surrounding_whitespace"
    elif "://" in path:
        # socket:// and rfc2217:// gateways belong to the TCP transport.
        reason = "url_not_supported"
    elif not path.startswith("/"):
        reason = "not_absolute"
    else:
        return path
    raise InvalidConnectionSettings(CONF_SERIAL_PORT, reason)


def _choice(data: Mapping[str, Any], key: str, default: Any, allowed: tuple) -> Any:
    value = data.get(key, default)
    # Compare types too: True == 1 and 8.0 == 8 would pass otherwise.
    if type(value) is not type(default):
        raise InvalidConnectionSettings(key, "invalid_type")
    if value not in allowed:
        raise InvalidConnectionSettings(key, "unsupported_value")
    return value


def _parse_serial(data: Mapping[str, Any]) -> ConnectionSettings:
    return ConnectionSettings(
        TRANSPORT_SERIAL,
        serial_port=_serial_path(data),
        baud_rate=_choice(data, CONF_BAUD_RATE, DEFAULT_BAUD_RATE, SERIAL_BAUD_RATES),
        data_bits=_choice(data, CONF_DATA_BITS, DEFAULT_DATA_BITS, SERIAL_DATA_BITS),
        parity=_choice(data, CONF_PARITY, DEFAULT_PARITY, SERIAL_PARITIES),
        stop_bits=_choice(data, CONF_STOP_BITS, DEFAULT_STOP_BITS, SERIAL_STOP_BITS),
    )
