from __future__ import annotations

import asyncio
import errno
import logging
from collections.abc import Callable
from functools import partial
from typing import Any

import voluptuous as vol

from homeassistant import config_entries, exceptions
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
)

from .capabilities import discover_capabilities
from .connection import (
    CONNECTION_KEYS,
    ConnectionSettings,
    InvalidConnectionSettings,
    display_base,
    parse_connection,
)
from .const import (
    CONF_BAUD_RATE,
    CONF_CAPABILITIES,
    CONF_DATA_BITS,
    CONF_DISPLAY_HOST,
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
    DEFAULT_DIAG_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MAX_DIAG_SCAN_INTERVAL,
    MAX_SCAN_INTERVAL,
    MIN_DIAG_SCAN_INTERVAL,
    MIN_SCAN_INTERVAL,
    OPT_DIAG_SCAN_INTERVAL,
    OPT_SCAN_INTERVAL,
    SERIAL_BAUD_RATES,
    SERIAL_DATA_BITS,
    SERIAL_PARITIES,
    SERIAL_STOP_BITS,
    THRESHOLD_DEFAULTS,
    TRANSPORT_SERIAL,
    TRANSPORT_TCP,
    build_meter_unique_id,
)
from .hub import Hub, ReconfigureWrongMeterError
from .serial_lease import SerialPortInUse, async_get_leases, serial_port_keys

_LOGGER = logging.getLogger(__name__)

# How long reconfigure waits for a probe. The blocking connect keeps running
# after that, see Hub.reconfigure_probe.
_PROBE_TIMEOUT = 15
# Serial is slower: the probe waits for the running poll, and a silent meter
# costs 3 x 5 s per frame.
_SERIAL_PROBE_TIMEOUT = 60


def _probe_timeout(connection: ConnectionSettings) -> float:
    if connection.transport == TRANSPORT_SERIAL:
        return _SERIAL_PROBE_TIMEOUT
    return _PROBE_TIMEOUT


_SERIAL_ERRNO_ERRORS = {
    errno.ENOENT: "serial_port_not_found",
    errno.ENODEV: "serial_port_not_found",
    errno.ENXIO: "serial_port_not_found",
    errno.EACCES: "serial_port_permission_denied",
    errno.EPERM: "serial_port_permission_denied",
    errno.EBUSY: "serial_port_in_use",
    errno.ENOTTY: "not_a_serial_port",
}


def _serial_error(err: BaseException | None) -> str:
    """Error key for a failed serial probe, from the exception chain."""
    seen: set[int] = set()
    while err is not None and id(err) not in seen:
        seen.add(id(err))
        if isinstance(err, SerialPortInUse):
            return "serial_port_in_use"
        if isinstance(err, ImportError):
            return "serialx_missing"
        if isinstance(err, OSError) and err.errno in _SERIAL_ERRNO_ERRORS:
            return _SERIAL_ERRNO_ERRORS[err.errno]
        err = err.__cause__ or err.__context__
    return "cannot_connect"

# HA is setting up or unloading the entry, so a connection may already be open.
_TRANSITIONAL_STATES = {
    ConfigEntryState.SETUP_IN_PROGRESS,
    ConfigEntryState.UNLOAD_IN_PROGRESS,
    ConfigEntryState.MIGRATION_ERROR,
    ConfigEntryState.FAILED_UNLOAD,
}


def _connection_fields(defaults: dict[str, Any] | None = None) -> dict:
    """Host and port fields shared by the user and reconfigure steps."""
    defaults = defaults or {}
    host_key = (
        vol.Required("host", default=defaults["host"])
        if "host" in defaults
        else vol.Required("host")
    )
    port_key = (
        vol.Required("port", default=defaults["port"])
        if "port" in defaults
        else vol.Required("port")
    )
    return {host_key: str, port_key: int}


DATA_SCHEMA = vol.Schema({
    **_connection_fields(),
    vol.Required("serial"): int,
    vol.Required(
        "entity_type",
        default="Default",
    ): vol.In(["Default", "IP", "Serial"]),
})


def _select(options, translation_key: str | None = None) -> SelectSelector:
    config = SelectSelectorConfig(
        options=[str(option) for option in options], mode=SelectSelectorMode.DROPDOWN
    )
    if translation_key:
        config["translation_key"] = translation_key
    return SelectSelector(config)


def _serial_fields(values: dict[str, Any]) -> dict:
    """Serial line fields, prefilled from stored or typed values."""
    path = values.get(CONF_SERIAL_PORT)
    path_key = (
        vol.Required(CONF_SERIAL_PORT)
        if path is None
        else vol.Required(CONF_SERIAL_PORT, default=path)
    )
    fields: dict = {path_key: str}
    for key, default, options, translation_key in (
        (CONF_BAUD_RATE, DEFAULT_BAUD_RATE, SERIAL_BAUD_RATES, None),
        (CONF_DATA_BITS, DEFAULT_DATA_BITS, SERIAL_DATA_BITS, None),
        (CONF_PARITY, DEFAULT_PARITY, SERIAL_PARITIES, "parity"),
        (CONF_STOP_BITS, DEFAULT_STOP_BITS, SERIAL_STOP_BITS, None),
    ):
        fields[vol.Required(key, default=str(values.get(key, default)))] = _select(
            options, translation_key
        )
    return fields


def _serial_schema(user_input: dict[str, Any] | None) -> vol.Schema:
    """Schema of the serial step of the user flow."""
    values = user_input or {}
    fields = _serial_fields(values)
    meter_key = (
        vol.Required("serial", default=values["serial"])
        if "serial" in values
        else vol.Required("serial")
    )
    entity_key = vol.Required("entity_type", default=values.get("entity_type", "Default"))
    # No "IP" suffix: there is no address to take it from.
    return vol.Schema({**fields, meter_key: int, entity_key: vol.In(["Default", "Serial"])})


def _serial_settings(user_input: dict[str, Any]) -> ConnectionSettings:
    """Settings from the form; selectors return the numbers as strings."""
    return parse_connection(
        {
            CONF_TRANSPORT: TRANSPORT_SERIAL,
            CONF_SERIAL_PORT: user_input[CONF_SERIAL_PORT],
            CONF_BAUD_RATE: int(user_input[CONF_BAUD_RATE]),
            CONF_DATA_BITS: int(user_input[CONF_DATA_BITS]),
            CONF_PARITY: user_input[CONF_PARITY],
            CONF_STOP_BITS: int(user_input[CONF_STOP_BITS]),
        }
    )


def _settings_error(err: InvalidConnectionSettings) -> str:
    if err.reason == "url_not_supported":
        return "serial_port_url_not_supported"
    return "serial_port_invalid"


class _PortClaim:
    """A port leased for one probe.

    The executor job cannot be interrupted, so the lease is released when it ends.
    """

    def __init__(self, release: Callable[[], None]) -> None:
        self._release = release
        self._job: asyncio.Future | None = None

    def start(self, hass: HomeAssistant, job: Callable[[], Any]) -> asyncio.Future:
        self._job = hass.async_add_executor_job(job)
        self._job.add_done_callback(self._finished)
        return self._job

    def _finished(self, job: asyncio.Future) -> None:
        self._release()
        if not job.cancelled():
            job.exception()  # nobody may be left to retrieve it

    def drop(self) -> None:
        """Release now, unless a job still holds the port."""
        if self._job is None or self._job.done():
            self._release()


async def _claim_port(
    hass: HomeAssistant,
    owner: str,
    connection: ConnectionSettings,
    *,
    skip_entry_id: str | None = None,
) -> _PortClaim:
    """Lease the port to owner, unless another entry or flow uses it."""
    others = [
        entry.data[CONF_SERIAL_PORT]
        for entry in hass.config_entries.async_entries(DOMAIN)
        if entry.entry_id != skip_entry_id
        and entry.data.get(CONF_TRANSPORT) == TRANSPORT_SERIAL
        and isinstance(entry.data.get(CONF_SERIAL_PORT), str)
    ]

    def _resolve() -> tuple[frozenset[str], set[str]]:
        taken: set[str] = set()
        for path in others:
            taken |= serial_port_keys(path)
        return serial_port_keys(connection.serial_port), taken

    keys, taken = await hass.async_add_executor_job(_resolve)
    if not keys.isdisjoint(taken):
        raise SerialPortInUse("another entry")
    return _PortClaim(async_get_leases(hass).acquire(owner, keys))


def _probe_new_serial(probe_hub: Hub) -> bool:
    try:
        return probe_hub.test_connection()
    finally:
        probe_hub.disconnect()


def _probe_serial_meter(probe_hub: Hub) -> Any:
    try:
        return probe_hub.read_serial_after_connect()
    finally:
        probe_hub.disconnect()


def _duplicate_meter_serial_exists(hass: HomeAssistant, serial, *, skip_entry_id: str | None = None) -> bool:
    """True if any entry, migrated or not, already uses this meter serial."""
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.entry_id == skip_entry_id:
            continue
        if entry.data.get("serial") == serial:
            return True
    return False


async def validate_input(hass: HomeAssistant, data: dict) -> dict[str, Any]:
    """Validate that the user input allows us to connect to the meter."""
    if len(data["host"]) < 3:
        raise InvalidHost

    probe_hub = Hub(hass, parse_connection(data), data["serial"], data["entity_type"])
    try:
        connected = await hass.async_add_executor_job(probe_hub.test_connection)
    except Exception as err:
        raise CannotConnect from err
    finally:
        await hass.async_add_executor_job(probe_hub.disconnect)

    if not connected:
        raise CannotConnect

    return {
        "title": data["host"],
        "capabilities": getattr(probe_hub, "last_probe_capabilities", None),
    }


async def _probe_reconfigure_candidate(
    hass: HomeAssistant,
    meter_hub: Hub,
    candidate: ConnectionSettings,
    expected_serial,
    claim: _PortClaim | None = None,
) -> Any:
    """Probe the candidate through the loaded hub, with a time limit.

    A timeout only stops the wait; the hub still restores its old session.
    Returns the candidate's capabilities or None.
    """
    job = partial(meter_hub.reconfigure_probe, candidate, expected_serial)
    try:
        async with asyncio.timeout(_probe_timeout(candidate)):
            if claim is None:
                await hass.async_add_executor_job(job)
            else:
                # Keep the timeout from cancelling the job, or the port would be freed early.
                await asyncio.shield(claim.start(hass, job))
    except ReconfigureWrongMeterError as err:
        raise WrongMeter from err
    except Exception as err:  # pylint: disable=broad-except
        raise CannotConnect from err
    return getattr(meter_hub, "last_probe_capabilities", None)


async def _probe_reconfigure_candidate_unloaded(
    hass: HomeAssistant,
    candidate: ConnectionSettings,
    serial,
    entity_type: str,
    claim: _PortClaim | None = None,
) -> Any:
    """Probe the candidate with a temporary hub when the entry has no live session.

    Returns the candidate's capabilities or None.
    """
    probe_hub = Hub(hass, candidate, serial, entity_type)
    job = None
    try:
        async with asyncio.timeout(_probe_timeout(candidate)):
            if claim is None:
                serial_value = await hass.async_add_executor_job(
                    probe_hub.read_serial_after_connect
                )
            else:
                job = claim.start(hass, partial(_probe_serial_meter, probe_hub))
                serial_value = await asyncio.shield(job)
    except Exception as err:  # pylint: disable=broad-except
        raise CannotConnect from err
    finally:
        if claim is None:
            await hass.async_add_executor_job(probe_hub.disconnect)
        elif job is not None:
            # The port must be closed before the old retry is resumed.
            await asyncio.wait([job])

    if serial_value is not None and str(serial_value) != str(serial):
        raise WrongMeter

    return getattr(probe_hub, "last_probe_capabilities", None)


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):

    VERSION = 1
    MINOR_VERSION = 3

    async def async_step_user(self, user_input=None):
        """Choose how the meter is connected."""
        return self.async_show_menu(
            step_id="user", menu_options=["user_tcp", "user_serial"]
        )

    async def async_step_user_tcp(self, user_input=None):
        """Add a meter behind a TCP gateway."""
        errors = {}
        if user_input is not None:
            # Check for duplicates first: probing would open a second connection to a
            # gateway that another entry may already use.
            if _duplicate_meter_serial_exists(self.hass, user_input["serial"]):
                return self.async_abort(reason="already_configured")

            await self.async_set_unique_id(build_meter_unique_id(user_input["serial"]))
            self._abort_if_unique_id_configured()

            try:
                info = await validate_input(self.hass, user_input)
            except CannotConnect:
                errors["base"] = "cannot_connect"
            except InvalidHost:
                errors["host"] = "cannot_connect"
            except Exception:  # pylint: disable=broad-except
                _LOGGER.exception("Unexpected exception")
                errors["base"] = "unknown"
            else:
                return self._create_meter_entry(
                    info["title"], user_input, info.get("capabilities")
                )

        return self.async_show_form(
            step_id="user_tcp", data_schema=DATA_SCHEMA, errors=errors
        )

    async def async_step_user_serial(self, user_input=None):
        """Add a meter on a serial port of this machine."""
        errors: dict[str, str] = {}
        if user_input is not None:
            meter_serial = user_input["serial"]
            if _duplicate_meter_serial_exists(self.hass, meter_serial):
                return self.async_abort(reason="already_configured")

            await self.async_set_unique_id(build_meter_unique_id(meter_serial))
            self._abort_if_unique_id_configured()

            try:
                connection = _serial_settings(user_input)
                claim = await _claim_port(self.hass, self.flow_id, connection)
            except InvalidConnectionSettings as err:
                errors[CONF_SERIAL_PORT] = _settings_error(err)
            except SerialPortInUse:
                errors[CONF_SERIAL_PORT] = "serial_port_in_use"
            else:
                try:
                    probe_hub = Hub(
                        self.hass, connection, meter_serial, user_input["entity_type"]
                    )
                    job = claim.start(self.hass, partial(_probe_new_serial, probe_hub))
                    connected = await asyncio.shield(job)
                except Exception as err:  # pylint: disable=broad-except
                    _LOGGER.debug("Probing the serial port failed", exc_info=True)
                    errors[CONF_SERIAL_PORT] = _serial_error(err)
                else:
                    if connected:
                        return self._create_meter_entry(
                            f"DLMS Meter {meter_serial}",
                            {
                                **connection.to_entry_data(),
                                "serial": meter_serial,
                                "entity_type": user_input["entity_type"],
                            },
                            probe_hub.last_probe_capabilities,
                        )
                    errors[CONF_SERIAL_PORT] = "cannot_connect"
                finally:
                    claim.drop()

        return self.async_show_form(
            step_id="user_serial",
            data_schema=_serial_schema(user_input),
            errors=errors,
        )

    def _create_meter_entry(self, title: str, data: dict, capabilities: dict | None):
        # Store all defaults now so the number entities show values right away.
        return self.async_create_entry(
            title=title,
            data={**data, CONF_CAPABILITIES: capabilities or discover_capabilities(())},
            options={**THRESHOLD_DEFAULTS},
        )

    async def async_step_reconfigure(self, user_input=None):
        """Choose the new connection. Meter serial and entity_type are fixed."""
        entry = await self._async_reconfigure_entry()
        return self.async_show_menu(
            step_id="reconfigure",
            menu_options=["reconfigure_tcp", "reconfigure_serial"],
            description_placeholders={"serial": str(entry.data.get("serial"))},
        )

    async def async_step_reconfigure_tcp(self, user_input=None):
        """Point an existing entry at a TCP gateway."""
        entry = await self._async_reconfigure_entry()
        errors: dict[str, str] = {}

        if user_input is not None:
            candidate = parse_connection(user_input)
            result = await self._async_reconfigure_to(entry, candidate)
            if not isinstance(result, str):
                return result
            errors["base"] = result

        if user_input is not None:
            defaults = user_input
        elif entry.data.get(CONF_TRANSPORT, TRANSPORT_TCP) == TRANSPORT_TCP:
            defaults = {
                key: entry.data[key]
                for key in (CONF_HOST, CONF_PORT)
                if key in entry.data
            }
        else:
            defaults = {}
        return self.async_show_form(
            step_id="reconfigure_tcp",
            data_schema=vol.Schema(_connection_fields(defaults)),
            errors=errors,
            description_placeholders={"serial": str(entry.data.get("serial"))},
        )

    async def async_step_reconfigure_serial(self, user_input=None):
        """Point an existing entry at a serial port."""
        entry = await self._async_reconfigure_entry()
        errors: dict[str, str] = {}

        if user_input is not None:
            try:
                candidate = _serial_settings(user_input)
            except InvalidConnectionSettings as err:
                errors[CONF_SERIAL_PORT] = _settings_error(err)
            else:
                result = await self._async_reconfigure_to(entry, candidate)
                if not isinstance(result, str):
                    return result
                errors["base" if result == "entry_busy" else CONF_SERIAL_PORT] = result

        if user_input is not None:
            values = user_input
        elif entry.data.get(CONF_TRANSPORT) == TRANSPORT_SERIAL:
            values = dict(entry.data)
        else:
            values = {}
        return self.async_show_form(
            step_id="reconfigure_serial",
            data_schema=vol.Schema(_serial_fields(values)),
            errors=errors,
            description_placeholders={"serial": str(entry.data.get("serial"))},
        )

    async def _async_reconfigure_entry(self) -> config_entries.ConfigEntry:
        entry = self._get_reconfigure_entry()
        # Stop if the entry is not keyed on this meter's serial number.
        await self.async_set_unique_id(build_meter_unique_id(entry.data.get("serial")))
        self._abort_if_unique_id_mismatch(reason="duplicate_meter_identity")
        return entry

    async def _async_reconfigure_to(
        self, entry: config_entries.ConfigEntry, candidate: ConnectionSettings
    ):
        """Probe the candidate and save it. Returns a flow result or an error key."""
        try:
            current = parse_connection(entry.data)
        except InvalidConnectionSettings:
            current = None
        if candidate == current:
            return self.async_update_and_abort(entry)

        if entry.state in _TRANSITIONAL_STATES:
            # A connection attempt may already be running for this entry.
            return "entry_busy"

        claim = None
        if candidate.transport == TRANSPORT_SERIAL:
            try:
                claim = await _claim_port(
                    self.hass, entry.entry_id, candidate, skip_entry_id=entry.entry_id
                )
            except SerialPortInUse:
                return "serial_port_in_use"
        try:
            return await self._async_probe_and_store(entry, candidate, claim)
        finally:
            if claim is not None:
                claim.drop()

    async def _async_probe_and_store(
        self,
        entry: config_entries.ConfigEntry,
        candidate: ConnectionSettings,
        claim: _PortClaim | None,
    ):
        """Probe according to the entry state, then save."""

        def _error(err: CannotConnect) -> str:
            if candidate.transport == TRANSPORT_SERIAL:
                return _serial_error(err)
            return "cannot_connect"

        serial = entry.data.get("serial")
        entity_type = entry.data.get("entity_type") or ""
        state = entry.state

        if state is ConfigEntryState.LOADED:
            meter_hub = self.hass.data.get(DOMAIN, {}).get(entry.entry_id)
            try:
                if meter_hub is None:
                    # Should not happen while LOADED.
                    raise CannotConnect
                capabilities = await _probe_reconfigure_candidate(
                    self.hass, meter_hub, candidate, serial, claim
                )
            except WrongMeter:
                return self.async_abort(reason="wrong_meter")
            except CannotConnect as err:
                return _error(err)
            # The update listener reloads the entry.
            return self._finish_reconfigure(
                entry, candidate, reload_now=False, capabilities=capabilities
            )

        if state is ConfigEntryState.SETUP_RETRY:
            # HA is retrying the old address in the background. Stop that first: both
            # addresses may lead to the same single-client gateway.
            try:
                unloaded = await self.hass.config_entries.async_unload(entry.entry_id)
            except Exception:  # pylint: disable=broad-except
                _LOGGER.warning(
                    "Could not stop the pending setup_retry before a reconfigure probe",
                    exc_info=True,
                )
                unloaded = False

            if not unloaded:
                # The old retry may still be running, so do not probe.
                return "entry_busy"

            # From here on, any failure or cancellation must schedule a reload, or the
            # entry stays unloaded with nothing retrying it.
            must_resume = True
            try:
                try:
                    capabilities = await _probe_reconfigure_candidate_unloaded(
                        self.hass, candidate, serial, entity_type, claim
                    )
                except WrongMeter:
                    return self.async_abort(reason="wrong_meter")
                except CannotConnect as err:
                    return _error(err)
                must_resume = False
                return self._finish_reconfigure(
                    entry, candidate, reload_now=True, capabilities=capabilities
                )
            finally:
                if must_resume:
                    try:
                        self.hass.config_entries.async_schedule_reload(entry.entry_id)
                    except Exception:  # pylint: disable=broad-except
                        _LOGGER.warning(
                            "Could not reschedule setup after an interrupted "
                            "reconfigure probe for a not_loaded entry",
                            exc_info=True,
                        )

        # Nothing is running for this entry, so a plain probe is safe.
        try:
            capabilities = await _probe_reconfigure_candidate_unloaded(
                self.hass, candidate, serial, entity_type, claim
            )
        except WrongMeter:
            return self.async_abort(reason="wrong_meter")
        except CannotConnect as err:
            return _error(err)
        # There is no listener yet, so reload here unless the entry is disabled.
        return self._finish_reconfigure(
            entry,
            candidate,
            reload_now=entry.disabled_by is None,
            capabilities=capabilities,
        )

    def _finish_reconfigure(
        self,
        entry,
        candidate: ConnectionSettings,
        *,
        reload_now: bool,
        capabilities=None,
    ):
        """Save the new connection.

        Use reload_now only when the entry has no update listener, or it reloads twice.
        """
        data: dict[str, Any] = {
            key: value
            for key, value in entry.data.items()
            if key not in CONNECTION_KEYS
        }
        connection_data = candidate.to_entry_data()
        if candidate.transport == TRANSPORT_TCP:
            # TCP entries stay in the shape older versions can load.
            del connection_data[CONF_TRANSPORT]
        data.update(connection_data)

        if CONF_DISPLAY_HOST not in entry.data:
            serial = entry.data.get("serial")
            try:
                old_label = display_base(parse_connection(entry.data), serial)
            except InvalidConnectionSettings:
                old_label = str(entry.data.get(CONF_HOST) or serial)
            if old_label != display_base(candidate, serial):
                data[CONF_DISPLAY_HOST] = old_label
        if capabilities is not None:
            data[CONF_CAPABILITIES] = capabilities
        if reload_now:
            return self.async_update_reload_and_abort(entry, data=data)
        return self.async_update_and_abort(entry, data=data)

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: config_entries.ConfigEntry) -> "OptionsFlowHandler":
        return OptionsFlowHandler()


class OptionsFlowHandler(config_entries.OptionsFlow):
    """Options flow for the poll intervals; the connection is changed by reconfigure."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None):
        current = self.config_entry.options
        if user_input is not None:
            new_options = dict(current)
            new_options[OPT_SCAN_INTERVAL] = user_input[OPT_SCAN_INTERVAL]
            new_options[OPT_DIAG_SCAN_INTERVAL] = user_input[OPT_DIAG_SCAN_INTERVAL]
            return self.async_create_entry(title="", data=new_options)

        schema = vol.Schema({
            vol.Required(
                OPT_SCAN_INTERVAL,
                default=current.get(OPT_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL),
            ): vol.All(vol.Coerce(int), vol.Range(min=MIN_SCAN_INTERVAL, max=MAX_SCAN_INTERVAL)),
            vol.Required(
                OPT_DIAG_SCAN_INTERVAL,
                default=current.get(OPT_DIAG_SCAN_INTERVAL, DEFAULT_DIAG_SCAN_INTERVAL),
            ): vol.All(
                vol.Coerce(int), vol.Range(min=MIN_DIAG_SCAN_INTERVAL, max=MAX_DIAG_SCAN_INTERVAL)
            ),
        })
        return self.async_show_form(step_id="init", data_schema=schema)


class CannotConnect(exceptions.HomeAssistantError):
    """Error to indicate we cannot connect."""


class InvalidHost(exceptions.HomeAssistantError):
    """Error to indicate there is an invalid hostname."""


class WrongMeter(exceptions.HomeAssistantError):
    """The new address answers as a different meter."""
