"""Switch platform for ocpp."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Final

from homeassistant.components.switch import (
    DOMAIN as SWITCH_DOMAIN,
    SwitchEntity,
    SwitchEntityDescription,
)
from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.helpers.restore_state import ExtraStoredData, RestoreEntity
from homeassistant.util import slugify
from ocpp.v16.enums import ChargePointStatus

from .api import CentralSystem
from .const import (
    CONF_CPID,
    CONF_CPIDS,
    CONF_NUM_CONNECTORS,
    DEFAULT_NUM_CONNECTORS,
    DATA_UPDATED,
    DOMAIN,
    ICON,
)
from .enums import HAChargerServices, HAChargerStatuses


# Switch configuration definitions
# At a minimum define switch name and on service call,
# metric and condition combination can be used to drive switch state, use default to set initial state to True
@dataclass
class OcppSwitchDescription(SwitchEntityDescription):
    """Class to describe a Switch entity."""

    on_action: str | None = None
    off_action: str | None = None
    metric_state: str | None = None
    metric_condition: list[str] | None = None
    default_state: bool = False
    per_connector: bool = False
    single_connector_status_fallback: bool = False
    # The switch acts on the connector's transaction, so it is unavailable
    # while that transaction's state is held as unresolved (see ocppv16).
    transaction_bound: bool = False


SWITCHES: Final[list[OcppSwitchDescription]] = [
    OcppSwitchDescription(
        key="charge_control",
        name="Charge Control",
        icon=ICON,
        on_action=HAChargerServices.service_charge_start.name,
        off_action=HAChargerServices.service_charge_stop.name,
        metric_state=HAChargerStatuses.status_connector,
        metric_condition=[
            ChargePointStatus.charging.value,
            ChargePointStatus.suspended_evse.value,
            ChargePointStatus.suspended_ev.value,
        ],
        per_connector=True,
        transaction_bound=True,
    ),
    OcppSwitchDescription(
        key="availability",
        name="Availability",
        icon=ICON,
        on_action=HAChargerServices.service_availability.name,
        off_action=HAChargerServices.service_availability.name,
        metric_state=HAChargerStatuses.status,  # charger-level status
        metric_condition=[ChargePointStatus.available.value],
        default_state=True,
        per_connector=False,
        single_connector_status_fallback=True,
    ),
    OcppSwitchDescription(
        key="connnector_availability",
        name="Connector Availability",
        icon=ICON,
        on_action=HAChargerServices.service_availability.name,
        off_action=HAChargerServices.service_availability.name,
        metric_state=HAChargerStatuses.status_connector,  # connector-level status
        metric_condition=[
            ChargePointStatus.available.value,
            ChargePointStatus.preparing.value,
            ChargePointStatus.charging.value,
            ChargePointStatus.suspended_evse.value,
            ChargePointStatus.suspended_ev.value,
            ChargePointStatus.finishing.value,
            ChargePointStatus.reserved.value,
            ChargePointStatus.faulted.value,  # a fault is not out of service
        ],
        default_state=True,
        per_connector=True,
    ),
]


async def async_setup_entry(hass, entry, async_add_devices):
    """Configure the switch platform."""
    central_system = hass.data[DOMAIN][entry.entry_id]
    entities: list[ChargePointSwitch] = []
    ent_reg = er.async_get(hass)

    for charger in entry.data[CONF_CPIDS]:
        cp_settings = list(charger.values())[0]
        cpid = cp_settings[CONF_CPID]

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
        flatten_single = num_connectors == 1

        if num_connectors > 1:
            for desc in SWITCHES:
                if not desc.per_connector:
                    continue
                # unique_id used when flattened: "<switch>.<domain>.<cpid>.<key>"
                uid_flat = ".".join([SWITCH_DOMAIN, DOMAIN, cpid, desc.key])
                stale_eid = ent_reg.async_get_entity_id(SWITCH_DOMAIN, DOMAIN, uid_flat)
                if stale_eid:
                    ent_reg.async_remove(stale_eid)

        for desc in SWITCHES:
            if desc.per_connector:
                # Only create Connector Availability switches for multi-connector chargers
                if desc.key == "connnector_availability" and num_connectors <= 1:
                    continue
                for conn_id in range(1, num_connectors + 1):
                    entities.append(
                        ChargePointSwitch(
                            central_system,
                            cpid,
                            desc,
                            connector_id=conn_id,
                            flatten_single=flatten_single,
                            charger_device_id=charger_device_id,
                        )
                    )
            else:
                entities.append(
                    ChargePointSwitch(
                        central_system,
                        cpid,
                        desc,
                        connector_id=None,
                        flatten_single=False,
                        charger_device_id=charger_device_id,
                    )
                )

    async_add_devices(entities, False)


@dataclass
class OcppSwitchExtraStoredData(ExtraStoredData):
    """Last state a charger status gave the switch, None if there was none."""

    is_on: bool | None

    def as_dict(self) -> dict[str, Any]:
        """Return a dict representation of the stored data."""
        return {"is_on": self.is_on}


class ChargePointSwitch(RestoreEntity, SwitchEntity):
    """Individual switch for charge point."""

    _attr_has_entity_name = False
    entity_description: OcppSwitchDescription

    def __init__(
        self,
        central_system: CentralSystem,
        cpid: str,
        description: OcppSwitchDescription,
        connector_id: int | None = None,
        flatten_single: bool = False,
        charger_device_id: str | None = None,
    ):
        """Instantiate instance of a ChargePointSwitch."""
        self.cpid = cpid
        self.central_system = central_system
        self.entity_description = description
        self.connector_id = connector_id
        self._flatten_single = flatten_single
        self._state = self.entity_description.default_state
        # Last state derived from a reported status, restored after a restart.
        self._last_reported: bool | None = None
        parts = [SWITCH_DOMAIN, DOMAIN, cpid]
        if self.connector_id and not self._flatten_single:
            parts.append(f"conn{self.connector_id}")
        parts.append(description.key)
        self._attr_unique_id = ".".join(parts)
        self._attr_name = self.entity_description.name
        if self.connector_id and not self._flatten_single:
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
        if self.connector_id is not None and not flatten_single:
            object_id = f"{self.cpid}_connector_{self.connector_id}_{self.entity_description.key}"
        else:
            object_id = f"{self.cpid}_{self.entity_description.key}"
        self.entity_id = f"{SWITCH_DOMAIN}.{slugify(object_id)}"

    @property
    def extra_state_attributes(self) -> dict | None:
        """Expose the start action target even before session limits are available."""
        if not self.entity_description.transaction_bound or not self.connector_id:
            return None
        return {
            "devid": self.cpid,
            "conn_id": self.connector_id,
            "charger_generation": self.central_system.charger_generation(self.cpid),
            "transaction_id": self.central_system.session_transaction_id(
                self.cpid, self.connector_id
            ),
        }

    @property
    def available(self) -> bool:
        """Return if switch is available."""
        target_conn = (
            self.connector_id if self.entity_description.per_connector else None
        )
        if (
            self.entity_description.transaction_bound
            and self.central_system.is_transaction_indeterminate(self.cpid, target_conn)
        ):
            return False
        return bool(self.central_system.get_available(self.cpid, target_conn))

    @property
    def should_poll(self) -> bool:
        """Don't poll - updates will be pushed."""
        return False

    @property
    def is_on(self) -> bool:
        """Return true if the switch is on."""
        """Test metric state against condition if present"""
        if self.entity_description.metric_state is not None:
            if self.entity_description.single_connector_status_fallback:
                resp = self.central_system.get_availability_status(self.cpid)
            else:
                metric_conn = (
                    self.connector_id
                    if (
                        self.entity_description.metric_state
                        == HAChargerStatuses.status_connector
                        or self.entity_description.per_connector
                    )
                    else None
                )
                resp = self.central_system.get_metric(
                    self.cpid, self.entity_description.metric_state, metric_conn
                )
            if resp is None:
                # Nothing reported since startup. A charger need not repeat an
                # unchanged status when it reconnects, so keep showing the last
                # one, as the status sensors do.
                self._state = bool(self._last_reported)
                return self._state
            if self.entity_description.metric_condition is not None:
                self._state = resp in self.entity_description.metric_condition
            else:
                self._state = bool(resp)
            self._last_reported = self._state
        return self._state

    @property
    def extra_restore_state_data(self) -> OcppSwitchExtraStoredData:
        """Store the last reported state, which outlives an offline charger."""
        return OcppSwitchExtraStoredData(self._last_reported)

    async def async_turn_on(self, **kwargs):
        """Turn the switch on."""
        target_conn = self.connector_id if self.entity_description.per_connector else 0
        self._state = await self.central_system.set_charger_state(
            self.cpid, self.entity_description.on_action, True, connector_id=target_conn
        )

    async def async_turn_off(self, **kwargs):
        """Turn the switch off."""
        target_conn = self.connector_id if self.entity_description.per_connector else 0
        if self.entity_description.off_action is None:
            resp = True
        elif self.entity_description.off_action == self.entity_description.on_action:
            resp = await self.central_system.set_charger_state(
                self.cpid,
                self.entity_description.off_action,
                False,
                connector_id=target_conn,
            )
        else:
            resp = await self.central_system.set_charger_state(
                self.cpid, self.entity_description.off_action, connector_id=target_conn
            )
        self._state = not resp

    async def async_added_to_hass(self) -> None:
        """Handle entity which will be added."""
        await super().async_added_to_hass()

        if (restored := await self.async_get_last_extra_data()) is not None:
            is_on = restored.as_dict().get("is_on")
            if isinstance(is_on, bool):
                self._last_reported = is_on

        @callback
        def update(*args):
            """Pass through real-time updates to state."""
            active_lookup = None
            if args:
                try:
                    active_lookup = set(args[0])
                except Exception:
                    active_lookup = None

            if active_lookup is None or self.entity_id in active_lookup:
                self.async_schedule_update_ha_state(True)

        # subscribe to updates
        self.async_on_remove(async_dispatcher_connect(self.hass, DATA_UPDATED, update))

        # Ensure switch publishes its current state immediately after being added
        self.async_schedule_update_ha_state(True)
