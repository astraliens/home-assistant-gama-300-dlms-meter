"""Hub that owns the DLMS meter session of a config entry."""
from __future__ import annotations

import logging

from homeassistant.core import HomeAssistant

from .capabilities import discover_capabilities as _discover_capabilities
from .connection import ConnectionSettings, display_base
from .device_info import build_device_info as _build_device_info
from .dlms_read_data.MeterClient import MeterClient
from .const import TRANSPORT_TCP, build_device_identifier

_LOGGER = logging.getLogger(__name__)


class ReconfigureWrongMeterError(Exception):
    """The probed address answers as a different meter."""

    def __init__(self, serial) -> None:
        super().__init__(f"candidate reports serial {serial!r}")
        self.serial = serial


class Hub:
    """One MeterClient session per config entry.

    connect, disconnect and read block, so call them through the executor.
    """

    # OBIS to build_device_info() argument name.
    _DEVICE_INFO_OBIS = {
        "1.0.96.1.1.255": "model_id_raw",
        "1.0.96.1.2.255": "hw_config_raw",
        "1.0.0.0.0.255": "serial_number_raw",
        "1.0.0.2.0.255": "sw_version_raw",
    }

    # The serial_number_raw OBIS above; attribute index from meter_param.json.
    _SERIAL_OBIS = "1.0.0.0.0.255"
    _SERIAL_OBIS_ATTR = 2

    def __init__(
        self,
        hass: HomeAssistant,
        connection: ConnectionSettings,
        meter_serial: int,
        entity_type: str,
        display_name: str | None = None,
    ) -> None:
        """display_name replaces the address in the device name and the "IP" suffix.

        It does not change the connection or the meter identity.
        """
        self.connection = connection
        self._serial = meter_serial
        self._hass = hass
        self.meter_client = MeterClient(connection, meter_serial)
        label = display_base(connection, meter_serial, display_name)
        self._name = "DLMS Meter " + label
        self._entity_type = entity_type.lower()

        # Identity is always the meter serial; display_suffix only changes names.
        self.identity_key = str(meter_serial)
        self.display_suffix: str | None = None

        if self._entity_type == "ip":
            self.display_suffix = label.lower()
        elif self._entity_type == "serial":
            self.display_suffix = str(meter_serial)
            # Do not repeat the serial if the label already is the serial.
            is_host = connection.transport == TRANSPORT_TCP and not display_name
            if is_host or label != str(meter_serial):
                self._name += f" ({meter_serial})"

        self.meters = [
            DLMSMeter(f"{self.identity_key}_1", f"{self._name}", self),
        ]

        # Config values for build_device_info(), filled by the config coordinator.
        self._config_metadata: dict[str, str] = {}

        # Capabilities found by the last probe; normal polling does not change it.
        self.last_probe_capabilities: dict | None = None

    def discover_capabilities(self) -> dict:
        """Capabilities from the association view; empty lists if it cannot be read."""
        try:
            available = self.meter_client.list_available_obis()
        except Exception:  # pylint: disable=broad-except
            available = set()
        return _discover_capabilities(available)

    def update_device_info(self, config_items) -> None:
        """Cache config values; empty ones keep the previous value."""
        for item in config_items:
            field = self._DEVICE_INFO_OBIS.get(item.get("meter_param"))
            if field is None:
                continue
            value = item.get("value")
            if value is not None and value != "":
                self._config_metadata[field] = value

    def build_device_info(self) -> dict:
        """DeviceInfo shared by all entities, built from cached values."""
        return _build_device_info(
            identifiers={build_device_identifier(self.identity_key)},
            name=self._name,
            flag_id=self.meter_client.get_manufacturer_flag_id(),
            **self._config_metadata,
        )

    @property
    def endpoint_label(self) -> str:
        """TCP host:port or the serial device path."""
        return self.connection.endpoint_label

    @property
    def manufacturer_name(self) -> str | None:
        """Manufacturer as shown in DeviceInfo, or None."""
        return self.build_device_info().get("manufacturer")

    @property
    def model_name(self) -> str | None:
        """Model name as shown in DeviceInfo, or None."""
        return self.build_device_info().get("model")

    @property
    def hub_id(self) -> str:
        return self.identity_key

    @property
    def online(self) -> bool:
        """Cached session flag; no network I/O."""
        return self.meter_client.is_connected()

    @property
    def closed(self) -> bool:
        """True after close()."""
        return self.meter_client._closed

    def connect(self) -> None:
        self.meter_client.connect()

    def disconnect(self) -> None:
        self.meter_client.disconnect()

    def close(self) -> None:
        """Close the session for good; see MeterClient.close()."""
        self.meter_client.close()

    def reconnect(self) -> None:
        self.meter_client.reconnect()

    def test_connection(self) -> bool:
        """Connect and return whether the association is up. Raises on failure."""
        self.meter_client.connect()
        self.last_probe_capabilities = self.discover_capabilities()
        return self.meter_client.is_connected()

    def read_all_data(self):
        return self.meter_client.read_all_data()

    def read_all_config(self):
        return self.meter_client.read_all_config()

    def reconfigure_probe(
        self, candidate: ConnectionSettings, expected_serial: int | None = None
    ) -> object:
        """Probe a new connection for reconfigure and return its meter serial.

        The session lock is held throughout, so a poll cannot reconnect the old
        session while the gateway or port may accept only one client.

        The old session is restored before returning, on success too: the caller
        may have timed out, and switching happens only when the entry reloads.

        Returns None if the serial cannot be read, and raises
        ReconfigureWrongMeterError if it differs from expected_serial.
        """
        client = self.meter_client
        with client._lock:
            was_connected = client.is_connected()
            client.disconnect()

            probe_client = MeterClient(candidate, self._serial)
            connect_error: Exception | None = None
            serial_value: object = None
            try:
                probe_client.connect()
            except Exception as err:  # pylint: disable=broad-except
                connect_error = err
            else:
                try:
                    candidate_capabilities = _discover_capabilities(
                        probe_client.list_available_obis()
                    )
                except Exception:  # pylint: disable=broad-except
                    candidate_capabilities = None
                if candidate_capabilities is not None:
                    self.last_probe_capabilities = candidate_capabilities
                try:
                    serial_value = probe_client.read_item(
                        self._SERIAL_OBIS, self._SERIAL_OBIS_ATTR
                    )
                except Exception:  # pylint: disable=broad-except
                    serial_value = None
            finally:
                probe_client.disconnect()

            if was_connected:
                try:
                    client.connect()
                except Exception:  # pylint: disable=broad-except
                    _LOGGER.warning(
                        "Could not restore the meter session after a "
                        "reconfigure probe; the next poll will reconnect it",
                        exc_info=True,
                    )

        if connect_error is not None:
            raise connect_error

        if (
            expected_serial is not None
            and serial_value is not None
            and str(serial_value) != str(expected_serial)
        ):
            raise ReconfigureWrongMeterError(serial_value)

        return serial_value

    def read_serial_after_connect(self) -> object:
        """Connect and return the meter serial, or None if it cannot be read.

        For a temporary hub. The caller must call disconnect().
        """
        self.meter_client.connect()
        self.last_probe_capabilities = self.discover_capabilities()
        try:
            return self.meter_client.read_item(self._SERIAL_OBIS, self._SERIAL_OBIS_ATTR)
        except Exception:  # pylint: disable=broad-except
            return None


class DLMSMeter:
    """A single meter exposed by the hub (device for HA)."""

    def __init__(self, dlmsmeterid: str, name: str, hub: Hub) -> None:
        self._id = dlmsmeterid
        self.hub = hub
        self.name = name
        # Filled in once a session can read them.
        self.model = None
        self.firmware_version = None

    @property
    def dlmsmeter_id(self) -> str:
        return self._id

    def get_available_params(self):
        meter_client = self.hub.meter_client
        return meter_client.filter_known(meter_client.GetDataList())

    def get_available_diag_params(self):
        meter_client = self.hub.meter_client
        return meter_client.filter_known(meter_client.GetMeterConfigList())

    @property
    def online(self) -> bool:
        """Cached session flag; no network I/O."""
        return self.hub.meter_client.is_connected()
