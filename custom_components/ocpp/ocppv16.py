"""Representation of a OCPP 1.6 charging station."""

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta, UTC
import hashlib
import logging
import math
import re

import time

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

# StopTransaction identity: transaction ID, timestamp and final reading.
_StopKey = bytes
_MAX_PENDING_STOPS = 128
_MAX_BOOT_SAMPLES = 64


_StopTime = tuple[datetime, str]


def _stop_time(value) -> _StopTime | None:
    """Compare aware RFC 3339 times without changing the replay key."""
    if not isinstance(value, str):
        return None
    match = re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}[Tt][0-9]{2}:[0-9]{2}:[0-9]{2}"
        r"(?:\.([0-9]+))?(?:[Zz]|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])",
        value,
    )
    if not match:
        return None
    try:
        stamp = datetime.fromisoformat(value.upper())
    except ValueError:
        return None
    # datetime truncates after six digits. Compare the remaining decimal
    # digits exactly, ignoring trailing zeroes. Bound retained input.
    extra = (match[1] or "")[6:].rstrip("0")
    return (stamp, extra) if len(extra) <= 64 else None


def _stop_key(tx: int, timestamp, reading) -> bytes:
    """Keep fixed-size fingerprints instead of untrusted fields."""
    digest = hashlib.sha256()
    for field in (tx, timestamp, reading):
        raw = str(field).encode("utf-8", "surrogatepass")
        digest.update(len(raw).to_bytes(8))
        digest.update(raw)
    return digest.digest()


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
        self._send_checks: dict[asyncio.Task | None, Callable[[], None]] = {}
        self._session_tokens: dict[int, object] = {}
        self._active_tx: dict[int, int] = {}  # connector_id -> transaction_id
        self._reboot_ended: set[int] = set()
        # Session-only registers can arrive before the stop in source time.
        # Their ordering must never move the restart boundary backwards.
        self._direct_energy: set[int] = set()
        self._final_register: dict[int, _StopTime | None] = {}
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
        self._pending_stops: dict[_StopKey, dict] = {}
        # Retries may arrive after a new start has replaced _ended_tx.
        # A transaction fingerprint means received without any owner, not completed.
        self._recent_stops: dict[_StopKey, bytes] = {}
        self._retired_stops: dict[_StopKey, bytes] = {}
        self._discarded_candidates: dict[int, dict[_StopTime | None, bool]] = {}
        self._failed_stops: dict[bytes, tuple[int, object | None]] = {}
        self._released_peers: dict[_StopKey, tuple[_StopTime | None, dict]] = {}
        self._boot_samples: dict[
            tuple[int, bytes], tuple[object | None, int, list]
        ] = {}
        self._boot_registers: dict[
            tuple[int, bytes], tuple[object | None, int, list]
        ] = {}
        self._failed_boot_samples: dict[int, tuple[object | None, int, int, list]] = {}
        self._pre_boot_retries: set[tuple[int, bytes]] = set()
        self._boot_lock = asyncio.Lock()
        self._boot_pending = False
        self._early_boot = False
        self._closed_retries: dict[tuple[int, bytes], _StopTime | None] = {}
        self._retry_evidence: dict[int, tuple[bytes, _StopTime]] = {}
        self._last_stop_by_connector: dict[int, _StopKey] = {}
        self._settled_peers: dict[int, None] = {}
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
        """Forget how the charger reports energy, to be detected again.

        The mode is detected from MeterValues against a session's meter start,
        so a detection made for an earlier transaction, or against a meter
        start since replaced, must not decide how this one is read. The flag is
        charger-wide, so it is kept while a transaction is still running on
        another connector: that session may be the one it was detected on.
        Connector 0 is the main meter and never holds a transaction of its own.
        """
        if not any(
            tx for conn, tx in self._active_tx.items() if conn not in (0, connector_id)
        ):
            self._charger_reports_session_energy = False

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
        self._seal_unowned(tx_id)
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

    def _matching_stop_owners(self, tx, live):
        """Check both active and restored IDs before relying on fallback."""
        return [
            c
            for c in live
            if tx and tx in (self._active_tx.get(c), self._metric_transaction(c))
        ]

    def _resolve_stop_connector(self, transaction_id: int) -> int | None:
        """Find the connector a StopTransaction belongs to, or None if unsure.

        Never guesses: applying a stop to the wrong connector ends a session
        that is still running and files the other one's energy against it.
        None means the caller must contain the uncertainty instead.
        """
        tx = int(transaction_id or 0)
        live = self._live_connectors()
        owners = self._matching_stop_owners(tx, live)
        if owners:
            return owners[0] if len(owners) == 1 else None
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

    def _restore_stop_meter_start(self, connector_id: int, transaction_id: int) -> None:
        """Restore the matching baseline before computing energy or clearing state."""
        if int(self._active_tx.get(connector_id, 0) or 0) <= int(transaction_id or 0):
            # A stop can be the first to name the session after a restart, and
            # its final energy counts from that session's own start. A late one
            # for an earlier session leaves the running one's start alone.
            self._restore_meter_start(connector_id, transaction_id)

    def _clear_transaction_state(
        self, connector_id: int, transaction_id: int, stop_reason=None
    ) -> None:
        """Forget the connector's transaction: the per-connector part of a stop."""
        self._report_transaction_end(connector_id, transaction_id)
        self._release_stop_owner(connector_id, transaction_id)
        self._discarded_candidates.pop(connector_id, None)
        self._failed_boot_samples.pop(connector_id, None)
        self._session_tokens[connector_id] = object()
        self._reboot_ended.discard(connector_id)
        self._ended_tx[connector_id] = int(transaction_id or 0)
        self._active_tx[connector_id] = 0
        persisted_ms = self._persisted_meter_start.get(connector_id)
        if persisted_ms is not None and persisted_ms[0] <= int(transaction_id or 0):
            # One for a later transaction is kept: HA can be a session behind,
            # and this stop then ends the earlier one.
            self._persisted_meter_start.pop(connector_id, None)
        self._confirmed_meter_start.pop(connector_id, None)
        self._tx_started_at.pop(connector_id, None)
        self._tx_indeterminate.discard(connector_id)
        self._metrics[(connector_id, cstat.id_tag)].value = ""
        self._metrics[(connector_id, csess.transaction_id)].value = 0
        self._metrics[(connector_id, cstat.stop_reason)].value = stop_reason

    def _process_session_samples(self, port, values, matches, stopped):
        """Scope the shared synchronous parser's energy mode to this session."""
        previous = self._charger_reports_session_energy
        try:
            self._charger_reports_session_energy = (
                port in self._final_register if stopped else self._direct_meter(port)
            )
            self.process_measurands(values, matches, port)
            if (
                matches
                and self._active_tx.get(port)
                and self._charger_reports_session_energy
            ):
                self._direct_energy.add(port)
        finally:
            if stopped or not matches:
                self._charger_reports_session_energy = previous

    def _record_final_register(self, port, groups):
        """Only advance the cutoff after the parser accepted the register."""
        for group in groups:
            if self._has_final_total(group):
                stamp = _stop_time(group.get("timestamp"))
                previous = self._final_register[port]
                if stamp and (not previous or stamp > previous):
                    self._final_register[port] = stamp

    def _reset_meter_mode(self, connector_id):
        """Forget the previous session when adopting a new transaction."""
        self._direct_energy.discard(connector_id)
        if self.num_connectors == 1:
            self._charger_reports_session_energy = False

    def _direct_meter(self, connector_id: int) -> bool:
        """Use the meter mode detected for this connector alone."""
        if self.num_connectors == 1:
            return self._charger_reports_session_energy
        return connector_id in self._direct_energy

    def _apply_stop_energy(self, connector_id: int, meter_stop) -> None:
        """Set the session's energy from the meter reading at its stop."""
        ms_key = (connector_id, csess.meter_start)
        if self._metrics[ms_key].value is None or self._direct_meter(connector_id):
            return
        try:
            session_kwh = int(meter_stop) / 1000.0 - float(self._metrics[ms_key].value)
        except Exception:
            return
        # A stop below the start value can't be told apart from a
        # session-relative meter, a meter replacement, a reset or a rollover,
        # so keep the session value already derived instead of publishing a
        # negative or the raw register.
        if session_kwh < 0:
            return
        self._metrics[(connector_id, csess.session_energy)].value = session_kwh

    def _forget_stop_candidate(self, connector_id: int) -> None:
        """Record that this connector can no longer own any pending stop.

        Used when the connector proves its transaction is still running: the
        stop was not its, so it is kept for the remaining candidates.
        """
        self._discarded_candidates.pop(connector_id, None)
        for key, pending in list(self._pending_stops.items()):
            candidates = pending["candidates"]
            if connector_id in candidates:
                candidates.remove(connector_id)
                if not candidates:
                    # No status can claim this stop. A later exact match
                    # may still settle it, regardless of peer update order.
                    self._retire_pending_stop(key, pending["waiting"])

    def _hold_discarded(self, candidates, stopped, *, lost=True):
        """Track stop times and whether an unassigned reading was lost."""
        for port in candidates:
            if not self._known_stop_connector(port) and not (
                1 <= port <= _MAX_CONNECTORS and self._active_tx.get(port)
            ):
                continue
            times = self._discarded_candidates.setdefault(port, {})
            times[stopped] = lost or times.get(stopped, False)
            if len(times) > _MAX_PENDING_STOPS:
                times.pop(
                    None if None in times else min(t for t in times if t is not None)
                )

    def _invalidate_pending_stops(self, connector_id: int, evidence: str) -> None:
        """Drop every pending stop this connector could have owned.

        Evidence that a candidate's transaction ended by another route - its
        own StopTransaction, its closing values, a new transaction starting on
        it - means an unattributed stop naming it may have been a malformed
        duplicate for it, so no other candidate can be shown to own it.
        """
        # A dropped payload cannot prove its other candidates are running.
        # Keep their holds until the charger reports their own status.
        for pending in self._pending_stops.values():
            if connector_id in pending["candidates"]:
                self._hold_discarded(pending["candidates"], pending["stopped"])
        self._discarded_candidates.pop(connector_id, None)
        dropped = 0
        for key, pending in list(self._pending_stops.items()):
            if connector_id in pending["candidates"]:
                self._retire_pending_stop(key, pending["waiting"])
                dropped += 1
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
        if any(self._discarded_candidates.get(connector_id, {}).values()):
            self._mark_ambiguous(connector_id)
            self._forget_stop_candidate(connector_id)
            return None
        mine = [
            (k, p)
            for k, p in self._pending_stops.items()
            if connector_id in p["candidates"]
        ]
        provisional = any(
            connector_id in p["released"]
            and p["released"][connector_id] is self._session_tokens.get(connector_id)
            for p in self._pending_stops.values()
        )
        if len(mine) == 1 and not provisional and not mine[0][1]["ambiguous"]:
            key, pending = mine[0]
            self._hold_discarded(
                pending["candidates"] - {connector_id}, pending["stopped"], lost=False
            )
            self._pending_stops.pop(key, None)
            self._remember_stop(key)
            self._remember_connector_stop(connector_id, key)
            return pending
        self._forget_stop_candidate(connector_id)
        if mine:
            # Removing an idle candidate proves nothing about which reading
            # was its own. Later eliminations cannot make these claims safe.
            for _, pending in mine:
                pending["ambiguous"] = True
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

    def _confirm_peer(self, connector_id, running, samples, *, closing):
        """Check each stop independently, including already released peers."""
        latest = None
        if samples is not None:
            latest = max(
                (
                    stamp
                    for group in samples
                    if (stamp := _stop_time(group.get("timestamp"))) is not None
                ),
                default=None,
            )

        def newer(stopped):
            return samples is None or (
                latest is not None
                and (
                    stopped is None
                    or latest > stopped
                    or (not running and latest == stopped)
                )
            )

        confirmed = self._confirm_candidates(connector_id, running, newer)
        # A released peer is no longer a candidate for this stop. A dated
        # end for its own session can close it independently of the owner.
        own_end = closing and latest is not None and confirmed
        # An exact owner's stop may have arrived before its peers report
        # idle. Never settle a successor or transfer the owner's energy.
        for key, (stopped, peers) in list(self._released_peers.items()):
            if connector_id not in peers or not (own_end or newer(stopped)):
                continue
            if (
                peers[connector_id] is self._session_tokens.get(connector_id)
                and not running
            ):
                if not closing and latest is None:
                    continue
                self._mark_ambiguous(connector_id)
                self._tx_indeterminate.add(connector_id)
                confirmed = True
            del peers[connector_id]
            if not peers:
                del self._released_peers[key]
        for key, pending in list(self._pending_stops.items()):
            released = pending["released"]
            if connector_id not in released or not (
                own_end or newer(pending["stopped"])
            ):
                continue
            if not running and released[connector_id] is self._session_tokens.get(
                connector_id
            ):
                self._mark_ambiguous(connector_id)
                if not closing and latest is None:
                    # An undated idle report alone cannot settle a released
                    # peer. Keep the token in case the owner is refuted.
                    continue
                # This same session is known idle after its earlier stop.
                # A later disputed stop cannot supply its closing values.
                confirmed = True
                self._tx_indeterminate.add(connector_id)
            del released[connector_id]
            if not released and not pending["candidates"]:
                self._retire_pending_stop(key, pending["waiting"])
        return confirmed

    def _mark_ambiguous(self, connector_id):
        """Prevent provisional ownership from proving a different stop."""
        for pending in self._pending_stops.values():
            if connector_id in pending["candidates"]:
                pending["ambiguous"] = True

    def _confirm_candidates(self, connector_id, running, newer):
        """Exclude only the stops predating a running report."""
        times = self._discarded_candidates.get(connector_id, {})
        verdicts = [newer(t) for t in times]
        if running and times:
            for t in list(times):
                if newer(t):
                    del times[t]
            if not times:
                self._discarded_candidates.pop(connector_id)
        for key, pending in list(self._pending_stops.items()):
            candidates = pending["candidates"]
            if connector_id not in candidates:
                continue
            eligible = newer(pending["stopped"])
            verdicts.append(eligible)
            if running and eligible:
                candidates.remove(connector_id)
                if not candidates:
                    self._retire_pending_stop(key, pending["waiting"])
        if not running and any(verdicts) and not all(verdicts):
            # An idle report between stops settles the session without
            # proving which final reading, if any, belongs to it.
            self._mark_ambiguous(connector_id)
            return True
        return all(verdicts)

    def _resolve_indeterminate(
        self, connector_id: int, *, running: bool, claim: bool = True, samples=None
    ) -> None:
        """Settle a connector whose transaction state was held as unresolved.

        `claim` is True only for a status report saying the connector is idle
        with nothing else known: then a pending stop may be attributed to it.
        Any other evidence that its transaction ended (closing values) passes
        claim=False, and the stops it could have owned are discarded instead.
        """
        if not self._confirm_peer(connector_id, running, samples, closing=not claim):
            return
        if connector_id not in self._tx_indeterminate:
            return
        if running:
            self._tx_indeterminate.discard(connector_id)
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
            tx = self._active_tx.get(connector_id) or self._metric_transaction(
                connector_id
            )
            self._restore_stop_meter_start(connector_id, tx)
            self._clear_transaction_state(
                connector_id, tx, pending.get("reason") if pending else None
            )
            if self.num_connectors == 1 and self.active_transaction_id == tx:
                self.active_transaction_id = 0
            if tx and self._known_stop_connector(connector_id):
                self._remember_settled_peer(tx)
            if pending is not None:
                self._apply_stop_energy(connector_id, pending.get("meter_stop"))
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

    def _reset_protocol_generation_state(self) -> None:
        """Expire a pending boot request when its connection is replaced."""
        super()._reset_protocol_generation_state()
        self.triggered_boot_notification = False
        self._boot_pending = False
        # A serialized trigger may still be awaiting its response. The
        # report belongs to that request even across a silent reconnect.
        if not self._early_boot:
            self._pre_boot_retries.clear()
            self._boot_samples.clear()
            self._boot_registers.clear()

    async def trigger_boot_notification(self):
        """Trigger a boot notification."""
        req = call.TriggerMessage(requested_message=MessageTrigger.boot_notification)
        # A report has no request ID. Serialize requests, but never block
        # the inbound handler waiting for the TriggerMessage response.
        async with self._boot_lock:
            if self.triggered_boot_notification:
                # One accepted report is still outstanding. Do not send a
                # second indistinguishable trigger.
                return True
            self._boot_pending = True
            accepted = False
            try:
                resp = await self.call(req)
                accepted = resp.status == TriggerMessageStatus.accepted
                if not accepted:
                    _LOGGER.warning("Failed with response: %s", resp.status)
                return accepted
            finally:
                replay = {}
                if self._boot_pending or self._early_boot:
                    if accepted and not self._early_boot:
                        self.triggered_boot_notification = True
                    elif self._early_boot:
                        keys = (
                            self._boot_registers.keys()
                            if accepted
                            else self._pre_boot_retries
                        )
                        for key in keys:
                            saved = (
                                self._boot_registers if accepted else self._boot_samples
                            ).get(key)
                            port = key[0]
                            ended = self._ended_tx.get(port)
                            if accepted:
                                # Same clock: recover only a withheld closing
                                # register, never a provisional restart.
                                if not (
                                    saved
                                    and port in self._final_register
                                    and ended == saved[1]
                                ):
                                    continue
                            else:
                                self._closed_retries.pop(key, None)
                                if ended and key[1] == _stop_key(ended, "", ""):
                                    self._reboot_ended.add(port)
                                    if port in self._final_register:
                                        self._final_register[port] = None
                            if saved and saved[0] is self._session_tokens.get(port):
                                _, tx, groups = saved
                                if accepted:
                                    boundary = self._closed_retries.get(key)
                                    if not boundary:
                                        continue
                                    register = self._late_final_register(
                                        port,
                                        self._group_final_samples(groups),
                                        boundary,
                                    )
                                    if not register:
                                        continue
                                    groups = [register]
                                group = groups[0]
                                rank = (
                                    _stop_time(group["timestamp"]),
                                    self._closing_group(group),
                                )
                                # Rank ownership by the latest activity. A newer
                                # voltage-only end cannot replace closing energy.
                                if (
                                    not accepted
                                    and rank[1]
                                    and port in self._final_register
                                ):
                                    groups = self._reset_clock_end(groups)
                                else:
                                    groups = [group]
                                if port not in replay or rank > replay[port][0]:
                                    replay[port] = (rank, tx, groups)
                                elif rank == replay[port][0]:
                                    # Equally recent IDs cannot establish ownership.
                                    replay[port] = (rank, None, [])
                        if not accepted:
                            self._notify_reboot()
                early = self._early_boot
                self._boot_pending = False
                self._early_boot = False
                self._pre_boot_retries.clear()
                self._boot_samples.clear()
                self._boot_registers.clear()
                if early:
                    if accepted:
                        self._resume_boot_retries()
                    else:
                        self._failed_boot_samples.clear()
                for port, (rank, tx, groups) in replay.items():
                    if (
                        tx
                        and not self._active_tx.get(port)
                        and not self._superseded_after_boot(
                            port,
                            rank[0],
                            ignore=_stop_key(tx, "", "") if accepted else None,
                        )
                    ):
                        self._failed_boot_samples[port] = (
                            self._session_tokens.get(port),
                            self.charger_generation,
                            tx,
                            groups,
                        )
                        if not self._replay_boot_sample(port, tx):
                            # Give other connectors priority over a transient failure.
                            self.hass.loop.call_soon(self._replay_boot_sample, port, tx)

    @classmethod
    def _reset_clock_end(cls, groups):
        """Keep a voltage end separate from an unrelated context-free total."""
        group = cls._normalize_final_group(groups[0])
        if cls._closing_registers(group):
            return [group]
        samples = [
            s
            for s in group[om.sampled_value.name]
            if s.get(om.measurand, DEFAULT_MEASURAND) != DEFAULT_MEASURAND
            or s.get(om.context) == ReadingContext.transaction_end.value
        ]
        previous = [cls._normalize_final_group(g) for g in groups[1:2]]
        return [*previous, {**group, om.sampled_value.name: samples}]

    def _resume_boot_retries(self):
        """Carry a failed batch across exactly one confirmed requested report."""
        for port, (token, generation, tx, groups) in list(
            self._failed_boot_samples.items()
        ):
            if generation + 1 != self.charger_generation:
                self._failed_boot_samples.pop(port)
                continue
            self._failed_boot_samples[port] = (
                token,
                self.charger_generation,
                tx,
                groups,
            )
            self._replay_boot_sample(port, tx)

    def _replay_boot_sample(self, port, tx):
        """Retry only the selected session, with at most one saved batch per port."""
        pending = self._failed_boot_samples.get(port)
        if self._early_boot or pending is None or pending[2] != tx:
            return True
        token, generation, _, groups = self._failed_boot_samples.pop(port)
        if (
            token is not self._session_tokens.get(port)
            or generation != self.charger_generation
            or self._active_tx.get(port) not in (None, 0, tx)
        ):
            return True
        failed = []
        for group in groups:
            try:
                self.on_meter_values(port, [group], transaction_id=tx)
            except Exception:
                failed.append(group)
                _LOGGER.exception(
                    "Could not replay buffered meter values for connector %s", port
                )
        if failed:
            self._failed_boot_samples[port] = (token, generation, tx, failed)
        return not failed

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
    ) -> bool:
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
            value = await self.get_configuration(key)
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
            if not math.isfinite(value) or value <= 0:
                raise HomeAssistantError("Invalid charging limit after unit conversion")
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

    async def async_update_device_info_v16(self, boot_info: dict):
        """Update device info asynchronuously."""

        _LOGGER.debug("Updating device info %s: %s", self.settings.cpid, boot_info)
        await self.async_update_device_info(
            boot_info.get(om.charge_point_serial_number.name, None),
            boot_info.get(om.charge_point_vendor.name, None),
            boot_info.get(om.charge_point_model.name, None),
            boot_info.get(om.firmware_version.name, None),
        )

    @on(Action.meter_values)
    def on_meter_values(self, connector_id: int, meter_value: list[dict], **kwargs):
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
        if tx_has_id and connector_id in self._failed_boot_samples:
            self._replay_boot_sample(connector_id, transaction_id)
        reopening = tx_has_id and self._ended_tx.get(connector_id) == transaction_id
        meter_value = self._retry_samples(connector_id, transaction_id, meter_value)
        if not meter_value:
            return call_result.MeterValues()
        tx_end_context = any(self._closing_group(group) for group in meter_value)
        closing_phases = None
        if tx_end_context and tx_has_id and self._pending_stops:
            meter_value, closing_phases = self._prepare_owner_end(
                connector_id, transaction_id, meter_value
            )

        # Restore missing per-connector meter_start / active_transaction_id from HA if possible.
        ms_key = (connector_id, csess.meter_start)
        tx_key = (connector_id, csess.transaction_id)
        session_key = (connector_id, csess.session_time)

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
        if (
            tx_end_context
            and tx_has_id
            and not current_tx
            and connector_id in self._final_register
            and self._ended_tx.get(connector_id) != transaction_id
        ):
            # Remember the foreign close without assigning its energy to the
            # displayed transaction or reviving it on a queued periodic sample.
            self._observe_retry_owner(
                connector_id, transaction_id, meter_value, closing=True
            )
            return call_result.MeterValues()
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
            self._final_register.pop(connector_id, None)
            if not reopening:
                self._reset_meter_mode(connector_id)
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
        if n_con == 1 and connector_id != 0:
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

        meter_values: list[list[MeasurandValue]] = []
        for bucket in meter_value:
            measurands: list[MeasurandValue] = []
            samples = bucket.get(om.sampled_value.name, [])
            has_register = None
            for sampled_value in samples:
                measurand = sampled_value.get(om.measurand, None)
                if (
                    tx_end_context
                    and (
                        closing_phases is not None
                        or connector_id in self._final_register
                    )
                    and (measurand or DEFAULT_MEASURAND) == DEFAULT_MEASURAND
                    and not self._usable_register({**sampled_value, om.phase: None})
                ):
                    continue
                value = sampled_value.get(om.value, None)
                # Where an empty string is supplied convert to 0
                try:
                    value = float(value)
                except (ValueError, TypeError, OverflowError):
                    # Preserve the zero fallback for an isolated malformed value.
                    # Never let that fallback outrank a usable phase reading.
                    if (measurand or DEFAULT_MEASURAND) == DEFAULT_MEASURAND:
                        if has_register is None:
                            has_register = any(
                                self._usable_register({**other, om.phase: None})
                                for other in samples
                            )
                        if has_register:
                            continue
                    value = 0.0
                if not math.isfinite(value):
                    continue
                unit = sampled_value.get(om.unit, None)
                phase = sampled_value.get(om.phase, None)
                location = sampled_value.get(om.location, None)
                context = sampled_value.get(om.context, None)
                measurands.append(
                    MeasurandValue(measurand, value, phase, unit, context, location)
                )
            meter_values.append(measurands)

        self._process_session_samples(
            connector_id, meter_values, transaction_matches, tx_ended and not current_tx
        )
        if closing_phases and not self._direct_meter(connector_id):
            # Publish one coherent breakdown. Older phases need not share
            # this observation's timestamp, unit or measurement location.
            attrs = self._metrics[(connector_id, DEFAULT_MEASURAND)].extra_attr
            for phase in ("L1", "L2", "L3", "L1-N", "L2-N", "L3-N", "N"):
                attrs.pop(phase, None)
            attrs.update(closing_phases)
            attrs[om.unit] = "kWh"
        pending = self._failed_boot_samples.get(connector_id)
        if pending and pending[2] == transaction_id:
            # Successful newer energy supersedes an earlier failed replay.
            old = _stop_time(pending[3][0].get("timestamp"))
            if (
                old
                and self._has_final_total(pending[3][0])
                and any(
                    (_stop_time(group.get("timestamp")) or ()) >= old
                    and self._has_final_total(group)
                    for group in meter_value
                )
            ):
                remaining = pending[3][1:]
                # Supersede only energy, not other samples in the failed group.
                first = pending[3][0]
                telemetry = [
                    s
                    for s in first.get(om.sampled_value.name, [])
                    if s.get(om.measurand, DEFAULT_MEASURAND) != DEFAULT_MEASURAND
                ]
                if telemetry:
                    remaining.insert(0, {**first, om.sampled_value.name: telemetry})
                if remaining:
                    self._failed_boot_samples[connector_id] = (*pending[:3], remaining)
                else:
                    self._failed_boot_samples.pop(connector_id, None)
        if tx_ended and not current_tx and connector_id in self._final_register:
            self._record_final_register(connector_id, meter_value)

        # The closing values are the last thing a charger sends for a session and
        # they still carry the final current and power, so they would otherwise
        # leave those sensors reading as though charging never stopped.
        if tx_ended:
            self._zero_flow_measurands(connector_id)

        # A newer matching closing reading also vetoes an older stop.
        # Record it before clearing a connector held by a different stop.
        if (
            tx_has_id
            and (
                self._active_tx.get(connector_id) == transaction_id
                or (tx_ended and not current_tx)
            )
            and (
                (tx_end_context and not current_tx)
                or self._pending_stops
                or any(self._recent_stops.values())
                or any(self._retired_stops.values())
                or self._closed_retries
            )
        ):
            self._observe_retry_owner(
                connector_id, transaction_id, meter_value, closing=tx_ended
            )

        # A sample for the transaction a held connector still has settles it as
        # running; the closing values of that transaction settle it as over.
        if tx_has_id and (
            connector_id in self._tx_indeterminate
            or self._pending_stops
            or self._released_peers
        ):
            if tx_ended:
                # The connector's own transaction is over, which is evidence
                # of how it ended; an unattributed stop is not claimed here.
                self._resolve_indeterminate(
                    connector_id,
                    running=False,
                    claim=False,
                    samples=[
                        group for group in meter_value if self._closing_group(group)
                    ],
                )
            elif transaction_matches:
                self._resolve_indeterminate(
                    connector_id, running=True, samples=meter_value
                )

        # Session time comes from the recorded start, never from the id. The
        # closing values leave the final figure alone. A held connector only
        # gets here once the sample above has settled it as running, so its
        # timer stands still until the charger says something about it.
        if (
            tx_has_id
            and transaction_matches
            and not tx_ended
            and connector_id not in self._tx_indeterminate
        ):
            started_at = self._ensure_session_start(connector_id, transaction_id)
            self._metrics[session_key].value = max(
                0, round((time.time() - started_at) / 60)
            )
            self._metrics[session_key].unit = UnitOfTime.MINUTES
        self.hass.async_create_task(self.update(self.settings.cpid))
        return call_result.MeterValues()

    @on(Action.boot_notification)
    def on_boot_notification(self, **kwargs):
        """Handle a boot notification."""
        resp = call_result.BootNotification(
            current_time=datetime.now(tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            interval=3600,
            status=RegistrationStatus.accepted.value,
        )
        self.received_boot_notification = True
        _LOGGER.debug("Received boot notification for %s: %s", self.id, kwargs)

        self._ensure_tx_store_loaded()
        self.hass.async_create_task(self.async_update_device_info_v16(kwargs))
        if not self.triggered_boot_notification:
            if self._boot_pending and not self._early_boot:
                self._pre_boot_retries = set(self._closed_retries)
                self._early_boot = True
                self.triggered_boot_notification = True
            else:
                # A second report supersedes all provisional evidence.
                self._failed_boot_samples.clear()
                self._early_boot = False
                self._boot_pending = False
                self._boot_samples.clear()
                self._boot_registers.clear()
                self._pre_boot_retries.clear()
                self._closed_retries.clear()
                self._reboot_ended = set(self._ended_tx)
                self._final_register = dict.fromkeys(self._final_register)
        self._register_boot_notification()
        if self.triggered_boot_notification and not self._early_boot:
            self._resume_boot_retries()
        self.triggered_boot_notification = False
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
            if status in _TX_RUNNING_STATUSES or status in _TX_ENDED_STATUSES:
                self._resolve_indeterminate(
                    connector_id,
                    running=status in _TX_RUNNING_STATUSES,
                    samples=[kwargs] if "timestamp" in kwargs else None,
                )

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
            tx_id = self._allocate_transaction_id()
            self._release_stop_owner(connector_id)
            self._direct_energy.discard(connector_id)
            self._failed_boot_samples.pop(connector_id, None)
            self._session_tokens[connector_id] = object()
            self._reboot_ended.discard(connector_id)
            self._ended_tx.pop(connector_id, None)
            self._persisted_meter_start.pop(connector_id, None)
            if connector_id in self._tx_indeterminate:
                # Whatever it held has been superseded; a stop that named it
                # can no longer be attributed to anyone.
                self._tx_indeterminate.discard(connector_id)
                self._invalidate_pending_stops(
                    connector_id, "started a new transaction"
                )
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

    def _retire_pending_stop(self, key: _StopKey, waiting: bytes = b"") -> None:
        """Keep a bounded receipt without displacing more recent stops."""
        pending = self._pending_stops.pop(key)
        if pending["released"]:
            self._released_peers[key] = (pending["stopped"], pending["released"])
        self._retired_stops[key] = waiting
        if len(self._retired_stops) > _MAX_PENDING_STOPS:
            oldest = next(iter(self._retired_stops))
            del self._retired_stops[oldest]
            self._released_peers.pop(oldest, None)

    def _release_stop_owner(self, port: int, tx: int = 0) -> None:
        """Seal only IDs no other live connector can still resolve."""
        self._retry_evidence.pop(port, None)
        self._final_register.pop(port, None)
        leaving = {tx, self._active_tx.get(port), self._metric_transaction(port)}
        for other in self._live_connectors():
            if other != port:
                leaving.discard(self._active_tx.get(other))
                leaving.discard(self._metric_transaction(other))
        for previous in leaving:
            if previous:
                self._seal_unowned(previous)

    def _seal_unowned(self, tx: int | None) -> None:
        """Close the retry window on a new local start or end."""
        if tx:
            fingerprint = _stop_key(tx, "", "")
            for key, pending in list(self._pending_stops.items()):
                if pending["waiting"] == fingerprint:
                    if pending["candidates"]:
                        pending["waiting"] = b""
                    else:
                        self._retire_pending_stop(key)
            for history in (self._recent_stops, self._retired_stops):
                for key, waiting in history.items():
                    if waiting == fingerprint:
                        history[key] = b""

    def _remember_stop(self, key: bytes, waiting: int = 0) -> None:
        """Bound the combined receipt and completion history."""
        # A newly completed stop gets its full retention window.
        self._recent_stops.pop(key, None)
        self._recent_stops[key] = _stop_key(waiting, "", "") if waiting else b""
        if len(self._recent_stops) > 64:
            del self._recent_stops[next(iter(self._recent_stops))]

    def _known_stop_connector(self, conn: int) -> bool:
        """Only reserve per-port replay state within the station's known range."""
        return 1 <= conn <= min(int(self.num_connectors or 1), _MAX_CONNECTORS)

    def _remember_connector_stop(self, conn: int, key: _StopKey) -> None:
        """Keep out-of-range stops only in the bounded shared history."""
        if self._known_stop_connector(conn):
            self._last_stop_by_connector[conn] = key

    @staticmethod
    def _closing_group(group):
        """Check for a closing context within one timestamped group."""
        return any(
            value.get(om.context) == ReadingContext.transaction_end.value
            for value in group.get(om.sampled_value.name, [])
        )

    def _superseded_after_boot(self, port, stamp, *, ignore=None):
        """Apply the same post-boot evidence to delayed and direct samples."""
        return any(
            conn == port and fingerprint != ignore and (end is None or end >= stamp)
            for (conn, fingerprint), end in self._closed_retries.items()
        )

    def _retry_samples(self, conn, tx, groups):
        """Filter stale groups only for known retry targets."""
        # After a reset, protect against context-free final values while
        # allowing explicit activity on the charger's new clock.
        if tx and conn in self._reboot_ended and not self._active_tx.get(conn):
            ordered, periodic = self._ordered_retry_groups(groups, False, None, True)
            if periodic and not any(self._closing_group(group) for group in ordered):
                if self._superseded_after_boot(conn, periodic):
                    return []
                if self._ended_tx.get(conn) == tx:
                    self._reboot_ended.discard(conn)
                    self._ended_tx.pop(conn, None)
            groups = ordered
        evidence = self._retry_evidence.get(conn)
        # Keep the original groups for a rejected trigger on a reset clock.
        original = groups
        if not tx or (not evidence and not self._closed_retries and len(groups) < 2):
            return groups
        if not self._known_stop_connector(conn):
            return groups
        fingerprint = _stop_key(tx, "", "")
        key = (conn, fingerprint)
        closed = key in self._closed_retries and self._active_tx.get(conn) != tx
        if closed:
            if self._ended_tx.get(conn) == tx and (
                self._active_tx.get(conn) or self._metric_transaction(conn)
            ):
                # A successor adopted via MeterValues owns this port now.
                return []
            boundary = self._closed_retries[key]
        elif evidence and evidence[0] == fingerprint:
            boundary = evidence[1]
        elif len(groups) > 1 and (
            any(
                p["waiting"] == fingerprint
                or conn in p["released"]
                or conn in p["candidates"]
                for p in self._pending_stops.values()
            )
            or any(
                conn in peers and peers[conn] is self._session_tokens.get(conn)
                for _, peers in self._released_peers.values()
            )
            or fingerprint in self._recent_stops.values()
            or fingerprint in self._retired_stops.values()
        ):
            boundary = None
        else:
            return groups

        ended = self._ended_tx.get(conn) == tx
        direct = closed and ended and conn in self._final_register
        if direct:
            groups = self._group_final_samples(groups)
            groups = self._filter_final_registers(conn, groups, boundary)
        result, latest = self._ordered_retry_groups(groups, closed, boundary, ended)
        if direct and boundary and latest is None:
            recovery = original if key in self._pre_boot_retries else groups
            self._recover_final_register(key, tx, recovery, boundary, result)

        # A provisional report may be a real restart with a reset clock.
        # Keep the latest dated activity per target across messages.
        # An end wins a tie, just as in the normal ordering path.
        if key in self._pre_boot_retries:
            previous = self._boot_samples.get(key)
            candidates = (
                list(previous[2])
                if previous and previous[0] is self._session_tokens.get(conn)
                else []
            )
            candidates.extend(
                group
                for group in original
                if (group not in result or (direct and self._closing_group(group)))
                and _stop_time(group.get("timestamp"))
                and (
                    self._closing_group(group)
                    or (direct and self._has_final_total(group))
                    or any(
                        s.get(om.context) == ReadingContext.sample_periodic.value
                        for s in group.get(om.sampled_value.name, [])
                    )
                )
            )
            if candidates:
                # Coalesce complementary closing samples even across messages.
                pending = self._boot_registers.get(key)
                if (
                    direct
                    and pending
                    and pending[0] is self._session_tokens.get(conn)
                    and pending[1] == tx
                ):
                    stamps = {_stop_time(g["timestamp"]) for g in candidates}
                    candidates.extend(
                        g for g in pending[2] if _stop_time(g["timestamp"]) in stamps
                    )
                candidates = self._buffer_boot_groups(candidates)
                # Context-free totals may complement a closing observation,
                # but cannot establish activity on a reset clock by themselves.
                activity = [
                    g
                    for g in candidates
                    if self._closing_group(g)
                    or any(
                        s.get(om.context) == ReadingContext.sample_periodic.value
                        for s in g[om.sampled_value.name]
                    )
                ]
                if activity:
                    latest_group = max(
                        activity, key=lambda g: _stop_time(g["timestamp"])
                    )
                    retained = [latest_group]
                    if direct:
                        self._retain_boot_totals(retained, candidates)
                    self._boot_samples[key] = (
                        self._session_tokens.get(conn),
                        tx,
                        retained,
                    )

        # Only an explicitly periodic reading newer than the known end
        # can distinguish resumed activity from context-free final values.
        if (
            closed
            and self._ended_tx.get(conn) == tx
            and latest is not None
            and not any(self._closing_group(group) for group in result)
        ):
            self._ended_tx.pop(conn, None)
        return result

    @staticmethod
    def _usable_register(sample):
        """Only a usable import register can settle a final reading."""
        if sample.get(om.measurand, DEFAULT_MEASURAND) != DEFAULT_MEASURAND:
            return False
        if sample.get(om.phase) is not None or not ChargePoint._raw_energy(sample):
            return False
        if sample.get(om.context) == ReadingContext.transaction_begin.value:
            return False
        try:
            value = float(sample.get(om.value))
        except (ValueError, TypeError, OverflowError):
            return False
        return math.isfinite(value) and value >= 0

    @staticmethod
    def _buffer_boot_groups(groups):
        """Keep raw phases until all fragments at a timestamp have arrived."""

        def role(sample):
            context = sample.get(om.context)
            if ChargePoint._usable_register({**sample, om.phase: None}):
                return ("energy", context, sample.get(om.phase))
            if context in (
                ReadingContext.transaction_end.value,
                ReadingContext.sample_periodic.value,
            ):
                return ("activity", context)
            return None

        def kwh(sample):
            return ChargePoint.get_energy_kwh(
                MeasurandValue(
                    DEFAULT_MEASURAND,
                    float(sample[om.value]),
                    sample.get(om.phase),
                    sample.get(om.unit),
                    sample.get(om.context),
                    sample.get(om.location),
                )
            )

        merged = {}
        reserved = {}
        for group in groups:
            stamp = _stop_time(group.get("timestamp"))
            if stamp is None:
                continue
            if stamp not in merged:
                merged[stamp] = {**group, om.sampled_value.name: []}
                reserved[stamp] = {}
            samples = merged[stamp][om.sampled_value.name]
            slots = reserved[stamp]
            for sample in group.get(om.sampled_value.name, []):
                required = role(sample)
                if required in slots and required[0] == "energy":
                    # Equal phase and context have equal parser priority.
                    # Keep the largest reading in kWh, regardless of arrival order.
                    index = slots[required]
                    if kwh(sample) > kwh(samples[index]):
                        samples[index] = sample
                    continue
                if sample in samples:
                    continue
                if len(samples) < _MAX_BOOT_SAMPLES:
                    index = len(samples)
                    samples.append(sample)
                elif required and required not in slots:
                    # Evict incidental telemetry first.
                    occupied = set(slots.values())
                    index = next(
                        (i for i in reversed(range(len(samples))) if i not in occupied),
                        None,
                    )
                    if (
                        index is None
                        and required[1] == ReadingContext.transaction_end.value
                    ):
                        # Losing the end marker could reopen a stopped session.
                        # Keep closing, unmarked and periodic registers intact.
                        for key in reversed(slots):
                            if key[0] == "energy" and key[1] not in (
                                None,
                                ReadingContext.transaction_end.value,
                                ReadingContext.sample_periodic.value,
                            ):
                                index = slots.pop(key)
                                break
                    if index is None:
                        continue
                    samples.pop(index)
                    for key, slot in slots.items():
                        if slot > index:
                            slots[key] = slot - 1
                    index = len(samples)
                    samples.append(sample)
                else:
                    continue
                if required:
                    slots.setdefault(required, index)
        return list(merged.values())

    @staticmethod
    def _group_final_samples(groups):
        """Keep all phases of a dated observation together before selection."""
        merged = {}
        for index, group in enumerate(groups):
            key = _stop_time(group.get("timestamp")) or index
            if key not in merged:
                merged[key] = {**group, om.sampled_value.name: []}
            merged[key][om.sampled_value.name].extend(
                group.get(om.sampled_value.name, [])
            )
        return [ChargePoint._normalize_final_group(group) for group in merged.values()]

    @staticmethod
    def _normalize_final_group(group):
        """Match the parser's isolated L1 rule before filtering late registers."""
        samples = group.get(om.sampled_value.name, [])
        closing = ChargePoint._closing_group(group)
        registers = [
            s
            for s in samples
            if s.get(om.measurand, DEFAULT_MEASURAND) == DEFAULT_MEASURAND
            and ChargePoint._usable_register({**s, om.phase: None})
            and not (
                closing
                and s.get(om.context)
                not in (None, ReadingContext.transaction_end.value)
            )
        ]
        if not registers or registers[0].get(om.phase) not in ("L1", "L1-N"):
            return group
        if any(s.get(om.phase) != registers[0][om.phase] for s in registers):
            return group
        return {
            **group,
            om.sampled_value.name: [
                {**s, om.phase: None}
                if s.get(om.measurand, DEFAULT_MEASURAND) == DEFAULT_MEASURAND
                else s
                for s in samples
            ],
        }

    def _filter_final_registers(self, conn, groups, boundary):
        """Compare periodic activity to the final totals even within one batch."""
        cutoff = self._final_register[conn]
        ends = set()
        for group in groups:
            stamp = _stop_time(group.get("timestamp"))
            if self._closing_group(group):
                ends.add(stamp)
            if (
                stamp
                and (not boundary or stamp >= boundary)
                and self._has_final_total(group)
            ):
                cutoff = max(cutoff or stamp, stamp)
        result = []
        for group in groups:
            stamp = _stop_time(group.get("timestamp"))
            closing = stamp in ends
            samples = [
                s
                for s in group.get(om.sampled_value.name, [])
                if self._keep_final_sample(s, closing, stamp, cutoff)
            ]
            if closing and not any(
                s.get(om.context) == ReadingContext.transaction_end.value
                for s in samples
            ):
                # Filtering an older end must never turn telemetry into a restart.
                samples = [
                    s
                    for s in samples
                    if s.get(om.context) != ReadingContext.sample_periodic.value
                ]
            if samples:
                result.append({**group, om.sampled_value.name: samples})
        return result

    @classmethod
    def _has_final_total(cls, group):
        """Exclude explicitly periodic samples from closing totals."""
        return any(
            cls._usable_register(s)
            and s.get(om.context) in (None, ReadingContext.transaction_end.value)
            for s in group.get(om.sampled_value.name, [])
        )

    @classmethod
    def _keep_final_sample(cls, sample, closing, stamp, cutoff):
        """Preserve unrelated telemetry, even beside a stale register."""
        if sample.get(om.measurand, DEFAULT_MEASURAND) != DEFAULT_MEASURAND:
            return closing or not (
                sample.get(om.context) == ReadingContext.sample_periodic.value
                and cutoff
                and stamp
                and stamp <= cutoff
            )
        if cutoff and stamp and stamp < cutoff:
            return False
        if not cls._usable_register({**sample, om.phase: None}):
            return False
        if sample.get(om.context) == ReadingContext.sample_periodic.value:
            if closing or (cutoff and stamp and stamp <= cutoff):
                return False
        return not cutoff or stamp is not None

    @classmethod
    def _retain_boot_totals(cls, retained, candidates):
        """Keep a confirmed total behind an L1 that may still gain a peer."""
        for group in sorted(
            candidates, key=lambda g: _stop_time(g["timestamp"]), reverse=True
        ):
            if not cls._closing_group(group):
                continue
            if cls._closing_registers(group):
                if group is not retained[0]:
                    retained.append(group)
                break
            if (
                len(retained) == 1
                and group is not retained[0]
                and cls._closing_registers(cls._normalize_final_group(group))
            ):
                retained.append(group)

    def _recover_final_register(self, key, tx, groups, boundary, result):
        """Keep provisional closing energy separate from reboot activity."""
        conn = key[0]
        token = self._session_tokens.get(conn)
        if key in self._pre_boot_retries:
            pending = self._boot_registers.get(key)
            if pending and pending[0] is token and pending[1] == tx:
                groups = [*pending[2], *groups]
            raw = self._buffer_boot_groups(groups)
            # Retain the newest incomplete observation as well as the last
            # usable end. Neither may lose its original phase information.
            candidates = [
                g
                for g in raw
                if _stop_time(g["timestamp"]) < boundary
                and any(
                    s.get(om.context) in (None, ReadingContext.transaction_end.value)
                    and self._usable_register({**s, om.phase: None})
                    for s in g[om.sampled_value.name]
                )
            ]
            if candidates:
                candidates.sort(key=lambda g: _stop_time(g["timestamp"]), reverse=True)
                retained = candidates[:1]
                self._retain_boot_totals(retained, candidates)
                # A newer context-free total cannot complete an older phase.
                # Reserve the latest incomplete phase observation separately.
                for group in candidates:
                    if any(
                        s.get(om.phase)
                        and s.get(om.context) == ReadingContext.transaction_end.value
                        and self._usable_register({**s, om.phase: None})
                        for s in group[om.sampled_value.name]
                    ):
                        if group not in retained:
                            retained.append(group)
                        break
                self._boot_registers[key] = (token, tx, retained)
            return
        final = self._late_final_register(conn, groups, boundary)
        if final:
            result.insert(0, final)

    @classmethod
    def _closing_registers(cls, group):
        """Require a closing energy context before accepting a late total."""
        samples = group.get(om.sampled_value.name, [])
        # A context-free total beside closing phase registers belongs to
        # that same end. Preserve the end context when replaying it alone.
        end = ReadingContext.transaction_end.value
        phase_end = any(
            s.get(om.context) == end
            and s.get(om.phase)
            and s.get(om.measurand, DEFAULT_MEASURAND) == DEFAULT_MEASURAND
            for s in samples
        )
        values = [
            s for s in samples if s.get(om.context) == end and cls._usable_register(s)
        ]
        if not values and phase_end:
            values = [
                {**s, om.context: end}
                for s in samples
                if om.context not in s and cls._usable_register(s)
            ]
        return values

    def _late_final_register(self, conn, groups, boundary):
        """Recover only session energy, without adopting an old transaction."""
        latest = self._final_register[conn]
        result = None
        for group in groups:
            stamp = _stop_time(group.get("timestamp"))
            if stamp is None or stamp >= boundary or (latest and stamp <= latest):
                continue
            values = self._closing_registers(group)
            if values:
                latest = stamp
                result = {**group, om.sampled_value.name: values}
        return result

    def _ordered_retry_groups(self, groups, closed, boundary, ended):
        """Keep valid groups and compare closing and periodic times separately."""
        retained = []
        for group in groups:
            stamp = _stop_time(group.get("timestamp"))
            if boundary and (stamp is None or stamp < boundary):
                continue
            if closed and not self._closing_group(group):
                samples = group.get(om.sampled_value.name, [])
                final = (
                    ended
                    and bool(samples)
                    and (
                        all(om.context not in s for s in samples)
                        or any(
                            om.context not in s and self._usable_register(s)
                            for s in samples
                        )
                    )
                )
                periodic = any(
                    s.get(om.context) == ReadingContext.sample_periodic.value
                    for s in samples
                )
                if not (
                    stamp and boundary and (final or (periodic and stamp > boundary))
                ):
                    continue
            retained.append((stamp, group))
        if all(stamp for stamp, _ in retained):
            retained.sort(
                key=lambda pair: (pair[0] or (), self._closing_group(pair[1]))
            )
        latest = max(
            (
                stamp
                for stamp, group in retained
                if stamp
                and any(
                    sample.get(om.context) == ReadingContext.sample_periodic.value
                    for sample in group.get(om.sampled_value.name, [])
                )
                and not self._closing_group(group)
            ),
            default=None,
        )
        result = [
            group
            for stamp, group in retained
            if not (
                latest and (not stamp or stamp < latest) and self._closing_group(group)
            )
        ]

        return result, latest

    @staticmethod
    def _raw_energy(sample):
        """Check that the closing register is decodable as energy."""
        return (
            sample.get(om.unit, "Wh") in ("Wh", "kWh")
            and sample.get("format", "Raw") == "Raw"
        )

    def _prepare_owner_end(self, conn, tx, groups):
        """Use the same closing register for parsing and meterStop precedence."""
        key = _stop_key(tx, "", "")
        stops = [
            p["stopped"] for p in self._pending_stops.values() if p["waiting"] == key
        ]
        if len(stops) != 1 or self._exact_stop_owner(tx, stops[0]) != conn:
            return groups, None
        stamp = stops[0]
        if any(
            (_stop_time(g.get("timestamp")) or ()) > stamp and self._closing_group(g)
            for g in groups
        ):
            return groups, None
        at_stop = [g for g in groups if _stop_time(g.get("timestamp")) == stamp]
        if not any(self._closing_group(g) for g in at_stop):
            return groups, None
        # Invalid phase data must not prevent a valid isolated L1 total.
        samples = [
            sample
            for group in at_stop
            for sample in group.get(om.sampled_value.name, [])
            if sample.get(om.measurand, DEFAULT_MEASURAND) != DEFAULT_MEASURAND
            or (self._usable_register({**sample, om.phase: None}))
        ]
        # Select a complete outlet observation before considering an inlet.
        # Phases from another meter must not change single-phase detection.
        by_location = {"Outlet": []}
        telemetry = []
        for sample in samples:
            if sample.get(om.measurand, DEFAULT_MEASURAND) != DEFAULT_MEASURAND:
                telemetry.append(sample)
            elif isinstance(location := sample.get(om.location, "Outlet"), str):
                by_location.setdefault(location, []).append(sample)
        for local in by_location.values():
            end = self._normalize_final_group(
                {**at_stop[-1], om.sampled_value.name: local}
            )
            totals = self._closing_registers(end)
            if totals:
                break
        else:
            # Keep split phases together even without a total. A single
            # bucket must not establish direct reporting from one leg.
            for local in by_location.values():
                legs = [
                    {
                        **s,
                        om.unit: "kWh",
                        om.value: float(s[om.value])
                        / (1 if s.get(om.unit) == "kWh" else 1000),
                    }
                    for s in local
                    if s.get(om.phase)
                    and s.get(om.context) == ReadingContext.transaction_end.value
                ]
                if legs:
                    end = {**at_stop[-1], om.sampled_value.name: telemetry + legs}
                    break
            else:
                return groups, {}
        # A phase breakdown must not replace the total via process_phases.
        # Keep its values in kWh alongside the selected closing register.
        phases = {}
        for sample in end[om.sampled_value.name]:
            if (
                sample.get(om.phase) in ("L1", "L2", "L3", "L1-N", "L2-N", "L3-N")
                and sample.get(om.context) == ReadingContext.transaction_end.value
            ):
                scale = 1 if sample.get(om.unit) == "kWh" else 1000
                phases[sample[om.phase]] = float(sample[om.value]) / scale
        if totals:
            end[om.sampled_value.name] = telemetry + totals
        return [
            end if g is at_stop[-1] else g
            for g in groups
            if g is at_stop[-1] or _stop_time(g.get("timestamp")) != stamp
        ], phases

    def _observe_retry_owner(self, conn, tx, groups, *, closing=False):
        """Keep the latest charger timestamp only for potential retries."""
        if not self._known_stop_connector(conn):
            return
        fingerprint = _stop_key(tx, "", "")
        matches = [
            p for p in self._pending_stops.values() if p["waiting"] == fingerprint
        ]
        if (
            not (closing and not self._active_tx.get(conn))
            and not matches
            and (conn, fingerprint) not in self._closed_retries
            and fingerprint not in self._recent_stops.values()
            and fingerprint not in self._retired_stops.values()
        ):
            return
        # A late owner must already be known before its closing report.
        # A first sighting or a conflict must not transfer a pending meterStop.
        exact = (
            closing
            and len(matches) == 1
            and self._exact_stop_owner(tx, matches[0]["stopped"]) == conn
        )
        last_end = None
        for group in groups:
            stamp = _stop_time(group.get("timestamp"))
            if stamp is None:
                continue
            if self._closing_group(group) and (last_end is None or stamp > last_end):
                last_end = stamp
            previous = self._retry_evidence.get(conn)
            if not previous or previous[0] != fingerprint or stamp > previous[1]:
                self._retry_evidence[conn] = (fingerprint, stamp)

        if closing:
            if (
                (
                    conn in self._reboot_ended
                    or (conn, fingerprint) in self._pre_boot_retries
                )
                and self._ended_tx.get(conn) == tx
                and last_end is None
            ):
                # A context-free final value is not a new stop boundary.
                self._retry_evidence.pop(conn, None)
                return
            self._remember_closed_retry(conn, fingerprint, last_end)
            if not self._active_tx.get(conn):
                # Closing was the first sighting. Do not invent a session.
                self._retry_evidence.pop(conn, None)
                self._remember_settled_peer(tx)
                for pending in matches:
                    pending["ambiguous"] = True
                if not any(
                    self._active_tx.get(c) == tx or self._metric_transaction(c) == tx
                    for c in self._live_connectors()
                ):
                    self._seal_unowned(tx)
                return
            if (
                exact
                and last_end is not None
                and last_end == matches[0]["stopped"]
                and not any(
                    self._has_final_total(group)
                    for group in groups
                    if _stop_time(group.get("timestamp")) == last_end
                )
                and self._exact_stop_owner(tx, last_end) == conn
            ):
                self._apply_stop_energy(conn, matches[0]["meter_stop"])
            # Settle the identified owner through the normal closing path
            # even if it was never among the original held connectors.
            self._tx_indeterminate.add(conn)
        for pending in matches:
            # Even conflicting adoptions preclude attribution by elimination.
            # Only a later exact match can prove which owner to settle.
            pending["ambiguous"] = True
            self._reconcile_stop_owner(pending, tx)

    def _remember_closed_retry(self, conn, fingerprint, last_end):
        """Retain a bounded closing time per connector and transaction."""
        key = (conn, fingerprint)
        self._pre_boot_retries.discard(key)
        previous = self._closed_retries.pop(key, None)
        self._closed_retries[key] = (
            max(previous, last_end) if previous and last_end else last_end or previous
        )
        if len(self._closed_retries) > _MAX_PENDING_STOPS:
            # The displayed totals still need their original stop boundaries.
            # At most one key per connector is protected (10 of 128).
            displayed = {
                (port, _stop_key(self._ended_tx[port], "", ""))
                for port in self._final_register
                if port in self._ended_tx
            }
            oldest = next(iter(self._closed_retries))
            evict = next(
                (k for k in self._closed_retries if k not in displayed), oldest
            )
            del self._closed_retries[evict]

    def _reconcile_stop_owner(self, pending, tx):
        """Reconsider provisional releases when ownership evidence changes."""
        owner = self._exact_stop_owner(tx, pending["stopped"])
        candidates = pending["candidates"]
        released = pending["released"]
        if owner is None:
            # Revoking an attribution restores uncertainty, not the right
            # to give its final reading to an idle peer.
            # Never restore a hold on a replacement transaction.
            candidates.update(
                c
                for c, token in released.items()
                if self._session_tokens.get(c) is token
                and (self._active_tx.get(c) or self._metric_transaction(c))
            )
            released.clear()
            self._tx_indeterminate.update(candidates)
        elif candidates:
            released.update({c: self._session_tokens.get(c) for c in candidates})
            candidates.clear()
            held = set(self._discarded_candidates)
            for other in self._pending_stops.values():
                held.update(other["candidates"])
            self._tx_indeterminate.difference_update(released.keys() - held)
        return owner

    def _exact_stop_owner(self, tx: int, stopped: _StopTime | None) -> int | None:
        """Only complete a previously unowned receipt on unambiguous evidence."""
        owners = [
            conn
            for conn in self._live_connectors()
            if tx in (self._active_tx.get(conn), self._metric_transaction(conn))
        ]
        if len(owners) != 1:
            return None
        conn = owners[0]
        evidence = self._retry_evidence.get(conn)
        if not evidence or evidence[0] != _stop_key(tx, "", ""):
            return None
        if stopped is None or evidence[1] > stopped:
            return None
        if self._active_tx.get(conn) == self._metric_transaction(conn) == tx:
            return conn
        return None

    def _remember_settled_peer(self, tx):
        """Keep bounded evidence against fallback to another session."""
        self._settled_peers.pop(tx, None)
        self._settled_peers[tx] = None
        if len(self._settled_peers) > _MAX_PENDING_STOPS:
            del self._settled_peers[next(iter(self._settled_peers))]

    def _already_settled(self, tx: int) -> bool:
        """Prefer exact live ownership over evidence of a past session."""
        return tx in self._settled_peers and not any(
            tx in (self._active_tx.get(c), self._metric_transaction(c))
            for c in self._live_connectors()
        )

    @on(Action.stop_transaction)
    def on_stop_transaction(self, meter_stop, timestamp, transaction_id, **kwargs):
        """Acknowledge retries without repeating single-connector fallback."""
        tx = int(transaction_id or 0)
        key = _stop_key(tx, timestamp, meter_stop)
        pending = self._pending_stops.get(key)
        receipt = self._retired_stops.get(key, self._recent_stops.get(key))
        response = call_result.StopTransaction(
            id_tag_info={om.status: AuthorizationStatus.accepted.value}
        )
        if key in self._last_stop_by_connector.values():
            # A quiet connector's own receipt must not displace another
            # connector's still protected stop from shared history.
            return response
        if pending is None and receipt is None and self._already_settled(tx):
            # A status or closing reading settled this session before the
            # first StopTransaction. Never guess a different live connector.
            self._remember_stop(key)
        else:
            if pending is None and receipt is None:
                self._ensure_tx_store_loaded()
                conn = self._resolve_stop_connector(tx)
                failed = self._failed_stops.get(key)
                token = self._session_tokens.get(conn) if conn is not None else None
                if (
                    failed
                    and conn is None
                    and failed[1] is self._session_tokens.get(failed[0])
                    and failed[0] in self._live_connectors()
                    and not self._matching_stop_owners(tx, self._live_connectors())
                ):
                    # Only the original fallback owner was present when
                    # processing failed. A newcomer cannot inherit the stop.
                    self._tx_indeterminate.add(failed[0])
                    self._hold_discarded([failed[0]], _stop_time(timestamp))
                    self._remember_stop(key)
                    self._failed_stops.pop(key, None)
                    self.hass.async_create_task(self.update(self.settings.cpid))
                elif failed is None or (
                    failed[1] is self._session_tokens.get(failed[0])
                    and (
                        failed[0] == conn
                        or (
                            conn is None
                            and failed[0]
                            in self._matching_stop_owners(tx, self._live_connectors())
                        )
                    )
                ):
                    try:
                        self._apply_transaction_stop(
                            key,
                            tx,
                            conn,
                            meter_stop,
                            kwargs.get(om.reason.name),
                            timestamp,
                        )
                    except Exception:
                        # If processing fails before a receipt is committed,
                        # never retry against a replacement session.
                        if conn is not None:
                            self._failed_stops[key] = (
                                conn,
                                token,
                            )
                            if len(self._failed_stops) > _MAX_PENDING_STOPS:
                                del self._failed_stops[next(iter(self._failed_stops))]
                        raise
                    self._failed_stops.pop(key, None)
                    self.hass.async_create_task(self.update(self.settings.cpid))
            elif pending["waiting"] if pending else receipt:
                # A conflicting owner may have gone away since the sample.
                conn = (
                    self._reconcile_stop_owner(pending, tx)
                    if pending
                    else self._exact_stop_owner(tx, _stop_time(timestamp))
                )
                if conn is not None:
                    self._apply_transaction_stop(
                        key, tx, conn, meter_stop, kwargs.get(om.reason.name), timestamp
                    )
                    self.hass.async_create_task(self.update(self.settings.cpid))
        return response

    def _apply_transaction_stop(
        self,
        key: _StopKey,
        transaction_id: int,
        conn: int | None,
        meter_stop,
        reason,
        timestamp,
    ) -> None:
        """Apply one new stop or hold it until ownership can be resolved."""
        if not isinstance(reason, str) or len(reason) > 64:
            reason = None
        if conn is None:
            # Guessing here used to reset connector 1, ending a session that
            # may still be running and filing another connector's energy
            # against it. Hold every connector that could own this stop
            # instead: its timer stops advancing and the next status report
            # from the charger settles it.
            live = self._live_connectors()
            matches = self._matching_stop_owners(transaction_id, live)
            if matches:
                live = matches
            if live:
                self._tx_indeterminate.update(live)
                # Keep the stop's payload for whichever of them ended.
                if len(self._pending_stops) >= _MAX_PENDING_STOPS:
                    # Never infer a unique final reading after dropping a candidate.
                    self._hold_discarded(live, _stop_time(timestamp))
                else:
                    # Duplicate live IDs are not late adoption. A later
                    # disappearance of one owner cannot disambiguate them.
                    unknown = transaction_id and not matches
                    self._pending_stops[key] = {
                        "stopped": _stop_time(timestamp),
                        "waiting": _stop_key(transaction_id, "", "")
                        if unknown
                        else b"",
                        "meter_stop": meter_stop
                        if len(str(meter_stop)) <= 32
                        else None,
                        "reason": reason,
                        "candidates": set(live),
                        "released": {},
                        "ambiguous": False,
                    }
                _LOGGER.warning(
                    "%s: StopTransaction for unknown transaction id=%s; cannot "
                    "tell which of connectors %s it ends, holding their session "
                    "state until the charger reports their status",
                    self.id,
                    transaction_id,
                    live,
                )
            else:
                _LOGGER.warning(
                    "%s: StopTransaction for unknown transaction id=%s with no "
                    "transaction recorded on any connector; nothing to end",
                    self.id,
                    transaction_id,
                )
            self._remember_stop(
                key,
                transaction_id if not live and transaction_id else 0,
            )
            return

        # Finalize the readings while a failed attempt still has a known
        # owner. A retry must never resolve against a different connector.
        self._zero_flow_measurands(conn)
        self._restore_stop_meter_start(conn, transaction_id)
        self._apply_stop_energy(conn, meter_stop)
        self._invalidate_pending_stops(conn, "received its own StopTransaction")
        target = (conn, _stop_key(transaction_id, "", ""))
        if (
            target not in self._closed_retries
            and self._known_stop_connector(conn)
            and (boundary := _stop_time(timestamp)) is not None
        ):
            self._remember_closed_retry(conn, target[1], boundary)
        elif target in self._closed_retries:
            self._pre_boot_retries.discard(target)
            previous = self._closed_retries[target]
            # Use the same precision as the periodic samples compared here.
            stopped = _stop_time(timestamp)
            self._closed_retries[target] = (
                max((stamp for stamp in (previous, stopped) if stamp), default=None)
                if stopped
                else None
            )
        direct = (
            self._direct_meter(conn)
            and self._known_stop_connector(conn)
            and self._active_tx.get(conn) == transaction_id
            and bool(transaction_id)
        )
        self._clear_transaction_state(conn, transaction_id, reason)
        if direct:
            self._final_register[conn] = None
        # Once the owner is cleared a retry can no longer be attributed
        # safely, even if scheduling persistence fails.
        self._remember_stop(key)
        self._remember_connector_stop(conn, key)
        self.active_transaction_id = 0
        self._schedule_tx_store_save()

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
