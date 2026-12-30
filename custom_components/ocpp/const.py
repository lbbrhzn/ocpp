"""Define constants for OCPP integration."""

import pathlib

from dataclasses import dataclass, field, fields
import homeassistant.components.input_number as input_number
from homeassistant.components.sensor import SensorDeviceClass
import homeassistant.const as ha
from ocpp.v16.enums import Measurand, UnitOfMeasure

CONF_AUTH_LIST = "authorization_list"
CONF_AUTH_STATUS = "authorization_status"
CONF_CHARGE_POINT_MAX_PROFILE_ABSOLUTE = "charge_point_max_profile_absolute"
CONF_CPI = "charge_point_identity"
CONF_CPID = "cpid"
CONF_CPIDS = "cpids"
CONF_CSID = "csid"
CONF_ENABLE_HA_NOTIFICATIONS = "enable_ha_notifications"
CONF_DEFAULT_AUTH_STATUS = "default_authorization_status"
CONF_HOST = ha.CONF_HOST
CONF_ID_TAG = "id_tag"
CONF_ICON = ha.CONF_ICON
CONF_IDLE_INTERVAL = "idle_interval"
CONF_MAX_CURRENT = "max_current"
CONF_METER_INTERVAL = "meter_interval"
CONF_MODE = ha.CONF_MODE
CONF_MONITORED_VARIABLES = ha.CONF_MONITORED_VARIABLES
CONF_MONITORED_VARIABLES_AUTOCONFIG = "monitored_variables_autoconfig"
CONF_NAME = ha.CONF_NAME
CONF_NUM_CONNECTORS = "num_connectors"
CONF_OCPP_VERSION = "ocpp_version"
CONF_PASSWORD = ha.CONF_PASSWORD
CONF_PORT = ha.CONF_PORT
CONF_REMOTE_ID_TAG = "remote_id_tag"
CONF_SESSION_LIMIT_DEFAULT_PROFILE = "session_limit_default_profile"
CONF_SKIP_SCHEMA_VALIDATION = "skip_schema_validation"
CONF_FORCE_SMART_CHARGING = "force_smart_charging"
CONF_RESPONSE_TIMEOUT = "response_timeout"
CONF_AUTHORIZATION_KEY = "authorization_key"
CONF_SSL = "ssl"
CONF_SSL_CERTFILE_PATH = "ssl_certfile_path"
CONF_SSL_KEYFILE_PATH = "ssl_keyfile_path"
CONF_STACK_LEVEL_BELOW_MAX = "stack_level_below_max"
CONF_STEP = input_number.CONF_STEP
CONF_SUBPROTOCOL = "subprotocol"
CONF_THREE_PHASE_SUPPLY = "three_phase_supply"
CONF_UNIT_OF_MEASUREMENT = ha.CONF_UNIT_OF_MEASUREMENT
CONF_USERNAME = ha.CONF_USERNAME
CONF_WEBSOCKET_CLOSE_TIMEOUT = "websocket_close_timeout"
CONF_WEBSOCKET_PING_TRIES = "websocket_ping_tries"
CONF_WEBSOCKET_PING_INTERVAL = "websocket_ping_interval"
CONF_WEBSOCKET_PING_TIMEOUT = "websocket_ping_timeout"
DATA_UPDATED = "ocpp_data_updated"
DEFAULT_CHARGE_POINT_MAX_PROFILE_ABSOLUTE = False
DEFAULT_CSID = "central"
DEFAULT_CPID = "charger"
DEFAULT_ENABLE_HA_NOTIFICATIONS = True
DEFAULT_HOST = "0.0.0.0"
DEFAULT_MAX_CURRENT = 32
DEFAULT_NUM_CONNECTORS = 1
DEFAULT_PORT = 9000
DEFAULT_RESPONSE_TIMEOUT = 10
DEFAULT_AUTHORIZATION_KEY = ""
DEFAULT_SKIP_SCHEMA_VALIDATION = False
DEFAULT_FORCE_SMART_CHARGING = False
DEFAULT_SESSION_LIMIT_DEFAULT_PROFILE = False
DEFAULT_SSL = False
DEFAULT_SSL_CERTFILE_PATH = pathlib.Path.cwd().joinpath("fullchain.pem")
DEFAULT_SSL_KEYFILE_PATH = pathlib.Path.cwd().joinpath("privkey.pem")
DEFAULT_STACK_LEVEL_BELOW_MAX = False
DEFAULT_SUBPROTOCOLS = ["ocpp1.6", "ocpp2.0.1", "ocpp2.1"]
DEFAULT_THREE_PHASE_SUPPLY = False
# Anchor used when the station ceiling (ChargePointMaxProfile / 1.6,
# ChargingStationMaxProfile / 2.0.1+) is sent as an absolute schedule
# (charge_point_max_profile_absolute). Any fixed past instant works, since
# the charger only needs an absolute reference to accept a non-relative
# profile.
STATION_MAX_PROFILE_ABSOLUTE_START = "2020-01-01T00:00:00Z"
OCPP_1_6 = "ocpp1.6"
OCPP_2_0 = "ocpp2"
OCPP_VERSION_AUTO = "auto"
DEFAULT_OCPP_VERSION = OCPP_VERSION_AUTO
# Selectable values for the config-flow "OCPP version" field. "auto" advertises
# every supported subprotocol (DEFAULT_SUBPROTOCOLS) and negotiates in that
# order, so a charger offering several versions gets the first entry; any other
# value restricts negotiation to that single OCPP version, so such a charger is
# held to it and cannot fall back to (and then crash on) the wrong one.
OCPP_VERSIONS = [OCPP_VERSION_AUTO, "1.6", "2.0.1", "2.1"]
DEFAULT_METER_INTERVAL = 60
DEFAULT_IDLE_INTERVAL = 900
DEFAULT_WEBSOCKET_CLOSE_TIMEOUT = 10
DEFAULT_WEBSOCKET_PING_TRIES = 2
DEFAULT_WEBSOCKET_PING_INTERVAL = 20
DEFAULT_WEBSOCKET_PING_TIMEOUT = 20
DOMAIN = "ocpp"
CONFIG = "config"
# Where the connector counts chargers reported are kept across reloads
FOUND_CONNECTORS = "found_connectors"
EVENT_AUTHORIZATION = f"{DOMAIN}_authorization"


def sensor_unique_id(cpid: str, metric: str, connector_id: int | None = None) -> str:
    """Return the canonical unique_id of the sensor backing a metric.

    The single source of truth: ChargePointMetric builds its unique_id
    from this, the stale-entity cleanup in sensor.py matches against it,
    and chargepoint.py resolves entities through it for targeted refresh
    dispatches. Hand-mirrored copies of this format drifted apart once
    already (a copy that forgot the dot replacement never matched any
    dotted metric), so changes belong here and nowhere else. And think
    hard before changing it at all: unique_ids are persisted in the
    entity registry, so a new format orphans every existing sensor.
    """
    key = str(metric).strip().lower().replace(".", "_")
    parts = [DOMAIN, cpid, key, "sensor"]
    if connector_id is not None:
        parts.insert(2, f"conn{connector_id}")
    return ".".join(parts)


def meter_signal(cpid: str, metric: str) -> str:
    """Route one measurement to its charger, including flat sensor layouts."""
    return f"{DOMAIN}_meter_{sensor_unique_id(cpid, metric)}"


ICON = "mdi:ev-station"
SLEEP_TIME = 60

# Platforms
NUMBER = "number"
SENSOR = "sensor"
SWITCH = "switch"
BUTTON = "button"

PLATFORMS = [SENSOR, SWITCH, NUMBER, BUTTON]

# First set of sensor measurements carrying a source timestamp.
TIMED_MEASURANDS = {
    Measurand.current_import.value,
    Measurand.current_offered.value,
    Measurand.voltage.value,
    Measurand.power_active_import.value,
}

# Ocpp supported measurands
MEASURANDS = [
    Measurand.current_export.value,
    Measurand.current_import.value,
    Measurand.current_offered.value,
    Measurand.energy_active_export_interval.value,
    Measurand.energy_active_export_register.value,
    Measurand.energy_active_import_interval.value,
    Measurand.energy_active_import_register.value,
    Measurand.energy_reactive_export_interval.value,
    Measurand.energy_reactive_export_register.value,
    Measurand.energy_reactive_import_interval.value,
    Measurand.energy_reactive_import_register.value,
    Measurand.frequency.value,
    Measurand.power_active_export.value,
    Measurand.power_active_import.value,
    Measurand.power_factor.value,
    Measurand.power_offered.value,
    Measurand.power_reactive_export.value,
    Measurand.power_reactive_import.value,
    Measurand.rpm.value,
    Measurand.soc.value,
    Measurand.temperature.value,
    Measurand.voltage.value,
]
DEFAULT_MEASURAND = Measurand.energy_active_import_register.value
DEFAULT_MONITORED_VARIABLES = ",".join(MEASURANDS)
DEFAULT_MONITORED_VARIABLES_AUTOCONFIG = True
DEFAULT_ENERGY_UNIT = UnitOfMeasure.wh.value
DEFAULT_POWER_UNIT = UnitOfMeasure.w.value
HA_ENERGY_UNIT = UnitOfMeasure.kwh.value
HA_POWER_UNIT = UnitOfMeasure.kw.value

# Where a HA unit does not exist use Ocpp unit
UNITS_OCCP_TO_HA = {
    UnitOfMeasure.wh: ha.UnitOfEnergy.WATT_HOUR,
    UnitOfMeasure.kwh: ha.UnitOfEnergy.KILO_WATT_HOUR,
    UnitOfMeasure.varh: UnitOfMeasure.varh,
    UnitOfMeasure.kvarh: UnitOfMeasure.kvarh,
    UnitOfMeasure.w: ha.UnitOfPower.WATT,
    UnitOfMeasure.kw: ha.UnitOfPower.KILO_WATT,
    UnitOfMeasure.va: ha.UnitOfApparentPower.VOLT_AMPERE,
    UnitOfMeasure.kva: UnitOfMeasure.kva,
    UnitOfMeasure.var: ha.UnitOfReactivePower.VOLT_AMPERE_REACTIVE,
    UnitOfMeasure.kvar: UnitOfMeasure.kvar,
    UnitOfMeasure.a: ha.UnitOfElectricCurrent.AMPERE,
    UnitOfMeasure.v: ha.UnitOfElectricPotential.VOLT,
    UnitOfMeasure.celsius: ha.UnitOfTemperature.CELSIUS,
    UnitOfMeasure.fahrenheit: ha.UnitOfTemperature.FAHRENHEIT,
    UnitOfMeasure.k: ha.UnitOfTemperature.KELVIN,
    UnitOfMeasure.percent: ha.PERCENTAGE,
}

# Where an occp unit is not reported and only one possibility assign HA unit on device class
DEFAULT_CLASS_UNITS_HA = {
    SensorDeviceClass.CURRENT: ha.UnitOfElectricCurrent.AMPERE,
    SensorDeviceClass.VOLTAGE: ha.UnitOfElectricPotential.VOLT,
    SensorDeviceClass.FREQUENCY: ha.UnitOfFrequency.HERTZ,
    SensorDeviceClass.BATTERY: ha.PERCENTAGE,
    SensorDeviceClass.POWER: ha.UnitOfPower.KILO_WATT,
    SensorDeviceClass.REACTIVE_POWER: ha.UnitOfReactivePower.VOLT_AMPERE_REACTIVE,
    SensorDeviceClass.ENERGY: ha.UnitOfEnergy.KILO_WATT_HOUR,
    SensorDeviceClass.TEMPERATURE: ha.UnitOfTemperature.CELSIUS,
}


@dataclass
class ChargerSystemSettings:
    """CentralSystem configuration passed to a ChargePoint."""

    cpid: str
    max_current: int
    idle_interval: int
    meter_interval: int
    monitored_variables: str
    monitored_variables_autoconfig: bool
    skip_schema_validation: bool
    force_smart_charging: bool
    enable_ha_notifications: bool = DEFAULT_ENABLE_HA_NOTIFICATIONS
    connection: int | None = None  # number of this connection in central server
    num_connectors: int = DEFAULT_NUM_CONNECTORS
    charge_point_max_profile_absolute: bool = DEFAULT_CHARGE_POINT_MAX_PROFILE_ABSOLUTE
    session_limit_default_profile: bool = DEFAULT_SESSION_LIMIT_DEFAULT_PROFILE
    # OCPP 1.6: send managed profiles one level below the reported
    # ChargeProfileMaxStackLevel, for chargers that read it as a count.
    stack_level_below_max: bool = DEFAULT_STACK_LEVEL_BELOW_MAX
    # Convert limits between amps and watts for three phases, whatever the
    # per-phase meter values show.
    three_phase_supply: bool = DEFAULT_THREE_PHASE_SUPPLY
    # Seconds to wait for the charger to answer a request.
    response_timeout: int = DEFAULT_RESPONSE_TIMEOUT
    # Password the charger must send with HTTP Basic authentication (OCPP
    # Security Profile 1 and 2); empty means the charger is not authenticated.
    authorization_key: str = field(default=DEFAULT_AUTHORIZATION_KEY, repr=False)


@dataclass
class CentralSystemSettings:
    """CentralSystem configuration values."""

    csid: str
    host: str
    port: str
    ssl: bool
    ssl_certfile_path: str
    ssl_keyfile_path: str
    websocket_close_timeout: int
    websocket_ping_interval: int
    websocket_ping_timeout: int
    websocket_ping_tries: int
    cpids: list = field(default_factory=list)  # holds cpid config flow settings
    subprotocols: list = field(default_factory=lambda: DEFAULT_SUBPROTOCOLS)
    # "auto" (advertise all) or a specific OCPP version to pin negotiation to.
    ocpp_version: str = DEFAULT_OCPP_VERSION

    # def __post_init__(self):
    #     i = 0
    #     for id in self.cpids:
    #        self.cpids[i] = ChargerSystemSettings(**id)
    #        i =+ 1


def settings_from_config(cls, data: dict):
    """Build a settings dataclass from a stored config, ignoring unknown keys.

    A key added by a later release is not a field here. Ignoring it lets
    this release still load an entry after a rollback, instead of failing
    every charger with an unexpected keyword argument.
    """
    known = {f.name for f in fields(cls)}
    return cls(**{key: value for key, value in data.items() if key in known})
