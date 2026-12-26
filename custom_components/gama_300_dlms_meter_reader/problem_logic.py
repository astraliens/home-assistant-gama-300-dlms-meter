"""Calculations behind the problem and voltage sensors."""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any, Mapping, Sequence


def normalize_measurement(raw: Any) -> float | None:
    """A meter value as float, or None if it is not a finite number."""
    if raw is None or isinstance(raw, bool):
        return None
    if not isinstance(raw, (int, float)):
        return None
    value = float(raw)
    if not math.isfinite(value):
        return None
    return value


def value_for_obis(data: Sequence[Mapping[str, Any]] | None, obis: str) -> Any:
    """Raw value for one OBIS in the coordinator data."""
    if not data:
        return None
    for item in data:
        if item.get("meter_param") == obis:
            return item.get("value")
    return None


@dataclass(frozen=True)
class VoltageSnapshot:
    """Lowest and highest voltage of the expected phases."""

    values_by_obis: Mapping[str, float]
    minimum: float | None
    maximum: float | None


_EMPTY_SNAPSHOT = VoltageSnapshot({}, None, None)


def compute_voltage_snapshot(
    data: Sequence[Mapping[str, Any]] | None, expected_obis: Sequence[str]
) -> VoltageSnapshot:
    """Voltage range of one poll; empty if any expected phase is missing or invalid."""
    if not expected_obis:
        return _EMPTY_SNAPSHOT

    values: dict[str, float] = {}
    for obis in expected_obis:
        normalized = normalize_measurement(value_for_obis(data, obis))
        if normalized is None:
            return _EMPTY_SNAPSHOT
        values[obis] = normalized

    return VoltageSnapshot(values, min(values.values()), max(values.values()))


def frequency_problem(frequency: float | None, min_hz: float, max_hz: float) -> bool | None:
    """True if the frequency is out of range, None if unknown."""
    if frequency is None:
        return None
    return not (min_hz <= frequency <= max_hz)


def voltage_problem_transition(
    latched: bool,
    snapshot: VoltageSnapshot,
    min_v: float,
    max_v: float,
    hysteresis_v: float,
) -> bool | None:
    """Apply the voltage trigger and recovery limits."""
    if snapshot.minimum is None or snapshot.maximum is None:
        return None
    if latched:
        recovered = snapshot.minimum >= min_v + hysteresis_v and snapshot.maximum <= max_v - hysteresis_v
        return not recovered
    return snapshot.minimum < min_v or snapshot.maximum > max_v


def grid_outage_transition(
    latched: bool,
    snapshot: VoltageSnapshot,
    outage_v: float,
    hysteresis_v: float,
) -> bool | None:
    """Outage means all phases are below outage_v, so the maximum is checked."""
    if snapshot.maximum is None:
        return None
    if latched:
        recovered = snapshot.maximum >= outage_v + hysteresis_v
        return not recovered
    return snapshot.maximum < outage_v


def overload_transition(
    latched: bool,
    power_w: float | None,
    limit_w: float,
    hysteresis_w: float,
) -> bool | None:
    """Used by the phase and total overload sensors.

    abs() is used because the limit applies to import and export alike.
    """
    if power_w is None:
        return None
    magnitude = abs(power_w)
    if latched:
        recovered = magnitude <= limit_w - hysteresis_w
        return not recovered
    return magnitude > limit_w
