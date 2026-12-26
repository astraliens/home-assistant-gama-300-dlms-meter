"""Which OBIS groups this meter provides, stored in entry.data."""
from __future__ import annotations

from typing import Any, Iterable

from .const import (
    ACTIVE_POWER_OBIS_ORDER,
    CAPABILITY_SNAPSHOT_SCHEMA_VERSION,
    OBIS_FREQUENCY,
    VOLTAGE_OBIS_ORDER,
)

_SNAPSHOT_KEYS = ("frequency_obis", "voltage_obis", "active_power_obis")


def discover_capabilities(available_obis: Iterable[str]) -> dict[str, Any]:
    """Build a capability snapshot from a set of OBIS strings."""
    available = set(available_obis)
    return {
        "version": CAPABILITY_SNAPSHOT_SCHEMA_VERSION,
        "frequency_obis": [OBIS_FREQUENCY] if OBIS_FREQUENCY in available else [],
        "voltage_obis": sorted(obis for obis in VOLTAGE_OBIS_ORDER if obis in available),
        "active_power_obis": sorted(obis for obis in ACTIVE_POWER_OBIS_ORDER if obis in available),
    }


def is_valid_snapshot(snapshot: Any) -> bool:
    """True if the snapshot is well formed and has the current schema version."""
    if not isinstance(snapshot, dict):
        return False
    if snapshot.get("version") != CAPABILITY_SNAPSHOT_SCHEMA_VERSION:
        return False
    for key in _SNAPSHOT_KEYS:
        value = snapshot.get(key)
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            return False
    return True
