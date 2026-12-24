"""Representation of a OCPP 2.0.1 or 2.1 charging station."""

import asyncio
import contextlib
from datetime import datetime, UTC
from dataclasses import dataclass, field, replace
import hashlib
import json
import logging
from math import isfinite
from typing import Any, Final, cast

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTime
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError, HomeAssistantError
from websockets.asyncio.server import ServerConnection

import ocpp.exceptions
from ocpp.exceptions import OCPPError
from ocpp.routing import on
from ocpp.v201 import call, call_result
from ocpp.v16.enums import ChargePointStatus as ChargePointStatusv16
from ocpp.v201.enums import (
    Action,
    ConnectorStatusEnumType,
    GetVariableStatusEnumType,
    IdTokenEnumType,
    MeasurandEnumType,
    OperationalStatusEnumType,
    ResetEnumType,
    ResetStatusEnumType,
    SetVariableStatusEnumType,
    AuthorizationStatusEnumType,
    TransactionEventEnumType,
    ReadingContextEnumType,
    RequestStartStopStatusEnumType,
    ChargingStateEnumType,
    ChargingProfilePurposeEnumType,
    ChargingRateUnitEnumType,
    ChargingProfileKindEnumType,
    ChargingProfileStatusEnumType,
    ClearChargingProfileStatusEnumType,
)

from .chargepoint import (
    Metric,
    SetVariableResult,
    MeasurandValue,
)
from .chargepoint import ChargePoint as cp
from .transaction_meter import TransactionMeterValues

from .enums import Profiles

from .enums import (
    HAChargerStatuses as cstat,
    HAChargerSession as csess,
)

from .const import (
    CentralSystemSettings,
    ChargerSystemSettings,
    DEFAULT_NUM_CONNECTORS,
    DOMAIN,
    HA_ENERGY_UNIT,
    STATION_MAX_PROFILE_ABSOLUTE_START,
)

_LOGGER: logging.Logger = logging.getLogger(__package__)

# Inventory normally settles within a few seconds. Leave enough room for a
# burst of events from every connector of a large station, without retaining
# up to a gigabyte of one-megabyte websocket frames from a misbehaving peer
# for the whole window.
_MAX_PENDING_TRANSACTION_EVENTS = 128
_MAX_ORDERING_RECORDS = 1024


@dataclass
class InventoryReport:
    """Cached full inventory report for a charger."""

    evse_count: int = 0
    connector_count: list[int] = field(default_factory=list)
    # None means the charger never reported SmartChargingCtrlr/Available.
    # The variable is optional in OCPP 2.0.1, so its absence is "unknown"
    # rather than "no" - the two are told apart here so that only the
    # unknown case is resolved by probing. An explicit false stands.
    smart_charging_available: bool | None = None
    charging_rate_units: frozenset[str] = field(default_factory=frozenset)
    profile_stack_level: int | None = None
    reservation_available: bool = False
    local_auth_available: bool = False
    tx_updated_measurands: list[MeasurandEnumType] = field(default_factory=list)
    # Precedence of the resolved list, so a later report entry cannot
    # silently narrow a better-scoped one:
    #   2 = advertised valuesList, charging-station level - authoritative
    #   1 = advertised valuesList, EVSE-scoped - may be narrower than the
    #       station, so it is reported but never written back
    #   0 = derived from the current value, or entries were dropped
    tx_updated_measurands_rank: int = 0


class ChargePoint(cp):
    """Server side representation of a charger."""

    _inventory: InventoryReport | None = None
    _wait_inventory: asyncio.Event | None = None
    _connector_status: list[list[ConnectorStatusEnumType | None]]
    _tx_start_time: dict[int, datetime]
    _tx_last_seen: dict[int, datetime]  # latest applied event of the displayed tx
    _global_to_evse: dict[int, tuple[int, int]]  # global_idx -> (evse_id, connector_id)
    _evse_to_global: dict[tuple[int, int], int]  # (evse_id, connector_id) -> global_idx
    _evse_status_v16: dict[int, ChargePointStatusv16]
    _pending_status_notifications: list[
        tuple[str, str, int, int]
    ]  # (timestamp, connector_status, evse_id, connector_id)
    _pending_transaction_events: list[tuple[tuple[Any, ...], dict[str, Any]]]
    _inventory_mapping_pending: bool

    def __init__(
        self,
        id: str,
        connection: ServerConnection,
        hass: HomeAssistant,
        entry: ConfigEntry,
        central: CentralSystemSettings,
        charger: ChargerSystemSettings,
    ):
        """Instantiate a ChargePoint."""

        super().__init__(
            id,
            connection,
            connection.subprotocol.replace("ocpp", ""),
            hass,
            entry,
            central,
            charger,
        )
        self._tx_start_time = {}
        self._tx_last_seen: dict[int, datetime] = {}
        self._replay_cutoff: dict[int, datetime] = {}
        self._global_to_evse: dict[int, tuple[int, int]] = {}
        self._evse_to_global: dict[tuple[int, int], int] = {}
        self._pending_status_notifications: list[tuple[str, str, int, int]] = []
        self._pending_transaction_events = []
        self._pending_transaction_overflow_logged = False
        self._replaying_transaction_events = False
        self._inventory_mapping_pending = True
        self._connector_status = []
        self._evse_status_v16: dict[int, ChargePointStatusv16] = {}
        self._tx_event_state: dict[str, dict[str, Any]] = {}
        # Unattributed or historical events must not evict live replay guards.
        self._deferred_events: dict[str, dict[str, Any]] = {}
        self._history_truncated = False
        self._status_position = 0
        self._fault_position: dict[int, int] = {}
        self._faulted_meters: set[int] = set()
        # Independent of the displayed stop target, which can be retired earlier.
        self._preboot_ids: dict[str, datetime | None] = {}

    def _reset_protocol_generation_state(self) -> None:
        """Demote buffered events at a websocket connection boundary."""
        super()._reset_protocol_generation_state()
        for record in self._deferred_events.values():
            record.pop("retry_start", None)
            record.pop("recovery", None)
        self._pending_transaction_overflow_logged = False
        # A reconnect without a BootNotification does not restart transaction
        # ids or seqNo. Keep the ordering guard so a charger cannot replay an
        # older event into current metrics after a momentary websocket drop.
        # BootNotification is the charger-generation boundary that clears it.
        # Events held from the previous connection were current when they
        # arrived but say nothing about this connection: keep them as history
        # so the sensors still learn which transaction they describe, without
        # ever counting as an online start. Replaying them, here or at the
        # settle, re-creates their ordering records, so a copy the charger
        # queued and re-sends after the reconnect is dropped as stale rather
        # than applied twice.
        for _args, kwargs in self._pending_transaction_events:
            kwargs["offline"] = True
        # A reconnect during the first setup, before any report was cached,
        # gets a fresh inventory window because post_connect runs again.
        # Otherwise no attempt is coming, so nothing may be held for one -
        # unless one is still streaming, in which case its settle replays the
        # history through the complete report rather than a partial one.
        self._inventory_mapping_pending = (
            not self.post_connect_success and self._inventory is None
        )
        if not self._inventory_mapping_pending and self._wait_inventory is None:
            self._drain_pending_transaction_events()

    # --- Connector mapping helpers (EVSE <-> global index) ---
    def _build_connector_map(self) -> bool:
        if not self._inventory or self._inventory.evse_count == 0:
            return False
        if self._evse_to_global and self._global_to_evse:
            return True

        g = 1
        self._evse_to_global.clear()
        self._global_to_evse.clear()
        for evse_id in range(1, self._inventory.evse_count + 1):
            count = 0
            if len(self._inventory.connector_count) >= evse_id:
                count = int(self._inventory.connector_count[evse_id - 1] or 0)
            for conn_id in range(1, count + 1):
                self._evse_to_global[(evse_id, conn_id)] = g
                self._global_to_evse[g] = (evse_id, conn_id)
                g += 1
        return bool(self._evse_to_global)

    def _ensure_connector_map(self) -> bool:
        if self._evse_to_global and self._global_to_evse:
            return True
        return self._build_connector_map()

    def _connector_map_is_pending(self) -> bool:
        """Whether connector messages must wait for the inventory boundary."""
        return not (self._evse_to_global and self._global_to_evse) and (
            self._inventory_mapping_pending or self._wait_inventory is not None
        )

    def _pair_to_global(self, evse_id: int, conn_id: int) -> int:
        """Return global index for (evse_id, conn_id)."""
        # Exact match available
        idx = self._evse_to_global.get((evse_id, conn_id))
        if idx is not None:
            return idx
        # Build from inventory if we have it
        if self._inventory and not self._evse_to_global:
            self._build_connector_map()
            idx = self._evse_to_global.get(
                (evse_id, conn_id)
            ) or self._evse_to_global.get((evse_id, 1))
            if idx is not None:
                return idx
        # Allocate a unique index to avoid collisions until inventory arrives
        new_idx = max(self._global_to_evse.keys(), default=0) + 1
        self._global_to_evse[new_idx] = (evse_id, conn_id)
        self._evse_to_global[(evse_id, conn_id)] = new_idx
        return new_idx

    def _global_to_pair(self, global_idx: int) -> tuple[int, int]:
        """Return (evse_id, connector_id) for a global index. Fallback: (global_idx,1)."""
        return self._global_to_evse.get(global_idx, (global_idx, 1))

    # Charging states are more specific than Occupied, which only reports that
    # a vehicle is connected. Only TransactionEvent can supply them.
    _CHARGING_STATES = frozenset(
        {
            ChargePointStatusv16.charging.value,
            ChargePointStatusv16.suspended_ev.value,
            ChargePointStatusv16.suspended_evse.value,
        }
    )

    def _aggregate_evse_status(self, evse_id: int):
        """Aggregate an EVSE's connector statuses, or None while any is unknown."""
        if evse_id - 1 >= len(self._connector_status):
            return None
        aggregate = None
        for status in self._connector_status[evse_id - 1]:
            if status is None:
                return None
            aggregate = status
            if status != ConnectorStatusEnumType.available:
                break
        return aggregate

    def _known_occupancy(self, evse_id: int, connector_id: int):
        """Return the last connector status reported for this pair, if any."""
        if evse_id - 1 < len(self._connector_status):
            row = self._connector_status[evse_id - 1]
            if connector_id - 1 < len(row):
                return row[connector_id - 1]
        return None

    def _has_live_transaction(self, evse_id: int, connector_id: int | None = None):
        """Whether a transaction is running on a connector, or on any of an EVSE's.

        _tx_start_time is populated when a transaction starts and dropped when
        it ends, so it is the authority on whether a charging state is still
        meaningful.
        """
        if connector_id is not None:
            # Deliberately not _pair_to_global: that allocates a global index
            # for an unknown pair, and a read-only predicate must not create
            # mappings for callers that merely ask a question.
            idx = self._evse_to_global.get((evse_id, connector_id))
            return idx is not None and idx in self._tx_start_time
        return any(
            idx in self._tx_start_time
            for (e, _c), idx in self._evse_to_global.items()
            if e == evse_id
        )

    # How prominent each state is when several EVSEs disagree. The charging
    # station has one status metric, so a second EVSE going idle must not
    # report the whole station as free while another is still delivering.
    # With a single EVSE the derived value is simply that EVSE's, so this
    # ordering only takes effect on multi-EVSE chargers.
    _STATION_PRECEDENCE: Final[list[str]] = [
        # Faulted first: _apply_status_notification notes that this metric must
        # not mask a faulted connector, and ranking a charge above it would
        # reintroduce that masking on a multi-EVSE charger.
        ChargePointStatusv16.faulted.value,
        ChargePointStatusv16.charging.value,
        ChargePointStatusv16.suspended_ev.value,
        ChargePointStatusv16.suspended_evse.value,
        ChargePointStatusv16.preparing.value,
        ChargePointStatusv16.finishing.value,
        ChargePointStatusv16.reserved.value,
        ChargePointStatusv16.unavailable.value,
        ChargePointStatusv16.available.value,
    ]

    def _derive_station_status(self) -> str | None:
        """Return the most prominent status across every known EVSE."""
        seen = {v.value for v in self._evse_status_v16.values()}
        for candidate in self._STATION_PRECEDENCE:
            if candidate in seen:
                return candidate
        return None

    @staticmethod
    def _charging_state_v16(state) -> ChargePointStatusv16 | None:
        """Map a transaction's chargingState onto the OCPP 1.6 vocabulary."""
        if state == ChargingStateEnumType.idle:
            return ChargePointStatusv16.available
        if state == ChargingStateEnumType.ev_connected:
            return ChargePointStatusv16.preparing
        if state == ChargingStateEnumType.suspended_evse:
            return ChargePointStatusv16.suspended_evse
        if state == ChargingStateEnumType.suspended_ev:
            return ChargePointStatusv16.suspended_ev
        if state == ChargingStateEnumType.charging:
            return ChargePointStatusv16.charging
        return None

    @staticmethod
    def _connector_status_v16(
        status: ConnectorStatusEnumType,
    ) -> ChargePointStatusv16:
        """Map an OCPP 2.0.1 connector status onto the 1.6 vocabulary.

        The status_connector metric is consumed by entities whose conditions
        are written in OCPP 1.6 terms (switch.py), so both the per-connector
        and the charging-station-level metric must speak that vocabulary.
        Occupied has no 1.6 equivalent on its own - it says a vehicle is
        connected, not whether it is charging - so it maps to Preparing and
        TransactionEvent's chargingState refines it from there.
        """
        if status == ConnectorStatusEnumType.available:
            return ChargePointStatusv16.available
        if status == ConnectorStatusEnumType.faulted:
            return ChargePointStatusv16.faulted
        if status == ConnectorStatusEnumType.unavailable:
            return ChargePointStatusv16.unavailable
        if status == ConnectorStatusEnumType.reserved:
            return ChargePointStatusv16.reserved
        return ChargePointStatusv16.preparing

    def _apply_status_notification(
        self, timestamp: str, connector_status: str, evse_id: int, connector_id: int
    ):
        """Update per connector and evse aggregated."""
        # Station-level notifications (evseId=0 / connectorId=0, which the OCPP
        # 2.0.1 spec allows and e.g. the FoxESS A-series sends on every boot)
        # don't belong in the per-connector bookkeeping below: evse_id - 1 == -1
        # would either raise IndexError, on the first such notification when
        # _connector_status is still empty, or silently write the station's
        # status into the LAST EVSE's slot once it is not.
        # Record them as the charger-level Status metric instead - the same key
        # the OCPP 1.6 handler uses for connectorId=0 and that the availability
        # switch reads. (0, Status.Connector) must stay owned by the EVSE
        # aggregation in _report_evse_status, or a station-level 'Available'
        # would mask a faulted connector via the flattened sensor's fallback
        # chain.
        if evse_id == 0 and connector_id == 0:
            self._metrics[(0, cstat.status)].value = ConnectorStatusEnumType(
                connector_status
            ).value
            return
        if evse_id < 1 or connector_id < 1:
            # Degenerate ids that are neither station-level nor a real
            # connector, e.g. (1, 0) or (0, 1). The per-connector bookkeeping
            # below would index them with -1 - the crash this guard exists to
            # prevent - and the charger-level metric would misattribute them,
            # so log and drop.
            _LOGGER.debug(
                "Ignoring malformed StatusNotification "
                "(evse_id=%s, connector_id=%s, status=%s)",
                evse_id,
                connector_id,
                connector_status,
            )
            return

        if evse_id > len(self._connector_status):
            needed = evse_id - len(self._connector_status)
            self._connector_status.extend([[] for _ in range(needed)])
        if connector_id > len(self._connector_status[evse_id - 1]):
            self._connector_status[evse_id - 1] += [None] * (
                connector_id - len(self._connector_status[evse_id - 1])
            )

        evse_list = self._connector_status[evse_id - 1]
        evse_list[connector_id - 1] = ConnectorStatusEnumType(connector_status)

        global_idx = self._pair_to_global(evse_id, connector_id)
        translated = self._connector_status_v16(
            ConnectorStatusEnumType(connector_status)
        )
        # Occupied says a vehicle is connected, not whether it is charging, so
        # it is strictly less specific than a charging state from
        # TransactionEvent. trigger_status_notification() provokes exactly this
        # message on every reconnect, and the periodic transaction events that
        # follow only carry chargingState when it changes - so letting it
        # overwrite Charging would turn charge_control off for the rest of the
        # session. Every other status is real news and still applies.
        current = self._metrics[(global_idx, cstat.status_connector)].value
        downgrades_live_charge = (
            translated == ChargePointStatusv16.preparing
            and current in self._CHARGING_STATES
            and self._has_live_transaction(evse_id, connector_id)
        )
        if not downgrades_live_charge:
            self._metrics[(global_idx, cstat.status_connector)].value = translated.value
        if translated == ChargePointStatusv16.available:
            self._supersede_start(
                (evse_id, connector_id), before_status=self._status_position
            )
        if translated == ChargePointStatusv16.faulted:
            self._faulted_meters.add(global_idx)
            self._fault_position[global_idx] = self._status_position
            self._zero_flow_measurands(global_idx)
            if tx := self.session_transaction_id(global_idx):
                self._meter_session(global_idx, tx).suspended = True

        evse_status = self._aggregate_evse_status(evse_id)
        if evse_status is not None:
            aggregate = self._connector_status_v16(evse_status)
            # Same precedence as the per-connector write above, applied to this
            # EVSE's own state. Other EVSEs are handled by deriving the station
            # value in _report_evse_status rather than overwriting it.
            held = self._evse_status_v16.get(evse_id)
            if not (
                aggregate == ChargePointStatusv16.preparing
                and held is not None
                and held.value in self._CHARGING_STATES
                and self._has_live_transaction(evse_id)
            ):
                self._report_evse_status(evse_id, aggregate)

    def _drain_pending_status_notifications(self):
        """Drain both message types together to retain their arrival order."""
        self._drain_pending_transaction_events()

    def _flush_pending_status_notifications(self):
        """Flush buffered status notifications when the map is ready."""
        if not self._ensure_connector_map():
            return
        self._drain_pending_status_notifications()

    @staticmethod
    def _start_signature(timestamp, trigger, info, data):
        """Recognize the same addressed start without retaining its payload."""
        fields = (
            timestamp,
            trigger,
            info.get("charging_state"),
            data.get("evse"),
            data.get("id_token"),
            data.get("meter_value"),
        )
        return hashlib.sha256(
            json.dumps(fields, sort_keys=True, default=str).encode()
        ).digest()

    def _supersede_start(self, target, *, before_status: int | None = None):
        """Discard retryable starts superseded by a new owner or later idle report."""
        for entry in self._deferred_events.values():
            retry = entry.get("retry_start")
            if retry is None or retry[3] != target:
                continue
            # The saved position counts statuses that preceded the start.
            # Equality means this report was already in the queue at arrival.
            if before_status is None or retry[2] < before_status:
                entry.pop("retry_start")

    def _remember_evicted(self, tx, seq, kind, info, data, timestamp, trigger):
        """Keep the measurement cutoff when dropping a buffered pause."""
        unseen = tx not in self._tx_event_state and tx not in self._deferred_events
        if data.get("offline"):
            # A historical pause fences its samples without changing live
            # connector state, claiming a start or clearing a fault.
            if not self._advance_transaction_event(tx, seq, kind, mapped=False):
                return
            if info.get("charging_state") in (
                ChargingStateEnumType.suspended_ev,
                ChargingStateEnumType.suspended_evse,
            ):
                self._remember_pause_cutoff(tx, data)
            return
        if not self._remember_unmapped(tx, seq, kind, info, False):
            return
        record = self._tx_event_state.get(tx) or self._deferred_events[tx]
        address = data.get("evse") or {}
        if address.get("id") and address.get("connector_id"):
            if unseen and kind == TransactionEventEnumType.started:
                self._supersede_start((address["id"], address["connector_id"]))
                record["retry_start"] = (
                    self._start_signature(timestamp, trigger, info, data),
                    data["_received_at"],
                    self._status_position + data["_status_count"],
                    (address["id"], address["connector_id"]),
                )
        if (
            address.get("id")
            and info.get("charging_state") == ChargingStateEnumType.charging
        ):
            record["recovery"] = (
                (address["id"], address.get("connector_id")),
                self._status_position + data["_status_count"],
            )
        if record.get("state") not in (None, ChargingStateEnumType.charging):
            self._remember_pause_cutoff(tx, data)

    def _remember_pause_cutoff(self, tx, data):
        """Keep only the latest timestamp for the addressed paused outlet."""
        record = self._tx_event_state.get(tx) or self._deferred_events[tx]
        if not (data.get("evse") or {}).get("id") or not isinstance(
            data.get("meter_value"), list
        ):
            return
        evse = data["evse"]
        pair = (evse["id"], evse.get("connector_id"))
        # An EVSE-only address may resolve to the same connector later.
        # Keep one bound for each address form, without retaining payloads.
        key = "partial_cutoff" if pair[1] is None else "exact_cutoff"
        address, previous = record.get(key, (None, None))
        scratch = TransactionMeterValues(
            tx, suspended=True, latest=previous if address == pair else None
        )
        scratch.record(data["meter_value"], data["_received_at"], None)
        if scratch.latest is not None:
            record[key] = (pair, scratch.latest)

    def _buffer_transaction_event(
        self,
        event_type: str,
        timestamp: str,
        trigger_reason: str,
        seq_no: int,
        transaction_info: dict[str, Any],
        kwargs: dict[str, Any],
        received_at: float,
    ) -> None:
        """Hold an event until its EVSE pair can be mapped without guessing."""
        if len(self._pending_transaction_events) >= _MAX_PENDING_TRANSACTION_EVENTS:
            dropped, data = self._pending_transaction_events.pop(0)
            # Retain ordering and state, never the discarded samples.
            kind, _, _, seq, info = dropped
            tx = info["transaction_id"]
            offline = data.get("offline", False)
            if not (offline and tx in self._preboot_ids):
                self._remember_evicted(
                    tx, int(seq), kind, info, data, dropped[1], dropped[2]
                )
            if not self._pending_transaction_overflow_logged:
                _LOGGER.warning(
                    "%s: pending TransactionEvent buffer exceeded %s entries; "
                    "oldest events will be discarded until inventory settles",
                    self.id,
                    _MAX_PENDING_TRANSACTION_EVENTS,
                )
                self._pending_transaction_overflow_logged = True
        # Retain only fields consumed by on_transaction_event. In particular,
        # don't keep arbitrary customData alive for the whole inventory window.
        buffered_transaction_info = {
            key: transaction_info[key]
            for key in ("transaction_id", "charging_state")
            if key in transaction_info
        }
        buffered_kwargs = {
            key: kwargs[key]
            for key in ("evse", "offline", "meter_value", "id_token")
            if key in kwargs
        }
        # Statuses and transactions have independent retention policies.
        # Record the position in the status queue, not the charger's clock.
        buffered_kwargs["_status_count"] = len(self._pending_status_notifications)
        buffered_kwargs["_received_at"] = received_at
        self._pending_transaction_events.append(
            (
                (
                    event_type,
                    timestamp,
                    trigger_reason,
                    seq_no,
                    buffered_transaction_info,
                ),
                buffered_kwargs,
            )
        )

    def _drain_pending_transaction_events(self) -> None:
        """Replay buffered events after inventory settles, even without a map."""
        statuses = self._pending_status_notifications
        self._pending_status_notifications = []
        applied = 0
        pending = self._pending_transaction_events
        self._pending_transaction_events = []
        self._pending_transaction_overflow_logged = False
        self._replaying_transaction_events = True
        try:
            for args, kwargs in pending:
                stop = kwargs.pop("_status_count")
                for status in statuses[applied:stop]:
                    self._status_position += 1
                    self._apply_status_notification(*status)
                applied = stop
                kwargs["_from_pending_transaction_event"] = True
                try:
                    self.on_transaction_event(*args, **kwargs)
                except (TypeError, ValueError, KeyError, AttributeError, OverflowError):
                    _LOGGER.warning("%s: malformed buffered transaction event", self.id)
            for status in statuses[applied:]:
                self._status_position += 1
                self._apply_status_notification(*status)
        finally:
            self._replaying_transaction_events = False
        if pending or statuses:
            # One refresh for the whole replay; the events themselves are
            # kept from scheduling their own.
            self.hass.async_create_task(self.update(self.settings.cpid))

    def _flush_pending_transaction_events(self) -> None:
        """Replay buffered events as soon as a canonical map is available."""
        if not self._ensure_connector_map():
            return
        self._drain_pending_transaction_events()

    def _settle_inventory_boundary(self) -> None:
        """Close the inventory window and replay everything held for it.

        With a map (even a partial one) connector messages route through it;
        without one they take _pair_to_global's dynamic allocation, so the
        first charger-reported pair becomes connector 1.
        """
        self._inventory_mapping_pending = False
        if self._inventory:
            self._build_connector_map()
        self._drain_pending_transaction_events()

    def _total_connectors(self) -> int:
        """Total physical connectors across all EVSE."""
        if not self._inventory:
            return 0
        return sum(self._inventory.connector_count or [0])

    async def async_update_device_info_v201(self, boot_info: dict):
        """Update device info asynchronuously."""

        _LOGGER.debug("Updating device info %s: %s", self.settings.cpid, boot_info)
        await self.async_update_device_info(
            boot_info.get("serial_number", None),
            boot_info.get("vendor_name", None),
            boot_info.get("model", None),
            boot_info.get("firmware_version", None),
        )

    async def _get_inventory(self):
        if self._wait_inventory is not None:
            # Capability consumers must wait for the single owner rather than
            # read an empty or half-streamed report. In particular, returning
            # here can make a managed rate request send amps just before the
            # owner learns that the station supports watts only.
            owner = self._wait_inventory
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(owner.wait(), self._response_timeout)
            return
        if self._inventory is not None:
            # With no attempt in flight, none is coming to settle the mapping
            # window, so settle it here: a reconnect can re-arm the window
            # after an earlier attempt already cached the report, and anything
            # held for it would otherwise wait forever. While an attempt is
            # still streaming its parts the report is partial, so the settle
            # stays with that owner.
            self._settle_inventory_boundary()
            return
        self._wait_inventory = asyncio.Event()
        owner = self._wait_inventory
        req = call.GetBaseReport(1, "FullInventory")
        resp: call_result.GetBaseReport | None = None
        try:
            try:
                resp = await self.call(req)
            except ocpp.exceptions.NotImplementedError:
                self._inventory = InventoryReport()
            except OCPPError:
                self._inventory = None
            if (resp is not None) and (resp.status == "Accepted"):
                # A charger that accepts GetBaseReport but never finishes
                # reporting must not abort post_connect: swallowing the
                # timeout lets get_number_of_connectors fall back to one
                # connector below. Accepted trade-off: parts that did arrive
                # may yield a partial inventory, and since a same-version
                # reconnect reuses this ChargePoint, anything wrong with it
                # persists until the integration is reloaded.
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(
                        self._wait_inventory.wait(), self._response_timeout
                    )
        finally:
            # Release ownership on EVERY exit. The request itself can raise
            # something the handlers above don't cover - the ocpp library's
            # response timeout is a bare TimeoutError, and the task can be
            # cancelled - and now that an in-flight event turns other callers
            # away, leaking it set would make every future attempt silently
            # return forever.
            if self._wait_inventory is owner:
                self._wait_inventory = None
            # However this attempt ended - final report received, timed out,
            # refused, unsupported, or an escaping exception - it is over,
            # and nothing else will drain the statuses buffered while it ran:
            # on_report's flush only fires when a final part arrives, a
            # timed-out partial report that yielded SOME connectors bypasses
            # the zero-connector fallback entirely, and on a persistently
            # failing charger the next attempt would strand them again. Drain
            # inside the finally so this really is the one point every
            # outcome passes through. With a map (even a partial one),
            # connector messages route through it; without one they take
            # _pair_to_global's dynamic allocation, so the first
            # charger-reported pair becomes connector 1. (Station-level
            # statuses never buffer - on_status_notification applies them
            # immediately - so only real connector pairs pass through here.)
            # A concurrent second caller (boot notification racing the 10s
            # monitor backstop) waits on the owner's event above, so it cannot
            # drain a half-streamed report into a dynamic map that the real
            # inventory could then not replace.
            try:
                self._settle_inventory_boundary()
            finally:
                # A refusal, unsupported request, exception or cancellation
                # has no final NotifyReport to wake callers sharing this
                # attempt. Always publish completion, even if replaying a
                # buffered charger message itself fails.
                owner.set()

    async def get_number_of_connectors(self) -> int:
        """Return number of connectors on this charger.

        Some chargers (e.g. FoxESS A-series, issue #2008) answer
        GetBaseReport with an inventory that omits their EVSE/Connector
        components - only a charging-station-level ``evse.id=0`` entry is
        reported - so the inventory yields 0 connectors even though the
        charger clearly has one (its StatusNotification reports
        evseId=1/connectorId=1). Chargers that cannot answer GetBaseReport at
        all land in the same place.

        Returning 0 left the base post_connect connector-slot init loop
        empty, so session metrics (Time.Session, Session.Energy, meter_start)
        never received their units - raising a spurious `units_changed`
        repair when a charger switches between OCPP 1.6 and 2.0.1 - and the
        EVSE<->global connector map could never be built, so buffered
        StatusNotifications were held forever.

        Such a charger is exposed as one logical connector, matching the
        OCPP 1.6 path which already defaults to 1. No topology is invented:
        statuses route through _pair_to_global's existing dynamic
        allocation, so the first charger-reported pair becomes connector 1.

        Accepted limitation: a genuine multi-connector charger with an
        unusable inventory is exposed as a single connector - discovering
        more would require growing entities after setup. Statuses for a
        second pair route to an index with no entity behind it; harmless.
        A same-version reconnect reuses this ChargePoint and its maps, so
        anything imperfect here persists until the integration is reloaded
        (or the charger starts reporting a usable inventory and Home
        Assistant is restarted).
        """
        await self._get_inventory()
        total = self._total_connectors()
        if total == 0:
            # Buffered statuses are drained by the owning attempt when it
            # settles (see _get_inventory); a concurrent second caller can
            # reach this floor while that attempt is still in flight, and
            # correctly leaves them for the owner. Only the count needs
            # flooring here.
            total = DEFAULT_NUM_CONNECTORS
        return total

    async def set_standard_configuration(self):
        """Send configuration values to the charger."""
        req = call.SetVariables(
            [
                {
                    "component": {"name": "SampledDataCtrlr"},
                    "variable": {"name": "TxUpdatedInterval"},
                    "attribute_value": str(self.settings.meter_interval),
                }
            ]
        )
        await self.call(req)

    async def get_supported_measurands(self) -> str:
        """Get comma-separated list of measurands supported by the charger."""
        await self._get_inventory()
        if self._inventory:
            measurands: str = ",".join(
                measurand.value for measurand in self._inventory.tx_updated_measurands
            )
            if not measurands:
                # Nothing to go on. Writing an empty list would clear whatever
                # the charger is configured to report, disabling every meter
                # value inside TransactionEvent, and it persists on the
                # charger. Return the configured value unchanged so the config
                # entry is not overwritten either - post_connect stores this
                # result in monitored_variables and reloads the entry when it
                # differs, and sensor.py builds no measurand sensors from "".
                _LOGGER.warning(
                    "No measurands could be resolved for '%s'; leaving the "
                    "charger and the configured measurands untouched",
                    self.id,
                )
                return self.settings.monitored_variables or ""
            if self._inventory.tx_updated_measurands_rank < 2:
                # Anything short of a charging-station-level advertised list
                # describes either the charger's current configuration or a
                # single EVSE, while this SetVariables targets the station.
                # Writing it back could only narrow the station's settings.
                # Report it to Home Assistant, but leave the charger alone.
                _LOGGER.debug(
                    "Measurands for '%s' came from the charger's current "
                    "configuration; not writing them back",
                    self.id,
                )
                return measurands
            req = call.SetVariables(
                [
                    {
                        "component": {"name": "SampledDataCtrlr"},
                        "variable": {"name": "TxUpdatedMeasurands"},
                        "attribute_value": measurands,
                    }
                ]
            )
            await self.call(req)
            return measurands
        return ""

    async def get_supported_features(self) -> Profiles:
        """Get feature profiles supported by the charger."""
        await self._get_inventory()
        features = Profiles.CORE
        if self._inventory and self._inventory.smart_charging_available:
            features |= Profiles.SMART
        if self._inventory and self._inventory.reservation_available:
            features |= Profiles.RES
        if self._inventory and self._inventory.local_auth_available:
            features |= Profiles.AUTH

        # Mirrors the OCPP 1.6 path. SmartChargingCtrlr/Available is optional
        # in OCPP 2.0.1, so a charger can implement smart charging and still
        # not advertise it, leaving the profile off. This override lets the
        # user restore it, and is the only escape hatch when detection fails.
        if self.settings.force_smart_charging:
            _LOGGER.warning("Force Smart Charging feature profile")
            features |= Profiles.SMART

        # SmartChargingCtrlr/Available is optional, so a charger can implement
        # smart charging and never advertise it - the FoxESS A-series reports
        # ProfileStackLevel, RateUnit and PeriodsPerSchedule but no Available.
        # Absence is not a denial, so resolve it by asking. GetCompositeSchedule
        # is read-only, unlike SetChargingProfile, which would mutate charger
        # state on every connect. Any answer at all proves the message is
        # implemented: Rejected is a legitimate reply to a schedule request the
        # charger cannot compute, and says nothing about support. Only a
        # CallError, which is how an unimplemented message comes back, denies it.
        if (Profiles.SMART not in features) and (
            self._inventory is None or self._inventory.smart_charging_available is None
        ):
            schedule_req = call.GetCompositeSchedule(60, 0)
            try:
                await self.call(schedule_req)
                features |= Profiles.SMART
            except OCPPError as e:
                _LOGGER.info("Smart charging not supported: %s", e)
            except TimeoutError:
                _LOGGER.warning(
                    "No response to GetCompositeSchedule probe, assuming no SMART"
                )

        fw_req = call.UpdateFirmware(
            1,
            {
                "location": "dummy://dummy",
                "retrieveDateTime": datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "signature": "☺",
            },
        )
        # A probe that goes unanswered has to cost only its own profile. The
        # ocpp library raises asyncio.TimeoutError rather than an OCPPError
        # when a charger never replies, so catching OCPPError alone let that
        # escape get_supported_features, past the assignment in
        # fetch_supported_features, into post_connect's bare handler - leaving
        # every profile off, including SMART, and no feature metric at all.
        try:
            await self.call(fw_req)
            features |= Profiles.FW
        except OCPPError as e:
            _LOGGER.info("Firmware update not supported: %s", e)
        except TimeoutError:
            _LOGGER.warning("No response to UpdateFirmware probe, assuming no FW")

        trigger_req = call.TriggerMessage("StatusNotification")
        try:
            await self.call(trigger_req)
            features |= Profiles.REM
        except OCPPError as e:
            _LOGGER.info("TriggerMessage not supported: %s", e)
        except TimeoutError:
            _LOGGER.warning("No response to TriggerMessage probe, assuming no REM")

        return features

    async def trigger_status_notification(self):
        """Trigger status notifications for all connectors."""
        if not self._inventory:
            return
        for evse_id in range(1, self._inventory.evse_count + 1):
            for connector_id in range(
                1, self._inventory.connector_count[evse_id - 1] + 1
            ):
                req = call.TriggerMessage(
                    "StatusNotification",
                    evse={"id": evse_id, "connector_id": connector_id},
                )
                await self.call(req)

    async def clear_profile(self, conn_id: int | None = None) -> bool:
        """Clear all charging profiles.

        conn_id is accepted for protocol-agnostic callers but is ignored here:
        OCPP 2.0.1 clears station-wide profiles and does not filter by
        connector.

        Returns True when the charger accepted, or reported it had nothing to
        clear - Unknown means the end state we wanted already holds. Mirrors
        ocppv16.clear_profile, and lets set_charge_rate avoid claiming success
        for a clear the charger refused.
        """
        req: call.ClearChargingProfile = call.ClearChargingProfile(
            None,
            {
                "charging_profile_purpose": ChargingProfilePurposeEnumType.charging_station_max_profile.value
            },
        )
        resp: call_result.ClearChargingProfile = await self.call(req)
        return resp.status in (
            ClearChargingProfileStatusEnumType.accepted,
            ClearChargingProfileStatusEnumType.unknown,
        )

    async def get_composite_schedule(
        self, conn_id: int, duration: int, charging_rate_unit: str | None
    ) -> dict:
        """Map the HA connector to its EVSE, reserving zero for the station."""
        evse_id = 0
        if conn_id:
            # Building a map between NotifyReport parts can freeze the wrong EVSE order.
            if self._connector_map_is_pending() or conn_id not in self._global_to_evse:
                raise ServiceValidationError(f"No known EVSE for connector {conn_id}")
            evse_id, _ = self._global_to_evse[conn_id]
        req = call.GetCompositeSchedule(
            evse_id=evse_id,
            duration=duration,
            charging_rate_unit=ChargingRateUnitEnumType(charging_rate_unit)
            if charging_rate_unit
            else None,
        )
        resp = await self.call(req, suppress=False)
        schedule = resp.schedule
        if schedule is not None and schedule["evse_id"] != evse_id:
            raise HomeAssistantError("The charger returned a schedule for another EVSE")
        return {
            "status": resp.status,
            "connector_id": conn_id,
            "evse_id": evse_id,
            "schedule_start": schedule["schedule_start"] if schedule else None,
            "charging_schedule": schedule,
            "status_info": resp.status_info,
            "custom_data": resp.custom_data,
        }

    async def prepare_session_limit(
        self,
        connector_id: int,
        limit_amps: float,
        *,
        source_watts: float | None = None,
    ) -> dict:
        """Resolve 2.0.1 smart-charging capabilities for a session profile."""
        await self._get_inventory()
        units = self._inventory.charging_rate_units if self._inventory else frozenset()
        voltage = self._line_voltage(connector_id)
        phases = self._phase_count(connector_id)
        # Unknown capability retains today's amp behaviour. Only an explicit
        # W-only report authorizes automatic conversion.
        watts_only = units == {ChargingRateUnitEnumType.watts.value}
        supports_watts = ChargingRateUnitEnumType.watts.value in units
        if source_watts is not None and supports_watts:
            unit = ChargingRateUnitEnumType.watts.value
            value = float(source_watts)
            amps = round(value / (voltage * phases), 1)
        elif watts_only:
            unit = ChargingRateUnitEnumType.watts.value
            value = self._amps_to_watts(float(limit_amps), connector_id)
            amps = float(limit_amps)
        else:
            unit = ChargingRateUnitEnumType.amps.value
            amps = (
                round(float(source_watts) / (voltage * phases), 1)
                if source_watts is not None
                else float(limit_amps)
            )
            value = amps
        evse_id, connector = self._global_to_pair(int(connector_id))
        stack = (
            self._inventory.profile_stack_level
            if self._inventory and self._inventory.profile_stack_level is not None
            else 0
        )
        converted = source_watts is not None or watts_only
        return {
            "unit": unit,
            "value": value,
            "amps": amps,
            "stack_level": max(0, int(stack)),
            "target": (evse_id, connector),
            "evse_id": evse_id,
            "conversion_voltage": voltage if converted else None,
            "conversion_phases": phases if converted else None,
        }

    def build_session_limit_request(
        self,
        connector_id: int,
        transaction_id: int | str,
        profile_id: int,
        prepared: dict,
    ):
        """Build a transaction-bound 2.0.1 TxProfile."""
        schedule = {
            "id": 1,
            "charging_rate_unit": prepared["unit"],
            "charging_schedule_period": [
                {"start_period": 0, "limit": prepared["value"]}
            ],
        }
        profile = {
            "id": int(profile_id),
            "stack_level": int(prepared["stack_level"]),
            "charging_profile_purpose": ChargingProfilePurposeEnumType.tx_profile.value,
            "charging_profile_kind": ChargingProfileKindEnumType.relative.value,
            "transaction_id": str(transaction_id),
            "charging_schedule": [schedule],
        }
        return call.SetChargingProfile(int(prepared["evse_id"]), profile)

    def session_default_target_known(self, connector_id: int) -> bool:
        """Only a reported mapping; _global_to_pair would guess EVSE n."""
        return (
            self._ensure_connector_map() and int(connector_id) in self._global_to_evse
        )

    def build_session_default_request(
        self,
        connector_id: int,
        profile_id: int,
        prepared: dict,
    ):
        """Build a Relative 2.0.1 TxDefaultProfile on the connector's EVSE.

        The same shape as 1.6: the stack level of the session TxProfile.
        """
        schedule = {
            "id": 1,
            "charging_rate_unit": prepared["unit"],
            "charging_schedule_period": [
                {"start_period": 0, "limit": prepared["value"]}
            ],
        }
        profile = {
            "id": int(profile_id),
            "stack_level": int(prepared["stack_level"]),
            "charging_profile_purpose": ChargingProfilePurposeEnumType.tx_default_profile.value,
            "charging_profile_kind": ChargingProfileKindEnumType.relative.value,
            "charging_schedule": [schedule],
        }
        return call.SetChargingProfile(int(prepared["evse_id"]), profile)

    async def set_station_charge_rate(
        self,
        limit_amps: int | float | None,
        limit_watts: int | float | None = None,
        conn_id: int = 0,
    ) -> bool:
        """Use the managed station limit for the Maximum Current entity.

        The station profile is always on evse_id 0, so conn_id is unused.
        """
        return await self.set_charge_rate(
            limit_amps=limit_amps, limit_watts=limit_watts, conn_id=0
        )

    async def set_charge_rate(
        self,
        limit_amps: int | None = None,
        limit_watts: int | None = None,
        conn_id: int = 0,
        profile: dict | None = None,
    ) -> bool:
        """Set a charging profile with defined limit (OCPP 2.x).

        - A caller-supplied ``profile`` is sent to the EVSE mapped from
          ``conn_id`` (0 = the Charging Station, evse_id 0); which EVSE is
          valid depends on the profile's purpose.
        - A managed ``limit_amps``/``limit_watts`` request below the maximum
          builds a ChargingStationMaxProfile. OCPP 2.0.1 requires that profile
          on evse_id 0, so ``conn_id`` is not used for it. This mirrors 1.6,
          which sends its ChargePointMaxProfile on connector 0.
        - A request at or above the maximum, or with no limit at all, clears
          the station profile with ClearChargingProfile instead of sending one.

        Returns whether the charger honoured the request. Callers treat the
        result as a success flag - number.py logs a rejection when it is
        falsy - so a path that succeeded must say so, and one that cleared a
        profile must report what the charger made of that rather than assume.
        A refused SetChargingProfile still raises HomeAssistantError, which
        carries the charger's own status message.
        """

        if profile is not None:
            # A caller-supplied profile is an escape hatch: its purpose decides
            # which EVSE is valid, so honour the requested connector's mapping.
            evse_target = 0
            if conn_id and conn_id > 0:
                with contextlib.suppress(Exception):
                    evse_target, _ = self._global_to_pair(int(conn_id))
            req = call.SetChargingProfile(evse_target, profile)
            resp: call_result.SetChargingProfile = await self.call(req)
            if resp.status != ChargingProfileStatusEnumType.accepted:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="set_charge_rate_error",
                    translation_placeholders={
                        "message": f"{str(resp.status)}: {str(resp.status_info)}"
                    },
                )
            return True

        # Removing the limit is a successful outcome too: a request at or above
        # the maximum means "no restriction", not a failure to apply one. The
        # amp threshold is the configured maximum because that is what bounds
        # number.<cpid>_maximum_current. Removing the managed station limit
        # needs no capability information, so resolve these cases before the
        # report refresh: a charger that accepts GetBaseReport but never
        # completes it must not delay the clear for the whole response timeout.
        if limit_watts is not None:
            if float(limit_watts) >= 22000:
                return await self.clear_profile()
        elif limit_amps is not None:
            if float(limit_amps) >= float(self.settings.max_current):
                return await self.clear_profile()
        else:
            return await self.clear_profile()

        # A boot discards the cached report and an established connection does
        # not run post_connect again, so refresh on use: otherwise a W-only
        # station is sent amps after a reboot. A failed refresh keeps today's
        # amp default rather than blocking the request.
        try:
            await self._get_inventory()
        except Exception as ex:
            _LOGGER.debug(
                "%s: inventory refresh before set_charge_rate failed: %s", self.id, ex
            )
        allowed_units = (
            self._inventory.charging_rate_units if self._inventory else frozenset()
        )
        watts_only = allowed_units == {ChargingRateUnitEnumType.watts.value}
        amps_only = allowed_units == {ChargingRateUnitEnumType.amps.value}

        if limit_watts is not None:
            if amps_only:
                period_limit = self._watts_to_amps(float(limit_watts), conn_id)
                unit_value = ChargingRateUnitEnumType.amps.value
            else:
                # Preserve caller-supplied watts whenever the charger permits
                # watts, rather than round-tripping through amps.
                period_limit = int(limit_watts)
                unit_value = ChargingRateUnitEnumType.watts.value

        elif limit_amps is not None:
            if watts_only:
                period_limit = self._amps_to_watts(float(limit_amps), conn_id)
                unit_value = ChargingRateUnitEnumType.watts.value
            else:
                period_limit = (
                    int(limit_amps)
                    if float(limit_amps).is_integer()
                    else float(limit_amps)
                )
                unit_value = ChargingRateUnitEnumType.amps.value

        schedule: dict = {
            "id": 1,
            "charging_rate_unit": unit_value,
            "charging_schedule_period": [{"start_period": 0, "limit": period_limit}],
        }
        if self.settings.charge_point_max_profile_absolute:
            charging_profile_kind = ChargingProfileKindEnumType.absolute.value
            schedule["start_schedule"] = STATION_MAX_PROFILE_ABSOLUTE_START
        else:
            charging_profile_kind = ChargingProfileKindEnumType.relative.value

        charging_profile: dict = {
            "id": 1,
            "stack_level": 0,
            "charging_profile_purpose": ChargingProfilePurposeEnumType.charging_station_max_profile.value,
            "charging_profile_kind": charging_profile_kind,
            "charging_schedule": [schedule],
        }

        # ChargingStationMaxProfile describes the whole station and OCPP 2.0.1
        # requires it on evseId 0, so conn_id has no meaning for it. 1.6 sends
        # its ChargePointMaxProfile on connector 0 for the same reason.
        req: call.SetChargingProfile = call.SetChargingProfile(0, charging_profile)
        resp: call_result.SetChargingProfile = await self.call(req)
        if resp.status != ChargingProfileStatusEnumType.accepted:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="set_charge_rate_error",
                translation_placeholders={
                    "message": f"{str(resp.status)}: {str(resp.status_info)}"
                },
            )
        return True

    async def set_availability(self, state: bool = True, connector_id: int | None = 0):
        """Change availability."""
        status = (
            OperationalStatusEnumType.operative.value
            if state
            else OperationalStatusEnumType.inoperative.value
        )
        if not connector_id:
            await self.call(call.ChangeAvailability(status))
            return

        evse_id = None
        with contextlib.suppress(Exception):
            evse_id, _ = self._global_to_pair(int(connector_id))

        if evse_id:
            await self.call(call.ChangeAvailability(status, evse={"id": evse_id}))
        else:
            await self.call(call.ChangeAvailability(status))

    async def start_transaction(self, connector_id: int = 1) -> bool:
        """Remote start a transaction."""
        evse_id = connector_id
        if connector_id and connector_id > 0:
            evse_id, _ = self._global_to_pair(connector_id)

        req: call.RequestStartTransaction = call.RequestStartTransaction(
            evse_id=evse_id,
            id_token={
                "id_token": self._remote_id_tag,
                "type": IdTokenEnumType.central.value,
            },
            remote_start_id=1,
        )
        resp: call_result.RequestStartTransaction = await self.call(req)
        return resp.status == RequestStartStopStatusEnumType.accepted.value

    async def stop_transaction(self, connector_id: int | None = None) -> bool:
        """Request remote stop of current transaction.

        If connector_id is provided, only stop the transaction running on that EVSE.
        If connector_id is None, stop the first active transaction found (legacy behavior).
        """
        await self._get_inventory()

        # Determine total EVSEs (connectors) if available
        total = int(self._total_connectors() or 1)

        tx_id: str | None = None

        if connector_id is not None:
            # Per-connector stop: do NOT fall back to other EVSEs
            evse = int(connector_id)
            if evse < 1 or evse > total:
                _LOGGER.info("Requested EVSE %s is out of range (1..%s)", evse, total)
                return False
            val = self._metrics[(evse, csess.transaction_id)].value
            tx_id = str(val) if val else None
        else:
            # Global stop: find the first active transaction across EVSEs
            for evse in range(1, total + 1):
                val = self._metrics[(evse, csess.transaction_id)].value
                if val:
                    tx_id = str(val)
                    break

        if not tx_id:
            _LOGGER.info("No active transaction found to stop")
            return False

        req: call.RequestStopTransaction = call.RequestStopTransaction(
            transaction_id=tx_id
        )
        resp: call_result.RequestStopTransaction = await self.call(req)
        return resp.status == RequestStartStopStatusEnumType.accepted.value

    async def reset(self, typ: str = ""):
        """Hard reset charger unless soft reset requested."""
        req: call.Reset = call.Reset(ResetEnumType.immediate)
        resp = await self.call(req)
        if resp.status != ResetStatusEnumType.accepted.value:
            status_suffix: str = f": {resp.status_info}" if resp.status_info else ""
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="ocpp_call_error",
                translation_placeholders={"message": resp.status + status_suffix},
            )

    @staticmethod
    def _parse_ocpp_key(key: str) -> tuple:
        try:
            [c, v] = key.split("/")
        except ValueError:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="invalid_ocpp_key",
            )
        [cname, paren, cinstance] = c.partition("(")
        cinstance = cinstance.partition(")")[0]
        [vname, paren, vinstance] = v.partition("(")
        vinstance = vinstance.partition(")")[0]
        component: dict = {"name": cname}
        if cinstance:
            component["instance"] = cinstance
        variable: dict = {"name": vname}
        if vinstance:
            variable["instance"] = vinstance
        return component, variable

    async def get_configuration(self, key: str = "") -> str | None:
        """Get Configuration of charger for supported keys else return None."""
        component, variable = self._parse_ocpp_key(key)
        req: call.GetVariables = call.GetVariables(
            [{"component": component, "variable": variable}]
        )
        try:
            resp: call_result.GetVariables = await self.call(req)
        except Exception as e:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="ocpp_call_error",
                translation_placeholders={"message": str(e)},
            )
        result: dict = resp.get_variable_result[0]
        if result["attribute_status"] != GetVariableStatusEnumType.accepted:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="get_variables_error",
                translation_placeholders={"message": str(result)},
            )
        return result["attribute_value"]

    async def configure(self, key: str, value: str) -> SetVariableResult:
        """Configure charger by setting the key to target value."""
        component, variable = self._parse_ocpp_key(key)
        req: call.SetVariables = call.SetVariables(
            [{"component": component, "variable": variable, "attribute_value": value}]
        )
        try:
            resp: call_result.SetVariables = await self.call(req)
        except Exception as e:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="ocpp_call_error",
                translation_placeholders={"message": str(e)},
            )
        result: dict = resp.set_variable_result[0]
        if result["attribute_status"] == SetVariableStatusEnumType.accepted:
            return SetVariableResult.accepted
        elif result["attribute_status"] == SetVariableStatusEnumType.reboot_required:
            return SetVariableResult.reboot_required
        else:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="set_variables_error",
                translation_placeholders={"message": str(result)},
            )

    @on(Action.boot_notification)
    def on_boot_notification(self, charging_station, reason, **kwargs):
        """Perform OCPP callback."""
        resp = call_result.BootNotification(
            current_time=datetime.now(tz=UTC).isoformat(),
            interval=10,
            status="Accepted",
        )

        self.hass.async_create_task(
            self.async_update_device_info_v201(charging_station)
        )
        self._inventory = None
        # An initial boot is followed by post_connect's inventory request. A
        # later boot on an already configured connection is not, so waiting in
        # that case would strand events forever on chargers whose inventory is
        # unusable.
        self._inventory_mapping_pending = not self.post_connect_success
        # Transaction ids are charger-defined strings and may be reused after
        # a boot. Ordering history from the preceding charger generation must
        # not reject the new transaction as a replay.
        self._tx_event_state.clear()
        self._deferred_events.clear()
        self._faulted_meters.clear()
        self._fault_position.clear()
        self._history_truncated = False
        connector_ids = set(self._tx_start_time) | set(self._tx_last_seen)
        for connector_id in self._global_to_evse:
            transaction = self._metrics.get((connector_id, csess.transaction_id))
            if transaction is not None and transaction.value not in (None, ""):
                connector_ids.add(connector_id)
        # The clock may restart behind its previous value, so the bound that
        # judges replayed history must not outlive the generation that set it.
        # Retiring a displayed target must not forget its replay guard on
        # the very next boot. Refresh active IDs in bounded insertion order.
        for index in connector_ids:
            if tx := self.session_transaction_id(index):
                previous = self._preboot_ids.pop(tx, None)
                self._preboot_ids[tx] = self._tx_last_seen.get(index, previous)
        while len(self._preboot_ids) > _MAX_ORDERING_RECORDS:
            self._preboot_ids.pop(next(iter(self._preboot_ids)))
        self._tx_last_seen.clear()
        self._replay_cutoff.clear()
        self._pending_status_notifications.clear()
        # A transaction id can be reused in this new charger generation, and
        # the charger's clock and energy register can restart behind their old
        # values. Keep the id available for a remote stop, but do not attach
        # the preceding generation's timer, token or meter baseline to the next
        # online event carrying that same id.
        self._tx_start_time.clear()
        for connector_id in connector_ids:
            for measurand in {
                csess.meter_start,
                csess.session_energy,
                csess.session_time,
            }:
                metric = self._metrics.get((connector_id, measurand))
                if metric is not None:
                    metric.value = None
            id_tag = self._metrics.get((connector_id, cstat.id_tag))
            if id_tag is not None:
                id_tag.value = ""
        self._pending_transaction_events.clear()
        self._pending_transaction_overflow_logged = False
        self.received_boot_notification = True
        self._register_boot_notification()
        return resp

    @on(Action.heartbeat)
    def on_heartbeat(self, **kwargs):
        """Perform OCPP callback."""
        # Mirrors the OCPP 1.6 handler: record the heartbeat and push the
        # entities, so sensor.<cpid>_heartbeat tracks the charger. Without
        # the write the sensor keeps whatever an earlier session left -
        # heartbeats were answered here but recorded nowhere.
        now = datetime.now(tz=UTC)
        self._metrics[(0, cstat.heartbeat)].value = now
        self._async_refresh_metric_entities([cstat.heartbeat])
        # Deliberately not mirrored: 1.6 replies with whole seconds
        # (strftime %H:%M:%SZ); 2.0.1 keeps its pre-existing isoformat
        # reply, microseconds and all - both are valid RFC 3339.
        return call_result.Heartbeat(current_time=now.isoformat())

    def _report_evse_status(
        self,
        evse_id: int,
        evse_status_v16: ChargePointStatusv16,
        connector_id: int | None = None,
    ):
        """Report EVSE-level status on the global connector.

        With a connector_id the same value is also recorded against that
        connector. StatusNotification reports occupancy rather than charging
        state, so Charging/SuspendedEV/SuspendedEVSE can only reach the
        per-connector metric from TransactionEvent - and without them
        switch.charge_control, whose condition is written in those terms,
        can never read on.
        """
        if evse_id >= 1:
            self._evse_status_v16[evse_id] = evse_status_v16
        derived = self._derive_station_status()
        self._metrics[(0, cstat.status_connector)].value = (
            derived if derived is not None else evse_status_v16.value
        )
        if connector_id is not None and evse_id >= 1 and connector_id >= 1:
            # Same guard as _apply_status_notification: a degenerate pair would
            # have _pair_to_global allocate a phantom connector and strand the
            # real one, so it must not reach the metric from here either.
            global_idx = self._pair_to_global(evse_id, connector_id)
            self._metrics[
                (global_idx, cstat.status_connector)
            ].value = evse_status_v16.value
        if not self._replaying_transaction_events:
            self.hass.async_create_task(self.update(self.settings.cpid))

    @on(Action.status_notification)
    def on_status_notification(
        self,
        timestamp: str,
        connector_status: str,
        evse_id: int,
        connector_id: int,
        **kwargs,
    ):
        """Perform OCPP callback.

        ``**kwargs`` absorbs optional OCPP fields such as ``custom_data``
        (e.g. KEBA sends ``customData: {vendorId: ...}``). Without it the
        ocpp library raises TypeError and the CSMS replies InternalError.
        """
        # Station-level (0, 0) and malformed ids never route through the
        # connector map, so they are applied immediately: buffering them on a
        # charger whose inventory yields no map would strand them - and the
        # chargers that send station-level statuses (e.g. FoxESS A-series)
        # are exactly the ones with such inventories.
        if evse_id >= 1 and connector_id >= 1 and self._connector_map_is_pending():
            # No inventory-derived map, and either the initial inventory
            # boundary has not settled or a later attempt is in flight
            # (stop_transaction re-fetches when none is cached): hold the
            # status so it cannot poison a map whose real report is still on
            # its way.
            # _get_inventory drains this buffer when the attempt ends, however
            # it ends, so nothing held here can be stranded.
            #
            # Once the inventory boundary has settled and no attempt is
            # running, a missing map means the inventory is unusable and no
            # flush is coming - fall through and let _pair_to_global's
            # dynamic allocation route it instead of buffering it forever.
            self._pending_status_notifications.append(
                (timestamp, connector_status, evse_id, connector_id)
            )
            return call_result.StatusNotification()

        if evse_id >= 1 and connector_id >= 1:
            self._status_position += 1
        self._apply_status_notification(
            timestamp, connector_status, evse_id, connector_id
        )
        self.hass.async_create_task(self.update(self.settings.cpid))
        return call_result.StatusNotification()

    @on(Action.firmware_status_notification)
    def on_firmware_status_notification(self, **kwargs):
        """Perform OCPP callback."""
        return call_result.FirmwareStatusNotification()

    def _meter_session_start(self, connector_id: int) -> float | None:
        """Use the source time of the transaction's Started event."""
        started = self._tx_start_time.get(connector_id)
        return started.timestamp() if started is not None else None

    @on(Action.meter_values)
    def on_meter_values(self, **kwargs):
        """Perform OCPP callback."""
        return call_result.MeterValues()

    @on(Action.log_status_notification)
    def on_log_status_notification(self, **kwargs):
        """Perform OCPP callback."""
        return call_result.LogStatusNotification()

    @on(Action.notify_event)
    def on_notify_event(self, **kwargs):
        """Perform OCPP callback."""
        return call_result.NotifyEvent()

    @on(Action.notify_report)
    def on_report(self, request_id: int, generated_at: str, seq_no: int, **kwargs):
        """Handle OCPP 2.x inventory/report updates."""
        if self._wait_inventory is None:
            return call_result.NotifyReport()

        if self._inventory is None:
            self._inventory = InventoryReport()

        reports: list[dict] = kwargs.get("report_data", []) or []
        for report_data in reports:
            component: dict = report_data.get("component", {}) or {}
            variable: dict = report_data.get("variable", {}) or {}
            component_name: str = str(component.get("name", "") or "")
            variable_name: str = str(variable.get("name", "") or "")

            value: str | None = None
            for attr in report_data.get("variable_attribute", []) or []:
                if ("type" not in attr) or (
                    str(attr.get("type", "")).casefold() == "actual"
                ):
                    if "value" in attr:
                        v = attr.get("value")
                        value = str(v) if v is not None else None
                        break

            bool_value: bool = False
            if value is not None and str(value).strip():
                bool_value = str(value).strip().casefold() == "true"

            if (component_name == "SmartChargingCtrlr") and (
                variable_name == "Available"
            ):
                self._inventory.smart_charging_available = bool_value
                continue
            if component_name == "SmartChargingCtrlr" and variable_name == "RateUnit":
                characteristics: dict = (
                    report_data.get("variable_characteristics", {}) or {}
                )
                # The actual value lists the units the station supports. The
                # characteristics' valuesList is the variable's whole domain,
                # "A,W" on every compliant station, so it only stands in when
                # no value was reported.
                raw_units = str(value or characteristics.get("values_list") or "")
                units = {
                    token.strip().upper()
                    for token in raw_units.replace(";", ",").split(",")
                    if token.strip().upper() in {"A", "W"}
                }
                self._inventory.charging_rate_units = frozenset(units)
                continue
            if (
                component_name == "SmartChargingCtrlr"
                and variable_name == "ProfileStackLevel"
            ):
                try:
                    parsed_stack = int(str(value).strip())
                except (TypeError, ValueError):
                    parsed_stack = None
                if parsed_stack is not None and parsed_stack >= 0:
                    self._inventory.profile_stack_level = parsed_stack
                continue
            if (component_name == "ReservationCtrlr") and (
                variable_name == "Available"
            ):
                self._inventory.reservation_available = bool_value
                continue
            if (component_name == "LocalAuthListCtrlr") and (
                variable_name == "Available"
            ):
                self._inventory.local_auth_available = bool_value
                continue

            if (component_name == "EVSE") and ("evse" in component):
                evse_id = int(component["evse"].get("id", 0) or 0)
                if evse_id > 0:
                    self._inventory.evse_count = max(
                        self._inventory.evse_count, evse_id
                    )
                    if (
                        len(self._inventory.connector_count)
                        < self._inventory.evse_count
                    ):
                        self._inventory.connector_count += [0] * (
                            self._inventory.evse_count
                            - len(self._inventory.connector_count)
                        )
                continue

            if (
                (component_name == "Connector")
                and ("evse" in component)
                and ("connector_id" in component["evse"])
            ):
                evse_id = int(component["evse"].get("id", 0) or 0)
                conn_id = int(component["evse"].get("connector_id", 0) or 0)
                if evse_id > 0 and conn_id > 0:
                    self._inventory.evse_count = max(
                        self._inventory.evse_count, evse_id
                    )
                    if (
                        len(self._inventory.connector_count)
                        < self._inventory.evse_count
                    ):
                        self._inventory.connector_count += [0] * (
                            self._inventory.evse_count
                            - len(self._inventory.connector_count)
                        )
                    self._inventory.connector_count[evse_id - 1] = max(
                        self._inventory.connector_count[evse_id - 1], conn_id
                    )
                continue

            if (component_name == "SampledDataCtrlr") and (
                variable_name == "TxUpdatedMeasurands"
            ):
                characteristics: dict = (
                    report_data.get("variable_characteristics", {}) or {}
                )
                # valuesList is optional in OCPP 2.0.1, so a charger need not
                # advertise the measurands it supports. Fall back to the ones
                # it is currently configured to report - the variable's actual
                # value, which arrives in this same report - rather than
                # treating the omission as "no measurands".
                values: str = str(characteristics.get("values_list", "") or "")
                advertised: bool = bool(values.strip())
                if not advertised:
                    values = str(value or "")
                meas_list = [
                    s.strip() for s in values.split(",") if s is not None and s.strip()
                ]
                parsed: list[MeasurandEnumType] = []
                for s in meas_list:
                    try:
                        parsed.append(MeasurandEnumType(s))
                    except ValueError:
                        # Two sources feed this list, so a value the enum does
                        # not know must not abort the whole report. Dropping it
                        # does mean the list no longer describes the charger,
                        # which is why it is not authoritative below.
                        _LOGGER.debug(
                            "Ignoring unknown measurand '%s' from '%s'", s, self.id
                        )
                # Only an advertised valuesList we understood in full may be
                # written back. A list derived from the current value is the
                # charger's own configuration - writing it back is a no-op at
                # best - and a list that lost entries would narrow it.
                understood: bool = advertised and len(parsed) == len(meas_list)
                rank: int = 0
                if understood:
                    rank = 1 if "evse" in component else 2
                # SampledDataCtrlr is reportable per-EVSE and reports may be
                # chunked, so entries can arrive more than once and in any
                # order. Take a new list only when it is at least as
                # well-scoped, so ordering alone cannot decide what we hold -
                # or, via rank 2 below, what we write to the charger.
                if rank >= self._inventory.tx_updated_measurands_rank:
                    self._inventory.tx_updated_measurands = parsed
                    self._inventory.tx_updated_measurands_rank = rank
                continue

        if not kwargs.get("tbc", False):
            self._inventory_mapping_pending = False
            if hasattr(self, "_build_connector_map"):
                self._build_connector_map()
            if hasattr(self, "_flush_pending_status_notifications"):
                self._flush_pending_status_notifications()
            if hasattr(self, "_flush_pending_transaction_events"):
                self._flush_pending_transaction_events()
            self._wait_inventory.set()

        return call_result.NotifyReport()

    @on(Action.authorize)
    def on_authorize(self, id_token: dict, **kwargs):
        """Perform OCPP callback."""
        status: str = AuthorizationStatusEnumType.unknown.value
        token_type: str = id_token["type"]
        token: str = id_token["id_token"]
        if (
            (token_type == IdTokenEnumType.iso14443)
            or (token_type == IdTokenEnumType.iso15693)
            or (token_type == IdTokenEnumType.central)
        ):
            status = self.get_authorization_status(token)
        else:
            self.fire_authorization_event(token, status)
        return call_result.Authorize(id_token_info={"status": status})

    @staticmethod
    def _convert_samples(samples):
        """Convert sensor samples without letting a malformed unit abort replay."""
        measurands = []
        for sampled_value in samples:
            if not isinstance(sampled_value, dict) or "value" not in sampled_value:
                continue
            measurand: str = sampled_value.get(
                "measurand", MeasurandEnumType.energy_active_import_register.value
            )
            value: float = sampled_value["value"]
            if type(value) not in (int, float):
                continue
            context: str | None = sampled_value.get("context", None)
            phase: str | None = sampled_value.get("phase", None)
            location: str | None = sampled_value.get("location", None)
            unit_struct: dict = sampled_value.get("unit_of_measure", {})
            if not isinstance(unit_struct, dict):
                # The action rejects the entire timestamp. Do not let a
                # malformed unit interrupt the rest of inventory replay.
                continue
            unit: str | None = unit_struct.get("unit", None)
            multiplier: int = unit_struct.get("multiplier", 0)
            if type(multiplier) is not int:
                continue
            try:
                value *= 10.0**multiplier
                if not isfinite(value):
                    continue
            except OverflowError:
                continue
            measurands.append(
                MeasurandValue(measurand, value, phase, unit, context, location)
            )
        return measurands

    def _baseline_register(self, bucket):
        """Use a total or a complete, comparable set of phase registers."""
        energy = MeasurandEnumType.energy_active_import_register.value
        readings = [item for item in bucket if item.measurand == energy]
        totals = [item for item in readings if not item.phase]
        index = self._best_energy_index(totals)
        if index is not None:
            return totals[index]
        phases = {
            item.phase
            for item in readings
            if isinstance(item.phase, str) and item.phase
        }
        if phases in ({"L1"}, {"L1-N"}):
            index = self._best_energy_index(readings)
            return readings[index] if index is not None else None
        if phases not in ({"L1", "L2", "L3"}, {"L1-N", "L2-N", "L3-N"}):
            return None
        chosen = []
        for phase in sorted(phases):
            values = [item for item in readings if item.phase == phase]
            index = self._best_energy_index(values)
            if index is None:
                return None
            chosen.append(values[index])
        first = chosen[0]
        if not all(
            s.unit == first.unit
            and s.location == first.location
            and s.context == first.context
            for s in chosen
        ):
            return None
        total = sum(s.value for s in chosen)
        return replace(first, value=total, phase=None) if isfinite(total) else None

    def _set_meter_values(
        self,
        tx_event_type: str,
        meter_values: list[dict],
        evse_id: int,
        connector_id: int,
        *,
        applies_to_current_transaction: bool = True,
        baseline_only: bool = False,
    ):
        if not applies_to_current_transaction:
            # Metrics are current-state storage, not an event archive.  A
            # delayed sample for transaction A must not roll lifetime energy
            # (or any flow/session metric) back after transaction B has begun.
            return
        global_idx: int = self._pair_to_global(evse_id, connector_id)
        groups = [
            group
            for group in meter_values
            if isinstance(group, dict) and isinstance(group.get("sampled_value"), list)
        ]
        if len(groups) > 1:
            # Compare absolute source times; preserve wire order when a
            # malformed timestamp prevents ordering the batch.
            with contextlib.suppress(
                KeyError, TypeError, ValueError, OverflowError, OSError
            ):
                groups = sorted(
                    groups,
                    key=lambda group: datetime.fromisoformat(
                        group["timestamp"]
                    ).astimezone(UTC),
                )
        converted_values = [
            self._convert_samples(group["sampled_value"]) for group in groups
        ]

        if applies_to_current_transaction and (
            (tx_event_type == TransactionEventEnumType.started.value)
            or (
                (tx_event_type == TransactionEventEnumType.updated.value)
                and (self._metrics[(global_idx, csess.meter_start)].value is None)
            )
        ):
            if tx_event_type == TransactionEventEnumType.started.value:
                cast(
                    Metric, self._metrics[(global_idx, csess.meter_start)]
                ).value = None
                cast(
                    Metric, self._metrics[(global_idx, csess.session_energy)]
                ).value = None
            register = None
            zero_begin = None
            for bucket in converted_values:
                register = self._baseline_register(bucket)
                if register is not None:
                    break
                if tx_event_type != TransactionEventEnumType.started.value:
                    continue
                # Select begin registers with identical total and phase
                # rules without publishing them as periodic measurements.
                begin = self._baseline_register(
                    [
                        replace(sample, context=None)
                        for sample in bucket
                        if sample.context
                        == ReadingContextEnumType.transaction_begin.value
                    ]
                )
                if begin is not None:
                    if begin.value > 0:
                        register = begin
                        break
                    zero_begin = begin
            if register is None:
                register = zero_begin
            if register is not None:
                baseline = self._metrics[(global_idx, csess.meter_start)]
                baseline.value = cp.get_energy_kwh(register)
                baseline.unit = HA_ENERGY_UNIT

        if baseline_only:
            return
        self.process_measurands(
            converted_values, applies_to_current_transaction, global_idx
        )

        if (
            applies_to_current_transaction
            and tx_event_type == TransactionEventEnumType.ended.value
        ):
            measurands_in_tx: set[str] = set()
            tx_end_context = ReadingContextEnumType.transaction_end.value
            for meter_value in converted_values:
                for measurand_item in meter_value:
                    if measurand_item.context == tx_end_context:
                        measurands_in_tx.add(measurand_item.measurand)
            if self._inventory:
                for measurand in self._inventory.tx_updated_measurands:
                    if (
                        (measurand not in measurands_in_tx)
                        and ((global_idx, measurand) in self._metrics)
                        and not measurand.startswith("Energy")
                    ):
                        self._metrics[(global_idx, measurand)].value = 0

    def _transaction_owner(self, tx_id: str):
        """Only evidence since boot may bind a partial address to a live ID."""
        matches = [
            pair
            for index, pair in self._global_to_evse.items()
            if index in self._tx_last_seen
            and self.session_transaction_id(index) == tx_id
        ]
        return matches[0] if len(matches) == 1 else None

    def _retire_reused_id(self, tx_id, connector):
        """Invalidate a retained remote-stop target when an ID moves after boot."""
        for index in self._global_to_evse:
            if (
                index != connector
                and index not in self._tx_last_seen
                and (index, csess.transaction_id) in self._metrics
                and self.session_transaction_id(index) == tx_id
            ):
                cast(Metric, self._metrics[(index, csess.transaction_id)]).value = ""
                self._transaction_meter_values.pop(index, None)
                if not self._replaying_transaction_events:
                    self.hass.async_create_task(self.update(self.settings.cpid))

    def _remember_unmapped(self, tx_id, sequence, event_type, info, offline):
        """Keep ordering and state evidence without choosing a connector."""
        if not self._advance_transaction_event(
            tx_id, sequence, event_type, mapped=False
        ):
            return False
        if offline:
            return False
        if "charging_state" in info:
            record = self._tx_event_state.get(tx_id) or self._deferred_events[tx_id]
            record.pop("recovery", None)
            record["state"] = info["charging_state"]
        return True

    def _advance_transaction_event(
        self,
        tx_id: str,
        sequence: int,
        event_type: str,
        *,
        mapped: bool = True,
        retry_start: bool = False,
    ) -> bool:
        """Track transaction ordering independently of connector attribution."""
        previous = self._tx_event_state.get(tx_id) or self._deferred_events.get(tx_id)
        # Do not consume retry eligibility until capacity is confirmed.
        if retry_start:
            previous = None
        if previous and (sequence <= previous["seq"] or previous["ended"]):
            _LOGGER.debug(
                "%s: ignored stale TransactionEvent tx=%s seq=%s (last=%s ended=%s)",
                self.id,
                tx_id,
                sequence,
                previous["seq"],
                previous["ended"],
            )
            return False
        record = {
            **(previous or {}),
            "seq": sequence,
            "ended": event_type == TransactionEventEnumType.ended.value,
        }
        record.pop("retry_start", None)
        if not mapped and tx_id not in self._tx_event_state:
            if previous is None and len(self._deferred_events) >= _MAX_ORDERING_RECORDS:
                self._history_truncated = True
                self._deferred_events.pop(next(iter(self._deferred_events)))
            self._deferred_events[tx_id] = record
            return True

        if (
            tx_id not in self._tx_event_state
            and len(self._tx_event_state) >= _MAX_ORDERING_RECORDS
        ):
            live = {self.session_transaction_id(index) for index in self._tx_last_seen}
            candidates = (key for key in self._tx_event_state if key not in live)
            victim = min(
                candidates,
                key=lambda key: not self._tx_event_state[key]["ended"],
                default=None,
            )
            if victim is None:
                return False
            self._history_truncated = True
            self._tx_event_state.pop(victim)
        self._deferred_events.pop(tx_id, None)
        self._tx_event_state[tx_id] = record
        return True

    def _connector_count_for_event(self, evse_id: int) -> int:
        """Resolve omitted connector IDs only against known topology."""
        configured = int(self.settings.num_connectors or 0)
        mapped_count = sum(mapped == evse_id for mapped, _ in self._evse_to_global)
        if self._inventory is not None and 0 < evse_id <= len(
            self._inventory.connector_count
        ):
            count = int(self._inventory.connector_count[evse_id - 1] or 0)
            if count == 1 and mapped_count and (evse_id, 1) not in self._evse_to_global:
                return 0
            if count > 1 or (
                count and sum(self._inventory.connector_count) >= configured
            ):
                return max(count, mapped_count)
        if len(self._evse_to_global) < configured and configured > 1:
            return 0
        if configured == 1:
            return max(1, mapped_count)
        return mapped_count

    def _report_unattributed_state(self, evse_id, info):
        """Keep known EVSE status even when a connector cannot be selected."""
        state = self._charging_state_v16(info.get("charging_state"))
        if (
            state
            and evse_id > 0
            and not any(
                index in self._tx_last_seen
                for (evse, _), index in self._evse_to_global.items()
                if evse == evse_id
            )
        ):
            self._report_evse_status(evse_id, state)

    def _partial_target(self, owner, evse_id, raw_connector, explicit_evse):
        """Use a unique live owner or an unambiguous topology, never a guess."""
        if owner and not explicit_evse:
            return owner if raw_connector in (None, owner[1]) else None
        if not explicit_evse and (
            (self._inventory and self._inventory.evse_count > 1)
            or len(self._global_to_evse) > 1
            or self._total_connectors() > 1
            or int(self.settings.num_connectors or 0) > 1
        ):
            return None
        if not explicit_evse and len(self._global_to_evse) == 1:
            sole = next(iter(self._global_to_evse.values()))
            if raw_connector is None and self._connector_count_for_event(sole[0]) != 1:
                return None
            return sole if raw_connector in (None, sole[1]) else None
        if raw_connector is None:
            if owner:
                return owner if owner[0] == evse_id else None
            if self._connector_count_for_event(evse_id) != 1:
                return None
            raw_connector = next(
                (conn for evse, conn in self._evse_to_global if evse == evse_id), 1
            )
        try:
            return evse_id, int(raw_connector)
        except (ValueError, TypeError):
            return evse_id, 0

    def _retained_target(self, tx_id):
        """Find a displayed remote-stop ID without fresh evidence since boot."""
        return next(
            (
                index
                for index in self._global_to_evse
                if index not in self._tx_last_seen
                and (index, csess.transaction_id) in self._metrics
                and self.session_transaction_id(index) == tx_id
            ),
            None,
        )

    def _transaction_target(
        self,
        tx_id,
        sequence,
        event_type,
        transaction_info,
        explicit_evse,
        evse_id,
        raw_connector,
        offline,
        timestamp,
    ) -> tuple[int, int] | None:
        """Reject conflicting ownership before consuming the sequence number."""
        retained = self._retained_target(tx_id)
        owner = self._transaction_owner(tx_id)
        if offline and (retained is not None or tx_id in self._preboot_ids):
            addressed = (
                self._partial_target(None, evse_id, raw_connector, True)
                if explicit_evse
                else None
            )
            if (
                owner
                and (
                    explicit_evse
                    or event_type == TransactionEventEnumType.updated.value
                    # The EVSE is optional, and a sole connector needs none.
                    or self._partial_target(None, evse_id, raw_connector, False)
                    == owner
                )
                and self._partial_target(owner, evse_id, raw_connector, explicit_evse)
                == owner
                and timestamp > self._tx_last_seen[self._evse_to_global[owner]]
            ):
                return owner
            # A pre-boot end can invalidate a stale stop, never establish
            # ownership or consume sequence numbers in the new generation.
            if (
                retained is not None
                and addressed == self._global_to_evse[retained]
                and (
                    self._preboot_ids.get(tx_id) is None
                    or timestamp > self._preboot_ids[tx_id]
                )
                and event_type == TransactionEventEnumType.ended.value
            ):
                self._retire_reused_id(tx_id, None)
            return None
        pair = self._partial_target(owner, evse_id, raw_connector, explicit_evse)
        if owner and owner != pair:
            return None
        if pair is None:
            if not self._remember_unmapped(
                tx_id, sequence, event_type, transaction_info, offline
            ):
                return None
            if retained is not None and (
                event_type == TransactionEventEnumType.started.value
                or (explicit_evse and self._global_to_evse[retained][0] != evse_id)
            ):
                self._retire_reused_id(tx_id, None)
            if explicit_evse or (self._inventory and self._inventory.evse_count == 1):
                self._report_unattributed_state(evse_id, transaction_info)
            return None
        if min(pair) < 1:
            if self._remember_unmapped(
                tx_id, sequence, event_type, transaction_info, offline
            ):
                self._report_unattributed_state(evse_id, transaction_info)
            return None
        return pair

    def _apply_meter_state(self, index, tx_id, info):
        """Keep a fault or pause in force until the charger reports Charging."""
        state = info.get("charging_state")
        if state == ChargingStateEnumType.charging:
            self._faulted_meters.discard(index)
        if state is None and index not in self._faulted_meters:
            return
        session = self._meter_session(index, tx_id)
        session.suspended = state != ChargingStateEnumType.charging
        if session.suspended:
            session.clear_samples()

    @on(Action.transaction_event)
    def on_transaction_event(
        self,
        event_type,
        timestamp,
        trigger_reason,
        seq_no,
        transaction_info,
        **kwargs,
    ):
        """Apply only advancing, online events to live connector state."""
        response = call_result.TransactionEvent()
        id_token = kwargs.get("id_token")
        if id_token is not None:
            # Even buffered and stale events need a token reply. Only an
            # accepted event may update the displayed tag.
            valid = (
                isinstance(id_token, dict)
                and isinstance(id_token.get("type"), str)
                and bool(id_token["type"])
                and isinstance(id_token.get("id_token"), str)
                and bool(id_token["id_token"])
            )
            # A start button or key switch reports an empty NoAuthorization
            # token (C02.FR.01), and it must be accepted (C02.FR.02): any other
            # status can make the station stop charging. There is no tag to
            # display.
            tokenless = (
                isinstance(id_token, dict)
                and id_token.get("type") == "NoAuthorization"
                and id_token.get("id_token") == ""
            )
            response.id_token_info = {
                "status": AuthorizationStatusEnumType.accepted
                if valid or tokenless
                else AuthorizationStatusEnumType.invalid
            }
            if tokenless:
                id_token = None
            elif not valid:
                return response
        from_pending = bool(kwargs.pop("_from_pending_transaction_event", False))
        # Replaying a buffered message must not refresh its receipt time.
        received_at = (
            kwargs["_received_at"]
            if self._replaying_transaction_events and from_pending
            else datetime.now(tz=UTC).timestamp()
        )
        tx_id = transaction_info.get("transaction_id")
        if not isinstance(tx_id, str) or not tx_id.strip():
            return response
        try:
            sequence = int(seq_no)
        except (TypeError, ValueError):
            _LOGGER.warning(
                "%s: ignored TransactionEvent with invalid seqNo=%s", self.id, seq_no
            )
            return response

        try:
            t = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
            if t.tzinfo is None:
                t = t.replace(tzinfo=UTC)
            # Check the same UTC conversion used by the meter response before
            # consuming a sequence number or changing remote-stop ownership.
            datetime.fromtimestamp(t.timestamp(), UTC)
        except (AttributeError, TypeError, ValueError, OverflowError, OSError):
            return response
        evse = kwargs.get("evse") or {"id": 1}
        try:
            evse_id = int(evse.get("id", 1))
        except (TypeError, ValueError):
            evse_id = 0
        raw_connector = evse.get("connector_id")
        if evse_id > 0 and not from_pending and self._connector_map_is_pending():
            self._buffer_transaction_event(
                event_type,
                timestamp,
                trigger_reason,
                seq_no,
                transaction_info,
                kwargs,
                received_at,
            )
            return response
        offline = bool(kwargs.get("offline", False))
        explicit_evse = (kwargs.get("evse") or {}).get("id") is not None
        target = self._transaction_target(
            tx_id,
            sequence,
            event_type,
            transaction_info,
            explicit_evse,
            evse_id,
            raw_connector,
            offline,
            t,
        )
        if target is None:
            return response
        evse_id, evse_conn_id = target
        # Rejected replays must not allocate a dynamic connector.
        global_idx = self._evse_to_global.get(target, 0)
        current_tx_id = (
            (self.session_transaction_id(global_idx) or "") if global_idx else ""
        )
        is_started = event_type == TransactionEventEnumType.started.value
        is_ended = event_type == TransactionEventEnumType.ended.value
        foreign = bool(current_tx_id and current_tx_id != tx_id)
        # An online event for another transaction is normally current charger
        # evidence. Two shapes are history instead: an Ended says nothing
        # about whether the displayed transaction is still running, and an
        # Updated stamped no later than the displayed transaction's latest
        # applied event can only be a replay whose offline flag the charger
        # did not set. The latest event rather than the start is the bound so
        # that a transaction adopted without a Started is guarded as well.
        # Retiring the displayed session on those would hand its confirmed
        # limit to cleanup while the car is still charging under it.
        history = False
        if (
            not current_tx_id
            and self._history_truncated
            and not offline
            and not is_ended
        ):
            cutoff = self._replay_cutoff.get(global_idx)
            if cutoff is not None and t <= cutoff:
                self._advance_transaction_event(
                    tx_id, sequence, event_type, mapped=False
                )
                return response
        if foreign and not offline:
            if is_ended:
                history = True
            # Before eviction a genuinely new start may follow a clock
            # correction. Once history is incomplete an old start may
            # instead be a replay of a forgotten transaction.
            elif not is_started or self._history_truncated:
                # Losing history must never weaken the live owner's bound.
                last_seen = self._tx_last_seen.get(global_idx)
                cutoff = self._replay_cutoff.get(global_idx)
                history = (last_seen is not None and t <= last_seen) or (
                    self._history_truncated and cutoff is not None and t <= cutoff
                )
        foreign_online = foreign and not offline and not history
        # An offline Started is history too: it records ordering only, so a
        # replay can never resurrect an ended transaction. A transaction that
        # is still running announces itself with its next online event, which
        # adopts it below.
        applies_to_current_transaction = (
            (not offline and not history) or current_tx_id == tx_id
        ) and not (offline and is_started)

        # Only a previously unseen, never applied start may be retried.
        deferred = self._deferred_events.get(tx_id)
        retry_start = False
        baseline_only = False
        if (
            is_started
            and not offline
            and not history
            and not current_tx_id
            and deferred
            and sequence == deferred["seq"]
            and "retry_start" in deferred
            and t
            > self._replay_cutoff.get(global_idx, datetime.min.replace(tzinfo=UTC))
        ):
            signature, original_time, position, _ = deferred["retry_start"]
            if signature == self._start_signature(
                timestamp, trigger_reason, transaction_info, kwargs
            ):
                received_at = original_time
                if self._fault_position.get(global_idx, -1) > position:
                    # Recover the identity only. Older state and flow must
                    # not override the connector's subsequent fault.
                    transaction_info = {"transaction_id": tx_id}
                    baseline_only = True
                retry_start = True
        if not self._advance_transaction_event(
            tx_id,
            sequence,
            event_type,
            retry_start=retry_start,
            mapped=not history
            and not (offline and current_tx_id != tx_id and self._tx_last_seen),
        ):
            return response
        global_idx = self._pair_to_global(evse_id, evse_conn_id)
        if applies_to_current_transaction and not offline:
            if not is_ended and current_tx_id != tx_id:
                # A different owner supersedes an unapplied start even
                # when the station has since corrected its clock backwards.
                self._supersede_start(target)
            # A clock correction can put an evicted start ahead of a live
            # session. Carry forward the old owner's full ordering bound.
            self._replay_cutoff[global_idx] = max(
                t,
                self._replay_cutoff.get(global_idx, t),
                self._tx_last_seen.get(global_idx, t),
            )
            self._retire_reused_id(tx_id, global_idx)
            pending_state = self._tx_event_state[tx_id].pop("state", None)
            recovery = self._tx_event_state[tx_id].pop("recovery", None)
            if (
                pending_state
                and (
                    pending_state != ChargingStateEnumType.charging
                    or global_idx not in self._faulted_meters
                    or (
                        recovery
                        and (
                            recovery[0] == target
                            or (
                                recovery[0] == (evse_id, None)
                                and self._connector_count_for_event(evse_id) == 1
                            )
                        )
                        and recovery[1] >= self._fault_position[global_idx]
                    )
                )
                and "charging_state" not in transaction_info
            ):
                transaction_info = {**transaction_info, "charging_state": pending_state}

        if foreign_online:
            # Any online event is current charger evidence.  It retires the
            # displayed transaction even when the new transaction's Started
            # was missed, but only an actual online Started below is reported
            # to the transaction hook as a start.
            if is_started:
                _LOGGER.debug(
                    "%s[%s]: online Started replaced transaction %s with %s",
                    self.id,
                    global_idx,
                    current_tx_id,
                    tx_id,
                )
            else:
                _LOGGER.warning(
                    "%s[%s]: online TransactionEvent switched transaction "
                    "%s -> %s without a matching Started event",
                    self.id,
                    global_idx,
                    current_tx_id,
                    tx_id,
                )
            self._report_transaction_end(global_idx, current_tx_id)
            self._tx_start_time.pop(global_idx, None)
            self._tx_last_seen.pop(global_idx, None)
            self._metrics[(global_idx, csess.transaction_id)].value = ""
            self._metrics[(global_idx, cstat.id_tag)].value = ""
            self._metrics[(global_idx, csess.meter_start)].value = None
            self._metrics[(global_idx, csess.session_energy)].value = None
            self._metrics[(global_idx, csess.session_time)].value = None
            if not is_ended:
                self._metrics[(global_idx, csess.transaction_id)].value = tx_id

        if (
            offline
            and global_idx in self._faulted_meters
            and transaction_info.get("charging_state") == ChargingStateEnumType.charging
        ):
            transaction_info = {
                k: v for k, v in transaction_info.items() if k != "charging_state"
            }
        meter_values: list[dict] = kwargs.get("meter_value") or []
        if not isinstance(meter_values, list):
            meter_values = []
        self._set_meter_values(
            event_type,
            meter_values,
            evse_id,
            evse_conn_id,
            applies_to_current_transaction=applies_to_current_transaction,
            baseline_only=baseline_only,
        )

        if applies_to_current_transaction and "charging_state" in transaction_info:
            state = transaction_info["charging_state"]
            evse_status_v16 = self._charging_state_v16(state)
            if evse_status_v16:
                if state == ChargingStateEnumType.idle:
                    # Idle means no session, not an empty connector, so its
                    # Available must not reach the connector. Nor may the
                    # connector keep reporting Charging: a cable left in does
                    # not change the connector status, so the charger need not
                    # send another StatusNotification. Fall back to the
                    # occupancy already recorded, which is what describes the
                    # connector once the session has gone.
                    # The station keeps reporting the session's end. Only the
                    # charger knows whether the cable came out with it, so
                    # second-guessing that from stale occupancy would be wrong
                    # whenever the transaction ended because the EV left.
                    self._report_evse_status(evse_id, evse_status_v16)
                    known = self._known_occupancy(evse_id, evse_conn_id)
                    self._metrics[(global_idx, cstat.status_connector)].value = (
                        self._connector_status_v16(known).value
                        if known is not None
                        else None
                    )
                else:
                    self._report_evse_status(
                        evse_id, evse_status_v16, connector_id=evse_conn_id
                    )

        if id_token and applies_to_current_transaction:
            id_tag_string: str = id_token["type"] + ":" + id_token["id_token"]
            self._metrics[(global_idx, cstat.id_tag)].value = id_tag_string

        if is_started and applies_to_current_transaction:
            self._tx_start_time[global_idx] = t
            self._metrics[(global_idx, csess.transaction_id)].value = tx_id
            self._metrics[(global_idx, csess.session_time)].value = 0
            self._metrics[(global_idx, csess.session_time)].unit = UnitOfTime.MINUTES
            self._report_transaction_start(global_idx, tx_id, (evse_id, evse_conn_id))
        elif applies_to_current_transaction:
            if not offline and not current_tx_id and not is_ended:
                # Online evidence of a transaction nothing displays yet, such
                # as the first Updated after a Home Assistant restart. Adopt
                # its id so a remote stop can target it. No Started was
                # observed, so no start is reported to the transaction hook.
                self._metrics[(global_idx, csess.transaction_id)].value = tx_id
            if self._tx_start_time.get(global_idx):
                latest = max(t, self._tx_last_seen.get(global_idx, t))
                elapsed = max(
                    0.0, (latest - self._tx_start_time[global_idx]).total_seconds()
                )
                duration_minutes: int = int((elapsed + 59) // 60)
                self._metrics[(global_idx, csess.session_time)].value = duration_minutes
                self._metrics[
                    (global_idx, csess.session_time)
                ].unit = UnitOfTime.MINUTES
            if is_ended:
                self._report_transaction_end(global_idx, tx_id)
                self._metrics[(global_idx, csess.transaction_id)].value = ""
                self._metrics[(global_idx, cstat.id_tag)].value = ""
                self._tx_start_time.pop(global_idx, None)
                self._tx_last_seen.pop(global_idx, None)

        if applies_to_current_transaction and not is_ended:
            # The latest applied event bounds what can still count as history
            # for the transaction now displayed.
            previous_seen = self._tx_last_seen.get(global_idx)
            if previous_seen is None or t > previous_seen:
                self._tx_last_seen[global_idx] = t

        if applies_to_current_transaction and not is_ended:
            record = self._tx_event_state[tx_id]
            for key in ("exact_cutoff", "partial_cutoff"):
                address, cutoff = record.pop(key, (None, None))
                if address == (evse_id, evse_conn_id) or (
                    address == (evse_id, None)
                    and self._connector_count_for_event(evse_id) == 1
                ):
                    session = self._meter_session(global_idx, tx_id)
                    session.latest = max(session.latest or cutoff, cutoff)
            self._apply_meter_state(global_idx, tx_id, transaction_info)

        # Standalone MeterValues have no transaction ID in 2.0.1. Only
        # associate online TransactionEvent samples after ordering, mapping
        # and adoption. Never use the sensor path's fallback to EVSE 1.
        if (
            meter_values
            and applies_to_current_transaction
            and not is_ended
            # A paused session discards the data but remembers the timestamp.
            and (not offline or self._meter_session(global_idx, tx_id).suspended)
            and transaction_info.get("transaction_id")
            and explicit_evse
            and self._global_to_evse.get(global_idx) == (evse_id, evse_conn_id)
        ):
            self._record_transaction_meter_values(
                global_idx,
                tx_id,
                meter_values,
                received_at=received_at,
            )

        if offline and applies_to_current_transaction:
            _LOGGER.debug(
                "%s: applied offline TransactionEvent tx=%s seq=%s without "
                "reporting an online start",
                self.id,
                tx_id,
                sequence,
            )
        elif offline or history:
            _LOGGER.debug(
                "%s: ignored %s TransactionEvent tx=%s seq=%s for a "
                "transaction other than the one currently displayed",
                self.id,
                "offline" if offline else "superseded",
                tx_id,
                sequence,
            )
        elif not self._replaying_transaction_events:
            self.hass.async_create_task(self.update(self.settings.cpid))

        return response
