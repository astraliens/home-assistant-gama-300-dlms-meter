from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError, ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from . import hub
from .capabilities import discover_capabilities, is_valid_snapshot
from .connection import (
    CONNECTION_KEYS,
    ConnectionSettings,
    InvalidConnectionSettings,
    parse_connection,
)
from .const import (
    CAPABILITY_TRACKED_OBIS,
    CONF_CAPABILITIES,
    CONF_DISPLAY_HOST,
    DEFAULT_DIAG_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    OPT_DIAG_SCAN_INTERVAL,
    OPT_SCAN_INTERVAL,
    TRANSPORT_SERIAL,
    build_device_identifier,
    build_entry_unique_id,
    build_meter_unique_id,
    build_unique_id,
)
from .coordinator import DLMSMeterConfigCoordinator, DLMSMeterDataCoordinator, _ReconnectThrottle
from .device_info import preload_catalog
from .runtime import GamaRuntimeData
from .serial_lease import SerialPortInUse, async_get_leases, serial_port_keys
from .thresholds import ThresholdValidationError, validate_thresholds

PLATFORMS: list[str] = ["sensor", "number", "binary_sensor"]

_LOGGER = logging.getLogger(__name__)


def _migration_data(entry: ConfigEntry) -> tuple[str, int, int, str] | None:
    """Return the legacy connection data if it can be migrated, else None."""
    host = entry.data.get("host")
    port = entry.data.get("port")
    serial = entry.data.get("serial")

    if (
        not isinstance(host, str)
        or len(host) < 3
        or host != host.strip()
    ):
        return None
    if (
        isinstance(port, bool)
        or not isinstance(port, int)
        or not 1 <= port <= 65535
    ):
        return None
    if (
        isinstance(serial, bool)
        or not isinstance(serial, int)
        or serial <= 0
    ):
        return None

    entity_type = entry.data.get("entity_type")
    if entity_type is None or entity_type == "":
        normalized_entity_type = "default"
    elif isinstance(entity_type, str):
        normalized_entity_type = entity_type.lower()
    else:
        return None
    if normalized_entity_type not in {"default", "ip", "serial"}:
        return None

    return host, port, serial, normalized_entity_type


def _old_identity(entity_type: str, host: str, serial: int) -> str:
    """Identity that entities and the device were keyed on before the serial number."""
    if entity_type == "serial":
        return str(serial)
    return host.lower()


async def _migrate_entities_to_serial(
    hass: HomeAssistant, entry: ConfigEntry, old_identity: str, serial: int
) -> None:
    """Rewrite entity unique_ids to the serial scheme, keeping each entity_id.

    The callback must skip on a collision: one error would stop the migration halfway.
    """
    ent_reg = er.async_get(hass)
    old_prefix = f"dlms_meter_{old_identity}_"

    def _entry_callback(entity: er.RegistryEntry) -> dict | None:
        if entity.unique_id is None or not entity.unique_id.startswith(old_prefix):
            return None
        meter_param = entity.unique_id[len(old_prefix):]
        new_unique_id = build_unique_id(serial, meter_param)
        if new_unique_id == entity.unique_id:
            return None
        conflict = ent_reg.async_get_entity_id(entity.domain, entity.platform, new_unique_id)
        if conflict:
            _LOGGER.warning(
                "Skipping identity migration for %s: unique_id %s is already used by %s",
                entity.entity_id,
                new_unique_id,
                conflict,
            )
            return None
        return {"new_unique_id": new_unique_id}

    await er.async_migrate_entries(hass, entry.entry_id, _entry_callback)


def _devices_with_identifier(dev_reg, identifier: tuple[str, str]) -> list:
    """Return every device with this identifier, on old and new HA versions."""
    async_get_devices = getattr(dev_reg, "async_get_devices", None)
    if callable(async_get_devices):
        return list(async_get_devices(identifiers={identifier}))

    device = dev_reg.async_get_device(identifiers={identifier})
    return [] if device is None else [device]


def _config_entry_ids(device) -> set[str]:
    """Entries that own a device; newer HA has a single config_entry_id."""
    entry_id = getattr(device, "config_entry_id", None)
    if entry_id is not None:
        return {entry_id}
    return set(device.config_entries)


def _migrate_device_to_serial(
    hass: HomeAssistant, entry: ConfigEntry, old_identity: str, serial: int
) -> None:
    """Move the existing device to the serial identifier instead of creating a second one."""
    dev_reg = dr.async_get(hass)
    legacy_identifier = (DOMAIN, old_identity)
    devices = [
        device
        for device in dr.async_entries_for_config_entry(dev_reg, entry.entry_id)
        if legacy_identifier in device.identifiers
    ]
    if len(devices) != 1:
        _LOGGER.warning(
            "Skipping device identity migration for config entry %s: "
            "expected one associated device, found %d",
            entry.entry_id,
            len(devices),
        )
        return

    device = devices[0]
    owners = _config_entry_ids(device)
    if owners != {entry.entry_id}:
        _LOGGER.warning(
            "Skipping device identity migration for %s: device is shared by %d "
            "config entries",
            device.id,
            len(owners),
        )
        return

    target_identifier = build_device_identifier(serial)
    new_identifiers = (
        device.identifiers - {legacy_identifier}
    ) | {target_identifier}
    if new_identifiers == device.identifiers:
        return

    for other_device in _devices_with_identifier(dev_reg, target_identifier):
        if other_device.id != device.id:
            _LOGGER.warning(
                "Skipping device identity migration for %s: identifier is already "
                "used by %s",
                device.id,
                other_device.id,
            )
            return

    try:
        dev_reg.async_update_device(device.id, new_identifiers=new_identifiers)
    except dr.DeviceIdentifierCollisionError:
        _LOGGER.warning(
            "Skipping device identity migration for %s: identifier already in use",
            device.id,
        )


def _backfill_entry_unique_id(
    hass: HomeAssistant, entry: ConfigEntry, host: str, port: int, serial: int
) -> None:
    """Set entry.unique_id on old entries that have none."""
    if entry.unique_id is not None:
        return

    candidate = build_entry_unique_id(host, port, serial)
    for other in hass.config_entries.async_entries(DOMAIN):
        if other.entry_id != entry.entry_id and other.unique_id == candidate:
            _LOGGER.warning(
                "Not setting unique_id for entry %s: %s is already used by another entry",
                entry.entry_id, candidate,
            )
            return

    hass.config_entries.async_update_entry(entry, unique_id=candidate)


def _migrate_unique_id_to_meter_key(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Move entry.unique_id to the meter:{serial} key.

    A collision is only logged and is not retried on a later start.
    """
    serial = entry.data.get("serial")
    if isinstance(serial, bool) or not isinstance(serial, int) or serial <= 0:
        _LOGGER.warning(
            "Skipping meter identity migration for config entry %s: missing or "
            "invalid serial",
            entry.entry_id,
        )
        return

    candidate = build_meter_unique_id(serial)
    if entry.unique_id == candidate:
        return

    for other in hass.config_entries.async_entries(DOMAIN):
        if other.entry_id != entry.entry_id and other.unique_id == candidate:
            _LOGGER.warning(
                "Skipping meter identity migration for config entry %s: %s is "
                "already used by another entry",
                entry.entry_id, candidate,
            )
            return

    hass.config_entries.async_update_entry(entry, unique_id=candidate)


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Move entity, device and entry identity from the host to the meter serial.

    Downgrading is not supported: older versions recreate them without history.
    """
    if entry.version != 1:
        return True

    if entry.minor_version == 1:
        migration_data = _migration_data(entry)
        if migration_data is None:
            _LOGGER.error(
                "Cannot migrate config entry %s: invalid host, port, serial, or "
                "entity type",
                entry.entry_id,
            )
            return False

        host, port, serial, entity_type = migration_data
        old_identity = _old_identity(entity_type, host, serial)

        await _migrate_entities_to_serial(hass, entry, old_identity, serial)
        _migrate_device_to_serial(hass, entry, old_identity, serial)
        _backfill_entry_unique_id(hass, entry, host, port, serial)

        hass.config_entries.async_update_entry(entry, version=1, minor_version=2)

    if entry.minor_version == 2:
        _migrate_unique_id_to_meter_key(hass, entry)
        hass.config_entries.async_update_entry(entry, version=1, minor_version=3)

    return True


def _should_nudge_diag_coordinator(
    *, live_success: bool, diag_success: bool, already_nudged: bool
) -> tuple[bool, bool]:
    """Return (request a diagnostic refresh now, new "already nudged" flag).

    Only one refresh per outage, or the diagnostic poll would follow the live interval.
    """
    if not live_success:
        return False, False
    if diag_success or already_nudged:
        return False, already_nudged
    return True, True


def _capability_fingerprint(snapshot: Any) -> tuple | None:
    """Parts of a snapshot that need a reload; None if invalid, to avoid reload loops."""
    if not is_valid_snapshot(snapshot):
        return None
    return (
        tuple(snapshot.get("frequency_obis", [])),
        tuple(snapshot.get("voltage_obis", [])),
        tuple(snapshot.get("active_power_obis", [])),
    )


def _lifecycle_fingerprint(entry: ConfigEntry) -> tuple:
    """Values that need a reload when they change. Thresholds are applied live."""
    try:
        connection = parse_connection(entry.data).fingerprint()
    except InvalidConnectionSettings:
        connection = tuple(entry.data.get(key) for key in sorted(CONNECTION_KEYS))
    return (
        connection,
        entry.data.get("serial"),
        entry.data.get(CONF_DISPLAY_HOST),
        _capability_fingerprint(entry.data.get(CONF_CAPABILITIES)),
        entry.options.get(OPT_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
        entry.options.get(OPT_DIAG_SCAN_INTERVAL, DEFAULT_DIAG_SCAN_INTERVAL),
    )


def _make_lifecycle_listener(entry: ConfigEntry, runtime: GamaRuntimeData | None = None):
    """Build an update listener that reloads only when the fingerprint changes.

    With a runtime, threshold changes are applied without a reload.
    """
    initial_fingerprint = _lifecycle_fingerprint(entry)

    async def _listener(hass: HomeAssistant, updated_entry: ConfigEntry) -> None:
        if _lifecycle_fingerprint(updated_entry) != initial_fingerprint:
            await hass.config_entries.async_reload(updated_entry.entry_id)
            return

        if runtime is None:
            return

        try:
            new_thresholds = validate_thresholds(updated_entry.options)
        except ThresholdValidationError:
            _LOGGER.warning(
                "Ignoring invalid threshold options for config entry %s",
                updated_entry.entry_id,
                exc_info=True,
            )
            return

        if new_thresholds != runtime.thresholds:
            runtime.update_thresholds(new_thresholds)

    return _listener


def _infer_capabilities_from_registry(hass: HomeAssistant, entry: ConfigEntry) -> dict | None:
    """Recover capabilities from this entry's sensors, or None if there are none."""
    serial = entry.data.get("serial")
    if isinstance(serial, bool) or not isinstance(serial, int):
        return None

    prefix = f"dlms_meter_{serial}_"
    ent_reg = er.async_get(hass)
    present: set[str] = set()
    for entity in er.async_entries_for_config_entry(ent_reg, entry.entry_id):
        if entity.domain != "sensor" or entity.unique_id is None:
            continue
        if not entity.unique_id.startswith(prefix):
            continue
        obis = entity.unique_id[len(prefix):]
        if obis in CAPABILITY_TRACKED_OBIS:
            present.add(obis)

    if not present:
        return None
    return discover_capabilities(present)


async def _resolve_capabilities(
    hass: HomeAssistant, entry: ConfigEntry, meter_hub: hub.Hub, *, connected: bool
) -> dict | None:
    """Capabilities for this setup, or None if nothing is known about the meter."""
    if connected:
        return await hass.async_add_executor_job(meter_hub.discover_capabilities)

    stored = entry.data.get(CONF_CAPABILITIES)
    if is_valid_snapshot(stored):
        return stored
    if stored is not None:
        _LOGGER.warning(
            "Ignoring malformed capability snapshot for config entry %s",
            entry.entry_id,
        )

    return _infer_capabilities_from_registry(hass, entry)


def _maybe_persist_capability_snapshot(
    hass: HomeAssistant, entry: ConfigEntry, capabilities: dict
) -> None:
    if entry.data.get(CONF_CAPABILITIES) == capabilities:
        return
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_CAPABILITIES: capabilities}
    )


async def _claim_serial_port(
    hass: HomeAssistant, entry: ConfigEntry, path: str
) -> Callable[[], None]:
    """Lease the port before anything opens it; return the release."""
    keys = await hass.async_add_executor_job(serial_port_keys, path)
    try:
        return async_get_leases(hass).acquire(entry.entry_id, keys)
    except SerialPortInUse as err:
        owner = hass.config_entries.async_get_entry(err.owner)
        name = owner.title if owner is not None else "a setup dialog"
        raise ConfigEntryNotReady(
            f"Serial port {path} is already used by {name}",
            translation_domain=DOMAIN,
            translation_key="serial_port_in_use",
            translation_placeholders={"path": path, "owner": name},
        ) from err


async def _close_then_release(
    hass: HomeAssistant, meter_hub: hub.Hub, release_port: Callable[[], None]
) -> None:
    """Close the session, then release the port.

    Release only after close() has finished, even if we get cancelled.
    """
    released = False

    def _release(*_) -> None:
        nonlocal released
        if not released:
            released = True
            release_port()

    closing = hass.async_add_executor_job(meter_hub.close)
    closing.add_done_callback(_release)
    try:
        await asyncio.shield(closing)
    finally:
        # close() is done but its done callback may not have run yet.
        if closing.done():
            _release()


async def _cleanup_failed_setup(
    hass: HomeAssistant,
    entry: ConfigEntry,
    meter_hub: hub.Hub,
    release_port: Callable[[], None] | None = None,
) -> None:
    """Drop a half set up hub and close its session for good.

    close() keeps a pending coordinator poll from reconnecting it.
    """
    hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    entry.runtime_data = None
    try:
        await _close_then_release(hass, meter_hub, release_port or (lambda: None))
    except Exception:
        _LOGGER.debug("Closing session after a failed setup also failed", exc_info=True)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Connect to the meter and set up the platforms.

    If the meter is offline but its capabilities are known, set up anyway so the
    problem sensors can report it.
    """
    try:
        connection = parse_connection(entry.data)
    except InvalidConnectionSettings as err:
        raise ConfigEntryError(
            translation_domain=DOMAIN,
            translation_key="invalid_connection_settings",
            translation_placeholders={"field": err.field, "reason": err.reason},
        ) from err

    release_port = None
    if connection.transport == TRANSPORT_SERIAL:
        release_port = await _claim_serial_port(hass, entry, connection.serial_port)

    meter_hub = None
    try:
        meter_hub = hub.Hub(
            hass,
            connection,
            entry.data["serial"],
            entry.data.get("entity_type") or "",
            display_name=entry.data.get(CONF_DISPLAY_HOST),
        )
        await _async_setup_hub(hass, entry, meter_hub, connection)
    except BaseException:
        # A session left open would keep the next attempt from connecting.
        if meter_hub is not None:
            await _cleanup_failed_setup(hass, entry, meter_hub, release_port)
        elif release_port is not None:
            release_port()
        raise
    return True


async def _async_setup_hub(
    hass: HomeAssistant,
    entry: ConfigEntry,
    meter_hub: hub.Hub,
    connection: ConnectionSettings,
) -> None:
    """Connect, build the runtime and forward the platforms."""
    # Read the catalog file off the event loop, before device_info needs it.
    await hass.async_add_executor_job(preload_catalog)

    connect_error: Exception | None = None
    try:
        await hass.async_add_executor_job(meter_hub.connect)
    except Exception as err:  # pylint: disable=broad-except
        connect_error = err

    capabilities = await _resolve_capabilities(
        hass, entry, meter_hub, connected=connect_error is None
    )
    if capabilities is None:
        raise ConfigEntryNotReady(
            f"Could not connect to meter at {connection.endpoint_label}"
        ) from connect_error

    # Saved before the update listener exists, so it cannot trigger a reload.
    _maybe_persist_capability_snapshot(hass, entry, capabilities)

    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = meter_hub

    reconnect_throttle = _ReconnectThrottle()
    scan_interval = entry.options.get(OPT_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
    diag_scan_interval = entry.options.get(OPT_DIAG_SCAN_INTERVAL, DEFAULT_DIAG_SCAN_INTERVAL)

    coordinator = DLMSMeterDataCoordinator(
        hass, meter_hub, reconnect_throttle, scan_interval, config_entry=entry
    )
    coordinator_diag = DLMSMeterConfigCoordinator(
        hass, meter_hub, reconnect_throttle, diag_scan_interval, config_entry=entry
    )

    if connect_error is None:
        # Abort setup if even the first read fails.
        await coordinator.async_config_entry_first_refresh()
        await coordinator_diag.async_config_entry_first_refresh()
    else:
        # Offline: record the failure without aborting. Polling starts when the
        # first entity subscribes.
        await coordinator.async_refresh()
        await coordinator_diag.async_refresh()

    try:
        resolved_thresholds = validate_thresholds(entry.options)
    except ThresholdValidationError:
        _LOGGER.warning(
            "Invalid threshold options for config entry %s; using defaults",
            entry.entry_id,
            exc_info=True,
        )
        resolved_thresholds = validate_thresholds({})

    runtime = GamaRuntimeData(
        hub=meter_hub,
        coordinator=coordinator,
        coordinator_diag=coordinator_diag,
        thresholds=resolved_thresholds,
        capabilities=capabilities,
    )
    entry.runtime_data = runtime

    diag_recovery_state = {"nudged": False}

    def _nudge_diag_coordinator_on_recovery() -> None:
        """Refresh the diagnostic sensors as soon as live polling recovers.

        Without this they would stay unavailable for their much longer interval.
        """
        if runtime.shutting_down or meter_hub.closed:
            return
        should_nudge, diag_recovery_state["nudged"] = _should_nudge_diag_coordinator(
            live_success=coordinator.last_update_success,
            diag_success=coordinator_diag.last_update_success,
            already_nudged=diag_recovery_state["nudged"],
        )
        if should_nudge:
            hass.async_create_task(
                coordinator_diag.async_request_refresh(),
                f"{DOMAIN} diagnostic coordinator recovery refresh",
            )

    entry.async_on_unload(coordinator.async_add_listener(_nudge_diag_coordinator_on_recovery))

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    entry.async_on_unload(
        entry.add_update_listener(_make_lifecycle_listener(entry, runtime))
    )


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload platforms, then close the meter session for good.

    Coordinator timers stay armed until this returns, so close() is used to stop
    a late poll from reconnecting.
    """
    # Setup may have failed before runtime_data was assigned.
    runtime = getattr(entry, "runtime_data", None)
    if runtime is not None:
        # Stops the diagnostic refresh during the whole teardown.
        runtime.shutting_down = True

    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        leases = async_get_leases(hass)
        meter_hub = hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
        if meter_hub is None:
            leases.release(entry.entry_id)
        else:
            await _close_then_release(
                hass, meter_hub, lambda: leases.release(entry.entry_id)
            )

    return unload_ok
