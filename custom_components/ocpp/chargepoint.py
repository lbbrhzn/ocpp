"""Common classes for charge points of all OCPP versions."""

import asyncio
from collections import defaultdict
from collections.abc import Mapping, MutableMapping
from contextlib import suppress
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass
from enum import Enum, StrEnum
import json
import logging
from math import sqrt
import secrets
import string
import time

from homeassistant.components.persistent_notification import DOMAIN as PN_DOMAIN
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.const import (
    ATTR_UNIT_OF_MEASUREMENT,
    STATE_OK,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.const import UnitOfTime
from homeassistant.components.sensor import DOMAIN as SENSOR_DOMAIN
from homeassistant.helpers import device_registry, entity_registry
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.util import slugify
from homeassistant.util.unit_conversion import EnergyConverter
from websockets.asyncio.server import ServerConnection
from websockets.exceptions import WebSocketException
from websockets.protocol import State

from ocpp.charge_point import ChargePoint as cp
from ocpp.v16 import call as callv16
from ocpp.v16 import call_result as call_resultv16
from ocpp.v16.enums import (
    AuthorizationStatus,
    ChargingProfileStatus,
    ChargingRateUnitType,
    Measurand,
    Phase,
    ReadingContext,
)
from ocpp.v201 import call as callv201
from ocpp.v201 import call_result as call_resultv201
from ocpp.messages import CallError
from ocpp.exceptions import NotImplementedError

from .enums import (
    HAChargerDetails as cdet,
    HAChargerSession as csess,
    HAChargerStatuses as cstat,
    OcppMisc as om,
    Profiles as prof,
)

from .const import (
    TIMED_MEASURANDS,
    CentralSystemSettings,
    ChargerSystemSettings,
    CONF_AUTH_LIST,
    CONF_AUTH_STATUS,
    CONF_DEFAULT_AUTH_STATUS,
    CONF_ID_TAG,
    CONF_REMOTE_ID_TAG,
    CONF_MONITORED_VARIABLES,
    CONF_MONITORED_VARIABLES_AUTOCONFIG,
    CONF_NUM_CONNECTORS,
    CONF_CPIDS,
    CONFIG,
    DATA_UPDATED,
    DEFAULT_ENERGY_UNIT,
    DEFAULT_MAX_CURRENT,
    DEFAULT_NUM_CONNECTORS,
    DEFAULT_POWER_UNIT,
    DEFAULT_MEASURAND,
    DOMAIN,
    MEASURANDS,
    EVENT_AUTHORIZATION,
    HA_ENERGY_UNIT,
    HA_POWER_UNIT,
    UNITS_OCCP_TO_HA,
    sensor_unique_id,
)

TIME_MINUTES = UnitOfTime.MINUTES
_LOGGER: logging.Logger = logging.getLogger(__package__)

# Seconds before monitor_connection starts post_connect for chargers that
# never send a boot notification. Module-level so tests can shrink it
# without monkeypatching asyncio.sleep globally.
MONITOR_BACKSTOP_DELAY = 10
# Seconds a command may wait after a reconnect for the boot reply (#2319).
# Counted from the reconnect, so a charger that only reconnected, or boots
# late, delays commands by at most this long.
BOOT_REPLY_WAIT = 10
# The message id of the BootNotification the receive task is answering.
_BOOT_REPLY_ID: ContextVar[str | None] = ContextVar("_boot_reply_id", default=None)
_DEFAULT_LINE_VOLTAGE = 230.0
_DEFAULT_PHASES = 1
_PHASE_KEY_GROUPS = (
    frozenset({Phase.l1.value, Phase.l2.value, Phase.l3.value}),
    frozenset({Phase.l1_n.value, Phase.l2_n.value, Phase.l3_n.value}),
    frozenset({Phase.l1_l2.value, Phase.l2_l3.value, Phase.l3_l1.value}),
)


# Allow 10 Wh quantization in EAIR samples versus meterStart reported in Wh.
SESSION_ENERGY_DETECT_TOLERANCE = 0.01  # kWh

SESSION_PROFILE_BASE_ID = 3000


def _measurand_list(csv: str) -> list[str]:
    """Return the measurands in a comma-separated list, as sensor setup reads it."""
    return list(dict.fromkeys(m.strip() for m in str(csv).split(",") if m.strip()))


def check_limit_unit(
    unit: str, limit_amps: float | None, limit_watts: float | None
) -> None:
    """Reject implicit conversions for explicitly requested charging limits."""
    if limit_watts is not None and unit != ChargingRateUnitType.watts.value:
        raise HomeAssistantError(
            "This charger does not report support for limits in watts; "
            "use limit_amps instead"
        )
    if limit_amps is not None and unit != ChargingRateUnitType.amps.value:
        raise HomeAssistantError(
            "This charger does not report support for limits in amps; "
            "use limit_watts instead"
        )


def session_profile_id(connector_id: int) -> int:
    """Return the profile id a connector's session limit uses on both protocols."""
    return SESSION_PROFILE_BASE_ID + int(connector_id)


SESSION_DEFAULT_PROFILE_BASE_ID = 2000


def session_default_profile_id(connector_id: int) -> int:
    """Return the profile id a connector's default session limit uses on both protocols."""
    return SESSION_DEFAULT_PROFILE_BASE_ID + int(connector_id)


class Metric:
    """Metric class."""

    def __init__(self, value, unit):
        """Initialize a Metric."""
        self._value = value
        self._unit = unit
        self._extra_attr = {}

    @property
    def value(self):
        """Get the value of the metric."""
        return self._value

    @value.setter
    def value(self, value):
        """Set the value of the metric."""
        self._value = value
        # Never let a synthetic zero or undated replacement inherit a timestamp.
        if self._extra_attr:
            self._extra_attr.pop("measured_at", None)

    @property
    def unit(self):
        """Get the unit of the metric."""
        return self._unit

    @unit.setter
    def unit(self, unit: str):
        """Set the unit of the metric."""
        self._unit = unit

    @property
    def ha_unit(self):
        """Get the home assistant unit of the metric."""
        return UNITS_OCCP_TO_HA.get(self._unit, self._unit)

    @property
    def extra_attr(self):
        """Get the extra attributes of the metric."""
        return self._extra_attr

    @extra_attr.setter
    def extra_attr(self, extra_attr: dict):
        """Set the unit of the metric."""
        self._extra_attr = extra_attr


class _ConnectorAwareMetrics(MutableMapping):
    """Backwards compatible mapping for metrics.

    - m["Power.Active.Import"]         -> Metric for connector 0 (flat access)
    - m[(2, "Power.Active.Import")]    -> Metric for connector 2 (per connector)
    - m[2]                             -> dict[str -> Metric] for connector 2

    Iteration, len, keys(), values(), items() operate on connector 0 (flat view).
    """

    def __init__(self):
        self._by_conn = defaultdict(lambda: defaultdict(lambda: Metric(None, None)))

    def __getitem__(self, key):
        if isinstance(key, tuple) and len(key) == 2 and isinstance(key[0], int):
            conn, meas = key
            return self._by_conn[conn][meas]
        if isinstance(key, int):
            return self._by_conn[key]
        return self._by_conn[0][key]

    def __setitem__(self, key, value):
        if isinstance(key, tuple) and len(key) == 2 and isinstance(key[0], int):
            conn, meas = key
            if not isinstance(value, Metric):
                raise TypeError("Metric assignment must be a Metric instance.")
            self._by_conn[conn][meas] = value
            return
        if isinstance(key, int):
            if not isinstance(value, dict):
                raise TypeError("Connector mapping must be dict[str, Metric].")
            self._by_conn[key] = value
            return
        if not isinstance(value, Metric):
            raise TypeError("Metric assignment must be a Metric instance.")
        self._by_conn[0][key] = value

    def __delitem__(self, key):
        if isinstance(key, tuple) and len(key) == 2 and isinstance(key[0], int):
            conn, meas = key
            del self._by_conn[conn][meas]
            return
        if isinstance(key, int):
            del self._by_conn[key]
            return
        del self._by_conn[0][key]

    def __iter__(self):
        return iter(self._by_conn[0])

    def __len__(self):
        return len(self._by_conn[0])

    def get(self, key, default=None):
        if key in self:
            return self[key]
        return default

    def keys(self):
        return self._by_conn[0].keys()

    def values(self):
        return self._by_conn[0].values()

    def items(self):
        return self._by_conn[0].items()

    def clear(self):
        self._by_conn.clear()

    def __contains__(self, key):
        if isinstance(key, tuple) and len(key) == 2 and isinstance(key[0], int):
            conn, meas = key
            return meas in self._by_conn.get(conn, {})
        if isinstance(key, int):
            return key in self._by_conn
        return key in self._by_conn[0]


class OcppVersion(StrEnum):
    """OCPP version choice."""

    V16 = "1.6"
    V201 = "2.0.1"
    V21 = "2.1"


class SetVariableResult(Enum):
    """A response to successful SetVariable call."""

    accepted = 0
    reboot_required = 1


@dataclass
class MeasurandValue:
    """Version-independent representation of a measurand."""

    measurand: str
    value: float
    phase: str | None
    unit: str | None
    context: str | None
    location: str | None
    measured_at: str | None = None


class _DeferSchedule(Exception):
    """Release the call lock before waiting for a pending control command."""


@dataclass
class _BootWait:
    """A replacement connection that has not yet sent its boot reply."""

    connection: object
    token: object
    deadline: float
    ready: asyncio.Event
    # The session on this connection has ended, also after the boot reply.
    ended: bool = False


class ChargePoint(cp):
    """Server side representation of a charger."""

    def __init__(
        self,
        id,  # is charger cp_id not HA cpid
        connection,
        version: OcppVersion,
        hass: HomeAssistant,
        entry: ConfigEntry,
        central: CentralSystemSettings,
        charger: ChargerSystemSettings,
    ):
        """Instantiate a ChargePoint."""

        super().__init__(id, connection, charger.response_timeout)
        if version == OcppVersion.V16:
            self._call = callv16
            self._call_result = call_resultv16
            self._ocpp_version = "1.6"
        elif version == OcppVersion.V201:
            self._call = callv201
            self._call_result = call_resultv201
            self._ocpp_version = "2.0.1"
        elif version == OcppVersion.V21:
            self._call = callv201
            self._call_result = call_resultv201
            self._ocpp_version = "2.1"

        for action in self.route_map:
            self.route_map[action]["_skip_schema_validation"] = (
                charger.skip_schema_validation
            )

        self.hass = hass
        self.entry = entry
        self.cs_settings = central
        self.settings = charger
        self.status = "init"
        # Indicates if the charger requires a reboot to apply new
        # configuration.
        self._requires_reboot = False
        # Stack levels at which the charger has accepted a profile since
        # Home Assistant started. A charger that accepted one at a level does
        # not refuse that level, so a later refusal there has another cause.
        self._accepted_stack_levels: set[int] = set()
        self.preparing = asyncio.Event()
        self.active_transaction_id: int = 0
        self.triggered_boot_notification = False
        self.received_boot_notification = False
        self.post_connect_success = False
        # The latest setup's task, with the connection that it started on
        self._setup: tuple[object, asyncio.Task | None] | None = None
        # The running setup that is followed by another one if it fails
        self._retried_setup: asyncio.Task | None = None
        # Set once every sensor requested by a targeted refresh has
        # resolved; bounds the full-update fallback to the startup window.
        self._targeted_refresh_ready = False
        self.tasks = None
        self._session = None
        self._start_pending = True
        self._pending_controls = 0
        self._controls_done = asyncio.Event()
        self._controls_done.set()
        self._schedule_connections = {}
        # The wait each held-back command was released from, until it is sent.
        self._held_commands: dict[asyncio.Task | None, _BootWait] = {}
        self._boot_wait: _BootWait | None = None
        self._reconnect_token = None
        self._retirement_tasks: set[asyncio.Task] = set()
        self._session_energy_sources: set[int] = set()

        # Connector-aware, but backwards compatible:
        self._metrics: _ConnectorAwareMetrics = _ConnectorAwareMetrics()

        # Init standard metrics for connector 0
        self._metrics[(0, cdet.identifier)].value = id
        self._metrics[(0, cstat.reconnects)].value = 0

        self._attr_supported_features = prof.NONE
        self._remote_id_tag = self.get_remote_id_tag()
        self.num_connectors: int = DEFAULT_NUM_CONNECTORS
        # Measurands seen in meter values, so each is checked once per load
        self._received_measurands: set[str] = set()
        self.session_controller = None
        # Counts BootNotifications. A rebooted charger may reuse transaction
        # ids, so anything keyed on an id alone must also carry this number.
        self.charger_generation: int = 0

    def _init_connector_slots(self, conn_id: int) -> None:
        """Ensure connector-scoped metrics exist and carry the right units."""
        _ = self._metrics[(conn_id, cstat.status_connector)]
        _ = self._metrics[(conn_id, cstat.error_code_connector)]
        _ = self._metrics[(conn_id, csess.transaction_id)]

        self._metrics[(conn_id, csess.session_time)].unit = TIME_MINUTES
        self._metrics[(conn_id, csess.session_energy)].unit = HA_ENERGY_UNIT
        self._metrics[(conn_id, csess.meter_start)].unit = HA_ENERGY_UNIT

    def get_remote_id_tag(self) -> str:
        """Get the remote id tag from configuration.yaml, or generate a random 16 char one."""
        config = self.hass.data.get(DOMAIN, {}).get(CONFIG, {})
        alphabet = string.ascii_uppercase + string.digits
        # Stay short of the 20 character IdToken limit, for non-compliant
        # chargers that read past their own tag buffer when it is filled
        # exactly: they echo a longer tag back in StopTransaction than the spec
        # allows, which the payload validator rejects, so the stop never
        # completes and charging continues.
        fallback = "".join(secrets.choice(alphabet) for _ in range(16))
        remote_id_tag = config.get(CONF_REMOTE_ID_TAG)

        if isinstance(remote_id_tag, str):
            remote_id_tag = remote_id_tag.strip()
            if 0 < len(remote_id_tag) <= 20:
                return remote_id_tag

        if remote_id_tag is not None:
            _LOGGER.warning(
                "Invalid %s configured for charge point %s; using generated fallback tag",
                CONF_REMOTE_ID_TAG,
                self.id,
            )

        return fallback

    async def get_number_of_connectors(self) -> int:
        """Return number of connectors on this charger."""
        return self.num_connectors

    async def get_heartbeat_interval(self):
        """Retrieve heartbeat interval from the charger and store it."""
        pass

    async def get_supported_measurands(self) -> str:
        """Get comma-separated list of measurands supported by the charger."""
        return ""

    async def set_standard_configuration(self):
        """Send configuration values to the charger."""
        pass

    async def get_supported_features(self) -> prof:
        """Get features supported by the charger."""
        return prof.NONE

    async def fetch_supported_features(self):
        """Get supported features."""
        self._attr_supported_features = await self.get_supported_features()
        self._metrics[(0, cdet.features)].value = self._attr_supported_features
        _LOGGER.debug(
            "Feature profiles returned: %s", self._attr_supported_features.labels()
        )

    async def post_connect(self):
        """Logic to be executed right after a charger connects."""
        try:
            _LOGGER.debug("'%s' starting post connection setup", self.id)
            # What this setup started on, so a late result can be told apart
            connection = self._connection
            self._setup = (connection, asyncio.current_task())
            self.status = STATE_OK
            await self.fetch_supported_features()
            self.num_connectors = await self.get_number_of_connectors()
            for conn in range(1, self.num_connectors + 1):
                self._init_connector_slots(conn)
            self._metrics[(0, cdet.connectors)].value = self.num_connectors
            # The count isn't saved: that would move a multi-connector
            # charger's entities to a device per connector at the next load,
            # with new entity ids, which needs its own change (#2268). It used
            # to be changed in the entry's data in place, where any save of
            # the entry would carry it. So it's kept outside the entry, as
            # soon as it's found, and the setup after a reload reads it there.
            # Only while this charger and connection are still the live ones,
            # the connection is still open, and the charger is still set up:
            # this setup isn't cancelled when they're replaced, the charger
            # drops off or its device is removed. A fallback from a read that
            # never reached the charger mustn't overwrite a count it reported,
            # and a removed charger's count mustn't come back for another one
            # added with the same OCPP id.
            central = self.hass.data.get(DOMAIN, {}).get(self.entry.entry_id)
            if (
                central is not None
                and central.charge_points.get(self.id) is self
                and self._connection is connection
                and getattr(connection, "state", None) is State.OPEN
                and self._charger_record() is not None
            ):
                central.found_connectors[self.id] = int(self.num_connectors)
            await self.get_heartbeat_interval()

            accepted_measurands: str = await self.get_supported_measurands()
            new_measurands = self._store_new_measurands(accepted_measurands)
            if new_measurands:
                await self._warn_new_measurands(new_measurands)

            await self.set_standard_configuration()

            self.post_connect_success = True
            _LOGGER.debug("'%s' post connection setup completed successfully", self.id)

            # nice to have, but not needed for integration to function
            # and can cause issues with some chargers
            try:
                await self.set_availability()
            except asyncio.CancelledError:
                raise
            except Exception as ex:
                _LOGGER.debug("post_connect: set_availability ignored error: %s", ex)

            if prof.REM in self._attr_supported_features:
                if self.received_boot_notification is False:
                    try:
                        await asyncio.wait_for(
                            self.trigger_boot_notification(), timeout=3
                        )
                    except Exception as ex:
                        _LOGGER.debug("trigger_boot_notification ignored: %s", ex)
                try:
                    await asyncio.wait_for(
                        self.trigger_status_notification(), timeout=3
                    )
                except Exception as ex:
                    _LOGGER.debug("trigger_status_notification ignored: %s", ex)

            # Ensure HA states are correct immediately after connection
            self.hass.async_create_task(self.update(self.settings.cpid))

        except asyncio.CancelledError:
            # The connection dropped mid-setup, so the task was cancelled rather
            # than failed. CancelledError is not an Exception, so it passes the
            # handler below and setup ends without a word about why.
            _LOGGER.debug("'%s' post connection setup cancelled part way", self.id)
            raise
        except Exception as e:
            _LOGGER.debug("post_connect aborted non-fatally: %s", e)

    def _charger_record(self) -> dict | None:
        """Return this charger's record in the config entry, as it is now."""
        for item in self.entry.data.get(CONF_CPIDS, []):
            if self.id in item:
                return item[self.id]
        return None

    def _store_new_measurands(self, found: str) -> list[str]:
        """Save measurands found that aren't stored yet, and return them.

        With automatic detection on, the stored list only grows (#2258).
        Values also arrive in clock-aligned data, so a measurand missing from
        what setup found can still have a live sensor, and nothing stored is
        removed. With it off, the stored selection is
        left alone. The setting is read from the record as it is now, not as
        it was when this setup started.

        Sensors are created when the integration loads, so the new ones appear
        at the next reload. The save doesn't reload the entry itself: that
        would restart the central system and reconnect every charger on it.
        """
        record = self._charger_record()
        if record is None or not found:
            return []
        if not record.get(
            CONF_MONITORED_VARIABLES_AUTOCONFIG,
            self.settings.monitored_variables_autoconfig,
        ):
            return []
        stored = _measurand_list(record.get(CONF_MONITORED_VARIABLES, ""))
        # Only names the integration knows, so the options can show them all
        new = [m for m in _measurand_list(found) if m in MEASURANDS and m not in stored]
        if not new:
            return []
        # Copy the records too. Changing them in place would change
        # entry.data as well, so async_update_entry would see no difference
        # and save nothing.
        updated = deepcopy(dict(self.entry.data))
        for item in updated.get(CONF_CPIDS, []):
            if self.id in item:
                item[self.id][CONF_MONITORED_VARIABLES] = ",".join(stored + new)
                break
        central = self.hass.data.get(DOMAIN, {}).get(self.entry.entry_id)
        if central is not None and self.entry.update_listeners:
            # Tells the update listener this save needs no reload. Without a
            # listener yet, nothing reloads anyway, and a marker left behind
            # could make it skip a later change.
            central.saved_by_setup = updated
        self.hass.config_entries.async_update_entry(self.entry, data=updated)
        return new

    def _note_received_measurands(self, names: set[str]):
        """Make sure measurands the charger sends aren't silently dropped (#2258).

        Values can arrive for a measurand with no sensor, for example in
        clock-aligned data. With automatic detection on, it's added like one
        setup found, and with it off, a warning says it isn't selected. One
        that can't be selected, like an OCPP 2.0.1-only measurand, gets a
        warning too, unless it's stored, which gives it a sensor. Each is
        checked once per load, unless saving it fails.
        """
        names = set(names) - self._received_measurands
        if not names:
            return
        self._received_measurands |= names
        record = self._charger_record()
        if record is None:
            return
        stored = _measurand_list(record.get(CONF_MONITORED_VARIABLES, ""))
        unsupported = sorted(n for n in names if n not in MEASURANDS + stored)
        if unsupported:
            _LOGGER.warning(
                "Charger '%s' sends %s, which the integration has no sensors "
                "for, so the values aren't shown",
                self.id,
                ", ".join(unsupported),
            )
        unsensored = [n for n in MEASURANDS if n in names and n not in stored]
        if not unsensored:
            return
        try:
            new = self._store_new_measurands(",".join(unsensored))
        except Exception as ex:
            # The readings with them are still processed, and they're checked
            # again with the next values
            self._received_measurands -= set(unsensored)
            _LOGGER.warning(
                "Couldn't save the measurands charger '%s' sends: %s", self.id, ex
            )
            return
        if new:
            self.hass.async_create_task(self._warn_new_measurands(new))
        else:
            _LOGGER.warning(
                "Charger '%s' sends %s, which isn't among the chosen measurands, "
                "so it has no sensor. Select it in the integration's options to "
                "add one",
                self.id,
                ", ".join(unsensored),
            )

    async def _warn_new_measurands(self, new: list[str]):
        """Say which measurands were added, and that a reload adds their sensors."""
        names = ", ".join(new)
        _LOGGER.warning(
            "Charger '%s' reports %s, which had no sensors. They are now "
            "stored, and reloading the integration adds their sensors",
            self.id,
            names,
        )
        try:
            await self.notify_ha(
                f"Charger {self.id} reports {names}, which had no sensors. "
                "Reload the OCPP integration to add them."
            )
        except Exception as ex:
            # The warning above says the same, and a notification mustn't
            # stop setup
            _LOGGER.debug("New measurand notification failed: %r", ex)

    async def trigger_boot_notification(self):
        """Trigger a boot notification."""
        pass

    async def trigger_status_notification(self):
        """Trigger status notifications for all connectors."""
        pass

    async def trigger_custom_message(
        self,
        requested_message: str = "StatusNotification",
    ):
        """Trigger message request with a custom message."""
        pass

    async def clear_profile(self, conn_id: int | None = None):
        """Clear all charging profiles.

        conn_id is accepted for protocol-agnostic callers (e.g. the HA
        clear_profile service) but is only meaningful for OCPP 1.6; OCPP 2.0.1
        clears station-wide profiles regardless of connector.
        """
        pass

    async def call(self, payload, *args, **kwargs):
        """Hold OCPP 1.6 commands after a reconnect until the boot reply."""
        if isinstance(payload, callv16.RemoteStopTransaction):
            return await self._call_now(payload, *args, **kwargs)
        wait = self._boot_wait
        if wait is not None and wait.ended and wait.connection is self._connection:
            # The session ended, but its socket may not have closed yet.
            self._check_held_command(wait)
        if not self._waiting_for_boot_reply():
            return await self._call_now(payload, *args, **kwargs)
        task = asyncio.current_task()
        self._held_commands[task] = await self._wait_for_boot_reply()
        try:
            return await self._call_now(payload, *args, **kwargs)
        finally:
            del self._held_commands[task]

    def _boot_wait_for_reconnect(
        self, connection: ServerConnection, token: object
    ) -> _BootWait | None:
        """Allow time for a late boot after a restart (#2319).

        A network reconnect alone may never produce a BootNotification.
        Start one bounded wait per connection, shared by all pending commands.
        """
        if self._ocpp_version != OcppVersion.V16:
            return None
        return _BootWait(
            connection,
            token,
            asyncio.get_running_loop().time() + BOOT_REPLY_WAIT,
            asyncio.Event(),
        )

    def _waiting_for_boot_reply(self) -> bool:
        """Return whether the current connection still waits for its boot."""
        wait = self._boot_wait
        return (
            wait is not None
            and not wait.ready.is_set()
            and wait.connection is self._connection
            and asyncio.get_running_loop().time() < wait.deadline
        )

    async def _wait_for_boot_reply(self) -> _BootWait:
        """Wait for the boot reply or the bound, on the connection of now.

        Raise if that connection was replaced, lost or stopped meanwhile: a
        command is never sent on another connection than it was made for.
        """
        wait = self._boot_wait
        with suppress(TimeoutError):
            async with asyncio.timeout_at(wait.deadline):
                await wait.ready.wait()
        self._check_held_command(wait)
        return wait

    def _check_held_command(self, wait: _BootWait) -> None:
        """Raise unless the command's session is still the live, open one."""
        if (
            wait.ended
            or self._connection is not wait.connection
            or self._reconnect_token is not wait.token
            or getattr(wait.connection, "state", None) is not State.OPEN
        ):
            raise HomeAssistantError(
                f"Connection to {self.id} changed before the command was sent"
            )

    def _release_boot_wait(self, connection, *, ended: bool = False) -> None:
        """Send the commands held for this connection, or fail them if it ended."""
        wait = self._boot_wait
        if wait is not None and wait.connection is connection:
            wait.ended = wait.ended or ended
            wait.ready.set()

    async def _call_now(self, payload, *args, **kwargs):
        """Give stops and profile changes precedence over unsent schedule reads."""
        if isinstance(
            payload,
            (
                callv16.RemoteStopTransaction,
                callv201.RequestStopTransaction,
                callv16.SetChargingProfile,
                callv201.SetChargingProfile,
            ),
        ):
            # Register before python-ocpp awaits schema validation.
            self._pending_controls += 1
            self._controls_done.clear()
            try:
                return await super().call(payload, *args, **kwargs)
            finally:
                self._pending_controls -= 1
                if not self._pending_controls:
                    self._controls_done.set()

        if not isinstance(
            payload, (callv16.GetCompositeSchedule, callv201.GetCompositeSchedule)
        ):
            return await super().call(payload, *args, **kwargs)

        task = asyncio.current_task()
        self._schedule_connections[task] = (self._connection, self._reconnect_token)
        try:
            # The HA action's original timeout covers every wait and attempt.
            while True:
                await self._controls_done.wait()
                try:
                    return await super().call(payload, *args, **kwargs)
                except _DeferSchedule:
                    continue
        finally:
            del self._schedule_connections[task]

    async def _send(self, message):
        """Recheck under python-ocpp's call lock before sending any read bytes."""
        held = self._held_commands.get(asyncio.current_task())
        if held is not None:
            self._check_held_command(held)
        if (
            message.startswith("[2,")
            and self._waiting_for_boot_reply()
            and json.loads(message)[2] != "RemoteStopTransaction"
        ):
            # Queued on an earlier connection; waiting here would block a stop.
            raise HomeAssistantError(
                f"Connection to {self.id} changed before the command was sent"
            )
        reply_to = _BOOT_REPLY_ID.get()
        if (
            reply_to is not None
            and message.startswith("[3,")
            and json.loads(message)[1] == reply_to
        ):
            # The reply to a BootNotification: held commands may follow it.
            connection = self._connection
            await self._send_checked(message)
            self._release_boot_wait(connection)
            return
        await self._send_checked(message)

    async def _send_checked(self, message):
        """Send, after the schedule read's own connection check."""
        target = self._schedule_connections.get(asyncio.current_task())
        if target is not None:
            connection, token = target
            if self._connection is not connection or self._reconnect_token is not token:
                raise HomeAssistantError(
                    "Charger connection changed during schedule read"
                )
            if self._pending_controls:
                # Waiting here would deadlock the control that needs this lock.
                raise _DeferSchedule
        await super()._send(message)

    async def get_composite_schedule(
        self, conn_id: int, duration: int, charging_rate_unit: str | None
    ) -> dict:
        """Return the effective charging schedule reported by the charger."""
        raise NotImplementedError

    async def set_station_charge_rate(
        self,
        limit_amps: int | float | None,
        limit_watts: int | float | None = None,
        conn_id: int = 0,
    ) -> bool:
        """Set the station-wide maximum current without transaction fallbacks."""
        raise NotImplementedError

    def transaction_is_unsafe(self, connector_id: int | None) -> bool:
        """Return whether the connector's transaction cannot be acted on now.

        Only 1.6 has such a state, a connector held after an unattributed
        StopTransaction, and overrides this.
        """
        return False

    def session_transaction_id(self, connector_id: int) -> str | None:
        """Return the transaction id displayed for the connector, or None."""
        value = self._metrics[(int(connector_id), csess.transaction_id)].value
        return None if value in (None, "", 0) else str(value)

    async def prepare_session_limit(
        self,
        connector_id: int,
        limit_amps: float,
        *,
        source_watts: float | None = None,
    ) -> dict:
        """Resolve the unit, value and stack level a session profile will use."""
        raise NotImplementedError

    def build_session_limit_request(
        self,
        connector_id: int,
        transaction_id: int | str,
        profile_id: int,
        prepared: dict,
    ):
        """Build the protocol's SetChargingProfile for a transaction-bound limit."""
        raise NotImplementedError

    def build_session_default_request(
        self,
        connector_id: int,
        profile_id: int,
        prepared: dict,
    ):
        """Build the protocol's SetChargingProfile for a connector default limit."""
        raise NotImplementedError

    def session_default_target_known(self, connector_id: int) -> bool:
        """Return whether the charger has said where the connector's profile goes.

        A default profile outlives the request, so it must not be sent to a
        guessed target. 1.6 addresses the connector itself; 2.0.1 overrides.
        """
        return True

    async def set_session_default_limit(
        self, connector_id: int, limit_amps: float
    ) -> bool:
        """Set a TxDefaultProfile on the connector, with or without a transaction.

        For chargers that refuse both the station ceiling and a TxProfile but
        accept a connector default, which they also apply to the running
        transaction. Returns True only for an Accepted reply; anything else
        raises a HomeAssistantError, as set_session_limit does. The profile
        stays on the charger until it is replaced; nothing is cleared.
        """
        conn = int(connector_id)
        prepared = await self.prepare_session_limit(conn, float(limit_amps))
        # Preparation waits for the charger's inventory, which is what
        # settles the target on 2.0.1, so it is checked after it.
        if not self.session_default_target_known(conn):
            raise HomeAssistantError(
                f"the charger has not reported which EVSE connector {conn} is on"
            )
        request = self.build_session_default_request(
            conn, session_default_profile_id(conn), prepared
        )
        try:
            resp = await self.call(request)
        except TimeoutError as ex:
            raise HomeAssistantError(
                f"the charger did not answer the default limit for connector {conn}"
            ) from ex
        except Exception as ex:
            raise HomeAssistantError(
                f"default limit for connector {conn} failed: {ex}"
            ) from ex
        status = getattr(resp, "status", None)
        if status == ChargingProfileStatus.accepted:
            self._note_accepted_stack_level(int(prepared["stack_level"]))
            return True
        raise HomeAssistantError(
            f"charger rejected the default limit for connector {conn} ({status})"
            + self._stack_level_hint(int(prepared["stack_level"]), status)
        )

    async def set_session_limit(
        self,
        connector_id: int,
        limit_amps: float | None = None,
        *,
        limit_watts: float | None = None,
        strict_unit: bool = False,
    ) -> bool:
        """Bind a TxProfile to the connector's displayed transaction.

        Only the existing current slider may convert amps to watts.
        Returns True only for an Accepted reply. Anything else - a rejection,
        a timeout, a transport error, no displayed transaction - raises a
        HomeAssistantError so the entity reverts to its last accepted value.
        The flow is shared; each protocol supplies prepare_session_limit and
        build_session_limit_request. Nothing is ever cleared: the charger
        discards a TxProfile when its transaction ends.
        """
        if (limit_amps is None) == (limit_watts is None):
            raise HomeAssistantError("Provide exactly one of limit_amps or limit_watts")
        conn = int(connector_id)
        transaction_id = self.session_transaction_id(conn)
        if transaction_id is None:
            raise HomeAssistantError(
                f"connector {conn} has no active transaction to limit"
            )
        if self.transaction_is_unsafe(conn):
            raise HomeAssistantError(
                f"connector {conn} is being settled after an unattributed stop"
            )
        if limit_watts is not None:
            prepared = await self.prepare_session_limit(
                conn, 0.0, source_watts=float(limit_watts)
            )
        else:
            prepared = await self.prepare_session_limit(conn, float(limit_amps))
        if strict_unit or limit_watts is not None:
            check_limit_unit(prepared["unit"], limit_amps, limit_watts)
        # Preparation waits on the charger; a stop or a new start in that
        # window would leave this request bound to a transaction that is gone.
        if self.session_transaction_id(conn) != transaction_id:
            raise HomeAssistantError(
                f"the transaction on connector {conn} changed while the session "
                "limit was being prepared"
            )
        request = self.build_session_limit_request(
            conn, transaction_id, session_profile_id(conn), prepared
        )
        try:
            resp = await self.call(request)
        except TimeoutError as ex:
            raise HomeAssistantError(
                f"the charger did not answer the session limit for connector {conn}"
            ) from ex
        except Exception as ex:
            raise HomeAssistantError(
                f"session limit for connector {conn} failed: {ex}"
            ) from ex
        status = getattr(resp, "status", None)
        # Both protocols answer with the same word, so the 1.6 enum serves both.
        if status == ChargingProfileStatus.accepted:
            self._note_accepted_stack_level(int(prepared["stack_level"]))
            return True
        raise HomeAssistantError(
            f"charger rejected the session limit for connector {conn} ({status})"
            + self._stack_level_hint(int(prepared["stack_level"]), status)
        )

    async def set_charge_rate(
        self,
        limit_amps: int | float | None = None,
        limit_watts: int | float | None = None,
        conn_id: int = 0,
        profile: dict | None = None,
    ):
        """Set a charging profile with defined limit."""
        pass

    async def set_availability(self, state: bool = True) -> bool:
        """Change availability."""
        return False

    async def start_transaction(self, connector_id: int = 1) -> bool:
        """Remote start a transaction."""
        return False

    async def stop_transaction(self, connector_id: int | None = None) -> bool:
        """Request remote stop of current transaction.

        Leaves charger in finishing state until unplugged.
        Use reset() to make the charger available again for remote start
        """
        return False

    async def reset(self, typ: str | None = None) -> bool:
        """Hard reset charger unless soft reset requested."""
        return False

    async def unlock(self, connector_id: int = 1) -> bool:
        """Unlock charger if requested."""
        return False

    async def update_firmware(self, firmware_url: str, wait_time: int = 0):
        """Update charger with new firmware if available.

        - firmware_url is the http or https url of the new firmware
        - wait_time is hours from now to wait before install
        """
        pass

    async def get_diagnostics(self, upload_url: str):
        """Upload diagnostic data to server from charger."""
        pass

    async def data_transfer(self, vendor_id: str, message_id: str = "", data: str = ""):
        """Request vendor specific data transfer from charger."""
        pass

    async def get_configuration(self, key: str = "") -> str | dict | None:
        """Get Configuration of charger for supported keys else return None."""
        return None

    async def configure(self, key: str, value: str) -> SetVariableResult | None:
        """Configure charger by setting the key to target value."""
        return None

    async def _get_specific_response(self, unique_id, timeout):
        # The ocpp library silences CallErrors by default. See
        # https://github.com/mobilityhouse/ocpp/issues/104.
        # This code 'unsilences' CallErrors by raising them as exception
        # upon receiving.
        resp = await super()._get_specific_response(unique_id, timeout)

        if isinstance(resp, CallError):
            raise resp.to_exception()

        return resp

    async def monitor_connection(self):
        """Monitor the connection, by measuring the connection latency."""
        self._metrics[(0, cstat.latency_ping)].unit = "ms"
        self._metrics[(0, cstat.latency_pong)].unit = "ms"
        connection = self._connection
        timeout_counter = 0

        # Add backstop to start post connect for non-compliant chargers
        # after 10s to allow for when a boot notification has not been received
        await asyncio.sleep(MONITOR_BACKSTOP_DELAY)
        self._complete_setup()

        while connection.state is State.OPEN:
            try:
                await asyncio.sleep(self.cs_settings.websocket_ping_interval)
                time0 = time.perf_counter()
                latency_ping = self.cs_settings.websocket_ping_timeout * 1000
                latency_pong = self.cs_settings.websocket_ping_timeout * 1000
                pong_waiter = await asyncio.wait_for(
                    connection.ping(), timeout=self.cs_settings.websocket_ping_timeout
                )
                time1 = time.perf_counter()
                latency_ping = round(time1 - time0, 3) * 1000

                await asyncio.wait_for(
                    pong_waiter, timeout=self.cs_settings.websocket_ping_timeout
                )
                timeout_counter = 0
                time2 = time.perf_counter()
                latency_pong = round(time2 - time1, 3) * 1000

                _LOGGER.debug(
                    f"Connection latency from '{self.cs_settings.csid}' to '{self.id}': "
                    f"ping={latency_ping} ms, pong={latency_pong} ms",
                )
                self._metrics[(0, cstat.latency_ping)].value = latency_ping
                self._metrics[(0, cstat.latency_pong)].value = latency_pong
                # This loop is these sensors' only publisher: nothing
                # message-driven republishes them on an idle charger.
                self._async_refresh_metric_entities(
                    [cstat.latency_ping, cstat.latency_pong],
                    fallback_to_full_update=False,
                )

            except TimeoutError as timeout_exception:
                timeout_counter += 1
                _LOGGER.debug(
                    f"Connection latency from '{self.cs_settings.csid}' to '{self.id}': "
                    f"ping={latency_ping} ms, pong={latency_pong} ms",
                )
                self._metrics[(0, cstat.latency_ping)].value = latency_ping
                self._metrics[(0, cstat.latency_pong)].value = latency_pong
                self._async_refresh_metric_entities(
                    [cstat.latency_ping, cstat.latency_pong],
                    fallback_to_full_update=False,
                )

                if timeout_counter > self.cs_settings.websocket_ping_tries:
                    _LOGGER.debug(
                        f"Connection to '{self.id}' timed out after '{self.cs_settings.websocket_ping_tries}' ping tries",
                    )
                    raise timeout_exception
                else:
                    continue
            except Exception as ex:
                _LOGGER.debug(f"monitor_connection stopping due to exception: {ex}")
                break

    async def _handle_call(self, msg):
        boot = getattr(msg, "action", None) == "BootNotification"
        answering = _BOOT_REPLY_ID.set(msg.unique_id if boot else None)
        try:
            await self._handle_call_now(msg)
        finally:
            _BOOT_REPLY_ID.reset(answering)

    async def _handle_call_now(self, msg):
        try:
            await super()._handle_call(msg)
        except NotImplementedError as e:
            response = msg.create_call_error(e).to_json()
            await self._send(response)

    async def start(self):
        """Start charge point."""
        # A subclass may await initialization (v1.6 loads transaction state)
        # before reaching here. Stop/reconnect must block that pending start.
        # Check before creating coroutines; run publishes without yielding.
        if not self._start_pending:
            return
        self._start_pending = False
        await self.run([super().start(), self.monitor_connection()])

    async def run(self, tasks):
        """Run a specified list of tasks."""
        self.tasks = [asyncio.ensure_future(task) for task in tasks]
        # Capture ownership before yielding; a retiring run must never stop a
        # replacement that has since overwritten self._connection/self.tasks.
        self._session = None
        session = self._get_session()
        try:
            await asyncio.gather(*session["tasks"])
        except TimeoutError:
            pass
        except WebSocketException as websocket_exception:
            _LOGGER.debug(f"Connection closed to '{self.id}': {websocket_exception}")
        except Exception as other_exception:
            _LOGGER.error(
                f"Unexpected exception in connection to '{self.id}': '{other_exception}'",
                exc_info=True,
            )
        finally:
            await self._stop_session(session)

    def _get_session(self):
        """Snapshot the transport and task set, including stop before start."""
        if self._session is None:
            self._session = {
                "connection": self._connection,
                "tasks": tuple(self.tasks or ()),
                "cleanup": None,
            }
        return self._session

    async def _close_session(self, session, caller):
        """Bound the aggregate close/child join; retain, never abandon, survivors."""
        connection = session["connection"]
        tasks = [task for task in session["tasks"] if task is not caller]
        retirement_timeout = getattr(self, "_retirement_timeout", 10.0)
        if session.get("superseding"):
            close_grace = (
                1.0
                if retirement_timeout is None
                else min(1.0, max(0.0, retirement_timeout / 2))
            )
        else:
            ws_close_timeout = getattr(
                getattr(self, "cs_settings", None), "websocket_close_timeout", None
            )
            if retirement_timeout is None:
                close_grace = (
                    10.0
                    if ws_close_timeout is None
                    else max(0.0, float(ws_close_timeout))
                )
            else:
                headroom = min(2.0, max(0.0, retirement_timeout / 2))
                close_grace = max(0.0, retirement_timeout - headroom)
                if ws_close_timeout is not None:
                    close_grace = min(close_grace, max(0.0, float(ws_close_timeout)))

        def abort_transport():
            """Abort an unresponsive underlying transport so close() unblocks."""
            if getattr(connection, "state", None) is State.CLOSED:
                return
            transport = getattr(connection, "transport", None)
            abort = getattr(transport, "abort", None)
            if callable(abort):
                _LOGGER.debug(
                    f"Aborting unresponsive websocket transport to '{self.id}'"
                )
                try:
                    abort()
                except Exception as ex:
                    _LOGGER.debug(
                        f"Failed to abort websocket transport to '{self.id}': {ex}"
                    )

        async def close():
            """Close this session's socket and cancel only its captured children."""
            loop = asyncio.get_running_loop()
            abort_handle = None
            try:
                state = getattr(connection, "state", None)
                if state is State.OPEN:
                    _LOGGER.debug(f"Closing websocket to '{self.id}'")
                    abort_handle = loop.call_later(close_grace, abort_transport)
                    await connection.close()
                elif state is State.CLOSING:
                    abort_transport()
            except asyncio.CancelledError:
                abort_transport()
                raise
            finally:
                if abort_handle is not None:
                    abort_handle.cancel()
                for task in tasks:
                    task.cancel()

        close_task = asyncio.create_task(close())
        retirement = session["retirement"] = (*session["tasks"], close_task)

        def observed(task):
            """Retrieve a retired task's outcome before releasing owner tracking."""
            self._retirement_tasks.discard(task)
            if not task.cancelled():
                task.exception()

        for task in retirement:
            self._retirement_tasks.add(task)
            task.add_done_callback(observed)
        # asyncio.wait does not wait for cancellation acknowledgement. Unlike
        # wait_for/gather, this deadline includes a hostile close implementation.
        _, pending = await asyncio.wait(
            [close_task, *tasks],
            timeout=retirement_timeout,
        )
        if pending:
            for task in pending:
                task.cancel()
            raise TimeoutError("OCPP session retirement timed out; replacement blocked")
        close_task.result()

    async def _stop_session(self, session):
        """Share teardown and finish it even if a waiter is repeatedly cancelled."""
        # Held commands for this connection fail now instead of at the bound.
        self._release_boot_wait(session.get("connection"), ended=True)
        if session is self._session:
            self.status = STATE_UNAVAILABLE
            # Entities don't poll, so they only learn this from an update.
            self.hass.async_create_task(self.update(self.settings.cpid))
        if session["cleanup"] is None:
            session["cleanup"] = asyncio.create_task(
                self._close_session(session, asyncio.current_task())
            )
            session["cleanup"].add_done_callback(
                lambda task: None if task.cancelled() else task.exception()
            )
        elif asyncio.current_task() in session["tasks"]:
            # An owned child's finally may call stop while the shared cleanup
            # is gathering that child. Let it finish instead of forming a cycle;
            # the external stopper / run finalizer still awaits full teardown.
            return
        cleanup = session["cleanup"]
        cancelled = False
        while not cleanup.done():
            try:
                # wait() leaves cleanup running when this waiter is cancelled.
                # Unlike shield(), it doesn't install Python 3.14's late-error
                # logger on cancellation; cleanup.result() below owns errors.
                await asyncio.wait({cleanup})
            except asyncio.CancelledError:
                cancelled = True
        # Observe errors even when cancellation raced completion. Teardown
        # errors take precedence; otherwise preserve the waiter's cancellation.
        cleanup.result()
        if cancelled:
            raise asyncio.CancelledError

    async def stop(self):
        """Stop the session and invalidate pending initial start and reconnects."""
        self._start_pending = False
        self._reconnect_token = None
        await self._stop_session(self._get_session())

    async def reconnect(self, connection: ServerConnection):
        """Retire the previous session before publishing the newest replacement."""
        _LOGGER.debug(f"Reconnect websocket to {self.id}")
        self._start_pending = False
        token = self._reconnect_token = object()
        candidate = {"connection": connection, "tasks": (), "cleanup": None}
        installed = False
        try:
            session = self._get_session()
            cleanup = session["cleanup"]
            if (
                cleanup is not None
                and cleanup.done()
                and any(
                    not task.done()
                    for task in session.get("retirement", session["tasks"])
                )
            ):
                self.status = STATE_UNAVAILABLE
                raise TimeoutError(
                    "OCPP retirement survivors still active; replacement blocked"
                )
            if (
                cleanup is not None
                and cleanup.done()
                and (cleanup.cancelled() or cleanup.exception() is not None)
            ):
                # A failed close must reject this attempt, not poison every
                # future reconnect. Keep old waiters' teardown outcome intact.
                self._session = None
                session = self._get_session()
            session["superseding"] = True
            await self._stop_session(session)
            if any(
                not task.done() for task in session.get("retirement", session["tasks"])
            ):
                raise TimeoutError(
                    "OCPP retirement survivors still active; replacement blocked"
                )
            # No await between checking admission, installing, and run capturing
            # its task set. An overlapping reconnect supersedes this candidate;
            # an explicit stop invalidates every request already in progress.
            if self._reconnect_token is not token:
                return
            self._reset_protocol_generation_state()
            self.status = STATE_OK
            # Before the update below: an automation reacting to it can send a
            # command at once, which must wait on the new connection.
            self._connection = connection
            self._boot_wait = self._boot_wait_for_reconnect(connection, token)
            # A reconnecting charger may stay silent for a long time.
            self.hass.async_create_task(self.update(self.settings.cpid))
            self._metrics[(0, cstat.reconnects)].value += 1
            installed = True
            # post connect remains handled by boot notification / monitor backstop
            await self.run([super().start(), self.monitor_connection()])
        finally:
            if not installed:
                await self._stop_session(candidate)

    def _reset_protocol_generation_state(self) -> None:
        """Demote protocol state that cannot remain live across a reconnect.

        A reconnect is a transport boundary, not a charger-generation boundary.
        Protocol ordering guards therefore survive it and are reset only by a
        subsequent BootNotification.
        """

    def _report_transaction_start(
        self, connector_id: int, transaction_id: int | str, target=None
    ) -> None:
        """Tell the optional session hook that a transaction started online.

        The hook is not part of protocol handling: a failure inside it is
        logged and must not turn the charger's request into an error reply
        or skip the state changes that follow.
        """
        if self.session_controller is None:
            return
        try:
            self.session_controller.on_transaction_start(
                connector_id, transaction_id, target
            )
        except Exception:
            _LOGGER.exception(
                "%s: session hook failed on transaction %s start at connector %s",
                self.id,
                transaction_id,
                connector_id,
            )

    def _report_transaction_end(
        self, connector_id: int, transaction_id: int | str
    ) -> None:
        """Tell the optional session hook that a transaction ended."""
        if self.session_controller is None:
            return
        try:
            self.session_controller.on_transaction_end(connector_id, transaction_id)
        except Exception:
            _LOGGER.exception(
                "%s: session hook failed on transaction %s end at connector %s",
                self.id,
                transaction_id,
                connector_id,
            )

    async def async_update_device_info(
        self, serial: str, vendor: str, model: str, firmware_version: str
    ):
        """Update device info asynchronously."""

        self._metrics[(0, cdet.model)].value = model
        self._metrics[(0, cdet.vendor)].value = vendor
        self._metrics[(0, cdet.firmware_version)].value = firmware_version
        self._metrics[(0, cdet.serial)].value = serial

        identifiers = {(DOMAIN, self.id), (DOMAIN, self.settings.cpid)}

        registry = device_registry.async_get(self.hass)
        registry.async_get_or_create(
            config_entry_id=self.entry.entry_id,
            identifiers=identifiers,
            manufacturer=vendor,
            model=model,
            sw_version=firmware_version,
        )

    def _register_boot_notification(self):
        self.charger_generation += 1
        # A reboot may leave connector status unchanged. Push the new
        # generation to non-polling entities even on an existing connection.
        self.hass.async_create_task(self.update(self.settings.cpid))
        if self.triggered_boot_notification is False:
            self._report_reboot()

    def _report_reboot(self):
        """Tell the user about a reboot, and complete the setup if needed."""
        self.hass.async_create_task(self.notify_ha(f"Charger {self.id} rebooted"))
        if not self.post_connect_success:
            self.hass.async_create_task(self.post_connect())

    def _complete_setup(self):
        """Run an incomplete setup again, after the one that is running, if any."""
        if self.post_connect_success:
            return
        if self._setup is not None:
            connection, task = self._setup
            if connection is self._connection and task and not task.done():
                if self._retried_setup is not task:
                    self._retried_setup = task
                    task.add_done_callback(self._setup_ended)
                return
        self.hass.async_create_task(self.post_connect())

    def _setup_ended(self, task: asyncio.Task):
        """Try again if the setup failed and its connection is still the live one."""
        if (
            not task.cancelled()
            and self._setup == (self._connection, task)
            and self._connection.state is State.OPEN
        ):
            self._complete_setup()

    def _async_refresh_metric_entities(
        self, metrics: list[str], *, fallback_to_full_update: bool = True
    ) -> None:
        """Refresh only the sensors backing the given charger-level metrics.

        High-rate writers - heartbeats arriving at whatever rate the
        charger chooses, the latency ping loop every ping interval - must
        not pay for the full update(), which walks the device registry and
        force-refreshes every entity of this charger for a change to one
        or two values. Each sensor is resolved through the entity registry
        by its canonical unique_id - rename-proof, since the dispatcher
        filter matches on current entity_id - and only those entities are
        dispatched.

        A sensor can be unregistered when the first write beats the
        platforms to it. Event-driven callers fall back to the full update
        so the write is not lost; periodic callers pass
        fallback_to_full_update=False and simply dispatch whatever did
        resolve - the next tick republishes anyway, and falling back at
        ping rate would run the full registry walk more often than the
        behaviour this replaces.

        The fallback is bounded to that startup window: once every
        requested sensor has resolved, a later miss means the entity was
        removed from the registry, and there is nothing to refresh for a
        deleted entity - falling back there would silently reinstate the
        full walk at the writer's rate, forever.
        """
        er = entity_registry.async_get(self.hass)
        entity_ids: set[str] = set()
        missing = False
        for metric in metrics:
            uid = sensor_unique_id(self.settings.cpid, metric)
            entity_id = er.async_get_entity_id(SENSOR_DOMAIN, DOMAIN, uid)
            if entity_id is None:
                missing = True
            else:
                entity_ids.add(entity_id)
        if missing:
            if fallback_to_full_update and not self._targeted_refresh_ready:
                self.hass.async_create_task(self.update(self.settings.cpid))
                return
        else:
            self._targeted_refresh_ready = True
        if entity_ids:
            async_dispatcher_send(self.hass, DATA_UPDATED, entity_ids)

    async def update(self, cpid: str):
        """Update sensors values in HA (charger + connector child devices)."""
        er = entity_registry.async_get(self.hass)
        dr = device_registry.async_get(self.hass)

        identifiers = {(DOMAIN, cpid), (DOMAIN, self.id)}
        root_dev = next(
            iter(
                dr.async_get_devices(
                    identifiers=identifiers,
                    config_entry_id=self.entry.entry_id,
                )
            ),
            None,
        )
        if root_dev is None:
            return

        to_visit: list[str] = [root_dev.id]
        visited: set[str] = set()
        active_entities: set[str] = set()

        while to_visit:
            dev_id = to_visit.pop(0)
            if dev_id in visited:
                continue
            visited.add(dev_id)

            # Collect enabled and currently loaded entities for this device
            for ent in entity_registry.async_entries_for_device(er, dev_id):
                if getattr(ent, "disabled", False) or getattr(ent, "disabled_by", None):
                    continue
                if self.hass.states.get(ent.entity_id) is None:
                    continue
                active_entities.add(ent.entity_id)

            for dev in device_registry.async_entries_for_config_entry(
                dr, self.entry.entry_id
            ):
                if dev.via_device_id == dev_id and dev.id not in visited:
                    to_visit.append(dev.id)

        async_dispatcher_send(self.hass, DATA_UPDATED, active_entities)

    def get_authorization_status(self, id_tag, connector_id=None):
        """Get the authorization status for an id_tag and fire it as an event."""
        auth_status = self._lookup_authorization_status(id_tag)
        # Tags the charger accepts locally skip Authorize and only arrive
        # with StartTransaction, so the event cannot live in on_authorize.
        self.fire_authorization_event(id_tag, auth_status, connector_id)
        return auth_status

    def fire_authorization_event(self, id_tag, auth_status, connector_id=None):
        """Fire an ocpp_authorization event for an authorization decision."""
        self.hass.bus.async_fire(
            EVENT_AUTHORIZATION,
            {
                "charge_point_id": self.id,
                "connector_id": connector_id,
                "id_tag": id_tag,
                "authorization_status": auth_status,
            },
        )

    def _lookup_authorization_status(self, id_tag):
        """Look up the authorization status for an id_tag."""
        config = self.hass.data.get(DOMAIN, {}).get(CONFIG, {})
        # get the default authorization status. Use accept if not configured
        default_auth_status = config.get(
            CONF_DEFAULT_AUTH_STATUS, AuthorizationStatus.accepted.value
        )
        # get the authorization list
        auth_list = config.get(CONF_AUTH_LIST, {})
        # The YAML schema makes it a mapping of entry name -> entry; a plain
        # list of entries is accepted too.
        if isinstance(auth_list, Mapping):
            auth_list = auth_list.values()
        # search for the entry, based on the id_tag
        auth_status = None
        for auth_entry in auth_list:
            id_entry = auth_entry.get(CONF_ID_TAG, None)
            if id_tag == id_entry:
                # get the authorization status, use the default if not configured
                auth_status = auth_entry.get(CONF_AUTH_STATUS, default_auth_status)
                _LOGGER.debug("Card found in authorization list")
                break

        if auth_status is None:
            # The tag of this charger used for remote start_transaction is
            # accepted unless the authorization list says otherwise, so a
            # configured remote_id_tag that is also a real card keeps its
            # list entry (for example Blocked).
            if id_tag == self._remote_id_tag:
                return AuthorizationStatus.accepted.value
            auth_status = default_auth_status
            _LOGGER.debug("Card absent from authorization list, using default")
        return auth_status

    def _lookup_metric(self, measurand: str, conn_id: int):
        """Return a connector metric, falling back only to charger scope."""
        metrics = getattr(self, "_metrics", None)
        if metrics is None:
            return None
        try:
            target = int(conn_id) if conn_id and int(conn_id) > 0 else 1
        except (TypeError, ValueError):
            target = 1
        for cid in (target, 0):
            key = (cid, measurand)
            if key not in metrics:
                continue
            metric = metrics[key]
            if metric is not None and getattr(metric, "value", None) is not None:
                return metric
        return None

    def _note_accepted_stack_level(self, stack_level: int) -> None:
        """Remember that the charger takes profiles at this level."""
        self._accepted_stack_levels.add(int(stack_level))

    def _stack_level_hint(self, stack_level: int, status=None) -> str:
        """Name the level of a refused profile and, on 1.6, maybe the option.

        The option is for chargers that read the 1.6 ChargeProfileMaxStackLevel
        as a count, so it is suggested only on 1.6, while it is off, and above
        level 0. Only for a Rejected or NotSupported reply: ABB Terra AC
        answers Rejected at its reported maximum, Timxon A0 and Morek MEV11
        answer NotSupported. And not once the charger has accepted a profile at
        this level, which proves the level is not the cause.
        """
        hint = f" at stackLevel {stack_level}"
        if (
            self._ocpp_version == "1.6"
            and stack_level > 0
            and not self.settings.stack_level_below_max
            and status
            in (ChargingProfileStatus.rejected, ChargingProfileStatus.not_supported)
            and stack_level not in self._accepted_stack_levels
        ):
            hint += (
                ". Some chargers accept only levels below the maximum they"
                " report; if this one does, enable 'Charger accepts only stack"
                " levels below its reported maximum' in the charger options"
            )
        return hint

    def _line_voltage(self, conn_id: int) -> float:
        """Return a plausible line-to-neutral voltage, or the 230 V default."""
        metric = self._lookup_metric(Measurand.voltage.value, conn_id)
        if metric is not None:
            try:
                voltage = float(metric.value)
            except (TypeError, ValueError):
                voltage = 0.0
            if 50.0 <= voltage <= 500.0:
                return voltage
        return _DEFAULT_LINE_VOLTAGE

    def _phase_count(self, conn_id: int) -> int:
        """Count electrically active phases, or three if the charger is set so."""
        if self.settings.three_phase_supply:
            # Meter values don't always show the wiring: none survive a
            # restart, and a one-phase car can show as one phase. A
            # three-phase power-only charger sent a one-phase limit may refuse
            # to charge (#2224), so the configured wiring wins.
            return 3
        measurands = (
            Measurand.voltage.value,
            Measurand.current_import.value,
            Measurand.current_offered.value,
        )
        best = 0
        for measurand in measurands:
            metric = self._lookup_metric(measurand, conn_id)
            if metric is None:
                continue
            phase_values = {
                str(key): value for key, value in (metric.extra_attr or {}).items()
            }
            threshold = 50.0 if measurand == Measurand.voltage.value else 0.1
            for group in _PHASE_KEY_GROUPS:
                count = 0
                for phase in group:
                    if phase not in phase_values:
                        continue
                    try:
                        value = abs(float(phase_values[phase]))
                    except (TypeError, ValueError):
                        continue
                    if value >= threshold:
                        count += 1
                best = max(best, count)
        return best or _DEFAULT_PHASES

    def _amps_to_watts(self, amps: float, conn_id: int) -> float:
        """Convert current to power with the shared electrical assumptions."""
        return float(
            round(amps * self._line_voltage(conn_id) * self._phase_count(conn_id))
        )

    def _watts_to_amps(self, watts: float, conn_id: int) -> float:
        """Convert power to current with the shared electrical assumptions."""
        denominator = self._line_voltage(conn_id) * self._phase_count(conn_id)
        if denominator <= 0:
            return float(DEFAULT_MAX_CURRENT)
        return round(watts / denominator, 1)

    def _zero_flow_measurands(self, connector_id: int) -> None:
        """Clear the readings that only have meaning while current is flowing."""
        for meas in [
            Measurand.current_import.value,
            Measurand.power_active_import.value,
            Measurand.power_reactive_import.value,
            Measurand.current_export.value,
            Measurand.power_active_export.value,
            Measurand.power_reactive_export.value,
        ]:
            key = (connector_id, meas)
            if key in self._metrics:
                self._metrics[key].value = 0

    def process_phases(self, data: list[MeasurandValue], connector_id: int = 0):
        """Process per-phase MeterValues and aggregate them into per-connector metrics.

        Rules:
        - Voltage: average (L1-N/L2-N/L3-N or L-L divided by √3); fall back to averaging L1/L2/L3 if needed.
        - Current.*: average of L1/L2/L3 above 0.1 A (ignore N).
        - Power.Factor: **average** of L1/L2/L3 (ignore N). *Do not sum; unit is dimensionless and may be missing.*
        - Other (e.g. Power.Active.*): sum of L1/L2/L3 (ignore N).
        """
        # For single-connector chargers, use connector 1.
        n_connectors = getattr(self, CONF_NUM_CONNECTORS, DEFAULT_NUM_CONNECTORS) or 1
        if connector_id in (None, 0):
            target_cid = 1 if n_connectors == 1 else 0
        else:
            try:
                target_cid = int(connector_id)
            except Exception:
                target_cid = 1 if n_connectors == 1 else 0

        def average_of_nonzero(values: list[float], threshold: float = 0.0) -> float:
            """Average values above threshold; return 0.0 if there are none."""
            active = [v for v in values if abs(v) > threshold]
            return (sum(active) / len(active)) if active else 0.0

        measurand_data: dict[str, dict[str, float]] = {}
        timestamps = {}

        for item in data:
            # create ordered Dict for each measurand, eg {"voltage":{"unit":"V","L1-N":"230"...}}
            measurand = item.measurand
            phase = item.phase
            value = item.value
            unit = item.unit
            context = item.context

            if measurand is None or phase is None:
                continue

            if measurand in TIMED_MEASURANDS:
                timestamps.setdefault(measurand, set()).add(item.measured_at)
            if measurand not in measurand_data:
                measurand_data[measurand] = {}

            if unit is not None:
                measurand_data[measurand][om.unit] = unit
                self._metrics[(target_cid, measurand)].unit = unit
                self._metrics[(target_cid, measurand)].extra_attr[om.unit] = unit

            measurand_data[measurand][phase] = value
            self._metrics[(target_cid, measurand)].extra_attr[phase] = value
            if context is not None:
                self._metrics[(target_cid, measurand)].extra_attr[om.context] = context

        line_phases_all = [
            Phase.l1.value,
            Phase.l2.value,
            Phase.l3.value,
            Phase.n.value,
        ]
        phases_l123 = [Phase.l1.value, Phase.l2.value, Phase.l3.value]
        line_to_neutral_phases = [Phase.l1_n.value, Phase.l2_n.value, Phase.l3_n.value]
        line_to_line_phases = [Phase.l1_l2.value, Phase.l2_l3.value, Phase.l3_l1.value]

        def _avg_l123(phase_info: dict, threshold: float = 0.0) -> float:
            return average_of_nonzero(
                [phase_info.get(phase, 0.0) for phase in phases_l123], threshold
            )

        def _sum_l123(phase_info: dict) -> float:
            return sum(phase_info.get(phase, 0.0) for phase in phases_l123)

        for metric, phase_info in measurand_data.items():
            metric_value: float | None = None
            mname = str(metric)

            # --- THE NEUTRAL SHIELD ---
            # If the charger sends the "N" phase on its own, skip it to prevent overwriting the real voltage.
            active_phases = set(phase_info.keys()) - {"unit"}
            if active_phases == {"N"}:
                continue
            # --------------------------

            if metric in [Measurand.voltage.value]:
                if not phase_info.keys().isdisjoint(line_to_neutral_phases):
                    # Line to neutral voltages are averaged
                    metric_value = average_of_nonzero(
                        [phase_info.get(phase, 0.0) for phase in line_to_neutral_phases]
                    )
                elif not phase_info.keys().isdisjoint(line_to_line_phases):
                    # Line to line voltages are averaged and converted to line to neutral
                    metric_value = average_of_nonzero(
                        [phase_info.get(phase, 0.0) for phase in line_to_line_phases]
                    ) / sqrt(3)
                elif not phase_info.keys().isdisjoint(line_phases_all):
                    # Workaround for chargers that don't follow engineering convention
                    # Assumes voltages are line to neutral
                    metric_value = _avg_l123(phase_info)

            else:
                is_current = mname.lower().startswith("current")
                if is_current:
                    # Current.* shown per phase -> avg of L1/L2/L3, ignore N
                    # and near-zero noise on idle phases
                    if not phase_info.keys().isdisjoint(phases_l123):
                        metric_value = _avg_l123(phase_info, 0.1)
                    elif not phase_info.keys().isdisjoint(line_to_neutral_phases):
                        # Workaround for some chargers that erroneously use line to neutral for current
                        metric_value = average_of_nonzero(
                            [
                                phase_info.get(phase, 0.0)
                                for phase in line_to_neutral_phases
                            ],
                            0.1,
                        )

                # Special-case: Power.Factor must be averaged, never summed
                elif metric == Measurand.power_factor.value:
                    if not phase_info.keys().isdisjoint(phases_l123):
                        metric_value = _avg_l123(phase_info)
                    elif not phase_info.keys().isdisjoint(line_to_neutral_phases):
                        metric_value = average_of_nonzero(
                            [phase_info.get(p, 0.0) for p in line_to_neutral_phases]
                        )
                    # If only a single phase value exists, just pass it through
                    else:
                        metric_value = next(
                            (v for k, v in phase_info.items() if k != om.unit),
                            None,
                        )

                else:
                    # Other (e.g. Power.*): total is sum over phases
                    if not phase_info.keys().isdisjoint(phases_l123):
                        metric_value = _sum_l123(phase_info)
                    elif not phase_info.keys().isdisjoint(line_to_neutral_phases):
                        metric_value = sum(
                            phase_info.get(phase, 0.0)
                            for phase in line_to_neutral_phases
                        )

            if metric_value is not None:
                metric_unit = phase_info.get(om.unit)

                if metric_unit == DEFAULT_POWER_UNIT:
                    self._metrics[(target_cid, metric)].value = metric_value / 1000
                    self._metrics[(target_cid, metric)].unit = HA_POWER_UNIT
                elif metric_unit == DEFAULT_ENERGY_UNIT:
                    self._metrics[(target_cid, metric)].value = metric_value / 1000
                    self._metrics[(target_cid, metric)].unit = HA_ENERGY_UNIT
                else:
                    self._metrics[(target_cid, metric)].value = metric_value
                    self._metrics[(target_cid, metric)].unit = metric_unit

                stamps = timestamps.get(metric)
                if stamps and len(stamps) == 1 and None not in stamps:
                    attrs = self._metrics[(target_cid, metric)].extra_attr
                    for phase in Phase:
                        if phase.value not in phase_info:
                            attrs.pop(phase.value, None)
                    attrs["measured_at"] = next(iter(stamps))

    @staticmethod
    def get_energy_kwh(measurand_value: MeasurandValue) -> float:
        """Convert energy value from charger to kWh."""
        if (measurand_value.unit == "Wh") or (measurand_value.unit is None):
            return measurand_value.value / 1000
        return measurand_value.value

    def _energy_source(self, connector_id: int) -> int:
        """Scope OCPP 1.6 detection to a connector and keep 2.x station-wide."""
        return connector_id if self._ocpp_version == OcppVersion.V16 else 0

    @staticmethod
    def _best_energy_index(bucket: list[MeasurandValue], *, exclude=None) -> int | None:
        """Rank eligible import registers by context, then by energy in kWh."""
        best_eair_idx = None
        best_pr = -1
        best_val = None
        for j, sv in enumerate(bucket):
            meas = sv.measurand if sv.measurand is not None else DEFAULT_MEASURAND
            if meas != DEFAULT_MEASURAND:
                continue
            ctx = sv.context or ReadingContext.sample_periodic.value
            # Always ignore Transaction.Begin for EAIR (prevents resets to 0)
            if ctx == ReadingContext.transaction_begin.value:
                continue
            try:
                kwh = float(
                    ChargePoint.get_energy_kwh(
                        MeasurandValue(
                            meas,
                            sv.value,
                            sv.phase,
                            sv.unit,
                            ctx,
                            sv.location,
                        )
                    )
                )
            except Exception:
                continue
            if kwh < 0.0 or kwh != kwh:
                continue
            if exclude is not None and exclude(sv, kwh, ctx):
                continue
            pr = 0
            if ctx == ReadingContext.transaction_end.value:
                pr = 3
            elif ctx == ReadingContext.sample_periodic.value:
                pr = 2
            elif ctx == ReadingContext.sample_clock.value:
                pr = 1
            if (pr > best_pr) or (
                pr == best_pr and (best_val is None or kwh > best_val)
            ):
                best_pr = pr
                best_val = kwh
                best_eair_idx = j
        return best_eair_idx

    def process_measurands(
        self,
        meter_values: list[list[MeasurandValue]],
        is_transaction: bool,
        connector_id: int = 0,
        in_session: bool | None = None,
    ):
        """Process all values from OCPP 1.6 MeterValues or OCPP 2.0.1 TransactionEvent.

        in_session: the values carry a transaction id, or were sent while a
        transaction runs on their connector (for connector 0, on any), even if
        they are not attributed to it. Defaults to is_transaction.
        """
        if in_session is None:
            in_session = is_transaction

        # Only names that are strings, so a malformed one, which skipping
        # schema validation lets through, can't make this check fail
        self._note_received_measurands(
            {
                name
                for bucket in meter_values
                for sv in bucket
                for name in [
                    sv.measurand if sv.measurand is not None else DEFAULT_MEASURAND
                ]
                if isinstance(name, str)
            }
        )
        for bucket in meter_values:
            # Pre-scan: Count how many distinct phases are reported for the main energy register
            eair_phases = set()
            for v in bucket:
                v_measurand = getattr(v, "measurand", None) or DEFAULT_MEASURAND
                if v_measurand == DEFAULT_MEASURAND and getattr(v, "phase", None):
                    eair_phases.add(v.phase)

            def exclude(sv, kwh, ctx):
                # A charger can send a sample that is not attributed to the
                # running transaction: one tagged with an id that is no longer
                # the connector's (two StartTransactions seconds apart), or one
                # with no id at all (#2233). On a charger that reports session
                # energy in this measurand, it carries session energy. Below
                # the lifetime total it cannot be the current total on any
                # charger. Writing it would make the total_increasing sensor
                # drop and climb back, and statistics count the whole lifetime
                # total again on the way up. Chargers that report session
                # energy send the lifetime total clock-aligned, so a
                # Sample.Clock reading is always a candidate, and a
                # clock-aligned total beside such a reading is still taken.
                if self._eair_phase(
                    sv.phase, eair_phases
                ) is None and self._unattributed_session_energy(
                    connector_id,
                    kwh,
                    HA_ENERGY_UNIT,
                    ctx,
                    is_transaction=is_transaction,
                    in_session=in_session,
                ):
                    _LOGGER.debug(
                        "%s[%s]: Energy.Active.Import.Register sample %s kWh "
                        "during a transaction it is not attributed to is below "
                        "the lifetime total. Treating it as session energy and "
                        "not as the lifetime total.",
                        self.id,
                        connector_id,
                        kwh,
                    )
                    return True
                return False

            best_eair_idx = self._best_energy_index(bucket, exclude=exclude)

            unprocessed: list[MeasurandValue] = []

            for idx, sampled_value in enumerate(bucket):
                measurand = sampled_value.measurand
                value = sampled_value.value
                unit = sampled_value.unit
                phase = sampled_value.phase
                location = sampled_value.location
                context = sampled_value.context or ReadingContext.sample_periodic.value

                if (measurand or DEFAULT_MEASURAND) == DEFAULT_MEASURAND:
                    phase = self._eair_phase(phase, eair_phases)

                # Backwards compatibility
                if sampled_value.measurand is None:
                    measurand = DEFAULT_MEASURAND
                    unit = unit or DEFAULT_ENERGY_UNIT

                if measurand == DEFAULT_MEASURAND and unit is None:
                    unit = DEFAULT_ENERGY_UNIT

                # Normalize units
                if unit == DEFAULT_ENERGY_UNIT:
                    value = ChargePoint.get_energy_kwh(
                        MeasurandValue(measurand, value, phase, unit, context, location)
                    )
                    unit = HA_ENERGY_UNIT

                if unit == DEFAULT_POWER_UNIT:
                    value = value / 1000
                    unit = HA_POWER_UNIT

                if self._metrics[(connector_id, csess.meter_start)].value == 0:
                    # Charger reports Energy.Active.Import.Register directly as Session energy for transactions.
                    self._session_energy_sources.add(self._energy_source(connector_id))

                if phase is None:
                    is_eair = measurand == DEFAULT_MEASURAND

                    # Choose target connector id
                    if is_eair:
                        target_cid = self._eair_target_connector(connector_id)
                    else:
                        target_cid = connector_id

                    # For EAIR: process only the best candidate in this bucket, skip others (incl. Transaction.Begin)
                    if is_eair and idx != best_eair_idx:
                        continue

                    source = self._energy_source(target_cid)
                    # A transaction-bound EAIR sample below meter_start cannot
                    # be a lifetime register reading: the charger is reporting
                    # SESSION energy in MeterValues while StartTransaction
                    # reported a lifetime meter_start, so the meter_start == 0
                    # detection above never fired. Switch mode here, before
                    # skip_eair is evaluated, so the sample is neither written to
                    # the lifetime metric nor published as a negative on a
                    # total_increasing sensor.
                    if (
                        is_eair
                        and is_transaction
                        and source not in self._session_energy_sources
                    ):
                        ms_metric = self._metrics[(target_cid, csess.meter_start)]
                        if (
                            ms_metric.value is not None
                            and ms_metric.unit == unit
                            and value
                            < ms_metric.value - SESSION_ENERGY_DETECT_TOLERANCE
                        ):
                            _LOGGER.warning(
                                "%s[%s]: Energy.Active.Import.Register sample "
                                "%s %s is below meter_start %s %s. Treating the "
                                "reading as session energy for this connector.",
                                csess.session_energy,
                                target_cid,
                                value,
                                unit,
                                ms_metric.value,
                                ms_metric.unit,
                            )
                            self._session_energy_sources.add(source)

                    # Determine whether to skip writing EAIR to the main metric:
                    # - Skip only if this is an EAIR reading,
                    # - AND the charger reports session energy (meter_start == 0),
                    # - AND the reading belongs to an active transaction.
                    #
                    # Reason: in this situation, the EAIR value represents **session energy** for the current transaction,
                    # not the lifetime total meter. Writing it to the main metric would overwrite the true cumulative
                    # energy with a session-only value. For all other cases (non-EAIR readings or non-transaction readings),
                    # it is safe to write the metric normally.
                    skip_eair = (
                        is_eair
                        and source in self._session_energy_sources
                        and is_transaction
                    )

                    if not skip_eair:
                        # Normal write
                        self._metrics[(target_cid, measurand)].value = value
                        self._metrics[(target_cid, measurand)].unit = unit
                        if sampled_value.measured_at is not None:
                            attrs = self._metrics[(target_cid, measurand)].extra_attr
                            for old_phase in Phase:
                                attrs.pop(old_phase.value, None)
                            attrs["measured_at"] = sampled_value.measured_at
                        if location is not None:
                            self._metrics[(target_cid, measurand)].extra_attr[
                                om.location
                            ] = location
                        self._metrics[(target_cid, measurand)].extra_attr[
                            om.context
                        ] = context

                    # Session handling, only for EAIR during a transaction (per-connector)
                    if is_transaction and is_eair:
                        if source in self._session_energy_sources:
                            # Charger reports session energy directly; ignore Transaction.Begin.
                            if context != ReadingContext.transaction_begin.value:
                                self._metrics[
                                    (target_cid, csess.session_energy)
                                ].value = value
                                self._metrics[
                                    (target_cid, csess.session_energy)
                                ].unit = unit
                                self._metrics[
                                    (target_cid, csess.session_energy)
                                ].extra_attr[cstat.id_tag.name] = self._metrics[
                                    (target_cid, cstat.id_tag)
                                ].value
                        else:
                            # Initialize baseline on first tx-bound EAIR; then derive Session = EAIR - meter_start.
                            ms_metric = self._metrics[(target_cid, csess.meter_start)]
                            if ms_metric.value is None:
                                ms_metric.value = value
                                ms_metric.unit = unit
                                self._metrics[
                                    (target_cid, csess.session_energy)
                                ].value = 0.0
                                self._metrics[
                                    (target_cid, csess.session_energy)
                                ].unit = unit
                            elif ms_metric.unit == unit:
                                self._metrics[
                                    (target_cid, csess.session_energy)
                                ].value = max(
                                    0.0, round(1000 * (value - ms_metric.value)) / 1000
                                )
                                self._metrics[
                                    (target_cid, csess.session_energy)
                                ].unit = unit
                else:
                    unprocessed.append(sampled_value)

            try:
                self.process_phases(unprocessed, connector_id)
            except TypeError:
                self.process_phases(unprocessed)

    @staticmethod
    def _eair_phase(phase: str | None, eair_phases: set[str]) -> str | None:
        """Return an energy register reading's phase as it is processed.

        The tag is dropped only when a single-phase charger sends an isolated
        L1 or L1-N reading. If several phases are reported (L1, L2, ...), they
        are kept so process_phases() can sum them.
        """
        if phase in (Phase.l1.value, Phase.l1_n.value) and len(eair_phases) == 1:
            return None
        return phase

    def _unattributed_session_energy(
        self,
        connector_id: int,
        value: float,
        unit: str | None,
        context: str,
        *,
        is_transaction: bool,
        in_session: bool,
    ) -> bool:
        """Return True if an energy register reading cannot be the current total.

        The reading is in its connector's session but not attributed to its
        transaction, is not clock-aligned, and is below the lifetime total. It is
        session energy, or a stale reading, however the charger reports energy,
        so no detected mode is needed: one detected after a restart, or on
        another connector, could not decide it either.
        """
        if is_transaction or not in_session:
            return False
        if context == ReadingContext.sample_clock.value:
            return False
        target_cid = self._eair_target_connector(connector_id)
        return self._below_lifetime_register(target_cid, value, unit)

    def _eair_target_connector(self, connector_id: int) -> int:
        """Return the connector an unphased energy register reading is filed under.

        A positive connector id is always honoured, even without a transaction
        id. Connector 0 or none maps by topology: connector 1 on a charger
        known to have a single connector, else the main meter.
        """
        if connector_id and connector_id > 0:
            return connector_id
        return 1 if self._single_connector() else 0

    def _single_connector(self) -> bool:
        """Return False only if the charger is known to have several connectors."""
        try:
            n_connectors = int(getattr(self, "num_connectors", 1) or 1)
        except Exception:
            n_connectors = 1
        return n_connectors == 1

    def _below_lifetime_register(
        self, connector_id: int, value: float, unit: str | None
    ) -> bool:
        """Return True if an energy reading is below the connector's lifetime total.

        The reference is the last total taken, or before the first one after a
        restart, the register sensor's state in Home Assistant. That state is in
        the unit the sensor is shown in, kWh unless the user chose another, so
        it is converted to kWh, and a unit that can't be leaves no reference.
        """
        metric = self._metrics[(connector_id, DEFAULT_MEASURAND)]
        stored = metric.value if metric.unit == unit else None
        if stored is None and unit == HA_ENERGY_UNIT:
            stored = self._restored_register_kwh(connector_id)
        return (
            stored is not None
            and stored > 0
            and value < stored - SESSION_ENERGY_DETECT_TOLERANCE
        )

    def _restored_register_kwh(self, connector_id: int) -> float | None:
        """Return the register sensor's state in Home Assistant in kWh, or None.

        On a charger with several connectors, only the connector's own sensor
        is its meter: the charger-wide one may belong to another.
        """
        st = self._get_ha_state(
            DEFAULT_MEASURAND,
            connector_id,
            fallback=self._single_connector(),
        )
        if st is None:
            return None
        shown = st.attributes.get(ATTR_UNIT_OF_MEASUREMENT) or HA_ENERGY_UNIT
        try:
            return EnergyConverter.convert(float(st.state), shown, HA_ENERGY_UNIT)
        except (TypeError, ValueError, HomeAssistantError):
            return None

    @property
    def supported_features(self) -> int:
        """Flag of Ocpp features that are supported."""
        # Tests (and some external callers) may set supported features as a
        # `set` of `Profiles` members. Normalize to an IntFlag value so
        # callers can consistently perform bitwise operations or membership
        # checks.
        if isinstance(self._attr_supported_features, set):
            flags = prof.NONE
            for p in self._attr_supported_features:
                try:
                    flags |= p
                except Exception:
                    # ignore non-Profiles items
                    continue
            return flags
        return self._attr_supported_features

    def get_ha_metric(self, measurand: str, connector_id: int | None = None):
        """Return last known value in HA for given measurand, or None if not available."""
        st = self._get_ha_state(measurand, connector_id)
        return st.state if st is not None else None

    def _get_ha_state(
        self,
        measurand: str,
        connector_id: int | None = None,
        *,
        fallback: bool = True,
    ):
        """Return the measurand's last known state object in HA, or None.

        fallback: for a positive connector id, also try the charger-wide
        sensor when the connector has none.
        """
        cpid = self.settings.cpid
        meas_slug = measurand.lower().replace(".", "_")

        # Connector-specific sensor first, then the generic one as fallback.
        connectors: list[int | None] = []
        if connector_id and connector_id > 0:
            connectors.append(connector_id)
        if fallback or not connectors:
            connectors.append(None)

        # Resolve through the entity registry by unique_id, which survives
        # entities renamed by the user. The slugified entity id is the
        # fallback for sensors the registry doesn't know. Building the id
        # with cpid.lower() never matched a cpid with spaces or hyphens
        # ("Garage Charger"), since the sensor platform slugifies it.
        er = entity_registry.async_get(self.hass)
        candidates: list[str] = []
        for conn in connectors:
            uid = sensor_unique_id(cpid, measurand, conn)
            if entity_id := er.async_get_entity_id(SENSOR_DOMAIN, DOMAIN, uid):
                # Once the registry knows the sensor, its slug may belong to
                # another charger: "CP-A" and "CP_A" both slugify to "cp_a".
                candidates.append(entity_id)
                continue
            object_id = (
                f"{cpid}_connector_{conn}_{meas_slug}"
                if conn is not None
                else f"{cpid}_{meas_slug}"
            )
            fallback = f"{SENSOR_DOMAIN}.{slugify(object_id)}"
            # A registered entity at the slug isn't ours (ours would have
            # resolved above): it belongs to another charger.
            if er.async_get(fallback) is None:
                candidates.append(fallback)

        # Return the first valid state found among candidates.
        for entity_id in candidates:
            try:
                st = self.hass.states.get(entity_id)
            except Exception as e:
                _LOGGER.debug("Error getting entity %s from HA: %s", entity_id, e)
                st = None

            if st and st.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN, None):
                return st

        return None

    async def notify_ha(self, msg: str, title: str = "Ocpp integration"):
        """Notify user via HA web frontend."""
        if not self.settings.enable_ha_notifications:
            return False
        await self.hass.services.async_call(
            PN_DOMAIN,
            "create",
            service_data={
                "title": title,
                "message": msg,
            },
            blocking=False,
        )
        return True
