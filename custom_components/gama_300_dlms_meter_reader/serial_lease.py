"""Track which config entry or flow owns each serial port.

This refuses a second user before any I/O. Use from the event loop only.
"""
from __future__ import annotations

import os
from collections.abc import Callable

from homeassistant.core import HomeAssistant
from homeassistant.util.hass_dict import HassKey

from .const import DOMAIN


class SerialPortInUse(Exception):
    """The port is leased to another owner (a config entry or flow id)."""

    def __init__(self, owner: str) -> None:
        super().__init__(f"serial port is already used by {owner}")
        self.owner = owner


def serial_port_keys(path: str) -> frozenset[str]:
    """Names that identify the port behind path. Blocking."""
    if os.path.exists(path):
        return frozenset({path, os.path.realpath(path)})
    return frozenset({path})


class SerialLeases:
    """Holds on serial ports; one owner may hold several at once."""

    def __init__(self) -> None:
        self._holds: dict[object, tuple[str, frozenset[str]]] = {}

    def owner_of(self, key: str) -> str | None:
        for owner, keys in self._holds.values():
            if key in keys:
                return owner
        return None

    def acquire(self, owner: str, keys: frozenset[str]) -> Callable[[], None]:
        """Lease the port and return the release of exactly this hold."""
        for other, held in self._holds.values():
            if other != owner and not held.isdisjoint(keys):
                raise SerialPortInUse(other)
        token = object()
        self._holds[token] = (owner, keys)
        return lambda: self._holds.pop(token, None)

    def release(self, owner: str) -> None:
        """Drop every hold of owner."""
        for token, (holder, _) in list(self._holds.items()):
            if holder == owner:
                del self._holds[token]


_LEASES: HassKey[SerialLeases] = HassKey(f"{DOMAIN}_serial_leases")


def async_get_leases(hass: HomeAssistant) -> SerialLeases:
    if _LEASES not in hass.data:
        hass.data[_LEASES] = SerialLeases()
    return hass.data[_LEASES]
