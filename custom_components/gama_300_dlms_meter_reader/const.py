from dataclasses import dataclass

# The integration domain; must match the directory name.
DOMAIN = "gama_300_dlms_meter_reader"

# Device name label kept by reconfigure so that nothing gets renamed:
# the first host, or the meter serial for a former serial entry.
CONF_DISPLAY_HOST = "display_host"

# Connection keys in entry.data. An entry without CONF_TRANSPORT is a TCP one.
# "serial" is the meter serial number and is unrelated to CONF_SERIAL_PORT.
CONF_TRANSPORT = "transport"
TRANSPORT_TCP = "tcp"
TRANSPORT_SERIAL = "serial"
CONF_HOST = "host"
CONF_PORT = "port"
CONF_SERIAL_PORT = "serial_port"
CONF_BAUD_RATE = "baud_rate"
CONF_DATA_BITS = "data_bits"
CONF_PARITY = "parity"
CONF_STOP_BITS = "stop_bits"

# Slower lines cannot finish a poll within the coordinators' timeouts.
SERIAL_BAUD_RATES = (1800, 2400, 4800, 9600, 19200)
SERIAL_DATA_BITS = (7, 8)
SERIAL_PARITIES = ("none", "even", "odd")
SERIAL_STOP_BITS = (1, 2)
DEFAULT_BAUD_RATE = 9600
DEFAULT_DATA_BITS = 8
DEFAULT_PARITY = "none"
DEFAULT_STOP_BITS = 1

# entry.options keys for the poll intervals.
OPT_SCAN_INTERVAL = "scan_interval"
OPT_DIAG_SCAN_INTERVAL = "diag_scan_interval"

# Changing this default affects every install that never opened the options.
DEFAULT_SCAN_INTERVAL = 3
MIN_SCAN_INTERVAL = 3
MAX_SCAN_INTERVAL = 3600

DEFAULT_DIAG_SCAN_INTERVAL = 600
MIN_DIAG_SCAN_INTERVAL = 60
MAX_DIAG_SCAN_INTERVAL = 86400


def build_unique_id(serial, meter_param: str) -> str:
    """Entity unique_id, tied to the meter so it survives address changes."""
    return f"dlms_meter_{serial}_{meter_param}"


def build_device_identifier(serial) -> tuple[str, str]:
    """Device registry identifier for the meter."""
    return (DOMAIN, str(serial))


def build_meter_unique_id(serial) -> str:
    """Config entry unique_id, independent of the address."""
    return f"meter:{serial}"


def build_entry_unique_id(host: str, port: int, serial) -> str:
    """Old address-based unique_id, still needed by the migration."""
    return f"{host}:{port}:{serial}"


# OBIS codes behind the problem and voltage sensors
OBIS_FREQUENCY = "1.0.14.7.0.255"
OBIS_VOLTAGE_L1 = "1.0.32.7.0.255"
OBIS_VOLTAGE_L2 = "1.0.52.7.0.255"
OBIS_VOLTAGE_L3 = "1.0.72.7.0.255"
OBIS_POWER_L1 = "1.0.36.7.0.255"
OBIS_POWER_L2 = "1.0.56.7.0.255"
OBIS_POWER_L3 = "1.0.76.7.0.255"
OBIS_POWER_TOTAL = "1.0.16.7.0.255"

VOLTAGE_OBIS_ORDER = (OBIS_VOLTAGE_L1, OBIS_VOLTAGE_L2, OBIS_VOLTAGE_L3)
ACTIVE_POWER_OBIS_ORDER = (OBIS_POWER_TOTAL, OBIS_POWER_L1, OBIS_POWER_L2, OBIS_POWER_L3)

# OBIS codes that can be inferred from an old entry's sensor entities.
CAPABILITY_TRACKED_OBIS = frozenset({OBIS_FREQUENCY, *VOLTAGE_OBIS_ORDER, *ACTIVE_POWER_OBIS_ORDER})

# entry.data key for the meter capabilities found at setup or reconfigure.
CONF_CAPABILITIES = "capabilities"
CAPABILITY_SNAPSHOT_SCHEMA_VERSION = 1

# Threshold and hysteresis keys in entry.options
OPT_FREQUENCY_MIN_HZ = "frequency_min_hz"
OPT_FREQUENCY_MAX_HZ = "frequency_max_hz"
OPT_VOLTAGE_MIN_V = "voltage_min_v"
OPT_VOLTAGE_MAX_V = "voltage_max_v"
OPT_GRID_OUTAGE_VOLTAGE_V = "grid_outage_voltage_v"
OPT_VOLTAGE_HYSTERESIS_V = "voltage_hysteresis_v"
OPT_PHASE_L1_MAX_POWER_W = "phase_l1_max_power_w"
OPT_PHASE_L2_MAX_POWER_W = "phase_l2_max_power_w"
OPT_PHASE_L3_MAX_POWER_W = "phase_l3_max_power_w"
OPT_TOTAL_MAX_POWER_W = "total_max_power_w"
OPT_POWER_HYSTERESIS_W = "power_hysteresis_w"

THRESHOLD_DEFAULTS: dict[str, float] = {
    OPT_FREQUENCY_MIN_HZ: 49.75,
    OPT_FREQUENCY_MAX_HZ: 50.25,
    OPT_VOLTAGE_MIN_V: 200.0,
    OPT_VOLTAGE_MAX_V: 245.0,
    OPT_GRID_OUTAGE_VOLTAGE_V: 150.0,
    OPT_VOLTAGE_HYSTERESIS_V: 4.0,
    OPT_PHASE_L1_MAX_POWER_W: 7000.0,
    OPT_PHASE_L2_MAX_POWER_W: 7000.0,
    OPT_PHASE_L3_MAX_POWER_W: 7000.0,
    OPT_TOTAL_MAX_POWER_W: 14000.0,
    OPT_POWER_HYSTERESIS_W: 500.0,
}


@dataclass(frozen=True)
class NumberSetting:
    """Range of one number entity; key is also its translation_key."""

    key: str
    min_value: float
    max_value: float
    step: float
    unit: str
    icon: str


# Power limits are very wide because installations differ a lot.
# thresholds.py checks the values against each other.
NUMBER_SETTINGS: tuple[NumberSetting, ...] = (
    NumberSetting(OPT_FREQUENCY_MIN_HZ, 0.01, 100.0, 0.01, "Hz", "mdi:arrow-collapse-down"),
    NumberSetting(OPT_FREQUENCY_MAX_HZ, 0.01, 100.0, 0.01, "Hz", "mdi:arrow-collapse-up"),
    NumberSetting(OPT_VOLTAGE_MIN_V, 0.0, 500.0, 1.0, "V", "mdi:arrow-collapse-down"),
    NumberSetting(OPT_VOLTAGE_MAX_V, 0.0, 500.0, 1.0, "V", "mdi:arrow-collapse-up"),
    NumberSetting(OPT_GRID_OUTAGE_VOLTAGE_V, 0.0, 500.0, 1.0, "V", "mdi:power-plug-off"),
    NumberSetting(OPT_VOLTAGE_HYSTERESIS_V, 0.0, 500.0, 0.1, "V", "mdi:delta"),
    NumberSetting(OPT_PHASE_L1_MAX_POWER_W, 1.0, 1_000_000_000.0, 100.0, "W", "mdi:numeric-1-circle"),
    NumberSetting(OPT_PHASE_L2_MAX_POWER_W, 1.0, 1_000_000_000.0, 100.0, "W", "mdi:numeric-2-circle"),
    NumberSetting(OPT_PHASE_L3_MAX_POWER_W, 1.0, 1_000_000_000.0, 100.0, "W", "mdi:numeric-3-circle"),
    NumberSetting(OPT_TOTAL_MAX_POWER_W, 1.0, 1_000_000_000.0, 100.0, "W", "mdi:sigma"),
    NumberSetting(OPT_POWER_HYSTERESIS_W, 0.0, 1_000_000_000.0, 100.0, "W", "mdi:delta"),
)
