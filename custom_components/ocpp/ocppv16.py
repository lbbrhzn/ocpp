"""Representation of a OCPP 1.6 charging station."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, UTC
from decimal import Decimal, InvalidOperation, localcontext
import hashlib
import logging
import math
import re

import time
from typing import NamedTuple

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.const import STATE_UNAVAILABLE, UnitOfTime
from homeassistant.helpers.storage import Store
from homeassistant.util import slugify
import voluptuous as vol
from websockets.asyncio.server import ServerConnection
from websockets.exceptions import ConnectionClosed
from websockets.protocol import State

from ocpp.routing import on
from ocpp.v16 import call, call_result
from ocpp.v16.enums import (
    Action,
    AuthorizationStatus,
    AvailabilityStatus,
    AvailabilityType,
    ChargePointStatus,
    ChargingProfileKindType,
    ChargingProfilePurposeType,
    ChargingProfileStatus,
    ChargingRateUnitType,
    ClearChargingProfileStatus,
    ConfigurationStatus,
    DataTransferStatus,
    MessageTrigger,
    ReadingContext,
    RegistrationStatus,
    RemoteStartStopStatus,
    ResetStatus,
    ResetType,
    TriggerMessageStatus,
    UnlockStatus,
)

from .chargepoint import (
    SESSION_ENERGY_DETECT_TOLERANCE,
    OcppVersion,
    MeasurandValue,
    SetVariableResult,
)
from .chargepoint import ChargePoint as cp

from .enums import (
    ConfigurationKey as ckey,
    HAChargerDetails as cdet,
    HAChargerSession as csess,
    HAChargerStatuses as cstat,
    OcppMisc as om,
    Profiles as prof,
)

from .const import (
    CentralSystemSettings,
    ChargerSystemSettings,
    CONF_CPIDS,
    CONF_MONITORED_VARIABLES,
    DEFAULT_MEASURAND,
    DEFAULT_MAX_CURRENT,
    DOMAIN,
    HA_ENERGY_UNIT,
    MEASURANDS,
    STATION_MAX_PROFILE_ABSOLUTE_START,
)

_LOGGER: logging.Logger = logging.getLogger(__package__)


def _to_message_trigger(name: str) -> MessageTrigger | None:
    if isinstance(name, MessageTrigger):
        return name
    key = str(name).strip().replace(" ", "").replace("_", "").lower()
    mapping = {
        "bootnotification": MessageTrigger.boot_notification,
        "heartbeat": MessageTrigger.heartbeat,
        "metervalues": MessageTrigger.meter_values,
        "statusnotification": MessageTrigger.status_notification,
        "diagnosticsstatusnotification": MessageTrigger.diagnostics_status_notification,
        "firmwarestatusnotification": MessageTrigger.firmware_status_notification,
    }
    return mapping.get(key)


# Charge-rate defaults plus conservative electrical conversion fallbacks.
_DEFAULT_LIMIT_AMPS = DEFAULT_MAX_CURRENT
_DEFAULT_LIMIT_WATTS = 22000
_REMOTE_START_PROFILE_BASE_ID = 4000

# Limit connectors to prevent OOM in case a corrupted charger reports an invalid number.
_MAX_CONNECTORS = 10

# Persisted transaction identity: the last id handed out (so ids stay unique
# across restarts) and each running transaction's start time (so a session
# adopted after a restart keeps its real duration). Best effort by design: a
# handler never waits for the write, because charging must not depend on
# Home Assistant's disk.
_TX_STORE_VERSION = 1
_TX_STORE_SAVE_DELAY = 1.0

# Connector statuses that prove a transaction is running, and ones that prove
# the connector has none. Anything else - Faulted, Preparing - says nothing
# either way about a transaction the connector was holding.
_TX_RUNNING_STATUSES = (
    ChargePointStatus.charging.value,
    ChargePointStatus.suspended_ev.value,
    ChargePointStatus.suspended_evse.value,
)
_TX_ENDED_STATUSES = (
    ChargePointStatus.available.value,
    ChargePointStatus.finishing.value,
    ChargePointStatus.unavailable.value,
    ChargePointStatus.reserved.value,
)
# Ids adopted from a charger above this are outside the range the integration
# allocates in, so there is nothing to stay clear of.
_TX_ID_CEILING = 2**31 - 2


def tx_store_key(entry_id: str, cp_id: str) -> str:
    """Return the storage key for a charge point's transaction state.

    slugify alone would collide: "CP-A", "CP_A" and "CP A" all become "cp_a",
    and two chargers of one entry would then overwrite each other's state. A
    digest of the raw id keeps the key readable and distinct.
    """
    digest = hashlib.sha256(cp_id.encode()).hexdigest()[:8]
    return f"{DOMAIN}.v16_transactions.{entry_id}.{slugify(cp_id)}_{digest}"


_AMPS_UNIT_TOKENS = frozenset({"current", "a", "amp", "amps", "ampere", "amperes"})
_WATTS_UNIT_TOKENS = frozenset({"power", "w", "watt", "watts"})


def _allowed_charging_rate_units(units_resp: str | None) -> tuple[bool, bool]:
    """Parse ChargingScheduleAllowedChargingRateUnit into (amps, watts) support."""
    if not units_resp:
        return True, False
    tokens = {
        tok.strip().lower()
        for tok in str(units_resp).replace(";", ",").split(",")
        if tok.strip()
    }
    supports_amps = bool(tokens & _AMPS_UNIT_TOKENS)
    supports_watts = bool(tokens & _WATTS_UNIT_TOKENS)
    if not supports_amps and not supports_watts:
        return True, False
    return supports_amps, supports_watts


class _Register(NamedTuple):
    """Keep the original reading at the time boundary through clock rollback."""

    stamp: tuple[datetime, str] | None
    original: Decimal | None
    highest: Decimal | None
    location: str
    evidence_stamp: tuple[datetime, str] | None = None
    rejected: tuple[tuple[datetime, str], ...] = ()
    single_phase: bool = False
    phase_boundary: bool = False

    def rejects(self, stamp):
        """Include discarded timestamps compacted into the history boundary."""
        return stamp is not None and (
            stamp in self.rejected
            or (self.rejected_until is not None and stamp <= self.rejected_until)
        )

    rejected_until: tuple[datetime, str] | None = None
    clock_resolved: bool = False


@dataclass
class _BootMeter:
    """Bound the tentative new clock to one summary per existing connector."""

    register: _Register | None = None
    baseline: float | None = None
    # At most three observations per port, ordered by arrival across ports.
    lifetime: tuple[int, MeasurandValue] | None = None
    independent_location: str | None = None
    independent_sequence: int = -1
    live_phase_location: str | None = None
    clock_location: str | None = None
    deferred_phases: dict[str, dict[str, float]] = field(default_factory=dict)
    replay_phase_location: str | None = None
    first_direct: tuple[int, MeasurandValue] | None = None
    latest: tuple[int, MeasurandValue] | None = None
    multiphase: set[str] = field(default_factory=set)
    phases: dict[str, float] = field(default_factory=dict)
    has_activity: bool = False
    confirmed_while_held: bool = False
    direct: bool = False
    mixed_start: bool = False
    direct_before_boot: bool = field(init=False)

    def __post_init__(self):
        self.direct_before_boot = self.direct
@dataclass(frozen=True)
class _Register:
    """Latest timestamp and accepted periodic total for one connector and meter location."""

    transaction_id: int
    stamp: tuple[datetime, str]
    kwh: Decimal
    # The total was read after stamp, but at a time that cannot be compared
    ahead: bool = False


@dataclass(eq=False)
class _BootRequest:
    """A boot notification that was asked for on the current connection."""

    # Set when the charger accepts: the time until which a report is expected
    deadline: float | None = None
    reported: bool = False
    # The register order when an unanswered request's report arrived
    registers: dict[int, dict[str, _Register]] = field(default_factory=dict)


class ChargePoint(cp):
    """Server side representation of a charger."""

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
            OcppVersion.V16,
            hass,
            entry,
            central,
            charger,
        )
        self._multiphase_locations: dict[int, set[str]] = {}
        self._last_register: dict[int, _Register] = {}
        self._pending_totals: (
            dict[int, tuple[_BootMeter, float, str | None, dict]] | None
        ) = None
        self._mixed_start: set[int] = set()
        self._stopped_energy: dict[int, tuple[float, bool]] = {}
        self._boot_registers: dict[int, _BootMeter] = {}
        self._boot_lock = asyncio.Lock()
        self._boot_report_deadline = 0.0
        self._pending_boot_generation: int | None = None
        self._send_checks: dict[asyncio.Task | None, Callable[[], None]] = {}
        self._session_tokens: dict[int, object] = {}
        self._periodic_registers: dict[int, dict[str, _Register]] = {}
        self._boot_requests: list[_BootRequest] = []
        # One at a time, so that a report before the answer has a single owner
        self._boot_request_lock = asyncio.Lock()
        self._start_requests: dict[int, tuple[int, tuple]] = {}  # not yet confirmed
        self._active_tx: dict[int, int] = {}  # connector_id -> transaction_id
        self._ended_tx: dict[int, int] = {}  # connector_id -> last stopped tx
        # Transaction identity and timing (#2123). The id was int(time.time())
        # and doubled as the session start epoch: two connectors starting in
        # the same second collided, and a charger-supplied id adopted by the
        # self-heal path made the session timer count from a bogus reference.
        self._last_tx_id: int = 0
        self._tx_started_at: dict[int, float] = {}  # connector_id -> epoch
        # Connectors whose transaction state could not be resolved from a
        # StopTransaction: timer frozen, settled by the next status report.
        self._tx_indeterminate: set[int] = set()
        # connector_id -> (tx_id, started_at) as persisted before a restart
        self._persisted_tx: dict[int, tuple[int, float]] = {}
        # connector_id -> (tx_id, meter_start kWh) as persisted before a restart
        self._persisted_meter_start: dict[int, tuple[int, float]] = {}
        # connector_id -> tx_id whose meter start is confirmed: StartTransaction's,
        # or the persisted one restored for that same transaction. Only these
        # are stored; a fallback from HA or a sample may be another session's.
        self._confirmed_meter_start: dict[int, int] = {}
        # Payloads of StopTransactions that could not be attributed yet, each
        # with the held connectors it could belong to. One is applied only when
        # a settled connector is its sole possible owner; otherwise the final
        # figures are omitted rather than knowingly cross-applied.
        self._pending_stops: list[dict] = []
        # Not atomic on purpose: Home Assistant's atomic writes fsync, which it
        # documents as able to block for seconds, and this state is best
        # effort - the loader tolerates a torn file and the clock still bounds
        # new ids. An fsync per session on an SD-card install is not worth it.
        self._tx_store = Store(
            hass, _TX_STORE_VERSION, tx_store_key(entry.entry_id, id)
        )
        self._tx_store_load = None
        # Smart Charging configuration keys the managed limits need (both
        # required by OCPP 1.6 section 9.4), read on first use (#2148) and
        # kept for the lifetime of this object, like the feature profiles and
        # connector count read in post_connect. None means not read yet.
        self._rate_units: tuple[bool, bool] | None = None  # (amps, watts)
        # An int, or the charger's answer when it is not a number.
        self._max_stack_level: int | str | None = None
        # The library sends one request at a time, but two first limits would
        # both read; the second waits for the first one's answer instead.
        self._smart_charging_lock = asyncio.Lock()

    # ------------------------------------------------------------------
    # Transaction identity, timing and containment (#2123)
    # ------------------------------------------------------------------

    async def start(self):
        """Start the charge point once its persisted transaction state is in.

        The message loop would otherwise race the load: a StartTransaction
        could allocate an id below the persisted ceiling, and MeterValues
        could settle on an estimated start for the very session whose real
        start was persisted. Writes stay asynchronous; only the one-time load
        is waited for, and a broken store resolves immediately.
        """
        await self._async_tx_store_ready()
        await super().start()

    async def _async_tx_store_ready(self) -> None:
        """Wait for the one-time load; safe to call repeatedly."""
        self._ensure_tx_store_loaded()
        await self._tx_store_load

    def _ensure_tx_store_loaded(self) -> None:
        """Start loading persisted transaction state once, without blocking.

        start() awaits the load before the first message; handlers call this
        as a backstop for paths that bypass start(), where the reconciliation
        in the loader repairs anything decided before it finished.
        """
        if self._tx_store_load is None:
            self._tx_store_load = self.hass.async_create_task(
                self._async_load_tx_store()
            )

    async def _async_load_tx_store(self) -> None:
        """Adopt the persisted last id and start times, tolerating any failure."""
        try:
            data = await self._tx_store.async_load()
        except Exception as ex:  # a broken store must never stop charging
            _LOGGER.warning("%s: could not load transaction state: %s", self.id, ex)
            data = None
        if not isinstance(data, dict):
            return
        try:
            persisted_last = int(data.get("last_tx_id", 0) or 0)
        except (TypeError, ValueError):
            persisted_last = 0
        # Never hand out an id at or below one returned before the restart.
        self._last_tx_id = max(self._last_tx_id, persisted_last)
        connectors = data.get("connectors", {})
        if not isinstance(connectors, dict):
            return
        for key, item in connectors.items():
            try:
                conn, tx, started = (
                    int(key),
                    int(item["tx_id"]),
                    float(item["started_at"]),
                )
            except (KeyError, TypeError, ValueError):
                continue
            self._note_transaction_id(tx)
            # The meter reading the session started from. Without it, a restart
            # mid-session restored meter start from Home Assistant state, which
            # can be another session's, or took the next sample as the start,
            # and the session's energy was wrong until the next transaction.
            try:
                meter_start = float(item["meter_start"])
            except (KeyError, TypeError, ValueError):
                meter_start = None
            if meter_start is not None and math.isfinite(meter_start):
                # Held until a sample names this transaction: a stale file can
                # still describe a session that has since been replaced.
                self._persisted_meter_start[conn] = (tx, meter_start)
            # NaN and infinities parse as floats but would make every later
            # session-time calculation raise; treat them as no start at all,
            # which leaves the session with an estimated start instead.
            if not math.isfinite(started) or started <= 0:
                continue
            self._persisted_tx[conn] = (tx, started)
            # A session adopted before this finished settled on an estimated
            # start; if it is the persisted one, give it its real start.
            metric = self._metrics[(conn, csess.session_time)]
            if self._active_tx.get(conn) == tx and metric.extra_attr.get(
                "start_time_estimated"
            ):
                self._set_session_start(conn, started, estimated=False)

    def _note_transaction_id(self, transaction_id) -> None:
        """Keep allocations clear of an id that is live on some connector.

        A transaction restored from Home Assistant state or adopted from
        MeterValues is live but was not allocated here; without this, a
        StartTransaction in the same second could hand out its id again.
        """
        try:
            tx = int(transaction_id or 0)
        except (TypeError, ValueError):
            return
        if 0 < tx <= _TX_ID_CEILING:
            self._last_tx_id = max(self._last_tx_id, tx)

    def _tx_store_snapshot(self) -> dict:
        """Serialise what a restart needs: the last id and running sessions."""
        connectors = {}
        for conn, tx in self._active_tx.items():
            if not tx or conn not in self._tx_started_at:
                continue
            item = {"tx_id": int(tx), "started_at": float(self._tx_started_at[conn])}
            meter_start = (
                self._session_meter_start(conn)
                if self._confirmed_meter_start.get(conn) == int(tx)
                else None
            )
            if meter_start is not None:
                item["meter_start"] = meter_start
            connectors[str(conn)] = item
        return {"last_tx_id": int(self._last_tx_id), "connectors": connectors}

    def _session_meter_start(self, connector_id: int) -> float | None:
        """Return the connector's meter start in kWh, or None if not known."""
        metric = self._metrics.get((connector_id, csess.meter_start))
        if metric is None or metric.value is None:
            return None
        if metric.unit not in (None, HA_ENERGY_UNIT):
            return None
        try:
            value = float(metric.value)
        except (TypeError, ValueError):
            return None
        return value if math.isfinite(value) else None

    def _reset_energy_mode(self, connector_id: int) -> None:
        """Forget only the mode inferred from this connector's previous baseline."""
        self._mixed_start.discard(connector_id)
        self._session_energy_sources.discard(connector_id)
        self._periodic_registers.pop(connector_id, None)

    def _restore_meter_start(self, connector_id: int, transaction_id: int) -> None:
        """Give a transaction the meter start persisted for it, if any.

        Applies only to the transaction persisted before the restart: any other
        id is another session, which has its own start. It is applied once.
        """
        tx, meter_start = self._persisted_meter_start.get(connector_id, (0, 0.0))
        if not tx or int(transaction_id or 0) != tx:
            return
        metric = self._metrics[(connector_id, csess.meter_start)]
        metric.value = meter_start
        metric.unit = HA_ENERGY_UNIT
        self._confirmed_meter_start[connector_id] = tx
        self._persisted_meter_start.pop(connector_id, None)
        self._reset_energy_mode(connector_id)

    def _schedule_tx_store_save(self) -> None:
        """Persist best-effort: coalesced, and never awaited by a handler."""
        try:
            self._tx_store.async_delay_save(
                self._tx_store_snapshot, _TX_STORE_SAVE_DELAY
            )
        except Exception as ex:
            _LOGGER.debug("%s: transaction state not persisted: %s", self.id, ex)

    def _allocate_transaction_id(self) -> int:
        """Return an id unique for this charge point, even within one second."""
        tx_id = max(int(time.time()), self._last_tx_id + 1)
        self._last_tx_id = tx_id
        return tx_id

    def _set_session_start(
        self, connector_id: int, started_at: float, *, estimated: bool
    ) -> None:
        """Record when the connector's transaction began, flagging a guess."""
        self._tx_started_at[connector_id] = started_at
        metric = self._metrics[(connector_id, csess.session_time)]
        metric.extra_attr = {"start_time_estimated": True} if estimated else {}

    def _ensure_session_start(self, connector_id: int, transaction_id: int) -> float:
        """Return the transaction's start time, adopting one if none is known.

        A transaction learned from MeterValues rather than StartTransaction has
        no recorded start. If it is the one persisted before a restart, its
        real start is used; otherwise the first observation is, and the
        session-time sensor says so with `start_time_estimated`.
        """
        started = self._tx_started_at.get(connector_id)
        if started is not None:
            return started
        persisted = self._persisted_tx.get(connector_id)
        if persisted is not None and persisted[0] == int(transaction_id or 0):
            self._set_session_start(connector_id, persisted[1], estimated=False)
        else:
            self._set_session_start(connector_id, time.time(), estimated=True)
        return self._tx_started_at[connector_id]

    def _metric_transaction(self, connector_id: int) -> int:
        """Return the transaction id the connector's metric holds, or 0."""
        try:
            return int(self._metrics[(connector_id, csess.transaction_id)].value or 0)
        except (TypeError, ValueError):
            return 0

    def _live_connectors(self) -> list[int]:
        """Return the connectors that have a transaction recorded anywhere."""
        live = {c for c, tx in self._active_tx.items() if tx}
        for conn in range(1, int(self.num_connectors or 1) + 1):
            if self._metric_transaction(conn):
                live.add(conn)
        return sorted(live)

    def _resolve_stop_connector(self, transaction_id: int) -> int | None:
        """Find the connector a StopTransaction belongs to, or None if unsure.

        Never guesses: applying a stop to the wrong connector ends a session
        that is still running and files the other one's energy against it.
        None means the caller must contain the uncertainty instead.
        """
        tx = int(transaction_id or 0)
        by_map = [c for c, t in self._active_tx.items() if t and int(t) == tx]
        if len(by_map) == 1:
            return by_map[0]
        if by_map:
            return None  # duplicate ids on several connectors: cannot tell
        by_metric = [
            c
            for c in range(1, int(self.num_connectors or 1) + 1)
            if self._metric_transaction(c) == tx
        ]
        if len(by_metric) == 1:
            return by_metric[0]
        if by_metric:
            return None
        live = self._live_connectors()
        if len(live) == 1:
            _LOGGER.info(
                "%s: StopTransaction for unrecorded id=%s applied to connector %s, "
                "the only one with a transaction",
                self.id,
                tx,
                live[0],
            )
            return live[0]
        return None

    def _clear_transaction_state(
        self, connector_id: int, transaction_id: int, stop_reason=None
    ) -> _BootMeter | None:
        """Forget the connector's transaction: the per-connector part of a stop."""
        if int(self._active_tx.get(connector_id, 0) or 0) <= int(transaction_id or 0):
            # A stop can be the first to name the session after a restart, and
            # its final energy counts from that session's own start. A late one
            # for an earlier session leaves the running one's start alone.
            self._restore_meter_start(connector_id, transaction_id)
        self._report_transaction_end(connector_id, transaction_id)
        self._session_tokens[connector_id] = object()
        self._ended_tx[connector_id] = int(transaction_id or 0)
        self._active_tx[connector_id] = 0
        self._periodic_registers.pop(connector_id, None)
        self._start_requests.pop(connector_id, None)
        persisted_ms = self._persisted_meter_start.get(connector_id)
        if persisted_ms is not None and persisted_ms[0] <= int(transaction_id or 0):
            # One for a later transaction is kept: HA can be a session behind,
            # and this stop then ends the earlier one.
            self._persisted_meter_start.pop(connector_id, None)
        self._confirmed_meter_start.pop(connector_id, None)
        self._tx_started_at.pop(connector_id, None)
        self._multiphase_locations.pop(connector_id, None)
        self._last_register.pop(connector_id, None)
        meter = self._retire_boot_meter(connector_id)
        self._tx_indeterminate.discard(connector_id)
        self._metrics[(connector_id, cstat.id_tag)].value = ""
        self._metrics[(connector_id, csess.transaction_id)].value = 0
        self._metrics[(connector_id, cstat.stop_reason)].value = stop_reason

        return meter

    def _apply_stop_energy(self, connector_id: int, meter_stop, meter=None) -> None:
        """Set the session's energy from the meter reading at its stop."""
        ms_key = (connector_id, csess.meter_start)
        if self._metrics[ms_key].value is None or (
            connector_id in self._session_energy_sources
            and (
                meter is None
                or meter.direct_before_boot
                or not self._metrics[ms_key].value
            )
        ):
            return
        try:
            session_kwh = int(meter_stop) / 1000.0 - float(self._metrics[ms_key].value)
        except Exception:
            session_kwh = 0.0
        # A stop below the start value can't be told apart from a
        # session-relative meter, a meter replacement, a reset or a rollover,
        # so keep the session value already derived instead of publishing a
        # negative or the raw register.
        if session_kwh < 0:
            # Keep the last attributable observation, never its mode.
            if meter and meter.latest and meter.baseline is not None:
                value = meter.latest[1].value
                # A raw direct value may be an older cumulative reading.
                # Only replay it if the alternate clock is validated.
                tentative = (
                    meter.direct and connector_id not in self._session_energy_sources
                )
                energy = (
                    value
                    if meter.direct
                    else max(0.0, round(value - meter.baseline, 3))
                )
                self._stopped_energy[connector_id] = (energy, tentative)
            return
        self._metrics[(connector_id, csess.session_energy)].value = session_kwh

    def _forget_stop_candidate(self, connector_id: int) -> None:
        """Record that this connector can no longer own any pending stop.

        Used when the connector proves its transaction is still running: the
        stop was not its, so it is kept for the remaining candidates.
        """
        for pending in self._pending_stops:
            pending["candidates"].discard(connector_id)
        self._pending_stops = [p for p in self._pending_stops if p["candidates"]]

    def _invalidate_pending_stops(self, connector_id: int, evidence: str) -> None:
        """Drop every pending stop this connector could have owned.

        Evidence that a candidate's transaction ended by another route - its
        own StopTransaction, its closing values, a new transaction starting on
        it - means an unattributed stop naming it may have been a malformed
        duplicate for it, so no other candidate can be shown to own it.
        """
        remaining = [
            p for p in self._pending_stops if connector_id not in p["candidates"]
        ]
        dropped = len(self._pending_stops) - len(remaining)
        self._pending_stops = remaining
        if dropped:
            _LOGGER.warning(
                "%s: connector %s %s; %s unattributed stop(s) that could have been "
                "its can no longer be attributed and are discarded",
                self.id,
                connector_id,
                evidence,
                dropped,
            )

    def transaction_is_unsafe(self, connector_id: int | None) -> bool:
        """Return whether a remote stop of this connector would be refused.

        True while the connector is held, and also while it shares its id with
        a held connector: the same rule stop_transaction applies, so an
        entity gating on this never offers a stop that cannot be sent.
        """
        if connector_id is None:
            return False
        if connector_id in self._tx_indeterminate:
            return True
        tx = int(self._active_tx.get(connector_id, 0) or 0)
        return bool(tx) and tx in self._unsafe_transaction_ids()

    def _claim_pending_stop(self, connector_id: int) -> dict | None:
        """Return the one unattributed stop this connector can own, if any.

        A stop is applied only when the settled connector is a candidate for
        exactly one pending stop and no other evidence has since shown how a
        candidate's transaction ended. With two unattributed stops outstanding,
        neither can be shown to belong to whichever connector reports idle
        first, so both sessions keep their last periodic figures rather than
        knowingly receiving another session's final reading and reason.
        """
        mine = [p for p in self._pending_stops if connector_id in p["candidates"]]
        self._forget_stop_candidate(connector_id)
        if len(mine) == 1:
            self._pending_stops = [p for p in self._pending_stops if p is not mine[0]]
            return mine[0]
        if mine:
            _LOGGER.warning(
                "%s: %s unattributed stops could belong to connector %s; its final "
                "energy and stop reason are not recorded",
                self.id,
                len(mine),
                connector_id,
            )
        return None

    def _unsafe_transaction_ids(self) -> set[int]:
        """Return ids a held connector may still own; never stop these remotely."""
        unsafe = set()
        for conn in self._tx_indeterminate:
            unsafe.add(int(self._active_tx.get(conn, 0) or 0))
            unsafe.add(self._metric_transaction(conn))
        unsafe.discard(0)
        return unsafe

    def _resolve_indeterminate(
        self, connector_id: int, *, running: bool, claim: bool = True
    ) -> None:
        """Settle a connector whose transaction state was held as unresolved.

        `claim` is True only for a status report saying the connector is idle
        with nothing else known: then a pending stop may be attributed to it.
        Any other evidence that its transaction ended (closing values) passes
        claim=False, and the stops it could have owned are discarded instead.
        """
        if connector_id not in self._tx_indeterminate:
            return
        if running:
            self._tx_indeterminate.discard(connector_id)
            # It did not end, so no unattributed stop can be its.
            self._forget_stop_candidate(connector_id)
            _LOGGER.info(
                "%s: connector %s is still in its transaction", self.id, connector_id
            )
        else:
            _LOGGER.info(
                "%s: connector %s reports no transaction; ending the one it held",
                self.id,
                connector_id,
            )
            if claim:
                pending = self._claim_pending_stop(connector_id)
            else:
                pending = None
                self._invalidate_pending_stops(
                    connector_id, "sent its own closing meter values"
                )
            meter = self._clear_transaction_state(
                connector_id,
                self._active_tx.get(connector_id, 0),
                pending.get("reason") if pending else None,
            )
            if pending is not None:
                self._apply_stop_energy(connector_id, pending.get("meter_stop"), meter)
            self._zero_flow_measurands(connector_id)
        self._schedule_tx_store_save()

    async def get_number_of_connectors(self) -> int:
        """Return number of connectors on this charger."""
        resp = None

        try:
            req = call.GetConfiguration(key=["NumberOfConnectors"])
            resp = await self.call(req)
        except Exception:
            resp = None

        cfg = None
        if resp is not None:
            cfg = getattr(resp, "configuration_key", None)

            if (
                cfg is None
                and isinstance(resp, list | tuple)
                and len(resp) >= 3
                and isinstance(resp[2], dict)
            ):
                cfg = resp[2].get("configurationKey") or resp[2].get(
                    "configuration_key"
                )

        if cfg:
            for kv in cfg:
                k = getattr(kv, "key", None)
                v = getattr(kv, "value", None)
                if k is None and isinstance(kv, dict):
                    k = kv.get("key")
                    v = kv.get("value")
                if k == "NumberOfConnectors" and v not in (None, ""):
                    try:
                        n = int(str(v).strip())
                        if n > 0:
                            return min(n, _MAX_CONNECTORS)
                    except (ValueError, TypeError):
                        pass

        return 1

    async def get_heartbeat_interval(self):
        """Retrieve heartbeat interval from the charger and store it."""
        await self.get_configuration(ckey.heartbeat_interval)

    async def get_supported_measurands(self) -> str:
        """Get comma-separated list of measurands supported by the charger."""

        def _match_measurands(raw_csv: str) -> list[str]:
            """Return the compliant measurands found as tokens in the charger's string."""
            matched = []
            for token in raw_csv.split(","):
                token = token.strip()
                if not token:
                    continue

                for m in MEASURANDS:
                    # Token-aware match: Exact match OR prefix match with a dot (e.g. "Voltage.L1")
                    if token == m or token.startswith(f"{m}."):
                        if m not in matched:
                            matched.append(m)
                        break  # Match found for this token, move to the next one
            return matched

        def _filter_measurands(raw_csv: str) -> str:
            """Keep only compliant measurands found as tokens in the charger's string."""
            # Protect against empty lists and the "Unknown" sentinel (checked by test_measurands_manual_set_rejected_returns_empty)
            if not raw_csv or raw_csv.strip().lower() == "unknown":
                return ""

            matched = _match_measurands(raw_csv)
            if not matched:
                _LOGGER.debug(
                    "Charger '%s' returned no valid measurands; falling back to %s.",
                    self.id,
                    DEFAULT_MEASURAND,
                )
                return DEFAULT_MEASURAND

            return ",".join(matched)

        all_measurands = self.settings.monitored_variables or ""
        autodetect_measurands = bool(self.settings.monitored_variables_autoconfig)
        key = ckey.meter_values_sampled_data

        desired_csv = all_measurands.strip().strip(",")
        cfg_ok = {ConfigurationStatus.accepted, ConfigurationStatus.reboot_required}

        effective_csv: str = ""

        if autodetect_measurands:
            # Read the list the charger is set to sample, and never write it.
            # OCPP 1.6 has no way to ask which measurands a charger supports,
            # and few accept them all. Asking for the stored list and falling
            # back to the charger's own on refusal left the stored list unable
            # to grow, and writing it back on each connect undid any change
            # made on the charger or with ocpp.configure. Choosing measurands
            # is what manual configuration is for.
            connection = self._connection
            try:
                raw_csv = await self.get_configuration(key, match_key=True)
                problem = f"it returned {raw_csv!r}"
            except ConnectionClosed:
                # Setup can't carry on without the connection
                raise
            except Exception as ex:
                # A timeout, a refusal or a reply that can't be used. The
                # read is optional, so connecting carries on without it.
                raw_csv = None
                problem = f"the read failed: {ex!r}"
            if self._connection is not connection or (
                connection.state is not State.OPEN
            ):
                # The connection dropped or was replaced during the read, which
                # can show as a timeout or not at all. Setup stops, as for any
                # other failed read, without storing what came back, and the
                # new connection runs its own.
                raise HomeAssistantError(
                    f"Connection to charger '{self.id}' closed while reading "
                    "its measurands"
                )
            matched = _match_measurands(raw_csv) if isinstance(raw_csv, str) else []
            if not matched:
                # The read failed or gave nothing usable: an unknown key, an
                # empty value, or only names the integration doesn't know.
                # Keep the stored list rather than clear it or fall back to
                # the energy register, which would remove sensors.
                _LOGGER.warning(
                    "Could not read the measurands charger '%s' samples (%s); "
                    "keeping the stored measurands",
                    self.id,
                    problem,
                )
                # Read it from the entry, which holds what an earlier connect
                # found. self.settings only catches up when the entry reloads.
                for record in self.entry.data.get(CONF_CPIDS, []):
                    if self.id in record:
                        return record[self.id].get(
                            CONF_MONITORED_VARIABLES, all_measurands
                        )
                return all_measurands
            chgr_csv = ",".join(matched)
            _LOGGER.debug("'%s' charger samples measurands: '%s'", self.id, chgr_csv)
            if chgr_csv == DEFAULT_MEASURAND:
                # Many chargers sample only the energy register out of the
                # box, even when they support more, and nothing else would
                # show that the other measurands are there to be chosen.
                _LOGGER.warning(
                    "Automatic detection found only %s on charger '%s'. If the "
                    "charger supports more measurands, turn off automatic "
                    "detection in the integration's options and choose them",
                    DEFAULT_MEASURAND,
                    self.id,
                )
                try:
                    await self.notify_ha(
                        f"Automatic detection found only {DEFAULT_MEASURAND} on "
                        f"charger {self.id}. If the charger supports more "
                        "measurands, turn off automatic detection in the "
                        "integration's options and choose them."
                    )
                except Exception as ex:
                    # The warning above says the same, and a notification
                    # mustn't stop setup
                    _LOGGER.debug("Measurand notification failed: %r", ex)
            return chgr_csv

        # Non-autodetect path:
        if desired_csv:
            try:
                resp = await self.call(
                    call.ChangeConfiguration(key=key, value=desired_csv)
                )
                _LOGGER.debug(
                    "'%s' measurands set manually to %s", self.id, desired_csv
                )
                if getattr(resp, "status", None) in cfg_ok:
                    effective_csv = desired_csv
                else:
                    _LOGGER.debug(
                        "'%s' manual measurands set not accepted (status=%s); using charger's value",
                        self.id,
                        getattr(resp, "status", None),
                    )
                    effective_csv = await self.get_configuration(key)
            except Exception as ex:
                _LOGGER.debug(
                    "Manual measurands set failed for '%s': %s; using charger's value",
                    self.id,
                    ex,
                )
                effective_csv = await self.get_configuration(key)
        else:
            effective_csv = await self.get_configuration(key)

        # Filter whatever resulted from the manual path
        effective_csv = _filter_measurands(effective_csv)

        if effective_csv:
            _LOGGER.debug("'%s' allowed measurands: '%s'", self.id, effective_csv)
            await self.configure(key, effective_csv)
        else:
            _LOGGER.debug("'%s' measurands not configurable by integration", self.id)

        return effective_csv

    async def set_standard_configuration(self):
        """Send configuration values to the charger."""
        await self.configure(
            ckey.meter_value_sample_interval,
            str(self.settings.meter_interval),
        )
        await self.configure(
            ckey.clock_aligned_data_interval,
            str(self.settings.idle_interval),
        )

    async def get_supported_features(self) -> prof:
        """Get features supported by the charger."""
        features = prof.NONE
        req = call.GetConfiguration(key=[ckey.supported_feature_profiles])
        try:
            resp = await self.call(req)
        except TimeoutError:
            _LOGGER.warning(
                "No response to GetConfiguration for SupportedFeatureProfiles, "
                "defaulting to Core"
            )
            await self.notify_ha(
                "No response to GetConfiguration for SupportedFeatureProfiles, "
                "defaulting to Core"
            )
            feature_list = [om.feature_profile_core]
        else:
            try:
                feature_list = (resp.configuration_key[0][om.value]).split(",")
            except (IndexError, KeyError, TypeError):
                feature_list = [""]
        if feature_list[0] == "":
            _LOGGER.warning("No feature profiles detected, defaulting to Core")
            await self.notify_ha("No feature profiles detected, defaulting to Core")
            feature_list = [om.feature_profile_core]

        if self.settings.force_smart_charging:
            _LOGGER.warning("Force Smart Charging feature profile")
            features |= prof.SMART

        for item in feature_list:
            item = item.strip().replace(" ", "")
            if item == om.feature_profile_core:
                features |= prof.CORE
            elif item == om.feature_profile_firmware:
                features |= prof.FW
            elif item == om.feature_profile_smart:
                features |= prof.SMART
            elif item == om.feature_profile_reservation:
                features |= prof.RES
            elif item == om.feature_profile_remote:
                features |= prof.REM
            elif item == om.feature_profile_auth:
                features |= prof.AUTH
            else:
                _LOGGER.warning("Unknown feature profile detected ignoring: %s", item)
                await self.notify_ha(
                    f"Warning: Unknown feature profile detected ignoring {item}"
                )
        return features

    def _set_session_energy(self, port, value, unit):
        """Only an actual energy update supersedes the closing fallback."""
        self._stopped_energy.pop(port, None)
        super()._set_session_energy(port, value, unit)

    def _retire_boot_meter(self, port, *, closing=False):
        """Discard provisional mode evidence with the transaction that supplied it."""
        if not closing:
            self._stopped_energy.pop(port, None)
        meter = self._boot_registers.pop(port, None)
        if meter and self._pending_totals and port in self._pending_totals:
            # The lifetime write outlives the transaction that supplied it.
            owner, _, _, attributes = self._pending_totals[port]
            if owner is meter:
                location = attributes.get(om.location) or "Outlet"
                attributes.update(meter.deferred_phases.get(location, {}))

        return meter

    def _reset_protocol_generation_state(self) -> None:
        """Expire boot requests on reconnect without discarding meter history."""
        self.triggered_boot_notification = False
        self._pending_boot_generation = None
        # A silent reconnect retains the live register and rejects duplicates.
        self._finish_boot_window()

    def _finish_boot_window(self):
        """Keep live totals and confirmed activity when another boot takes over."""
        self._settle_boot_totals(accepted=True)
        # Activity after an unattributed stop can identify a running transaction
        # even though its provisional meter clock cannot survive reconnect.
        for port, meter in self._boot_registers.items():
            if meter.confirmed_while_held and self._active_tx.get(port):
                self._resolve_indeterminate(port, running=True)
        self._boot_registers.clear()

    def _handle_unsolicited_boot(self):
        """Reset the meter clock only on a spontaneous boot."""
        self._finish_boot_window()
        self._multiphase_locations.clear()
        self._last_register.clear()
        super()._handle_unsolicited_boot()

    def _write_metric(self, port, measurand, value, unit, attributes, is_transaction):
        """Hold only lifetime writes that could be session energy on the new clock."""
        pending = self._pending_totals
        meter = (
            self._boot_registers.get(port) if measurand == DEFAULT_MEASURAND else None
        )
        if meter and meter.clock_location and om.context not in attributes:
            # The generic phase aggregator supplies only the phase values.
            attributes = {
                **attributes,
                om.location: meter.clock_location,
                om.context: "Sample.Clock",
            }
        if pending is None:
            if meter and meter.independent_location:
                # Replay still needs the old reading for session calculations,
                # but an independent total arrived after that reading.
                return
        elif measurand == DEFAULT_MEASURAND:
            if meter and not is_transaction:
                phases = {
                    key: val
                    for key, val in attributes.items()
                    if key not in (om.context, om.location)
                }
                meter.phases.update(phases)
                # A phase detail is not evidence that the earlier total was
                # superseded. Scalar writes always carry a reading context.
                if om.context not in attributes and phases.keys() not in (
                    {"L1", "L2", "L3"},
                    {"L1-N", "L2-N", "L3-N"},
                ):
                    return
                meter.independent_location = attributes.get(om.location) or "Outlet"
                attributes = {**attributes, om.location: meter.independent_location}
                meter.independent_sequence = self._boot_sequence
            if (
                is_transaction
                and meter
                and (meter.direct or meter.independent_location)
            ):
                # The lifetime sensor outlives StopTransaction. Keep one write
                # per port and leave phase updates on the live metric.
                pending[port] = (
                    meter,
                    value,
                    unit,
                    {
                        key: val
                        for key, val in attributes.items()
                        if key in (om.context, om.location)
                    },
                )
                return
            # A newer total from the station or connector takes precedence.
            pending.pop(port, None)
        if meter and om.context in attributes:
            self._select_live_phases(
                port, meter, attributes.get(om.location) or "Outlet"
            )
        super()._write_metric(port, measurand, value, unit, attributes, is_transaction)

    def _visible_location(self, port, meter):
        """Use the location already visible in HA for the first boot sample."""
        return meter.live_phase_location or self._metrics[
            (port, DEFAULT_MEASURAND)
        ].extra_attr.get(om.location, "Outlet")

    def _select_live_phases(self, port, meter, location):
        """Keep published phase attributes on the same meter as the total."""
        if self._visible_location(port, meter) != location:
            self._clear_register_phases(port)
        meter.live_phase_location = location
        if deferred := meter.deferred_phases.pop(location, None):
            self._metrics[(port, DEFAULT_MEASURAND)].extra_attr.update(deferred)

    def _settle_boot_totals(self, accepted):
        """Release held totals unless the new clock will replay their transaction."""
        # A retired transaction cannot replay its final observation. The
        # trigger reply says nothing about which boot supplied that evidence.
        if self._stopped_energy:
            for port, (value, tentative) in self._stopped_energy.items():
                if accepted and tentative:
                    continue
                self._metrics[(port, csess.session_energy)].value = value
            self.hass.async_create_task(self.update(self.settings.cpid))
        self._stopped_energy.clear()
        pending, self._pending_totals = self._pending_totals, None
        if not accepted:
            for meter in self._boot_registers.values():
                meter.deferred_phases.clear()
            # A stopped transaction has no replay record. Its last live
            # lifetime write still belongs to the connector.
            pending = {
                port: write
                for port, write in (pending or {}).items()
                if self._boot_registers.get(port) is not write[0]
            }
        if pending:
            for port, (owner, value, unit, attributes) in pending.items():
                location = attributes.get(om.location) or "Outlet"
                if self._boot_registers.get(port) is owner:
                    self._select_live_phases(port, owner, location)
                elif (
                    self._metrics[(port, DEFAULT_MEASURAND)].extra_attr.get(
                        om.location, "Outlet"
                    )
                    != location
                ):
                    self._clear_register_phases(port)
                super()._write_metric(
                    port, DEFAULT_MEASURAND, value, unit, attributes, True
                )
            self.hass.async_create_task(self.update(self.settings.cpid))

    @classmethod
    def _phase_value(cls, sample):
        """Read a raw import phase in kWh without mistaking it for a total."""
        if sample.get("format", "Raw") != "Raw" or sample.get(om.phase) not in (
            "L1",
            "L2",
            "L3",
            "L1-N",
            "L2-N",
            "L3-N",
        ):
            return None
        value = cls._periodic_total(
            {**sample, om.phase: None, om.context: "Sample.Periodic"}
        )
        return None if value is None else float(value)

    def _live_clock_samples(self, port, samples, phases, latest):
        """Keep incomplete clock groups out of the generic phase sum."""
        legs = [
            s
            for s in samples
            if s.get(om.measurand, DEFAULT_MEASURAND) == DEFAULT_MEASURAND
            and s.get(om.context) == "Sample.Clock"
            and s.get(om.phase)
        ]
        if not legs:
            return samples
        known = self._multiphase_locations.get(port, set())
        if self._complete_phases(legs):
            return samples
        excluded = set()
        for leg in legs:
            location = leg.get(om.location, "Outlet")
            value = self._phase_value(leg)
            if location in known or value is None or len(legs) > 1:
                excluded.add(id(leg))
                if value is not None and location == (
                    latest.location if latest else "Outlet"
                ):
                    phases[leg[om.phase]] = value
        return [s for s in samples if id(s) not in excluded]

    def _boot_phase_samples(self, port, meter, samples, *, live=True, replay=True):
        """Select one coherent phase total and retain details in arrival order."""
        groups = {}
        details = {}
        unphased = []
        count = 0
        for sample in samples:
            if (
                sample.get(om.measurand, DEFAULT_MEASURAND) != DEFAULT_MEASURAND
                or sample.get(om.phase) is None
            ):
                unphased.append(sample)
                continue
            count += 1
            location = sample.get(om.location, "Outlet")
            context = sample.get(om.context, "Sample.Periodic")
            if location not in (
                "Outlet",
                "Inlet",
                "EV",
                "Body",
                "Cable",
            ) or not isinstance(context, str):
                continue
            value = self._phase_value(sample)
            # A historical baseline can identify a multiphase meter without
            # contributing to its live register or phase attributes.
            if value is not None and sample[om.phase] in ("L2", "L3", "L2-N", "L3-N"):
                if replay:
                    meter.multiphase.add(location)
                if live:
                    self._multiphase_locations.setdefault(port, set()).add(location)

            if context == ReadingContext.transaction_begin.value:
                continue
            group = groups.setdefault((location, context), [])
            group.append((sample, value))
            if value is not None:
                details.setdefault(location, {})[sample[om.phase]] = value
        if not count:
            return samples

        previous = self._last_register.get(port)
        live_location = previous.location if previous else None
        replay_location = (
            meter.latest[1].location
            if meter.latest
            else meter.register.location
            if meter.register
            else live_location
        )

        if live and replay and meter.independent_location:
            live_location = replay_location = meter.independent_location

        # Only one location can own the register. A partial group must never
        # supply a missing leg to another context or another meter.
        totals = [
            s
            for s in unphased
            if s.get(om.measurand, DEFAULT_MEASURAND) == DEFAULT_MEASURAND
            and s.get(om.context) != ReadingContext.transaction_begin.value
            and s.get("format", "Raw") == "Raw"
            and s.get(om.location, "Outlet")
            in ("Outlet", "Inlet", "EV", "Body", "Cable")
            and self._periodic_total({**s, om.context: "Sample.Periodic"}) is not None
        ]
        explicit_locations = [s.get(om.location, "Outlet") for s in totals]
        for (location, context), group in groups.items():
            keys = [sample[om.phase] for sample, value in group if value is not None]
            if len(keys) != len(group):
                continue
            complete = len(keys) == 3 and set(keys) in (
                {"L1", "L2", "L3"},
                {"L1-N", "L2-N", "L3-N"},
            )
            single = (
                count == 1
                and not explicit_locations
                and keys[0] in ("L1", "L1-N")
                and location not in meter.multiphase
                and location not in self._multiphase_locations.get(port, ())
            )
            if not (complete or single):
                continue
            if any(
                s.get(om.location, "Outlet") == location
                and s.get(om.context, "Sample.Periodic") == context
                for s in totals
            ):
                continue
            if not (live and replay):
                active = live_location if live else replay_location
                if active and location != active and location != "Outlet":
                    continue
                # Transaction-bound samples still need the live phase parser.
                return [
                    s
                    for s in samples
                    if s in unphased or any(s is item for item, _ in group)
                ]
            totals.append(
                {
                    om.measurand: DEFAULT_MEASURAND,
                    om.location: location,
                    om.context: context,
                    om.value: str(sum(value for _, value in group)),
                    om.unit: "kWh",
                }
            )

        if live and replay:
            # An independent total updates both timelines. Select its meter
            # before comparing explicit and derived totals in each context.
            owner = replay_location or live_location
            if any(s.get(om.location, "Outlet") == "Outlet" for s in totals):
                owner = "Outlet"
            elif explicit_locations:
                owner = explicit_locations[0]
            elif not owner:
                owner = next((s.get(om.location, "Outlet") for s in totals), None)
            unphased = [
                s
                for s in unphased
                if s.get(om.measurand, DEFAULT_MEASURAND) != DEFAULT_MEASURAND
            ]
            unphased.extend(
                s for s in totals if not owner or s.get(om.location, "Outlet") == owner
            )
            if any(
                s.get(om.measurand, DEFAULT_MEASURAND) == DEFAULT_MEASURAND
                for s in unphased
            ):
                live_location = replay_location = owner
        if replay:
            if values := details.get(replay_location or "Outlet"):
                if meter.replay_phase_location != (replay_location or "Outlet"):
                    meter.phases.clear()
                meter.replay_phase_location = replay_location or "Outlet"
                meter.phases.update(values)
        if live:
            attributes = self._metrics[(port, DEFAULT_MEASURAND)].extra_attr
            if values := details.get(live_location or "Outlet"):
                self._select_live_phases(port, meter, live_location or "Outlet")
                attributes.update(values)
                attributes[om.unit] = HA_ENERGY_UNIT
        return unphased

    @staticmethod
    def _clock_phase_group(samples):
        """Keep clock details on the timeline that selected the group."""
        return samples and all(
            s.get(om.measurand, DEFAULT_MEASURAND) != DEFAULT_MEASURAND
            or (
                s.get(om.phase)
                and s.get(om.context) == ReadingContext.sample_clock.value
            )
            for s in samples
        )

    @classmethod
    def _complete_phases(cls, samples, context="Sample.Clock", *, exact=False):
        """Recognize a complete raw register from one context and location."""
        energy = [
            s
            for s in samples
            if s.get(om.measurand, DEFAULT_MEASURAND) == DEFAULT_MEASURAND
        ]
        if len(energy) != 3:
            return None
        location = energy[0].get(om.location, "Outlet")
        phases = {}
        for sample in energy:
            phase = sample.get(om.phase)
            if (
                sample.get(om.context, "Sample.Periodic") != context
                or sample.get("format", "Raw") != "Raw"
                or sample.get(om.location, "Outlet") != location
                or not isinstance(phase, str)
            ):
                return None
            value = cls._periodic_total(
                {**sample, om.context: "Sample.Periodic", om.phase: None}
            )
            if value is None:
                return None
            phases[phase] = (
                value if exact or context == "Sample.Periodic" else float(value)
            )
        if phases.keys() not in ({"L1", "L2", "L3"}, {"L1-N", "L2-N", "L3-N"}):
            return None
        return phases

    @classmethod
    def _raw_import_samples(cls, samples, *, allow_phases=True):
        """Remove opaque readings before conversion loses their format."""

        def group(s):
            return (s.get(om.location, "Outlet"), s.get(om.context, "Sample.Periodic"))

        signed_locations = {
            s.get(om.location, "Outlet")
            for s in samples
            if s.get(om.measurand, DEFAULT_MEASURAND) == DEFAULT_MEASURAND
            and s.get(om.phase)
            and s.get("format", "Raw") != "Raw"
            and isinstance(s.get(om.location, "Outlet"), str)
        }
        # A partial group must not become a single-phase total when
        # evidence from another context on this meter is filtered out.
        groups = {}
        if signed_locations:
            for s in samples:
                location, context = group(s)
                if (
                    s.get(om.measurand, DEFAULT_MEASURAND) == DEFAULT_MEASURAND
                    and s.get(om.phase)
                    and isinstance(location, str)
                    and location in signed_locations
                    and isinstance(context, str)
                ):
                    groups.setdefault((location, context), []).append(s)
        multiple = {
            location
            for (location, _), legs in groups.items()
            if any(leg[om.phase] not in ("L1", "L1-N") for leg in legs)
        }
        excluded = {
            id(leg)
            for (location, context), legs in groups.items()
            if location in multiple
            if not cls._complete_phases(legs, context)
            for leg in legs
        }
        return [
            s
            for s in samples
            if s.get(om.measurand, DEFAULT_MEASURAND) != DEFAULT_MEASURAND
            or (
                s.get("format", "Raw") == "Raw"
                and s.get(om.location, "Outlet")
                in ("Outlet", "Inlet", "EV", "Body", "Cable")
                and (allow_phases or not s.get(om.phase))
                and id(s) not in excluded
            )
        ]

    @staticmethod
    def _phase_sum(legs):
        """Keep small increments over the finite float exponent span."""
        with localcontext() as ctx:
            ctx.prec = max(
                650, sum(len(v.as_tuple().digits) for v in legs.values()) + 2
            )
            return sum(legs.values())

    @classmethod
    def _periodic_phase_totals(cls, samples):
        """Give complete periodic groups the same ordering as scalar readings."""
        groups = {}
        explicit = set()
        for sample in samples:
            if (
                sample.get(om.measurand, DEFAULT_MEASURAND) != DEFAULT_MEASURAND
                or sample.get(om.context, "Sample.Periodic") != "Sample.Periodic"
            ):
                continue
            location = sample.get(om.location, "Outlet")
            if location not in ("Outlet", "Inlet", "EV", "Body", "Cable"):
                continue
            if sample.get(om.phase) is not None:
                groups.setdefault(location, []).append(sample)
            elif cls._periodic_total(sample) is not None:
                explicit.add(location)
        for location, group in groups.items():
            if location not in explicit and (
                legs := cls._complete_phases(group, "Sample.Periodic")
            ):
                total = cls._phase_sum(legs)
                # Preserve the order relative to other telemetry. A voltage
                # following a zero baseline can establish direct reporting.
                samples.insert(
                    samples.index(group[-1]) + 1,
                    {**group[-1], om.phase: None, om.unit: "kWh", om.value: str(total)},
                )

        # Keep a secondary periodic reading for replay detection even if
        # the aligned outlet group owns the energy sensors.
        locations = {
            s.get(om.location, "Outlet")
            for s in samples
            if s.get(om.location, "Outlet")
            in ("Outlet", "Inlet", "EV", "Body", "Cable")
            and cls._periodic_total(s) is not None
        }
        if (
            locations
            and "Outlet" not in locations
            and cls._complete_phases(
                [
                    s
                    for s in samples
                    if s.get(om.context) == "Sample.Clock"
                    and s.get(om.location, "Outlet") == "Outlet"
                ]
            )
        ):
            samples[:] = [
                s
                for s in samples
                if s.get(om.measurand, DEFAULT_MEASURAND) != DEFAULT_MEASURAND
                or s.get(om.location, "Outlet") == "Outlet"
                or s.get(om.context, "Sample.Periodic") != "Sample.Periodic"
            ]
            return True
        return False

    @classmethod
    def _select_clock_location(cls, samples, previous):
        """Keep both boot timelines on the same complete clock group."""
        groups = {}
        for sample in samples:
            if (
                sample.get(om.measurand, DEFAULT_MEASURAND) == DEFAULT_MEASURAND
                and sample.get(om.phase) is not None
                and sample.get(om.context) == "Sample.Clock"
            ):
                location = sample.get(om.location, "Outlet")
                if isinstance(location, str):
                    groups.setdefault(location, []).append(sample)
        if len(groups) < 2:
            return samples
        owner = previous.location if previous else "Outlet"
        if cls._complete_phases(groups.get("Outlet", [])):
            owner = "Outlet"
        elif not cls._complete_phases(groups.get(owner, [])):
            # An incomplete group must not become an isolated L1 when the
            # other location's legs disappear from the sample.
            return samples
        return [
            s
            for s in samples
            if s.get(om.measurand, DEFAULT_MEASURAND) != DEFAULT_MEASURAND
            or s.get(om.context) != "Sample.Clock"
            or s.get(om.phase) is None
            or s.get(om.location, "Outlet") == owner
        ]

    @classmethod
    def _clock_evidence(cls, samples):
        """Keep the aligned sum separate from subsequent phase details."""
        location = None
        # A periodic detail is independent of the aligned clock group.
        clock = [
            s
            for s in samples
            if not (
                s.get(om.measurand, DEFAULT_MEASURAND) == DEFAULT_MEASURAND
                and s.get(om.context, "Sample.Periodic") == "Sample.Periodic"
                and s.get(om.phase) is not None
            )
        ]
        mixed_details = len(clock) != len(samples)
        clock_phases = cls._complete_phases(clock, exact=True)
        if clock_phases:
            # Put the aggregate at the last contributing sample so following
            # telemetry keeps its position relative to the register.
            last = max(
                i
                for i, sample in enumerate(samples)
                if sample.get(om.measurand, DEFAULT_MEASURAND) == DEFAULT_MEASURAND
                and sample.get(om.context) == "Sample.Clock"
            )
            location = samples[last].get(om.location, "Outlet")
            later_details = samples[last + 1 :]
            samples = samples.copy()
            samples[last] = {
                **samples[last],
                om.phase: None,
                om.unit: "kWh",
                om.value: str(cls._phase_sum(clock_phases)),
            }
            clock_phases = {phase: float(v) for phase, v in clock_phases.items()}
            samples = [
                sample
                for i, sample in enumerate(samples)
                if i == last
                or sample.get(om.measurand, DEFAULT_MEASURAND) != DEFAULT_MEASURAND
            ]
            for detail in later_details:
                if (
                    detail.get(om.location, "Outlet") == location
                    and (value := cls._phase_value(detail)) is not None
                ):
                    clock_phases[detail[om.phase]] = value
        return samples, clock_phases, mixed_details, location

    @staticmethod
    def _initial_imports(samples):
        """Historical start readings cannot compete with the first live L1."""
        return [
            s
            for s in samples
            if s.get(om.measurand, DEFAULT_MEASURAND) == DEFAULT_MEASURAND
            and s.get(om.context) != "Transaction.Begin"
        ]

    def _observe_boot_meter(self, meter, samples, timestamp, port, secondary):
        """Track an alternative first reading until the boot trigger settles."""
        # Only decoded measurements can establish activity on a new clock.
        samples = [s for s in samples if s.get("format", "Raw") == "Raw"]
        raw_group = samples
        samples, clock_phases, mixed_details, location = self._clock_evidence(samples)
        prior = meter.register
        initial_phase = None
        if prior is None:
            # Mirror the parser's single-phase normalization on a fresh clock.
            energy = self._initial_imports(samples)
            if (
                len(energy) == 1
                and energy[0].get(om.phase) in ("L1", "L1-N")
                and energy[0].get(om.location, "Outlet") not in meter.multiphase
            ):
                initial_phase = energy[0][om.phase]
                samples = [
                    {**s, om.phase: None} if s is energy[0] else s for s in samples
                ]
            elif not (meter.latest and self._clock_phase_group(samples)) and not any(
                self._periodic_total(s) is not None for s in energy
            ):
                if meter.latest:
                    location = meter.latest[1].location or "Outlet"
                    self._boot_phase_samples(
                        port,
                        meter,
                        [
                            s
                            for s in samples
                            if s.get(om.location, "Outlet") == location
                        ],
                        live=False,
                    )
                # Phase details belong with a total but cannot independently
                # establish activity on a multiphase meter.
                samples = [
                    s
                    for s in samples
                    if s.get(om.measurand, DEFAULT_MEASURAND) != DEFAULT_MEASURAND
                    or s.get(om.phase) is None
                ]
        periodic_phases = {}
        selected, meter.register, live, _ = self._ordered_registers(
            samples,
            timestamp,
            prior,
            periodic_phases,
            meter.multiphase,
            secondary,
            baseline=None if meter.direct else meter.baseline,
            mixed_start=meter.mixed_start,
            boot=True,
        )
        if meter.register and (periodic_phases or meter.register != prior):
            if meter.replay_phase_location != meter.register.location:
                meter.phases.clear()
            meter.replay_phase_location = meter.register.location
            meter.phases.update(periodic_phases)
        if self._clock_phase_group(selected):
            selected = self._boot_phase_samples(port, meter, selected, live=False)
        if live:
            meter.has_activity = True
            # A new clock has no watermark yet. A replay of the last known
            # bucket cannot prove that the connector survived a later stop.
            previous = self._last_register.get(port)
            stamp = self._register_time(timestamp)
            if (
                port in self._tx_indeterminate
                and stamp is not None
                and (
                    previous is None
                    or (
                        stamp not in (previous.stamp, previous.evidence_stamp)
                        and not previous.rejects(stamp)
                    )
                )
            ):
                meter.confirmed_while_held = True
        if meter.register:
            if initial_phase and meter.register.highest is not None:
                meter.register = meter.register._replace(
                    single_phase=True, phase_boundary=True
                )
                meter.phases[initial_phase] = float(meter.register.highest)
            if prior and prior.location != meter.register.location:
                meter.first_direct = meter.latest = meter.lifetime = None
                meter.direct = False
                meter.mixed_start = False

        # A clock sample may establish direct reporting before or after a
        # periodic total. Preserve its order relative to other connectors.
        # A recovered transaction may establish its baseline in this very
        # message, before the live parser has processed any of its buckets.
        if meter.baseline is None:
            meter.baseline = self._metrics[(port, csess.meter_start)].value
        start = meter.baseline
        if start == 0 and selected:
            # The live parser checks zero starts even for non-energy telemetry.
            meter.direct = True
        if meter.mixed_start:
            selected = self._without_registers(selected, "Outlet")
        reading, followed = self._boot_energy_evidence(selected)
        if reading is None or (meter.mixed_start and reading.location != "Outlet"):
            return
        if (
            meter.replay_phase_location
            and meter.replay_phase_location != reading.location
        ):
            meter.phases.clear()
        meter.replay_phase_location = reading.location
        if clock_phases:
            if isinstance(location, str):
                meter.multiphase.add(location)
            meter.phases.update(clock_phases)
        if start is None:
            meter.baseline = reading.value
        self._boot_sequence += 1
        meter.latest = (self._boot_sequence, reading)
        # A low Outlet reading paired with a cumulative Inlet is ambiguous
        # on a provisional clock. A later cumulative Outlet resolves it.
        if (
            meter.mixed_start
            and reading.context in ("Sample.Periodic", "Sample.Clock")
            and start is not None
            and self._reaches_meter_start(reading.value, start)
        ):
            if reading.context == "Sample.Clock":
                meter.register = self._clock_register(
                    meter.register,
                    self._register_time(timestamp),
                    reading.value,
                    raw_group,
                )
            meter.first_direct = None
            meter.direct = meter.mixed_start = False
        if meter.first_direct is None:
            if start == 0 or (
                start is not None
                and reading.value < float(start) - SESSION_ENERGY_DETECT_TOLERANCE
            ):
                meter.mixed_start = meter.mixed_start or (
                    not meter.direct
                    and reading.location == "Outlet"
                    and start != 0
                    and any(
                        s.get(om.location) == "Inlet"
                        and (total := self._periodic_total(s)) is not None
                        and total >= Decimal(str(start))
                        for s in samples
                    )
                )
                meter.first_direct = meter.latest
                meter.direct = True
            elif not meter.direct:
                meter.lifetime = meter.latest
                # A mixed group still has live phase details pending. Keep
                # its independent owner visible until boot settlement.
                if not clock_phases or not mixed_details:
                    meter.independent_location = None
        # The sample following a newly established zero start activates
        # direct mode, even within the same group of sampled values.
        if start is None and reading.value == 0 and followed:
            meter.direct = True

    @classmethod
    def _boot_energy_evidence(cls, samples):
        """Use the live parser's ranking without advancing the periodic watermark."""
        bucket = []
        positions = []
        for position, sample in enumerate(samples):
            value = cls._periodic_total(
                {
                    **sample,
                    om.context: ReadingContext.sample_periodic.value,
                    om.phase: None,
                }
            )
            if value is not None:
                positions.append(position)
                bucket.append(
                    MeasurandValue(
                        DEFAULT_MEASURAND,
                        float(value),
                        sample.get(om.phase),
                        "kWh",
                        sample.get(om.context),
                        sample.get(om.location),
                    )
                )
        index = cls._best_energy_index(bucket)
        if index is None:
            return None, False
        phase = bucket[index].phase
        if phase and (
            phase not in ("L1", "L1-N")
            or any(v.phase and v.phase != phase for v in bucket)
        ):
            return None, False
        reading = bucket[index]
        return MeasurandValue(
            DEFAULT_MEASURAND,
            reading.value,
            None,
            "kWh",
            reading.context or "Sample.Periodic",
            reading.location or "Outlet",
        ), positions[index] < len(samples) - 1

    def _clear_register_phases(self, port):
        """Remove only the phase readings belonging to the previous meter."""
        attrs = self._metrics[(port, DEFAULT_MEASURAND)].extra_attr
        for phase in ("L1", "L2", "L3", "L1-N", "L2-N", "L3-N"):
            attrs.pop(phase, None)

    def _new_boot_meter(self, port):
        """Keep an unresolved meter choice across a clock change."""
        return _BootMeter(
            direct=port in self._session_energy_sources,
            mixed_start=port in self._mixed_start,
        )

    def _accept_new_clock(self):
        """Apply the latest post-boot total if the trigger was not accepted."""
        super()._handle_unsolicited_boot()
        replay = {}
        for port, meter in self._boot_registers.items():
            self._last_register.pop(port, None)
            self._multiphase_locations[port] = meter.multiphase
            register = meter.register
            if meter.has_activity:
                if meter.confirmed_while_held and port in self._tx_indeterminate:
                    self._resolve_indeterminate(port, running=True)
                if port not in self._tx_indeterminate:
                    self._update_session_time(port, self._active_tx[port])
            if register is not None:
                self._last_register[port] = register
            if meter.latest is None:
                continue
            if meter.lifetime and meter.lifetime[0] > meter.independent_sequence:
                meter.independent_location = None
            self._clear_register_phases(port)
            for event in (meter.lifetime, meter.first_direct, meter.latest):
                if event is not None and event[0] not in replay:
                    replay[event[0]] = (port, event[1], event is not meter.lifetime)

        # Only the new clock's accepted readings determine its reporting mode.
        # The live parser may have processed a low value rejected on this clock.
        for order in sorted(replay):
            port, reading, direct = replay[order]
            if direct:
                self._session_energy_sources.add(port)
            else:
                self._session_energy_sources.discard(port)
            self.process_measurands([[reading]], True, port)
        for port, meter in self._boot_registers.items():
            if meter.direct:
                self._session_energy_sources.add(port)
            if meter.mixed_start:
                self._mixed_start.add(port)
            elif meter.latest is not None:
                self._mixed_start.discard(port)
        for port, meter in self._boot_registers.items():
            if meter.latest is not None:
                owner = meter.independent_location or meter.latest[1].location
                if meter.replay_phase_location in (None, owner):
                    self._metrics[(port, DEFAULT_MEASURAND)].extra_attr.update(
                        meter.phases
                    )
        self.hass.async_create_task(self.update(self.settings.cpid))

    def _awaiting_boot_report(self) -> bool:
        """Bound the wait for a single report after an accepted request."""
        return (
            self.triggered_boot_notification
            and self.hass.loop.time() < self._boot_report_deadline
        )

    async def trigger_boot_notification(self):
        """Allow the requested boot to arrive before the trigger reply resumes."""
        connection = self._connection
        async with self._boot_lock:
            if self._awaiting_boot_report():
                return True
            self.triggered_boot_notification = False

            def mark_sent():
                # Only arm after schema validation and the OCPP call queue.
                if connection is not self._connection:
                    raise HomeAssistantError(
                        "Charger connection changed during boot request"
                    )
                self._pending_boot_generation = self.charger_generation

            task = asyncio.current_task()
            self._send_checks[task] = mark_sent
            accepted = False
            try:
                req = call.TriggerMessage(
                    requested_message=MessageTrigger.boot_notification
                )
                resp = await self.call(req)
                generation = self._pending_boot_generation
                if connection is not self._connection or (
                    generation is not None and self.charger_generation > generation + 1
                ):
                    return False
                accepted = (
                    resp is not None and resp.status == TriggerMessageStatus.accepted
                )
                if not accepted:
                    _LOGGER.warning("Boot notification request was not accepted")
                elif generation is None or self.charger_generation == generation:
                    self.triggered_boot_notification = True
                    self._boot_report_deadline = (
                        self.hass.loop.time() + self._response_timeout
                    )
                return accepted
            finally:
                if accepted:
                    self._finish_boot_window()
                else:
                    self._settle_boot_totals(False)
                del self._send_checks[task]
                pending = self._pending_boot_generation
                self._pending_boot_generation = None
                if (
                    not accepted
                    and pending is not None
                    and self.charger_generation == pending + 1
                ):
                    self._accept_new_clock()
                self._boot_registers.clear()
    async def trigger_boot_notification(self):
        """Trigger a boot notification."""
        req = call.TriggerMessage(requested_message=MessageTrigger.boot_notification)
        request = _BootRequest()
        connection = self._connection
        self._expected_boot()

        def mark_sent():
            # A boot before this point cannot answer the request.
            if self._connection is not connection:
                raise HomeAssistantError(
                    "Charger connection changed during boot request"
                )
            self._boot_requests.append(request)

        async with self._boot_request_lock:
            task = asyncio.current_task()
            self._send_checks[task] = mark_sent
            accepted = False
            try:
                resp = await self.call(req)
                if self._connection is not connection:
                    return False
                status = getattr(resp, "status", None)
                accepted = status == TriggerMessageStatus.accepted
                if not accepted:
                    _LOGGER.warning("Failed with response: %s", status)
                return accepted
            finally:
                del self._send_checks[task]
                if self._connection is connection:
                    self._settle_boot_request(request, accepted)

    def _settle_boot_request(self, request: _BootRequest, accepted: bool) -> None:
        """Apply the charger's answer, also to a report that came before it."""
        if request in self._boot_requests:
            self._boot_requests.remove(request)
        if accepted and not request.reported:
            self._boot_requests.append(request)
            request.deadline = self.hass.loop.time() + self._response_timeout
            self.triggered_boot_notification = True
        elif accepted:
            # Not a reboot. Go on from the old order where nothing was read since.
            for connector_id, registers in request.registers.items():
                since = self._periodic_registers.get(connector_id, {})
                self._periodic_registers[connector_id] = registers | since
            self._complete_setup()
        elif request.reported:
            self._report_reboot()

    def _expected_boot(self) -> _BootRequest | None:
        """Return the oldest request that a boot notification can answer."""
        now = self.hass.loop.time()
        self._boot_requests = [
            request
            for request in self._boot_requests
            if request.deadline is None or now <= request.deadline
        ]
        waiting = [request for request in self._boot_requests if not request.reported]
        if not any(request.deadline is not None for request in waiting):
            self.triggered_boot_notification = False
        return waiting[0] if waiting else None

    def _reset_protocol_generation_state(self) -> None:
        """Forget boot requests that were sent on the previous connection."""
        rebooted = [request for request in self._boot_requests if request.reported]
        self._boot_requests.clear()
        self.triggered_boot_notification = False
        if rebooted:
            # The answer that would have explained the report is lost.
            self.hass.async_create_task(self.notify_ha(f"Charger {self.id} rebooted"))

    async def trigger_status_notification(self):
        """Trigger status notifications for all connectors."""
        try:
            n = int(self._metrics[0][cdet.connectors].value or 1)
        except Exception:
            n = 1

        # Single connector: only probe 1. Multi: probe 0 then 1..n.
        attempts = [1] if n <= 1 else [0] + list(range(1, n + 1))

        for cid in attempts:
            _LOGGER.debug("trigger status notification for connector=%s", cid)
            try:
                req = call.TriggerMessage(
                    requested_message=MessageTrigger.status_notification,
                    connector_id=int(cid),
                )
                resp = await self.call(req)
                status = getattr(resp, "status", None)
            except Exception as ex:
                _LOGGER.debug("TriggerMessage failed for connector=%s: %s", cid, ex)
                status = None

            if status != TriggerMessageStatus.accepted:
                if cid > 0:
                    _LOGGER.warning("Failed with response: %s", status)
                    # Reduce to the last known-good connector index.
                    self._metrics[0][cdet.connectors].value = max(1, cid - 1)
                    return False
                # If connector 0 is rejected, continue probing numbered connectors.

        return True

    async def trigger_custom_message(
        self,
        requested_message: str | MessageTrigger = "StatusNotification",
    ):
        """Trigger Custom Message."""
        trig = _to_message_trigger(requested_message)
        if trig is None:
            _LOGGER.warning("Unsupported TriggerMessage: %s", requested_message)
            return False

        if trig == MessageTrigger.boot_notification:
            return await self.trigger_boot_notification()

        req = call.TriggerMessage(requested_message=trig)
        resp = await self.call(req)
        _LOGGER.debug("TriggerMessage %s to %s answered: %s", trig, self.id, resp)
        if resp.status != TriggerMessageStatus.accepted:
            _LOGGER.warning("Failed with response: %s", resp.status)
            return False
        return True

    async def clear_profile(
        self,
        conn_id: int | None = None,
        purpose: ChargingProfilePurposeType | None = None,
    ) -> bool:
        """Clear charging profiles (per connector and/or purpose)."""
        try:
            req = call.ClearChargingProfile(
                connector_id=(int(conn_id) if conn_id is not None else None),
                charging_profile_purpose=(purpose.value if purpose else None),
            )
            resp = await self.call(req)
            return resp.status in (
                ClearChargingProfileStatus.accepted,
                ClearChargingProfileStatus.unknown,
            )
        except Exception as ex:
            _LOGGER.debug("ClearChargingProfile raised %s (ignored)", ex)
            return False

    async def _read_config_key(self, key: str) -> str | None:
        """Read a configuration key: its value, or None without one.

        A failed read raises, naming the key.
        """
        try:
            value = await self.get_configuration(key, match_key=True)
        except Exception as ex:
            raise HomeAssistantError(f"Could not read {key} ({ex!r})") from ex
        return value if isinstance(value, str) and value else None

    async def _smart_charging_config(self) -> tuple[tuple[bool, bool], int]:
        """Return the accepted rate units and the reported maximum stack level.

        Each is read once. A failed read, or an answer without a value, keeps
        nothing, so the next limit reads again. There is no fallback stack
        level: one below a profile the charger already holds would be
        accepted without effect.
        """
        async with self._smart_charging_lock:
            rate_units = self._rate_units
            if rate_units is None:
                units = await self._read_config_key(
                    ckey.charging_schedule_allowed_charging_rate_unit
                )
                # No answer, "Unknown" or no known unit: Amps, as before.
                rate_units = _allowed_charging_rate_units(units)
                if units is not None:
                    self._rate_units = rate_units
            if self._max_stack_level is None:
                level = await self._read_config_key(ckey.charge_profile_max_stack_level)
                if level is None:
                    raise HomeAssistantError(
                        f"Charger returned no {ckey.charge_profile_max_stack_level}"
                    )
                if level == "Unknown":
                    # get_configuration's answer for a key the charger lists
                    # as unknown. Level 1 is what releases up to 0.12.x sent
                    # such a charger, so profiles they left are replaced, and
                    # stack_level_below_max still brings it down to 0.
                    _LOGGER.warning(
                        "Charger does not support %s; using stack level 1",
                        ckey.charge_profile_max_stack_level,
                    )
                    self._max_stack_level = 1
                else:
                    try:
                        self._max_stack_level = int(level)
                    except ValueError:
                        self._max_stack_level = level
            max_stack_level = self._max_stack_level
        if not isinstance(max_stack_level, int):
            raise HomeAssistantError(
                f"Charger reported {ckey.charge_profile_max_stack_level}"
                f" {max_stack_level!r}; OCPP 1.6 requires a number for smart"
                " charging"
            )
        return rate_units, max_stack_level

    async def get_composite_schedule(
        self, conn_id: int, duration: int, charging_rate_unit: str | None
    ) -> dict:
        """Read a connector or station schedule without changing profiles."""
        req = call.GetCompositeSchedule(
            connector_id=conn_id,
            duration=duration,
            charging_rate_unit=ChargingRateUnitType(charging_rate_unit)
            if charging_rate_unit
            else None,
        )
        resp = await self.call(req, suppress=False)
        if resp.connector_id is not None and resp.connector_id != conn_id:
            raise HomeAssistantError(
                "The charger returned a schedule for another connector"
            )
        schedule = resp.charging_schedule
        # The 1.6 schema validator parses fractional limits as Decimal.
        # HA action responses need JSON numbers, including minChargingRate.
        if schedule is not None:
            if "min_charging_rate" in schedule:
                schedule["min_charging_rate"] = float(schedule["min_charging_rate"])
            for period in schedule["charging_schedule_period"]:
                period["limit"] = float(period["limit"])
        return {
            "status": resp.status,
            "connector_id": conn_id,
            "reported_connector_id": resp.connector_id,
            "schedule_start": resp.schedule_start,
            "charging_schedule": schedule,
        }

    async def _resolve_charge_rate(
        self,
        limit_amps: int | float | None,
        limit_watts: int | float | None,
        conn_id: int,
    ) -> tuple[str, float, int]:
        """Resolve units, electrical conversion and stack level for managed limits."""
        rate_units, stack_level = await self._smart_charging_config()
        supports_amps, supports_watts = rate_units
        # Watt-only chargers (Huawei FusionCharge reports "Power") must not
        # fall back to the old limit_watts=22000 default when the HA number
        # entity passes only limit_amps.
        if supports_amps and not supports_watts:
            use_amps = True
        elif supports_watts and not supports_amps:
            use_amps = False
        else:
            use_amps = limit_amps is not None or limit_watts is None

        if use_amps:
            if limit_amps is not None:
                limit_value = float(limit_amps)
            elif limit_watts is not None:
                limit_value = self._watts_to_amps(float(limit_watts), conn_id)
            else:
                limit_value = float(_DEFAULT_LIMIT_AMPS)
        elif limit_watts is not None:
            limit_value = float(limit_watts)
        elif limit_amps is not None:
            limit_value = self._amps_to_watts(float(limit_amps), conn_id)
            _LOGGER.debug(
                "Converted %.1f A to %.0f W for Power-only charger",
                float(limit_amps),
                limit_value,
            )
        else:
            limit_value = float(_DEFAULT_LIMIT_WATTS)

        units_value = (
            ChargingRateUnitType.amps.value
            if use_amps
            else ChargingRateUnitType.watts.value
        )

        # The 1.6 spec reads as both a maximum value and a count; some
        # chargers (Timxon A0, Morek MEV11, ABB Terra AC) take it as a count.
        if self.settings.stack_level_below_max:
            stack_level -= 1
        stack_level = max(0, stack_level)

        return units_value, limit_value, stack_level

    def _station_charge_rate_request(
        self, units_value: str, limit_value: float, stack_level: int
    ) -> call.SetChargingProfile:
        """Build the shared station ceiling used by the slider and action."""
        charging_schedule = {
            om.charging_rate_unit: units_value,
            om.charging_schedule_period: [{om.start_period: 0, om.limit: limit_value}],
        }
        if self.settings.charge_point_max_profile_absolute:
            charging_profile_kind = ChargingProfileKindType.absolute.value
            charging_schedule[om.start_schedule] = STATION_MAX_PROFILE_ABSOLUTE_START
        else:
            charging_profile_kind = ChargingProfileKindType.relative.value
        return call.SetChargingProfile(
            connector_id=0,
            cs_charging_profiles={
                om.charging_profile_id: 1000,
                om.stack_level: stack_level,
                om.charging_profile_kind: charging_profile_kind,
                om.charging_profile_purpose: ChargingProfilePurposeType.charge_point_max_profile.value,
                om.charging_schedule: charging_schedule,
            },
        )

    def session_limit_check(self, connector_id: int) -> Callable[[], None]:
        """Capture the connection and transaction before a limit can queue."""
        connection = self._connection
        reconnect = self._reconnect_token
        generation = self.charger_generation
        transaction = self.session_transaction_id(connector_id)
        started = self._tx_started_at.get(connector_id)

        def check() -> None:
            if (
                self._connection is not connection
                or self._reconnect_token is not reconnect
                or self.status == STATE_UNAVAILABLE
                or self.charger_generation != generation
                or self._active_tx.get(connector_id)
                not in (None, int(transaction or 0))
                or self.session_transaction_id(connector_id) != transaction
                # MeterValues can supply the first start time after a restart.
                or (
                    started is not None
                    and self._tx_started_at.get(connector_id) != started
                )
                or self.transaction_is_unsafe(connector_id)
            ):
                raise HomeAssistantError(
                    f"Session limit not sent: connection or transaction on "
                    f"connector {connector_id} changed or is no longer safe"
                )

        return check

    async def set_session_limit(self, connector_id: int, limit_amps: float) -> bool:
        """Keep the original session across preparation and the OCPP call queue."""
        # python-ocpp awaits _send in the calling task. Other calls on this
        # charger, including replies to incoming messages, keep their own task.
        task = asyncio.current_task()
        self._send_checks[task] = self.session_limit_check(connector_id)
        try:
            return await super().set_session_limit(connector_id, limit_amps)
        finally:
            del self._send_checks[task]

    async def _send(self, message):
        """python-ocpp calls this under its call lock, after schema validation."""
        if check := self._send_checks.get(asyncio.current_task()):
            check()
        await super()._send(message)

    async def prepare_session_limit(
        self,
        connector_id: int,
        limit_amps: float,
        *,
        source_watts: float | None = None,
    ) -> dict:
        """Resolve unit and stack before a transaction-bound set is recorded."""
        unit, value, stack_level = await self._resolve_charge_rate(
            None if source_watts is not None else limit_amps,
            source_watts,
            connector_id,
        )
        voltage = self._line_voltage(connector_id)
        phases = self._phase_count(connector_id)
        converted = source_watts is not None or (
            unit == ChargingRateUnitType.watts.value and limit_amps is not None
        )
        return {
            "unit": unit,
            "value": value,
            "amps": (
                round(float(source_watts) / (voltage * phases), 1)
                if source_watts is not None
                else float(limit_amps)
            ),
            "stack_level": int(stack_level),
            "target": connector_id,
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
        """Build a Relative TxProfile bound to the active 1.6 transaction."""
        return call.SetChargingProfile(
            connector_id=int(connector_id),
            cs_charging_profiles={
                om.charging_profile_id: int(profile_id),
                om.stack_level: int(prepared["stack_level"]),
                om.charging_profile_kind: ChargingProfileKindType.relative.value,
                om.charging_profile_purpose: ChargingProfilePurposeType.tx_profile.value,
                om.transaction_id: int(transaction_id),
                om.charging_schedule: {
                    om.charging_rate_unit: prepared["unit"],
                    om.charging_schedule_period: [
                        {om.start_period: 0, om.limit: prepared["value"]}
                    ],
                },
            },
        )

    def build_session_default_request(
        self,
        connector_id: int,
        profile_id: int,
        prepared: dict,
    ):
        """Build a Relative TxDefaultProfile for one connector.

        It is the shape 0.11.4 sent after a refused station ceiling, which
        chargers in #2158 apply.
        """
        return call.SetChargingProfile(
            connector_id=int(connector_id),
            cs_charging_profiles={
                om.charging_profile_id: int(profile_id),
                om.stack_level: int(prepared["stack_level"]),
                om.charging_profile_kind: ChargingProfileKindType.relative.value,
                om.charging_profile_purpose: ChargingProfilePurposeType.tx_default_profile.value,
                om.charging_schedule: {
                    om.charging_rate_unit: prepared["unit"],
                    om.charging_schedule_period: [
                        {om.start_period: 0, om.limit: prepared["value"]}
                    ],
                },
            },
        )

    async def set_station_charge_rate(
        self,
        limit_amps: int | float | None,
        limit_watts: int | float | None = None,
        conn_id: int = 0,
    ) -> bool:
        """Set only a station ceiling; transaction defaults cannot replace one.

        conn_id only picks the connector whose measurements convert between
        amps and watts; the profile is always on connector 0.
        """
        try:
            if not (int(self.supported_features or 0) & prof.SMART):
                raise HomeAssistantError(
                    "Smart charging is not supported by this charger"
                )
            units, limit, stack_level = await self._resolve_charge_rate(
                limit_amps, limit_watts, conn_id
            )
            req = self._station_charge_rate_request(units, limit, stack_level)
            # _get_specific_response already raises CALLERRORs. Be explicit
            # here so preserving the charger's reason does not rely on it.
            resp = await self.call(req, suppress=False)
            status = resp.status
        except TimeoutError as ex:
            # The library's text carries the whole outgoing frame.
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="set_charge_rate_error",
                translation_placeholders={
                    "message": "the charger did not answer the station limit"
                },
            ) from ex
        except Exception as ex:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="set_charge_rate_error",
                translation_placeholders={"message": str(ex)},
            ) from ex
        if status != ChargingProfileStatus.accepted:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="set_charge_rate_error",
                translation_placeholders={
                    "message": f"ChargePointMaxProfile: {status}"
                    f"{self._stack_level_hint(stack_level, status)}"
                },
            )
        self._note_accepted_stack_level(stack_level)
        return True

    async def set_charge_rate(
        self,
        limit_amps: int | float | None = None,
        limit_watts: int | float | None = None,
        conn_id: int = 0,
        profile: dict | None = None,
    ) -> bool:
        """Set charge rate."""
        if profile is not None:
            # A refusal raises with the charger's status, as on 2.0.1 and the
            # managed path, so the action's caller sees why.
            try:
                req = call.SetChargingProfile(
                    connector_id=int(conn_id), cs_charging_profiles=profile
                )
                resp = await self.call(req, suppress=False)
                status = resp.status
            except TimeoutError as ex:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="set_charge_rate_error",
                    translation_placeholders={
                        "message": "the charger did not answer the custom profile"
                    },
                ) from ex
            except Exception as ex:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="set_charge_rate_error",
                    translation_placeholders={"message": f"custom profile: {ex}"},
                ) from ex
            if status != ChargingProfileStatus.accepted:
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="set_charge_rate_error",
                    translation_placeholders={"message": f"custom profile: {status}"},
                )
            return True

        # The managed limit is the station ceiling only, the profile Maximum
        # Current writes. Per-connector limits have their own entity, Session
        # Current Limit, so a refused ceiling is an error rather than a
        # fallback onto the profiles that entity owns.
        return await self.set_station_charge_rate(limit_amps, limit_watts, conn_id)

    async def set_availability(self, state: bool = True, connector_id: int | None = 0):
        """Change availability."""
        try:
            conn = 0 if connector_id in (None, 0) else int(connector_id)
        except Exception:
            conn = 0

        typ = AvailabilityType.operative if state else AvailabilityType.inoperative
        req = call.ChangeAvailability(connector_id=conn, type=typ)

        try:
            resp = await self.call(req)
        except TimeoutError as ex:
            _LOGGER.debug("ChangeAvailability timed out (conn=%s): %s", conn, ex)
            return False
        except Exception as ex:
            _LOGGER.debug("ChangeAvailability failed (conn=%s): %s", conn, ex)
            return False

        try:
            status = getattr(resp, "status", None)

            # Fallback: some single-connector chargers reject station-level (connectorId=0).
            if status == AvailabilityStatus.rejected and conn == 0:
                try:
                    n = int(getattr(self, "num_connectors", 1) or 1)
                except Exception:
                    n = 1
                if n == 1:
                    _LOGGER.debug(
                        "Station-level ChangeAvailability rejected; retrying on connector 1."
                    )
                    return await self.set_availability(state=state, connector_id=1)

            pending_key = "availability_pending"
            target_str = "Operative" if state else "Inoperative"
            scope_str = "station" if conn == 0 else "connector"

            metric_key = (conn, cstat.status_connector)
            metric = self._metrics.get(metric_key)

            if status == AvailabilityStatus.scheduled:
                info = {
                    "target": target_str,
                    "scope": scope_str,
                    "since": datetime.now(tz=UTC).isoformat(),
                }
                if metric is not None:
                    metric.extra_attr[pending_key] = info

                self.hass.async_create_task(self.update(self.settings.cpid))
                return True

            if status == AvailabilityStatus.accepted:
                if metric is not None:
                    metric.extra_attr.pop(pending_key, None)
                self.hass.async_create_task(self.update(self.settings.cpid))
                return True

            _LOGGER.warning("Failed with response: %s", resp.status)
            return False

        except Exception:
            _LOGGER.warning("Failed with response: %s", resp.status)
            await self.notify_ha(
                f"Warning: Set availability failed with response {resp.status}"
            )
            return False

    def _check_start_tag(self, id_tag: str | None) -> None:
        """Check custom tags without changing the configured remote identity."""
        if (
            id_tag is not None
            and self._lookup_authorization_status(id_tag)
            != AuthorizationStatus.accepted.value
        ):
            raise HomeAssistantError("The requested ID tag is not authorized")

    async def start_transaction(
        self,
        connector_id: int = 1,
        *,
        limit_amps: float | None = None,
        limit_watts: int | None = None,
        duration: int | None = None,
        id_tag: str | None = None,
        check_target: Callable[[], None] | None = None,
    ) -> bool:
        """Apply an optional ID tag and TxProfile to this request only."""

        self._check_start_tag(id_tag)
        # Resolving the optional profile may already await a charger reply.
        connection = self._connection
        reconnect = self._reconnect_token
        generation = self.charger_generation
        # MeterValues can restore a transaction without a StartTransaction.
        # The token also catches a session that starts and ends while queued.
        session = self._session_tokens.get(connector_id)
        transaction = self.session_transaction_id(connector_id)

        def check() -> None:
            self._check_start_tag(id_tag)
            if check_target is not None:
                check_target()
            if (
                self._session_tokens.get(connector_id) is not session
                or self.session_transaction_id(connector_id) != transaction
            ):
                raise HomeAssistantError("Remote start not sent: session changed")
            if (
                self._connection is not connection
                or self._reconnect_token is not reconnect
                or self.charger_generation != generation
                or self.status == STATE_UNAVAILABLE
            ):
                raise HomeAssistantError(
                    "Remote start not sent: charger connection changed or unavailable"
                )

        profile = None
        if limit_amps is not None or limit_watts is not None:
            if not (int(self.supported_features or 0) & prof.SMART):
                raise HomeAssistantError(
                    "Smart charging is not supported by this charger"
                )
            unit, value, _ = await self._resolve_charge_rate(
                limit_amps, limit_watts, connector_id
            )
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
            schedule = {
                om.charging_rate_unit: unit,
                om.charging_schedule_period: [{om.start_period: 0, om.limit: value}],
            }
            if duration is not None:
                schedule["duration"] = duration
            # The charger binds this profile to the transaction it starts.
            # Keep the Session Current Limit slider's id independent.
            profile = {
                om.charging_profile_id: _REMOTE_START_PROFILE_BASE_ID + connector_id,
                om.stack_level: 0,
                om.charging_profile_kind: ChargingProfileKindType.relative.value,
                om.charging_profile_purpose: ChargingProfilePurposeType.tx_profile.value,
                om.charging_schedule: schedule,
            }

        req = call.RemoteStartTransaction(
            connector_id=connector_id,
            id_tag=self._remote_id_tag if id_tag is None else id_tag,
            charging_profile=profile,
        )
        task = asyncio.current_task()
        self._send_checks[task] = check
        try:
            resp = await self.call(req)
        finally:
            del self._send_checks[task]
        _LOGGER.debug(
            "RemoteStartTransaction to %s connector=%s answered: %s",
            self.id,
            connector_id,
            resp,
        )
        if resp.status == RemoteStartStopStatus.accepted:
            return True
        else:
            _LOGGER.warning("Failed with response: %s", resp.status)
            await self.notify_ha(
                f"Warning: Start transaction failed with response {resp.status}"
            )
            return False

    def _stop_owner(self, tx_id: int, *, allow_legacy: bool) -> int | None:
        """Resolve an outbound ID without the inbound stop's single-live fallback."""
        live = self._live_connectors()
        owners = {
            c
            for c in live
            if tx_id in (self._active_tx.get(c), self._metric_transaction(c))
        }
        if (
            not live
            and allow_legacy
            and self.num_connectors == 1
            and self.active_transaction_id == tx_id
        ):
            # Older single-port stations may only have a global ID.
            owners.add(1)
        if len(owners) != 1 or tx_id in self._unsafe_transaction_ids():
            return None
        owner = owners.pop()
        if (
            self._ended_tx.get(owner) == tx_id
            or owner in self._tx_indeterminate
            or self._metric_transaction(owner) not in (0, tx_id)
            or self._active_tx.get(owner) not in (None, 0, tx_id)
        ):
            return None
        return owner

    def _remote_stop_check(self, connector_id, tx_id: int) -> Callable[[], None]:
        """Capture the selected owner, even for a global stop."""
        owner = self._stop_owner(tx_id, allow_legacy=True)
        if owner is None or connector_id not in (None, 0, owner):
            raise HomeAssistantError("Remote stop not sent: transaction owner unclear")
        connection = self._connection
        reconnect = self._reconnect_token
        generation = self.charger_generation
        token = self._session_tokens.get(owner)
        started = self._tx_started_at.get(owner)
        mapped = bool(self._active_tx.get(owner))
        # Never downgrade connector-specific evidence to a station-wide ID.
        legacy = not mapped and not self._metric_transaction(owner)

        def check() -> None:
            if (
                self._connection is not connection
                or self._reconnect_token is not reconnect
                or self.status == STATE_UNAVAILABLE
                or self.charger_generation != generation
                or self._session_tokens.get(owner) is not token
                or self._stop_owner(tx_id, allow_legacy=legacy) != owner
                or (legacy and self.active_transaction_id != tx_id)
                or (mapped and not self._active_tx.get(owner))
                # A first meter reading can supply a missing start time.
                or (started is not None and self._tx_started_at.get(owner) != started)
            ):
                raise HomeAssistantError(
                    "Remote stop not sent: connection or transaction changed"
                )

        return check

    async def stop_transaction(self, connector_id: int | None = None):
        """Request remote stop of current transaction.

        If connector_id is provided, only stop the transaction running on that connector.
        """
        # Resolve which transaction to stop. An id a held connector may still
        # own is never sent: with duplicate charger-supplied ids the stop could
        # end another connector's running session, and this is the path the
        # Charge Control switch takes, since it always names its connector.
        unsafe = self._unsafe_transaction_ids()
        tx_id = 0
        if connector_id is not None:
            # Per-connector stop: do NOT fall back to other connectors
            try:
                tx_id = int(self._active_tx.get(int(connector_id), 0) or 0)
            except Exception:
                tx_id = 0

            # For single-connector chargers, maintain compatibility with legacy global field
            if tx_id == 0:
                try:
                    n = int(getattr(self, "num_connectors", 0) or 0)
                except Exception:
                    n = 0
                if n == 1 and int(connector_id) in (0, 1):
                    tx_id = int(self.active_transaction_id or 0)

            if int(connector_id) in self._tx_indeterminate or tx_id in unsafe:
                _LOGGER.warning(
                    "%s: not stopping connector %s: its transaction state is "
                    "unresolved until the charger reports its status",
                    self.id,
                    connector_id,
                )
                await self.notify_ha(
                    f"Warning: Stop transaction on connector {connector_id} refused: "
                    "transaction state unresolved"
                )
                return False
        else:
            # Global stop (legacy behaviour): the known active transaction, or
            # any active one - never an id a held connector may still own.
            candidates = [
                int(v)
                for c, v in self._active_tx.items()
                if v and c not in self._tx_indeterminate and int(v) not in unsafe
            ]
            legacy = int(self.active_transaction_id or 0)
            if legacy in unsafe:
                legacy = 0
            if legacy and (legacy in candidates or not self._active_tx):
                tx_id = legacy
            else:
                tx_id = candidates[0] if candidates else 0

        status = self._metrics[(1, cstat.status_connector)].value
        if (
            tx_id == 0
            and connector_id in (None, 0, 1)
            and int(self.num_connectors or 1) == 1
            and status in _TX_RUNNING_STATUSES
            # Nothing seen since a restart; 0 would mean the session ended.
            and self._metrics[(1, csess.transaction_id)].value is None
        ):
            # Until the first MeterValues only Home Assistant knows the id.
            try:
                tx_id = int(self.get_ha_metric(csess.transaction_id, 1) or 0)
            except ValueError:
                tx_id = 0
            if tx_id > 0 and tx_id == self._ended_tx.get(1):
                return True
            if tx_id <= 0 or tx_id in unsafe:
                await self.notify_ha(
                    "Warning: Stop transaction not sent: transaction id unknown"
                )
                return False
            self._metrics[(1, csess.transaction_id)].value = tx_id
            self._active_tx[1] = tx_id
            self._note_transaction_id(tx_id)

        # Nothing to stop - succeed as no-op
        if tx_id == 0:
            return True

        req = call.RemoteStopTransaction(transaction_id=tx_id)
        # python-ocpp awaits _send in this task. Other requests and inbound
        # replies must never inherit the stop's precondition.
        task = asyncio.current_task()
        self._send_checks[task] = self._remote_stop_check(connector_id, tx_id)
        try:
            resp = await self.call(req)
        finally:
            del self._send_checks[task]
        if resp.status == RemoteStartStopStatus.accepted:
            return True

        _LOGGER.warning("Failed with response: %s", resp.status)
        await self.notify_ha(
            f"Warning: Stop transaction failed with response {resp.status}"
        )
        return False

    async def reset(self, typ: str = ResetType.hard):
        """Hard reset charger unless soft reset requested."""
        self._metrics[0][cstat.reconnects].value = 0
        req = call.Reset(typ)
        resp = await self.call(req)
        if resp.status == ResetStatus.accepted:
            return True
        else:
            _LOGGER.warning("Failed with response: %s", resp.status)
            await self.notify_ha(f"Warning: Reset failed with response {resp.status}")
            return False

    async def unlock(self, connector_id: int = 1):
        """Unlock charger if requested."""
        req = call.UnlockConnector(connector_id)
        resp = await self.call(req)
        if resp.status == UnlockStatus.unlocked:
            return True
        else:
            _LOGGER.warning("Failed with response: %s", resp.status)
            await self.notify_ha(f"Warning: Unlock failed with response {resp.status}")
            return False

    async def update_firmware(self, firmware_url: str, wait_time: int = 0):
        """Update charger with new firmware if available.

        - firmware_url: http/https URL of the new firmware
        - wait_time: hours from now to wait before install
        """
        features = int(self.supported_features or 0)
        if not (features & prof.FW):
            _LOGGER.warning("Charger does not support OCPP firmware updating")
            return False

        schema = vol.Schema(vol.Url())
        try:
            url = schema(firmware_url)
        except vol.MultipleInvalid as e:
            _LOGGER.warning("Failed to parse url: %s", e)
            return False

        try:
            retrieve_time = (
                datetime.now(tz=UTC) + timedelta(hours=max(0, int(wait_time or 0)))
            ).strftime("%Y-%m-%dT%H:%M:%SZ")
        except Exception:
            retrieve_time = datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

        try:
            req = call.UpdateFirmware(location=str(url), retrieve_date=retrieve_time)
            resp = await self.call(req)
            _LOGGER.info("UpdateFirmware response: %s", resp)
            return True
        except Exception as e:
            _LOGGER.error("UpdateFirmware failed: %s", e)
            return False

    async def get_diagnostics(self, upload_url: str):
        """Upload diagnostic data to server from charger."""
        features = int(self.supported_features or 0)
        if features & prof.FW:
            schema = vol.Schema(vol.Url())
            try:
                url = schema(upload_url)
            except vol.MultipleInvalid as e:
                _LOGGER.warning("Failed to parse url: %s", e)
                return
            req = call.GetDiagnostics(location=str(url))
            resp = await self.call(req)
            _LOGGER.info("Response: %s", resp)
            return True
        else:
            _LOGGER.debug(
                "Charger %s does not support ocpp diagnostics uploading",
                self.id,
            )
            return False

    async def data_transfer(self, vendor_id: str, message_id: str = "", data: str = ""):
        """Request vendor specific data transfer from charger."""
        req = call.DataTransfer(vendor_id=vendor_id, message_id=message_id, data=data)
        resp = await self.call(req)
        if resp.status == DataTransferStatus.accepted:
            _LOGGER.info(
                "Data transfer [vendorId(%s), messageId(%s), data(%s)] response: %s",
                vendor_id,
                message_id,
                data,
                resp.data,
            )
            self._metrics[0][cdet.data_response].value = datetime.now(tz=UTC)
            self._metrics[0][cdet.data_response].extra_attr = {message_id: resp.data}
            return True
        else:
            _LOGGER.warning("Failed with response: %s", resp.status)
            await self.notify_ha(
                f"Warning: Data transfer failed with response {resp.status}"
            )
            return False

    async def get_configuration(
        self, key: str = "", match_key: bool = False
    ) -> str | dict | None:
        """Get Configuration of charger for supported keys.

        When key is empty, returns a dict of all configuration key-value pairs.
        When key is specified, returns the value as a string.

        With match_key, the value comes from the row for the key asked for
        rather than the first row, and a row without a value reads as "".
        A reply without that row is treated as one without the key, and only
        that key listed as unknown counts as unknown.
        """
        if key == "":
            req = call.GetConfiguration()
        else:
            req = call.GetConfiguration(key=[key])
        resp = await self.call(req)
        rows = resp.configuration_key
        if rows and key and match_key:
            # Some chargers send other keys too, or first
            rows = [
                {**entry, om.value: entry.get(om.value, "")}
                for entry in rows
                if str(entry.get(om.key, "")).lower() == key.lower()
            ][:1]
        if rows:
            if key == "":
                result = {}
                for entry in rows:
                    entry_key = entry.get("key", "")
                    entry_value = entry.get(om.value, "")
                    result[entry_key] = entry_value
                _LOGGER.debug("Get Configuration returned %d keys", len(result))
                return result
            value = rows[0][om.value]
            _LOGGER.debug("Get Configuration for %s: %s", key, value)
            self._metrics[0][cdet.config_response].value = datetime.now(tz=UTC)
            self._metrics[0][cdet.config_response].extra_attr = {key: value}
            return value
        unknown = resp.unknown_key
        if unknown and key and match_key:
            unknown = [k for k in unknown if str(k).lower() == key.lower()]
        if unknown:
            _LOGGER.warning("Get Configuration returned unknown key for: %s", key)
            await self.notify_ha(f"Warning: charger reports {key} is unknown")
            return "Unknown"

    async def configure(self, key: str, value: str):
        """Configure charger by setting the key to target value.

        First the configuration key is read using GetConfiguration. The key's
        value is compared with the target value. If the key is already set to
        the correct value nothing is done.

        If the key has a different value a ChangeConfiguration request is issued.

        """
        req = call.GetConfiguration(key=[key])

        resp = await self.call(req)

        if resp.unknown_key is not None:
            if key in resp.unknown_key:
                _LOGGER.warning("%s is unknown (not supported)", key)
                return "Unknown"

        for key_value in resp.configuration_key:
            # If the key already has the targeted value we don't need to set
            # it.
            if key_value[om.key] == key and key_value[om.value] == value:
                return

            if key_value.get(om.readonly.name, False):
                _LOGGER.warning("%s is a read only setting", key)
                await self.notify_ha(f"Warning: {key} is read-only")

        req = call.ChangeConfiguration(key=key, value=value)

        resp = await self.call(req)

        if resp.status in [
            ConfigurationStatus.rejected,
            ConfigurationStatus.not_supported,
        ]:
            _LOGGER.warning("%s while setting %s to %s", resp.status, key, value)
            await self.notify_ha(
                f"Warning: charger reported {resp.status} while setting {key}={value}"
            )
            return resp.status

        if resp.status == ConfigurationStatus.reboot_required:
            self._requires_reboot = True
            await self.notify_ha(f"A reboot is required to apply {key}={value}")
            return SetVariableResult.reboot_required

        return SetVariableResult.accepted

    @staticmethod
    def _periodic_total(sample):
        """Read an unphased periodic import register in kWh, including defaults."""
        if (
            sample.get(om.measurand, DEFAULT_MEASURAND) != DEFAULT_MEASURAND
            or sample.get(om.phase) is not None
            or sample.get(om.context, ReadingContext.sample_periodic.value)
            != ReadingContext.sample_periodic.value
            or sample.get(om.unit, "Wh") not in ("Wh", "kWh")
        ):
            return None
        try:
            raw = str(sample.get(om.value))
            if "_" in raw:
                return None
            value = Decimal(raw)
        except InvalidOperation:
            return None
        if not value.is_finite() or not math.isfinite(float(value)) or value < 0:
            return None
        if sample.get(om.unit) == "kWh":
            return value
        # Shift the decimal point without rounding a long Wh reading.
        sign, digits, exponent = value.as_tuple()
        return Decimal((sign, digits, int(exponent) - 3))

    @staticmethod
    def _register_time(timestamp):
        """Keep fractional digits that datetime truncates after microseconds."""
        try:
            stamp = datetime.fromisoformat(timestamp)
        except (ValueError, TypeError):
            return None
        if stamp.tzinfo is None:
            return None
        fraction = re.search(r"[Tt ][0-9:]+[.,]([0-9]+)", timestamp)
        return stamp, fraction[1][6:].rstrip("0") if fraction else ""

    def _ordered_registers(
        self,
        samples,
        timestamp,
        latest,
        phases,
        multiphase,
        secondary=False,
        *,
        baseline=None,
        mixed_start=False,
        boot=False,
    ):
        """Select comparable registers independently of whether time is known."""
        stamp = self._register_time(timestamp)
        previous = latest.stamp if latest else None
        # Telemetry at the same instant as a repeated register is not new
        # activity, even when sent in a separate group or message.
        fresh = previous is None or stamp is None or stamp > previous
        # A malformed clock total must not overwrite provisional Outlet
        # energy. Keep the usual clock fallback outside mixed starts.
        contexts = (
            ("Sample.Periodic", "Sample.Clock") if mixed_start else ("Sample.Periodic",)
        )
        samples = [
            sample
            for sample in samples
            if sample.get(om.measurand, DEFAULT_MEASURAND) != DEFAULT_MEASURAND
            or sample.get(om.context, "Sample.Periodic") not in contexts
            or sample.get(om.phase) is not None
            or (
                sample.get("format", "Raw") == "Raw"
                and self._periodic_total({**sample, om.context: "Sample.Periodic"})
                is not None
            )
        ]
        # Mirror first-L1 normalization before selecting the periodic
        # register so that delayed scalar and phase reports share its time.
        promoted = False
        phase_owner = None
        phase_detail = None
        energy = self._initial_imports(samples)
        if (mixed_start and latest is None) or (latest and latest.highest is None):
            # Inlet activity cannot initialize a periodic Outlet register.
            # Retain the original samples for clock and replay checks.
            energy = [s for s in energy if s.get(om.location, "Outlet") == "Outlet"]
        if len(energy) == 1 and energy[0].get(om.phase) is not None:
            leg = energy[0]
            detail = self._phase_value(leg)
            location = leg.get(om.location, "Outlet")
            clock = leg.get(om.context) == "Sample.Clock"
            if (
                detail is not None
                and leg[om.phase] in ("L1", "L1-N")
                and (
                    latest is None
                    or (latest.location != "Outlet" and location == "Outlet")
                    or (mixed_start and latest.highest is None and location == "Outlet")
                )
                and location not in multiphase
                and leg.get(om.context, "Sample.Periodic") == "Sample.Periodic"
            ):
                samples[samples.index(leg)] = {**leg, om.phase: None}
                phase_detail = (leg[om.phase], detail)
                promoted = True
            elif (
                location in multiphase
                and (latest is None or clock)
                and not (boot and clock)
            ):
                # A lone leg cannot replace a known multiphase total.
                # During boot the clock parser retains details for replay.
                samples.remove(leg)
                if detail is not None and (
                    latest is None or (latest.location == location and fresh)
                ):
                    phase_owner = location
                    phases[leg[om.phase]] = detail
        # HA has one session energy sensor per connector. Prefer the
        # outlet (also the OCPP default) over the station inlet. Never use
        # an inlet time or register as the boundary for an outlet sample.
        totals = [
            (sample.get(om.location, "Outlet"), value)
            for sample in samples
            if (value := self._periodic_total(sample)) is not None
        ]
        # Never pass phases alongside a periodic total to the aggregator.
        # It could overwrite the total with a partial sum or promote a lone L1.
        ordered = samples
        phase_samples = []
        if totals or latest:
            phase_samples = [
                sample
                for sample in samples
                if sample.get(om.phase) is not None
                and sample.get(om.measurand, DEFAULT_MEASURAND) == DEFAULT_MEASURAND
                and (
                    sample.get(om.context, "Sample.Periodic") == "Sample.Periodic"
                    # A selected periodic total outranks clock phases even
                    # when the phase parser runs after scalar publication.
                    or (totals and sample.get(om.context) == "Sample.Clock")
                )
            ]
            if phase_samples:
                samples = [sample for sample in samples if sample not in phase_samples]
        # A single-phase charger can switch from an unphased register to
        # L1 or L1-N (#2213). A lower phase reading is not itself a total.
        if (
            phase_samples
            and latest
            and fresh
            and any(
                s.get(om.context) == "Sample.Clock"
                and s.get(om.location, "Outlet") == latest.location
                and s.get(om.phase) in ("L2", "L3", "L2-N", "L3-N")
                and self._phase_value(s) is not None
                for s in samples
            )
        ):
            multiphase.add(latest.location)
        if (
            latest is not None
            and (
                not totals
                or (
                    latest.location == "Outlet"
                    and all(place == "Inlet" for place, _ in totals)
                )
            )
            and len(phase_samples) == 1
            and latest.highest is not None
            and (fresh or latest.single_phase)
            and (stamp is None or stamp != previous or latest.phase_boundary)
            and isinstance(latest.location, str)
            and latest.location not in multiphase
        ):
            phase = phase_samples[0]
            candidate = {**phase, om.phase: None}
            value = self._periodic_total(candidate)
            if (
                phase[om.phase] in ("L1", "L1-N")
                and phase.get("format", "Raw") == "Raw"
                and phase.get(om.location, "Outlet") == latest.location
                and value is not None
                and (
                    value > latest.highest
                    or (latest.single_phase and value == latest.highest)
                    or (
                        latest.phase_boundary
                        and stamp is not None
                        and stamp == previous
                    )
                )
            ):
                promoted = True
                samples.append(candidate)
                totals.append((latest.location, value))
        # Keep the Inlet activity boundary independent of the selected meter.
        # Rejected Outlet timestamps must not suppress later live telemetry.
        evidence_stamp = latest.evidence_stamp if latest else None
        new_time = stamp is not None and (
            evidence_stamp is None or stamp > evidence_stamp
        )
        selected, current, activity = self._select_register(
            samples,
            totals,
            stamp,
            latest,
            fresh
            and (stamp is None or new_time)
            and not (latest and latest.rejects(stamp)),
            baseline,
            mixed_start=mixed_start,
        )
        # Only a promoted phase can be corrected by another phase at the
        # same instant. An unphased register starts a new scalar boundary.
        if current:
            if latest and latest.location == current.location and latest.single_phase:
                current = current._replace(single_phase=True)
            if promoted and activity:
                current = current._replace(
                    single_phase=True, phase_boundary=current.stamp == stamp
                )
            elif (
                not promoted
                and current.stamp == stamp
                and any(place == current.location for place, _ in totals)
            ):
                # A duplicate scalar still establishes who owns this boundary.
                current = current._replace(phase_boundary=False)
        if (
            secondary
            and (current is None or current.location != "Outlet")
            and any(
                s.get(om.measurand, DEFAULT_MEASURAND) == DEFAULT_MEASURAND
                and s.get(om.context) == "Sample.Clock"
                and s.get(om.location, "Outlet") == "Outlet"
                for s in selected
            )
        ):
            # The outlet owns the clock sum, but has no periodic value
            # yet. Keep only the activity boundary from the other meter.
            current = _Register(
                None,
                None,
                None,
                "Outlet",
                evidence_stamp=stamp if new_time else evidence_stamp,
            )
        elif (
            current
            and new_time
            and (secondary or any(place == "Inlet" for place, _ in totals))
        ):
            current = current._replace(evidence_stamp=stamp)
        if current and latest and current.location != latest.location:
            phases.clear()
        if phase_detail and activity:
            phases[phase_detail[0]] = phase_detail[1]
        if phase_samples and (
            (stamp is not None and (current.stamp == stamp or (not totals and fresh)))
            or (
                totals
                and activity
                and any(self._periodic_total(s) is not None for s in selected)
            )
        ):
            # A clock detail interleaved with periodic details belongs at its
            # original position. A complete clock total still goes to the parser.
            clock = [
                s
                for s in selected
                if s.get(om.measurand, DEFAULT_MEASURAND) == DEFAULT_MEASURAND
                and s.get(om.phase) is not None
                and s.get(om.context) == "Sample.Clock"
            ]
            if clock:
                if self._complete_phases(clock) is None:
                    selected = [s for s in selected if s not in clock]
                elif clock[0].get(om.location, "Outlet") == current.location:
                    phase_owner = current.location
                phase_samples = [s for s in ordered if s in clock or s in phase_samples]
            for sample in phase_samples:
                if sample.get(om.location, "Outlet") == current.location:
                    value = self._phase_value(sample)
                    if value is not None:
                        if sample[om.phase] in ("L2", "L3", "L2-N", "L3-N"):
                            multiphase.add(current.location)
                        phases[sample[om.phase]] = value
        return selected, current, activity, phase_owner

    @staticmethod
    def _reaches_meter_start(value, start):
        """Allow rounding from converting and adding three phase readings."""
        return value >= start or math.isclose(
            value, start, rel_tol=0, abs_tol=2 * math.ulp(start)
        )

    def _clock_register(self, latest, stamp, value, raw_group):
        """Compare subsequent single phases against the resolved Outlet total."""
        # Session detection uses HA floats. Compare subsequent periodic
        # readings with the original decimal register instead.
        clock = [
            s
            for s in raw_group
            if s.get(om.context) == "Sample.Clock"
            and s.get(om.location, "Outlet") == "Outlet"
            and s.get(om.measurand, DEFAULT_MEASURAND) == DEFAULT_MEASURAND
        ]
        legs = self._complete_phases(clock, exact=True)
        if legs:
            total = self._phase_sum(legs)
        else:
            # Rank as the parser does (first wins a float tie), but retain
            # the original decimal reading for the periodic comparison.
            candidates = (
                self._periodic_total(
                    {**s, om.context: "Sample.Periodic", om.phase: None}
                )
                for s in clock
                if s.get(om.phase) in (None, "L1", "L1-N")
            )
            total = max(
                (raw for raw in candidates if raw is not None),
                key=float,
                default=Decimal(str(value)),
            )
        if latest is None:
            return _Register(stamp, total, total, "Outlet")
        # A clock-aligned total resolves the mode, but cannot end rollback
        # protection before the periodic register catches up.
        recovering = latest.highest is not None and latest.highest > latest.original
        return latest._replace(
            stamp=stamp or latest.stamp,
            original=latest.original if recovering else total,
            clock_resolved=recovering,
            highest=total,
            phase_boundary=False,
            single_phase=False,
        )

    def _check_mixed_start(self, port, raw_group, selected, pending):
        """Keep a low Outlet provisional when the same group has a cumulative Inlet."""
        start = self._session_meter_start(port)
        if not start:
            return
        mixed = port in self._mixed_start
        if not mixed and not any(
            s.get(om.location) == "Inlet"
            and (v := self._periodic_total(s)) is not None
            and v >= Decimal(str(start))
            for s in raw_group
        ):
            return
        # Restrict both ranking and publication to the same meter.
        if mixed:
            selected[:] = self._without_registers(selected, "Outlet")
        reading, _ = self._boot_energy_evidence(selected)
        if (
            reading is None
            or reading.location != "Outlet"
            or reading.context not in ("Sample.Periodic", "Sample.Clock")
        ):
            return
        if mixed:
            if not self._reaches_meter_start(reading.value, start):
                return
            if pending:
                self.process_measurands(pending, True, port)
                pending.clear()
            self._reset_energy_mode(port)
            if reading.context == "Sample.Clock":
                return reading.value
        elif reading.value < start - SESSION_ENERGY_DETECT_TOLERANCE:
            if pending:
                self.process_measurands(pending, True, port)
                pending.clear()
            if port not in self._session_energy_sources:
                self._mixed_start.add(port)

    def _select_register(
        self, samples, totals, stamp, latest, fresh, baseline=None, *, mixed_start=False
    ):
        """Keep energy selection independent of evidence for a running session."""
        previous = latest.stamp if latest else None
        if not totals:
            # An isolated L1 or clock sample can otherwise become the session
            # total when sent separately from a discarded periodic register.
            if not fresh:
                return self._without_registers(samples), latest, False
            # After a clock rollback the old timeline can overtake our last
            # timestamp. Wait for a comparable total before trusting telemetry.
            recovering = (
                latest
                and latest.highest is not None
                and latest.highest > latest.original
            )
            if recovering and latest.clock_resolved:
                # A queued clock reading must not switch a cumulative session
                # back to direct reporting before periodic readings catch up.
                samples = self._without_registers(samples, latest.location)
                normalized, _, _, _ = self._clock_evidence(samples)
                reading, _ = self._boot_energy_evidence(normalized)
                if reading and reading.context == "Sample.Clock":
                    aligned = self._clock_register(
                        latest, stamp, reading.value, samples
                    )
                    if aligned.highest < latest.highest:
                        return self._without_registers(samples), latest, False
                    latest = aligned
            return samples, latest, bool(samples) and not recovering
        location = latest.location if latest else totals[0][0]
        if mixed_start or any(place == "Outlet" for place, _ in totals):
            location = "Outlet"
        highest = max((v for place, v in totals if place == location), default=None)
        if highest is None:
            # New Inlet telemetry can prove that charging continues without
            # becoming an Outlet total. Replays are not new evidence.
            # Keep a simultaneous Outlet clock reading after phase validation.
            keep = "Outlet" if mixed_start and fresh else None
            other = self._without_registers(samples, keep)
            if mixed_start and latest is None:
                latest = _Register(None, None, None, "Outlet")
            inlet = stamp is not None and any(p == "Inlet" for p, _ in totals)
            return other, latest, fresh and (inlet or bool(other))
        selected = self._without_registers(samples, location)
        if latest and latest.location == location and latest.highest is not None:
            if stamp is None:
                if highest <= latest.highest:
                    return self._without_registers(samples), latest, False
                # Keep the last comparable timestamp and any increase in energy.
                return (
                    selected,
                    latest._replace(highest=highest),
                    True,
                )
            if highest <= latest.highest and latest.rejects(stamp):
                return self._without_registers(samples), latest, False
            # After an advance on an older or unknown clock, queued reports
            # can cross the old time boundary before the meter catches up.
            if latest.highest > latest.original and highest < latest.highest:
                # A split voltage report can arrive after the clock recovers.
                # Reject only the matching times, not every intervening sample.
                if fresh and stamp not in latest.rejected:
                    rejected = (*latest.rejected, stamp)
                    if len(rejected) > 32:
                        # Bound memory without accepting a replay of an evicted
                        # time. Require fresh telemetry beyond the oldest time.
                        oldest = min(rejected)
                        latest = latest._replace(
                            rejected_until=max(oldest, latest.rejected_until or oldest)
                        )
                        rejected = tuple(t for t in rejected if t != oldest)
                    latest = latest._replace(rejected=rejected)
                return self._without_registers(samples), latest, False
            if stamp == previous and (
                highest in (latest.original, latest.highest)
                # Allow same-time corrections within the same reporting mode.
                or (
                    not latest.phase_boundary
                    and baseline is not None
                    and float(highest) < baseline - SESSION_ENERGY_DETECT_TOLERANCE
                    and latest.highest >= Decimal(str(baseline))
                )
            ):
                return self._without_registers(samples), latest, False
            if previous is not None and stamp < previous:
                # Compare decimal energy across units without a tolerance
                # that could turn a real increase into a duplicate.
                if highest <= latest.highest:
                    return self._without_registers(samples), latest, False
                return selected, latest._replace(highest=highest), True
        evidence_stamp = latest.evidence_stamp if latest else None
        rejected = ()
        rejected_until = None
        if latest and latest.location == location and stamp is not None:
            rejected = tuple(t for t in latest.rejected if t >= stamp)
            rejected_until = latest.rejected_until
        return (
            selected,
            _Register(
                stamp,
                highest,
                highest,
                location,
                evidence_stamp,
                rejected,
                rejected_until=rejected_until,
            ),
            True,
        )

    @staticmethod
    def _without_registers(samples, keep=None):
        """Keep unrelated telemetry without promoting a secondary energy sample."""
        return [
            sample
            for sample in samples
            if sample.get(om.measurand, DEFAULT_MEASURAND) != DEFAULT_MEASURAND
            or sample.get(om.context)
            in (
                ReadingContext.transaction_begin.value,
                ReadingContext.transaction_end.value,
            )
            or (keep is not None and sample.get(om.location, "Outlet") == keep)
        ]

    async def async_update_device_info_v16(self, boot_info: dict):
        """Update device info asynchronuously."""

        _LOGGER.debug("Updating device info %s: %s", self.settings.cpid, boot_info)
        await self.async_update_device_info(
            boot_info.get(om.charge_point_serial_number.name, None),
            boot_info.get(om.charge_point_vendor.name, None),
            boot_info.get(om.charge_point_model.name, None),
            boot_info.get(om.firmware_version.name, None),
        )

    @staticmethod
    def _register_time(timestamp):
        """Compare instants across offsets, retaining digits beyond microseconds."""
        if not isinstance(timestamp, str):
            return None
        match = re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}"
            r"(?:[.]([0-9]+))?(?:[Zz]|[+-][0-9]{2}:[0-5][0-9])",
            timestamp,
        )
        if not match:
            return None
        try:
            stamp = datetime.fromisoformat(timestamp.upper())
        except ValueError:
            return None
        return stamp, (match[1] or "")[6:].rstrip("0")

    def _periodic_kwh(self, value, sample):
        """Keep exact register order only for totals the sensor can represent."""
        # The generic parser falls back to zero for malformed input. Limit
        # wire values to decimal notation understood by both float and Decimal.
        # Without schema validation, a charger can also send a JSON number.
        if isinstance(value, int | float) and not isinstance(value, bool):
            value = str(value)
        if not isinstance(value, str) or not re.fullmatch(
            r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?",
            value.strip(" \t\r\n"),
        ):
            return None
        measured = self.get_energy_kwh(sample)
        if not math.isfinite(measured * 1000):
            return None
        try:
            kwh = Decimal(value)
            if not kwh.is_finite() or kwh < 0 or (kwh and measured == 0):
                return None
            if sample.unit != "kWh" and kwh:
                sign, digits, exponent = kwh.as_tuple()
                kwh = Decimal((sign, digits, int(exponent) - 3))
            return kwh
        except InvalidOperation:
            return None

    def _select_register(
        self, connector_id, registers, transaction_id, bucket, readings, stamp
    ) -> None:
        """Filter unusable or delayed periodic totals from a live session."""
        # Selecting a different energy sample after removing the winner could
        # promote a phase or a clock sample. Leave mixed groups unchanged.
        indices = [
            i
            for i, reading in enumerate(readings)
            if reading.measurand in (None, DEFAULT_MEASURAND)
        ]
        if len(indices) != 1:
            return
        index = indices[0]
        sample = readings[index]
        raw = bucket[om.sampled_value.name][index]
        location = raw.get(om.location, "Outlet")
        if (
            sample.phase is not None
            or sample.context not in (None, ReadingContext.sample_periodic.value)
            or location not in ("Outlet", "Inlet", "Body", "Cable", "EV")
            or raw.get("format", "Raw") != "Raw"
        ):
            return

        def ignore(reason):
            _LOGGER.debug(
                "%s[%s]: Ignoring Energy.Active.Import.Register total %r %s at %s: %s",
                self.id,
                connector_id,
                raw.get(om.value),
                sample.unit,
                bucket.get("timestamp"),
                reason,
            )
            readings.pop(index)

        kwh = self._periodic_kwh(raw.get(om.value), sample)
        if kwh is None:
            ignore("not a usable total")
            return
        if sample.unit not in (None, "Wh", "kWh"):
            return
        previous = registers.get(location)
        if previous is None or previous.transaction_id != transaction_id:
            if stamp is not None:
                registers[location] = _Register(transaction_id, stamp, kwh)
        elif stamp is not None and stamp > previous.stamp:
            # After a clock change, a queued total can have a later timestamp.
            if previous.ahead and kwh < previous.kwh:
                ignore(f"below {previous.kwh} kWh, which has no comparable time")
            else:
                registers[location] = _Register(transaction_id, stamp, kwh)
        elif kwh > previous.kwh:
            # Accept the advance without reopening the replay window.
            ahead = previous.ahead or stamp != previous.stamp
            registers[location] = replace(previous, kwh=kwh, ahead=ahead)
        elif previous.ahead or (stamp is not None and stamp < previous.stamp):
            ignore(f"not above {previous.kwh} kWh and not known to be newer")
        elif stamp is not None:
            registers[location] = replace(previous, kwh=kwh)

    @on(Action.meter_values)
    def on_meter_values(self, connector_id: int, meter_value: dict, **kwargs):
        """Request handler for MeterValues Calls (multi-connector aware)."""

        self._ensure_tx_store_loaded()
        transaction_id: int = int(kwargs.get(om.transaction_id.name, 0) or 0)
        if transaction_id:
            # Seeing an id, including on closing values, is enough to keep a
            # later allocation clear of it; it does not make the id live.
            self._note_transaction_id(transaction_id)
        if connector_id == 0:
            # Connector 0 is the charge point itself and never runs a
            # transaction. A charger may still tag its station meter with the
            # running session's id; adopting it would record that id on two
            # connectors, and the StopTransaction could then not be attributed.
            transaction_id = 0
        tx_has_id: bool = transaction_id not in (None, 0)
        if tx_has_id and transaction_id == self._active_tx.get(connector_id):
            # The charger knows the id, so it will not repeat that start.
            self._start_requests.pop(connector_id, None)
        tx_end_context = any(
            sampled_value.get(om.context) == ReadingContext.transaction_end.value
            for bucket in meter_value
            for sampled_value in bucket.get(om.sampled_value.name, [])
        )

        # Restore missing per-connector meter_start / active_transaction_id from HA if possible.
        ms_key = (connector_id, csess.meter_start)
        tx_key = (connector_id, csess.transaction_id)

        persisted_ms = self._persisted_meter_start.get(connector_id)
        if (
            persisted_ms is not None
            and transaction_id > persisted_ms[0]
            and not tx_end_context
        ):
            # A later transaction is running: the persisted baseline is stale.
            self._persisted_meter_start.pop(connector_id, None)

        if self._metrics[ms_key].value is None:
            value = self.get_ha_metric(csess.meter_start, connector_id)
            if value is None:
                m = self._metrics.get((connector_id, DEFAULT_MEASURAND))
                value = m.value if m is not None else None
            else:
                try:
                    value = float(value)
                    _LOGGER.debug(
                        "%s[%s] was None, restored value=%s from HA.",
                        csess.meter_start,
                        connector_id,
                        value,
                    )
                except (ValueError, TypeError):
                    value = None
            self._metrics[ms_key].value = value

        if connector_id == 0 and self._metrics[tx_key].value is None:
            # Nor may connector 0 restore one: its HA fallback is the flattened
            # sensor, which on a single-connector charger shows connector 1's
            # session.
            self._metrics[tx_key].value = 0

        if self._metrics[tx_key].value is None:
            value = self.get_ha_metric(csess.transaction_id, connector_id)
            if value is None:
                # A first sighting normally restores a transaction after a
                # restart. Closing values are different: their id names a
                # transaction that has already ended and must not revive it.
                value = (
                    transaction_id if transaction_id and not tx_end_context else None
                )
            else:
                try:
                    value = int(value)
                    _LOGGER.debug(
                        "%s[%s] was None, restored value=%s from HA.",
                        csess.transaction_id,
                        connector_id,
                        value,
                    )
                except (ValueError, TypeError):
                    value = None
            self._metrics[tx_key].value = value
            # Track active tx per connector, and keep new ids clear of it
            self._active_tx[connector_id] = int(value or 0)
            self._note_transaction_id(value)

        if connector_id not in self._active_tx:
            try:
                self._active_tx[connector_id] = int(self._metrics[tx_key].value or 0)
            except Exception:
                self._active_tx[connector_id] = 0

        recorded_tx = int(self._metrics[tx_key].value or 0)
        active_tx = int(self._active_tx.get(connector_id, 0) or 0)

        if (
            transaction_id > active_tx > 0
            and not tx_end_context
            and transaction_id == self._persisted_tx.get(connector_id, (0, 0.0))[0]
        ):
            # HA's sensors can be a session behind after an unclean shutdown.
            # The store and the charger agree on a later transaction, so forget
            # the one HA restored, its meter start included, and let the sample
            # be adopted below. A late sample from an earlier session has a
            # lower id, as ids are allocated in rising order.
            self._session_tokens[connector_id] = object()
            self._tx_started_at.pop(connector_id, None)
            self._multiphase_locations.pop(connector_id, None)
            self._last_register.pop(connector_id, None)
            self._retire_boot_meter(connector_id)
            self._active_tx[connector_id] = active_tx = 0
            self._metrics[tx_key].value = recorded_tx = 0
            self._metrics[ms_key].value = None
            self._reset_energy_mode(connector_id)

        # The meter start persisted for a session beats the fallback above,
        # which belongs to whatever the sensor showed last. The transaction the
        # connector has decides; the sample's own counts if none is known,
        # closing values included.
        self._restore_meter_start(connector_id, active_tx or transaction_id)

        # A transaction's closing values arrive after its StopTransaction, so
        # adopting their id below would revive the session that just ended. A
        # charger says so with a Transaction.End context, but OCPP leaves that
        # field optional, so fall back to the id of the transaction we last saw
        # stop on this connector. The context speaks only for the id it comes
        # with: closing values for some other transaction, arriving while one
        # is known on this connector, end nothing here.
        current_tx = active_tx or recorded_tx
        tx_ended: bool = (
            bool(transaction_id)
            and current_tx
            in (
                0,
                transaction_id,
            )
            and (
                transaction_id == int(self._ended_tx.get(connector_id, 0) or 0)
                or tx_end_context
            )
        )

        # Self-heal after restart: adopt incoming txId if we have none recorded yet
        if transaction_id and not tx_ended and (recorded_tx == 0 and active_tx == 0):
            self._stopped_energy.pop(connector_id, None)
            self._metrics[tx_key].value = transaction_id
            self._active_tx[connector_id] = transaction_id
            active_tx = transaction_id
            recorded_tx = transaction_id
            self._note_transaction_id(transaction_id)
            # The charger chose this id, so it says nothing about when the
            # session began; use the persisted start if this is the session
            # that was running before the restart, else the first sighting.
            self._ensure_session_start(connector_id, transaction_id)
            self._schedule_tx_store_save()
            _LOGGER.debug(
                "Restored transactionId=%s on conn %s from MeterValues.",
                transaction_id,
                connector_id,
            )

        # Keep legacy field synced for single-connector chargers,
        # even if self-heal did not run (e.g., values were already restored).
        try:
            n_con = int(getattr(self, "num_connectors", 1) or 1)
        except Exception:
            n_con = 1
        if n_con == 1:
            try:
                legacy = int(getattr(self, "active_transaction_id", 0) or 0)
            except Exception:
                legacy = 0
            if legacy != int(active_tx or 0):
                self.active_transaction_id = int(active_tx or 0)

        transaction_matches: bool = False
        # Match is also false if no transaction is in progress, i.e. active_tx==transaction_id==0
        if transaction_id == active_tx and transaction_id != 0:
            transaction_matches = True
        elif transaction_id != 0 and tx_ended:
            # The closing values arrive once the transaction has been cleared, but
            # they belong to it and carry its final energy figures. Treating them
            # as outside a transaction would file session energy as lifetime
            # energy on chargers that report the two in the same measurand.
            transaction_matches = True
        elif transaction_id != 0 and active_tx != 0 and transaction_id != active_tx:
            _LOGGER.warning(
                "Unknown transaction detected on conn %s with id=%i (expected %s)",
                connector_id,
                transaction_id,
                active_tx,
            )

        # Connector zero is the main meter and can reflect any running session.
        running = (
            self._active_tx.get(connector_id)
            if connector_id > 0
            else any(self._active_tx.values())
        )
        in_session = bool(transaction_matches or transaction_id or running)
        track_register = bool(transaction_id and transaction_id == active_tx)
        processed = False
        latest = self._last_register.get(connector_id)
        has_activity = False
        phases = {}
        port = connector_id or (1 if self.num_connectors == 1 else 0)
        if track_register or not transaction_id:
            # Look ahead for split phases, but never let Inlet or an earlier
            # transaction's sensor attributes classify the current Outlet.
            multiphase = self._multiphase_locations.setdefault(port, set())
            locations = {
                sample.get(om.location, "Outlet")
                for bucket in meter_value
                for sample in bucket.get(om.sampled_value.name, [])
                if sample.get(om.phase) in ("L2", "L3", "L2-N", "L3-N")
                and sample.get(om.location, "Outlet")
                in ("Outlet", "Inlet", "EV", "Cable", "Body")
                and sample.get("format", "Raw") == "Raw"
                and self._phase_value(sample) is not None
            }
            multiphase.update(locations)
            if track_register and self._pending_totals is not None:
                # A connector can first report while the trigger is pending.
                if connector_id not in self._boot_registers:
                    self._boot_registers[connector_id] = self._new_boot_meter(
                        connector_id
                    )
            if pending_meter := self._boot_registers.get(port):
                pending_meter.multiphase.update(locations)
        meter_values: list[list[MeasurandValue]] = []
        # Stage ordering changes until the whole batch has been processed.
        registers = self._periodic_registers.get(connector_id, {}).copy()
        for bucket in meter_value:
            measurands: list[MeasurandValue] = []
            clock_location = None
            visible = None
            samples = self._raw_import_samples(
                bucket.get(om.sampled_value.name, []),
                allow_phases=transaction_matches or not transaction_id,
            )
            if track_register:
                secondary = self._periodic_phase_totals(samples)
            samples = self._select_clock_location(samples, latest)
            if not transaction_matches and (meter := self._boot_registers.get(port)):
                if meter_values:
                    self.process_measurands(
                        meter_values, False, connector_id, in_session=in_session
                    )
                    meter_values = []
                samples = self._boot_phase_samples(port, meter, samples)
            if track_register:
                if meter := self._boot_registers.get(connector_id):
                    # A later bucket can switch reporting mode. Commit earlier
                    # buckets under their own classification, just as if sent
                    # in separate MeterValues messages.
                    if meter_values:
                        self.process_measurands(
                            meter_values, transaction_matches, connector_id
                        )
                        processed = True
                        meter_values = []
                    self._observe_boot_meter(
                        meter, samples, bucket.get("timestamp"), connector_id, secondary
                    )
                elif (
                    meter_values
                    and latest
                    and latest.stamp is not None
                    and latest.stamp == self._register_time(bucket.get("timestamp"))
                ):
                    # A correction must see the mode established by earlier
                    # buckets, just as it would in a separate message.
                    self.process_measurands(meter_values, True, connector_id)
                    processed = True
                    meter_values = []
                raw_group = samples
                previous = latest
                samples, latest, activity, phase_owner = self._ordered_registers(
                    samples,
                    bucket.get("timestamp"),
                    latest,
                    phases,
                    multiphase,
                    secondary,
                    baseline=(
                        None
                        if connector_id in self._session_energy_sources
                        else self._session_meter_start(connector_id)
                    ),
                    mixed_start=connector_id in self._mixed_start,
                    boot=meter is not None,
                )
                if previous and latest and previous.location != latest.location:
                    # Finish the inlet groups before detecting how the outlet
                    # reports energy. This also covers both locations in one call.
                    if meter_values:
                        self.process_measurands(
                            meter_values, transaction_matches, connector_id
                        )
                        meter_values = []
                    self._clear_register_phases(connector_id)
                    self._reset_energy_mode(connector_id)
                has_activity |= activity
                # A clock total can settle the reporting mode during rollback
                # without proving that an uncertain transaction is still live.
                mixed = connector_id in self._mixed_start
                if mixed or (latest and latest.clock_resolved):
                    outlet = self._without_registers(samples, "Outlet")
                    normalized, values, _, owner = self._clock_evidence(outlet)
                    if values:
                        samples = normalized
                        multiphase.add(owner)
                        # An interleaved periodic leg has already been applied
                        # in sample order. Otherwise replace older bucket details.
                        if phase_owner != owner:
                            phases.update(values)
                        clock_location = owner
                if activity or mixed:
                    resolved = self._check_mixed_start(
                        connector_id, raw_group, samples, meter_values
                    )
                    if resolved is not None:
                        latest = self._clock_register(
                            latest,
                            self._register_time(bucket.get("timestamp")),
                            resolved,
                            raw_group,
                        )

                if latest is None:
                    # No periodic watermark yet: never send a mixed group
                    # to the generic phase parser as a single register.
                    normalized, values, combined, owner = self._clock_evidence(samples)
                    if combined and values:
                        multiphase.add(owner)
                        samples, phases, clock_location = normalized, values, owner
                if meter and self._clock_phase_group(samples):
                    processed = True
                    samples = self._boot_phase_samples(
                        port, meter, samples, replay=False
                    )
                if phase_owner is not None:
                    clock_location = phase_owner
                elif meter and (clock_values := self._complete_phases(samples)):
                    clock_location = next(
                        s.get(om.location, "Outlet")
                        for s in samples
                        if s.get(om.measurand, DEFAULT_MEASURAND) == DEFAULT_MEASURAND
                    )
                    # A separate clock group owns only its own meter details.
                    phases = clock_values
            if port not in self._boot_registers:
                samples = self._live_clock_samples(port, samples, phases, latest)
            for sampled_value in samples:
                measurand = sampled_value.get(om.measurand)
                if sampled_value.get(om.phase) and (
                    port in self._boot_registers
                    or clock_location is not None
                    or sampled_value.get(om.context) == "Sample.Clock"
                ):
                    measurand = sampled_value.get(om.measurand, DEFAULT_MEASURAND)
                value = sampled_value.get(om.value, None)
                # Where an empty string is supplied convert to 0
                try:
                    value = float(value)
                except (ValueError, TypeError):
                    value = 0.0
                unit = sampled_value.get(om.unit, None)
                phase = sampled_value.get(om.phase, None)
                location = sampled_value.get(om.location, None)
                if (
                    track_register
                    and location is None
                    and self._periodic_total(sampled_value) is not None
                ):
                    location = "Outlet"
                context = sampled_value.get(om.context, None)
                measurands.append(
                    MeasurandValue(measurand, value, phase, unit, context, location)
                )
            if measurands:
                meter_values.append(measurands)
                # Preserve the clock sum, then publish details in sample order.
                if clock_location is not None:
                    # The generic phase parser writes attributes eagerly, even
                    # when the lifetime write is held until the trigger reply.
                    attrs = self._metrics[(connector_id, DEFAULT_MEASURAND)].extra_attr
                    visible = dict(attrs)
                    if meter:
                        meter.clock_location = clock_location
                    try:
                        self.process_measurands(
                            meter_values, transaction_matches, connector_id
                        )
                    finally:
                        if meter:
                            meter.clock_location = None
                    meter_values = []
                    processed = True
            if track_register and phases and (meter or clock_location is not None):
                # Defer details from a different location until its total is
                # visible, including when a complete clock group supplied it.
                location = clock_location or latest.location
                if meter and self._visible_location(connector_id, meter) != location:
                    if visible is not None:
                        attrs.clear()
                        attrs.update(visible)
                    meter.deferred_phases.setdefault(location, {}).update(phases)
                else:
                    self._metrics[(connector_id, DEFAULT_MEASURAND)].extra_attr.update(
                        phases
                    )
                phases.clear()
                processed = True

        if track_register and latest is not None:
            self._last_register[connector_id] = latest
        if phases:
            self._metrics[(connector_id, DEFAULT_MEASURAND)].extra_attr.update(phases)
        if track_register and not (
            processed or meter_values or tx_ended or has_activity or phases
        ):
            # Discarded samples cannot confirm that a held connector is running.
            return call_result.MeterValues()
        if meter_values:
            self.process_measurands(
                meter_values, transaction_matches, connector_id, in_session=in_session
            )
            if transaction_matches and not tx_ended:
                stamp = self._register_time(bucket.get("timestamp"))
                self._select_register(
                    connector_id,
                    registers,
                    transaction_id,
                    bucket,
                    measurands,
                    stamp,
                )
            meter_values.append(measurands)

        # Values tagged with any transaction id, or sent while one runs on
        # their connector, may carry session energy even when they are not
        # this transaction's. Connector 0, the main meter, has no transaction of
        # its own and is in a session while any connector is.
        if connector_id > 0:
            running = bool(self._active_tx.get(connector_id, 0))
        else:
            running = any(tx for tx in self._active_tx.values())
        in_session = transaction_matches or bool(transaction_id) or running
        self.process_measurands(
            meter_values, transaction_matches, connector_id, in_session=in_session
        )

        if registers and transaction_matches and not tx_ended:
            self._periodic_registers[connector_id] = registers

        # The closing values are the last thing a charger sends for a session and
        # they still carry the final current and power, so they would otherwise
        # leave those sensors reading as though charging never stopped.
        if tx_ended:
            self._retire_boot_meter(connector_id, closing=True)
            self._zero_flow_measurands(connector_id)

        # A sample for the transaction a held connector still has settles it as
        # running; the closing values of that transaction settle it as over.
        if connector_id in self._tx_indeterminate and tx_has_id:
            if tx_ended:
                # The connector's own transaction is over, which is evidence
                # of how it ended; an unattributed stop is not claimed here.
                self._resolve_indeterminate(connector_id, running=False, claim=False)
            elif transaction_matches and has_activity:
                self._resolve_indeterminate(connector_id, running=True)

        # Session time comes from the recorded start, never from the id. The
        # closing values leave the final figure alone. A held connector only
        # gets here once the sample above has settled it as running, so its
        # timer stands still until the charger says something about it.
        if tx_has_id and transaction_matches and not tx_ended and has_activity:
            self._update_session_time(connector_id, transaction_id)
        self.hass.async_create_task(self.update(self.settings.cpid))
        return call_result.MeterValues()

    def _update_session_time(self, connector_id: int, transaction_id: int):
        """Refresh the timer only for confirmed activity on this connector."""
        started_at = self._ensure_session_start(connector_id, transaction_id)
        metric = self._metrics[(connector_id, csess.session_time)]
        metric.value = max(0, round((time.time() - started_at) / 60))
        metric.unit = UnitOfTime.MINUTES

    @on(Action.boot_notification)
    def on_boot_notification(self, **kwargs):
        """Handle a boot notification."""
        resp = call_result.BootNotification(
            current_time=datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            interval=3600,
            status=RegistrationStatus.accepted.value,
        )
        # Only the first report during a trigger is provisionally requested.
        self.triggered_boot_notification = (
            self._awaiting_boot_report()
            or self._pending_boot_generation == self.charger_generation
        )
        if self._pending_boot_generation == self.charger_generation:
            # One alternate clock per existing session, no raw message queue.
            self._pending_totals = {}
            self._boot_sequence = 0
            self._boot_registers = {
                port: self._new_boot_meter(port) for port in self._last_register
            }
        self.received_boot_notification = True
        _LOGGER.debug("Received boot notification for %s: %s", self.id, kwargs)

        self._ensure_tx_store_loaded()
        self.hass.async_create_task(self.async_update_device_info_v16(kwargs))
        request = self._expected_boot()
        if request is not None:
            self.triggered_boot_notification = True
        if request is not None and request.deadline is not None:
            self._boot_requests.remove(request)
        elif request is not None:
            # It was a reboot unless the charger accepts the request.
            request.reported = True
            request.registers, self._periodic_registers = self._periodic_registers, {}
        else:
            self._periodic_registers.clear()
            for pending in self._boot_requests:
                pending.registers = {}
        self._register_boot_notification()
        # The trigger applies only to this report. A later boot may reset the clock.
        self.triggered_boot_notification = False
        if request is not None and request.deadline is not None:
            self._complete_setup()
        self._expected_boot()
        return resp

    @on(Action.status_notification)
    def on_status_notification(self, connector_id, error_code, status, **kwargs):
        """Handle a status notification."""
        _LOGGER.debug(
            "Status notification from %s: connector=%s status=%s error_code=%s %s",
            self.id,
            connector_id,
            status,
            error_code,
            kwargs,
        )

        if connector_id == 0 or connector_id is None:
            self._metrics[(0, cstat.status)].value = status
            self._metrics[(0, cstat.error_code)].value = error_code
        else:
            self._metrics[(connector_id, cstat.status_connector)].value = status
            self._metrics[(connector_id, cstat.error_code_connector)].value = error_code

            if status in (
                ChargePointStatus.suspended_ev.value,
                ChargePointStatus.suspended_evse.value,
                ChargePointStatus.faulted.value,
            ):
                self._zero_flow_measurands(connector_id)

            # A connector held as unresolved after an unknown StopTransaction
            # is settled only by a status that proves something: Faulted or
            # Preparing leave it held rather than end a session that may be
            # running.
            if status in _TX_RUNNING_STATUSES:
                self._resolve_indeterminate(connector_id, running=True)
            elif status in _TX_ENDED_STATUSES:
                self._resolve_indeterminate(connector_id, running=False)

        self.hass.async_create_task(self.update(self.settings.cpid))
        return call_result.StatusNotification()

    @on(Action.firmware_status_notification)
    def on_firmware_status(self, status, **kwargs):
        """Handle firmware status notification."""
        self._metrics[0][cstat.firmware_status].value = status
        self.hass.async_create_task(self.update(self.settings.cpid))
        self.hass.async_create_task(self.notify_ha(f"Firmware upload status: {status}"))
        return call_result.FirmwareStatusNotification()

    @on(Action.diagnostics_status_notification)
    def on_diagnostics_status(self, status, **kwargs):
        """Handle diagnostics status notification."""
        _LOGGER.info("Diagnostics upload status: %s", status)
        self.hass.async_create_task(
            self.notify_ha(f"Diagnostics upload status: {status}")
        )
        return call_result.DiagnosticsStatusNotification()

    @on(Action.security_event_notification)
    def on_security_event(self, type, timestamp, **kwargs):
        """Handle security event notification."""
        _LOGGER.info(
            "Security event notification received: %s at %s [techinfo: %s]",
            type,
            timestamp,
            kwargs.get(om.tech_info.name, "none"),
        )
        self.hass.async_create_task(
            self.notify_ha(f"Security event notification received: {type}")
        )
        return call_result.SecurityEventNotification()

    @on(Action.authorize)
    def on_authorize(self, id_tag, **kwargs):
        """Handle an Authorization request."""
        self._metrics[0][cstat.id_tag].value = id_tag
        auth_status = self.get_authorization_status(id_tag)
        return call_result.Authorize(id_tag_info={om.status: auth_status})

    @on(Action.start_transaction)
    def on_start_transaction(self, connector_id, id_tag, meter_start, **kwargs):
        """Handle a Start Transaction request."""

        self._ensure_tx_store_loaded()
        auth_status = self.get_authorization_status(id_tag, connector_id)
        if auth_status == AuthorizationStatus.accepted.value:
            # A charger that gets no reply sends the same message again (OCPP 1.6
            # section 3.7.1). Answer with the id the first attempt was given.
            request = (id_tag, meter_start, kwargs)
            active_tx = self._active_tx.get(connector_id)
            if (
                kwargs.get("timestamp")
                and connector_id not in self._tx_indeterminate
                and self._start_requests.get(connector_id) == (active_tx, request)
            ):
                return call_result.StartTransaction(
                    id_tag_info={om.status: auth_status}, transaction_id=active_tx
                )
            tx_id = self._allocate_transaction_id()
            self._session_tokens[connector_id] = object()
            self._start_requests[connector_id] = (tx_id, request)
            self._ended_tx.pop(connector_id, None)
            self._persisted_meter_start.pop(connector_id, None)
            if connector_id in self._tx_indeterminate:
                # Whatever it held has been superseded; a stop that named it
                # can no longer be attributed to anyone.
                self._tx_indeterminate.discard(connector_id)
                self._invalidate_pending_stops(
                    connector_id, "started a new transaction"
                )
            self._multiphase_locations.pop(connector_id, None)
            self._last_register.pop(connector_id, None)
            self._retire_boot_meter(connector_id)
            self._active_tx[connector_id] = tx_id
            self.active_transaction_id = tx_id
            self._set_session_start(connector_id, time.time(), estimated=False)
            self._metrics[(connector_id, cstat.id_tag)].value = id_tag
            # StartTransaction is not always preceded by Authorize (local
            # authorization / cache). The HA IdTag sensor is charger-level
            # (connector 0); only set it on a single-connector charger.
            if self.settings.num_connectors == 1:
                self._metrics[0][cstat.id_tag.value].value = id_tag
            self._metrics[(connector_id, cstat.stop_reason)].value = ""
            self._metrics[(connector_id, csess.transaction_id)].value = tx_id
            try:
                meter_start_kwh = float(meter_start) / 1000.0
            except Exception:
                meter_start_kwh = 0.0
            self._metrics[(connector_id, csess.meter_start)].value = meter_start_kwh
            self._metrics[(connector_id, csess.meter_start)].unit = HA_ENERGY_UNIT
            self._confirmed_meter_start[connector_id] = int(tx_id)
            self._reset_energy_mode(connector_id)

            self._metrics[(connector_id, csess.session_time)].value = 0
            self._metrics[(connector_id, csess.session_time)].unit = UnitOfTime.MINUTES
            self._metrics[(connector_id, csess.session_energy)].value = 0.0
            self._metrics[(connector_id, csess.session_energy)].unit = HA_ENERGY_UNIT

            self._schedule_tx_store_save()
            self._report_transaction_start(connector_id, tx_id, connector_id)
            result = call_result.StartTransaction(
                id_tag_info={om.status: AuthorizationStatus.accepted.value},
                transaction_id=tx_id,
            )
        else:
            result = call_result.StartTransaction(
                id_tag_info={om.status: auth_status},
                transaction_id=0,
            )

        self.hass.async_create_task(self.update(self.settings.cpid))
        return result

    @on(Action.stop_transaction)
    def on_stop_transaction(self, meter_stop, timestamp, transaction_id, **kwargs):
        """Stop the current transaction (multi-connector)."""

        self._ensure_tx_store_loaded()
        conn = self._resolve_stop_connector(transaction_id)
        if conn is None:
            # Guessing here used to reset connector 1, ending a session that
            # may still be running and filing another connector's energy
            # against it. Hold every connector that could own this stop
            # instead: its timer stops advancing and the next status report
            # from the charger settles it.
            live = self._live_connectors()
            if live:
                self._tx_indeterminate.update(live)
                # A deferred report can settle only stops it followed.
                for port in live:
                    if meter := self._boot_registers.get(port):
                        meter.confirmed_while_held = False
                # Keep the stop's payload for whichever of them ended.
                self._pending_stops.append(
                    {
                        "transaction_id": transaction_id,
                        "meter_stop": meter_stop,
                        "reason": kwargs.get(om.reason.name, None),
                        "candidates": set(live),
                    }
                )
                _LOGGER.warning(
                    "%s: StopTransaction for unknown transaction id=%s; cannot "
                    "tell which of connectors %s it ends, holding their session "
                    "state until the charger reports their status",
                    self.id,
                    transaction_id,
                    live,
                )
            else:
                if int(self.num_connectors or 1) == 1:
                    # Home Assistant may still hold this id after a restart.
                    self._ended_tx[1] = int(transaction_id or 0)
                _LOGGER.warning(
                    "%s: StopTransaction for unknown transaction id=%s with no "
                    "transaction recorded on any connector; nothing to end",
                    self.id,
                    transaction_id,
                )
            self.hass.async_create_task(self.update(self.settings.cpid))
            return call_result.StopTransaction(
                id_tag_info={om.status: AuthorizationStatus.accepted.value}
            )

        # Reset active transaction (global + per-connector). A stop that names
        # this connector as a possible owner could have been a malformed
        # duplicate of this one, so it is discarded rather than left for
        # another connector to claim.
        self._invalidate_pending_stops(conn, "received its own StopTransaction")
        meter = self._clear_transaction_state(
            conn, transaction_id, kwargs.get(om.reason.name, None)
        )
        self.active_transaction_id = 0
        self._apply_stop_energy(conn, meter_stop, meter)

        self._zero_flow_measurands(conn)
        self._schedule_tx_store_save()

        self.hass.async_create_task(self.update(self.settings.cpid))
        return call_result.StopTransaction(
            id_tag_info={om.status: AuthorizationStatus.accepted.value}
        )

    @on(Action.data_transfer)
    def on_data_transfer(self, vendor_id, **kwargs):
        """Handle a Data transfer request."""
        _LOGGER.debug("Data transfer received from %s: %s", self.id, kwargs)
        self._metrics[0][cdet.data_transfer].value = datetime.now(tz=UTC)
        self._metrics[0][cdet.data_transfer].extra_attr = {vendor_id: kwargs}
        return call_result.DataTransfer(status=DataTransferStatus.accepted.value)

    @on(Action.heartbeat)
    def on_heartbeat(self, **kwargs):
        """Handle a Heartbeat."""
        now = datetime.now(tz=UTC)
        self._metrics[0][cstat.heartbeat].value = now
        self._async_refresh_metric_entities([cstat.heartbeat])
        return call_result.Heartbeat(current_time=now.strftime("%Y-%m-%dT%H:%M:%SZ"))
