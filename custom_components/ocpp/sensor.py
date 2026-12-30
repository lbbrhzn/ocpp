"""Sensor platform for ocpp."""

from __future__ import annotations

from dataclasses import dataclass
import logging

import homeassistant
from homeassistant.components.sensor import (
    DOMAIN as SENSOR_DOMAIN,
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import CONF_MONITORED_VARIABLES, UnitOfTime
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import DeviceInfo, EntityCategory
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import slugify

from .api import CentralSystem
from .chargepoint import OcppVersion
from .const import (
    TIMED_MEASURANDS,
    meter_signal,
    CONF_CPID,
    CONF_CPIDS,
    CONF_NUM_CONNECTORS,
    DATA_UPDATED,
    DEFAULT_CLASS_UNITS_HA,
    DEFAULT_NUM_CONNECTORS,
    DOMAIN,
    ICON,
    Measurand,
    sensor_unique_id,
)
from .enums import HAChargerDetails, HAChargerSession, HAChargerStatuses

_LOGGER: logging.Logger = logging.getLogger(__package__)


@dataclass
class OcppSensorDescription(SensorEntityDescription):
    """Class to describe a Sensor entity."""

    metric: str | None = None


async def async_setup_entry(hass, entry, async_add_devices):
    """Configure the sensor platform."""
    central_system = hass.data[DOMAIN][entry.entry_id]
    entities: list[ChargePointMetric] = []
    ent_reg = er.async_get(hass)

    # setup all chargers added to config
    for charger in entry.data[CONF_CPIDS]:
        cp_id_settings = list(charger.values())[0]
        cpid = cp_id_settings[CONF_CPID]

        charger_device_id = dr.async_get_device_id_by_identifier(
            hass, (DOMAIN, cpid), config_entry_id=entry.entry_id
        )

        num_connectors = 1
        for item in entry.data.get(CONF_CPIDS, []):
            for _, cfg in item.items():
                if cfg.get(CONF_CPID) == cpid:
                    num_connectors = int(
                        cfg.get(CONF_NUM_CONNECTORS, DEFAULT_NUM_CONNECTORS)
                    )
                    break
            else:
                continue
            break
        # A count the charger reported, kept outside the entry by its OCPP id
        # (#2268)
        num_connectors = int(
            central_system.found_connectors.get(list(charger)[0], num_connectors)
        )

        configured = [
            m.strip()
            for m in str(cp_id_settings.get(CONF_MONITORED_VARIABLES, "")).split(",")
            if m and m.strip()
        ]
        default_measurands: list[str] = []
        measurands = sorted(configured or default_measurands)

        CHARGER_ONLY = [
            HAChargerStatuses.status,
            HAChargerStatuses.error_code,
            HAChargerStatuses.firmware_status,
            HAChargerStatuses.heartbeat,
            HAChargerStatuses.id_tag,
            HAChargerStatuses.latency_ping,
            HAChargerStatuses.latency_pong,
            HAChargerStatuses.reconnects,
            HAChargerDetails.identifier,
            HAChargerDetails.vendor,
            HAChargerDetails.model,
            HAChargerDetails.serial,
            HAChargerDetails.firmware_version,
            HAChargerDetails.features,
            HAChargerDetails.connectors,
            HAChargerDetails.config_response,
            HAChargerDetails.data_response,
            HAChargerDetails.data_transfer,
        ]

        CONNECTOR_ONLY = measurands + [
            HAChargerStatuses.status_connector,
            HAChargerStatuses.error_code_connector,
            HAChargerStatuses.stop_reason,
            HAChargerSession.transaction_id,
            HAChargerSession.session_time,
            HAChargerSession.session_energy,
            HAChargerSession.meter_start,
        ]

        def _mk_desc(metric: str, *, cat_diag: bool = False) -> OcppSensorDescription:
            ms = str(metric).strip()
            return OcppSensorDescription(
                key=ms.lower().replace(".", "_"),
                name=ms.replace(".", " "),
                metric=ms,
                entity_category=EntityCategory.DIAGNOSTIC if cat_diag else None,
            )

        def _uid(cpid: str, key: str, connector_id: int | None) -> str:
            """Mirror ChargePointMetric unique_id construction.

            Delegates to the canonical helper. The previous local copy
            lowercased without replacing dots, so the stale-entity cleanup
            below never matched any dotted metric (Status.Connector and
            friends) - single-sourcing the format is what fixes that.
            """
            return sensor_unique_id(cpid, key, connector_id)

        if num_connectors > 1:
            for metric in CONNECTOR_ONLY:
                uid = _uid(cpid, metric, connector_id=None)
                stale_eid = ent_reg.async_get_entity_id(SENSOR_DOMAIN, DOMAIN, uid)
                if stale_eid:
                    # Remove the old entity so it doesn't linger as
                    # 'unavailable': with more than one connector these
                    # metrics exist per-connector only, so the flat variant
                    # is a genuine orphan. Removal destroys any rename or
                    # customisation with it, so say what happened - for
                    # dotted metrics this lookup never matched before the
                    # unique_id format was single-sourced, meaning upgrades
                    # can hit this for the first time long after setup.
                    _LOGGER.info(
                        "Removing stale charger-level entity %s; "
                        "%s is per-connector on this charger",
                        stale_eid,
                        metric,
                    )
                    ent_reg.async_remove(stale_eid)

        # Root/charger-entities
        for metric in CHARGER_ONLY:
            entities.append(
                ChargePointMetric(
                    hass,
                    central_system,
                    cpid,
                    _mk_desc(metric, cat_diag=True),
                    connector_id=None,
                    charger_device_id=charger_device_id,
                )
            )

        if num_connectors > 1:
            for conn_id in range(1, num_connectors + 1):
                for metric in CONNECTOR_ONLY:
                    entities.append(
                        ChargePointMetric(
                            hass,
                            central_system,
                            cpid,
                            _mk_desc(
                                metric,
                                cat_diag=metric
                                in [
                                    HAChargerStatuses.status_connector,
                                    HAChargerStatuses.error_code_connector,
                                ],
                            ),
                            connector_id=conn_id,
                            charger_device_id=charger_device_id,
                        )
                    )
        else:
            for metric in CONNECTOR_ONLY:
                entities.append(
                    ChargePointMetric(
                        hass,
                        central_system,
                        cpid,
                        _mk_desc(
                            metric,
                            cat_diag=metric
                            in [
                                HAChargerStatuses.status_connector,
                                HAChargerStatuses.error_code_connector,
                            ],
                        ),
                        connector_id=None,
                        charger_device_id=charger_device_id,
                    )
                )

    async_add_devices(entities, False)


class ChargePointMetric(RestoreSensor, SensorEntity):
    """Individual sensor for charge point metrics."""

    _attr_has_entity_name = False
    entity_description: OcppSensorDescription

    def __init__(
        self,
        hass: HomeAssistant,
        central_system: CentralSystem,
        cpid: str,
        description: OcppSensorDescription,
        connector_id: int | None = None,
        charger_device_id: str | None = None,
    ):
        """Instantiate instance of a ChargePointMetrics."""
        self.central_system = central_system
        self.cpid = cpid
        self.entity_description = description
        self.metric = self.entity_description.metric
        self.connector_id = connector_id
        self._hass = hass
        self._extra_attr = {}
        self._last_reset = homeassistant.util.dt.utc_from_timestamp(0)
        self._attr_unique_id = sensor_unique_id(
            self.cpid, self.entity_description.metric, self.connector_id
        )
        self._attr_name = self.entity_description.name
        if self.connector_id is not None:
            device_info: DeviceInfo = {
                "identifiers": {(DOMAIN, f"{cpid}-conn{self.connector_id}")},
                "name": f"{cpid} Connector {self.connector_id}",
            }
            if charger_device_id is not None:
                device_info["via_device_id"] = charger_device_id
            else:
                device_info["via_device"] = (DOMAIN, cpid)
            self._attr_device_info = DeviceInfo(**device_info)
        else:
            self._attr_device_info = DeviceInfo(
                identifiers={(DOMAIN, cpid)},
                name=cpid,
            )

        if self.connector_id is not None:
            object_id = f"{self.cpid}_connector_{self.connector_id}_{self.entity_description.key}"
        else:
            object_id = f"{self.cpid}_{self.entity_description.key}"
        self.entity_id = f"{SENSOR_DOMAIN}.{slugify(object_id)}"
        self._attr_icon = ICON
        self._attr_native_unit_of_measurement = None

    @property
    def available(self) -> bool:
        """Return if sensor is available."""
        return self.central_system.get_available(self.cpid, self.connector_id)

    @property
    def should_poll(self) -> bool:
        """Return True if entity has to be polled for state.

        False if entity pushes its state to HA.
        """
        return False

    @property
    def extra_state_attributes(self):
        """Return the state attributes."""
        return self.central_system.get_extra_attr(
            self.cpid, self.metric, self.connector_id
        )

    @property
    def state_class(self):
        """Return the state class of the sensor."""
        state_class = None
        if self.device_class is SensorDeviceClass.ENERGY:
            state_class = SensorStateClass.TOTAL_INCREASING
        elif self.device_class in [
            SensorDeviceClass.CURRENT,
            SensorDeviceClass.VOLTAGE,
            SensorDeviceClass.POWER,
            SensorDeviceClass.REACTIVE_POWER,
            SensorDeviceClass.TEMPERATURE,
            SensorDeviceClass.BATTERY,
            SensorDeviceClass.FREQUENCY,
        ] or self.metric in [
            HAChargerStatuses.latency_ping,
            HAChargerStatuses.latency_pong,
            HAChargerSession.session_time,
        ]:
            state_class = SensorStateClass.MEASUREMENT

        return state_class

    @property
    def device_class(self):
        """Return the device class of the sensor."""
        device_class = None
        if self.metric.lower().startswith("current."):
            device_class = SensorDeviceClass.CURRENT
        elif self.metric.lower().startswith("voltage"):
            device_class = SensorDeviceClass.VOLTAGE
        elif self.metric.lower().startswith("energy.r"):
            device_class = None
        elif self.metric.lower().startswith("energy"):
            device_class = SensorDeviceClass.ENERGY
        elif self.metric in [
            Measurand.frequency,
            Measurand.rpm,
        ] or self.metric.lower().startswith("frequency"):
            device_class = SensorDeviceClass.FREQUENCY
        elif self.metric.lower().startswith(("power.a", "power.o")):
            device_class = SensorDeviceClass.POWER
        elif self.metric.lower().startswith("power.r"):
            device_class = SensorDeviceClass.REACTIVE_POWER
        elif self.metric.lower().startswith("temperature"):
            device_class = SensorDeviceClass.TEMPERATURE
        elif self.metric.lower().startswith("timestamp") or self.metric in [
            HAChargerDetails.config_response,
            HAChargerDetails.data_response,
            HAChargerStatuses.heartbeat,
        ]:
            device_class = SensorDeviceClass.TIMESTAMP
        elif self.metric.lower().startswith("soc"):
            device_class = SensorDeviceClass.BATTERY
        return device_class

    @property
    def native_value(self):
        """Return the state of the sensor, rounding if a number."""
        value = self.central_system.get_metric(
            self.cpid, self.metric, self.connector_id
        )

        # Special case for features - show profiles as labels from IntFlag
        if self.metric == HAChargerDetails.features and value is not None:
            if hasattr(value, "labels"):
                self._attr_native_value = value.labels()
            else:
                self._attr_native_value = str(value)

            return self._attr_native_value

        if value is not None:
            self._attr_native_value = value
        return self._attr_native_value

    @property
    def native_unit_of_measurement(self):
        """Return the native unit of measurement."""
        # Session duration is calculated in minutes by both protocol handlers.
        # Keep its unit even before connection or when restoring offline state.
        if self.metric == HAChargerSession.session_time:
            return UnitOfTime.MINUTES

        value = self.central_system.get_ha_unit(
            self.cpid, self.metric, self.connector_id
        )
        if value is not None:
            self._attr_native_unit_of_measurement = value
        else:
            self._attr_native_unit_of_measurement = DEFAULT_CLASS_UNITS_HA.get(
                self.device_class
            )
        return self._attr_native_unit_of_measurement

    async def async_added_to_hass(self) -> None:
        """Handle entity which will be added."""
        await super().async_added_to_hass()

        if restored := await self.async_get_last_sensor_data():
            self._attr_native_value = restored.native_value
            self._attr_native_unit_of_measurement = restored.native_unit_of_measurement

        def current_charger():
            central = self.central_system
            return central.charge_points.get(central.cpids.get(self.cpid, self.cpid))

        def report():
            return (
                self.available,
                self.native_value,
                self.native_unit_of_measurement,
                dict(self.extra_state_attributes or {}),
            )

        coordinator = None
        if self.metric in TIMED_MEASURANDS:
            coordinator = DataUpdateCoordinator(
                self.hass,
                _LOGGER,
                name=self.unique_id,
                config_entry=self.central_system.entry,
            )
            coordinator.async_set_updated_data(report())

            @callback
            def publish():
                self.async_schedule_update_ha_state(False)

            @callback
            def refresh():
                current = report()
                if current != coordinator.data:
                    coordinator.async_set_updated_data(current)

            @callback
            def on_meter(source, connector):
                if self.connector_id is not None and connector != self.connector_id:
                    return
                if current_charger() is not source:
                    return
                refresh()

            self.async_on_remove(coordinator.async_add_listener(publish))
            self.async_on_remove(
                async_dispatcher_connect(
                    self.hass, meter_signal(self.cpid, self.metric), on_meter
                )
            )

        @callback
        def _maybe_update(*args):
            active_lookup = None
            if args:
                try:
                    active_lookup = set(args[0])
                except Exception:
                    active_lookup = None

            if active_lookup is None or self.entity_id in active_lookup:
                if coordinator is not None:
                    # Entities can outlive a protocol change on reconnect.
                    cp = current_charger()
                    if cp is not None and cp._ocpp_version == OcppVersion.V16:
                        # Availability and resets still use the general dispatcher.
                        refresh()
                        return
                    coordinator.data = None
                self.async_schedule_update_ha_state(True)

        self.async_on_remove(
            async_dispatcher_connect(self.hass, DATA_UPDATED, _maybe_update)
        )

        self.async_schedule_update_ha_state(True)
