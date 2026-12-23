"""Session sensors of a single-connector 1.6 charger that also meters connector 0.

Reported on a Wallbox Pulsar Plus (firmware 6.13.6). It sends its station meter
as clock-aligned MeterValues on connector 0 every 15 minutes, besides the
connector's own samples during a transaction. Two faults followed:

- `sensor.<cpid>_transaction_id` read 0 for the whole session from the first
  station sample on, and `sensor.<cpid>_energy_meter_start` never changed from
  one session to the next. A charger-level sensor reads connector 0 first, and
  connector 0 holds a placeholder for both: its transaction id is settled to 0
  (#2170) and its meter start is restored once and never updated.
- After a Home Assistant restart mid-session, the session energy was computed
  from a meter start restored from that stale sensor (189 kWh for a 4 kWh
  session), or from the first sample after the restart (near zero).
"""

from datetime import datetime, UTC
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.ocpp import ocppv16
from custom_components.ocpp.enums import HAChargerSession as csess

from .test_v16_transaction_identity import (
    NOW,
    _meter_values,
    _mk_cp,
    _mk_entry,
    _settle,
    _station_meter_values,
    _store_key,
)

STALE_START = "2774.435"  # kWh, a meter start from sessions ago
START_WH = 2_959_900  # the running session's StartTransaction meterStart
NOW_WH = 2_963_801  # the register now, 3.901 kWh into the session


@pytest.fixture
def frozen_time(monkeypatch):
    """Pin time.time() as the 1.6 handlers see it; tests move it explicitly."""
    clock = {"now": NOW}
    monkeypatch.setattr(ocppv16, "time", SimpleNamespace(time=lambda: clock["now"]))
    return clock


def _central(hass, cp):
    from .test_api_paths import _available_central_system

    cs, _ = _available_central_system(hass)
    cs.charge_points["CP_OK"] = cp
    return cs


async def test_station_samples_do_not_hide_the_running_session(hass, frozen_time):
    """The charger-level sensors show connector 1's session, not connector 0's."""
    hass.states.async_set("sensor.test_cpid_energy_meter_start", STALE_START)
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    cs = _central(hass, cp)

    tx = cp.on_start_transaction(1, "tag", START_WH).transaction_id
    cp.on_meter_values(**_meter_values(tx, value=str(START_WH + 1000)))
    cp.on_meter_values(**_station_meter_values(context="Sample.Clock"))
    await hass.async_block_till_done()

    # Connector 0 keeps its placeholders (#2170) ...
    assert cp._metrics[(0, csess.transaction_id)].value == 0
    # ... but they no longer stand in for the session on the flat sensors.
    assert cs.get_metric("ok", csess.transaction_id) == tx
    assert cs.get_metric("ok", csess.meter_start) == START_WH / 1000
    assert cs.get_metric("ok", csess.session_energy) == 1.0


async def test_the_meter_start_sensor_follows_each_new_session(hass, frozen_time):
    """A second session's meter start replaces the first one's on the sensor."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    cs = _central(hass, cp)

    first = cp.on_start_transaction(1, "tag", 1_000_000).transaction_id
    cp.on_meter_values(**_station_meter_values(context="Sample.Clock"))
    cp.on_stop_transaction(
        meter_stop=1_005_000, timestamp=None, transaction_id=first, reason="Local"
    )
    frozen_time["now"] += 3600
    cp.on_start_transaction(1, "tag", 1_005_000)
    cp.on_meter_values(**_station_meter_values(context="Sample.Clock"))
    await hass.async_block_till_done()

    assert cs.get_metric("ok", csess.meter_start) == 1005.0


async def test_meter_start_is_persisted_with_the_running_session(
    hass, hass_storage, frozen_time
):
    """StartTransaction's meter start is written with the id and start time."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    key = cp._tx_store.key

    tx = cp.on_start_transaction(1, "tag", START_WH).transaction_id
    assert cp._tx_store_snapshot()["connectors"]["1"] == {
        "tx_id": tx,
        "started_at": NOW,
        "meter_start": START_WH / 1000,
    }
    async_fire_time_changed(hass, datetime.now(tz=UTC).replace(year=2100))
    await hass.async_block_till_done()
    assert hass_storage[key]["data"]["connectors"]["1"]["meter_start"] == (
        START_WH / 1000
    )


async def test_restart_mid_session_keeps_the_session_energy(
    hass, hass_storage, frozen_time
):
    """After a restart the session energy still counts from its own meter start.

    In the order the charger sends it: a station sample at the quarter hour,
    then the connector's next sample of the session that was running.
    """
    entry = _mk_entry(hass)
    key = _store_key(entry)
    hass_storage[key] = {
        "version": 1,
        "key": key,
        "data": {
            "last_tx_id": 4242,
            "connectors": {
                "1": {
                    "tx_id": 4242,
                    "started_at": NOW - 3600,
                    "meter_start": START_WH / 1000,
                }
            },
        },
    }
    hass.states.async_set("sensor.test_cpid_energy_meter_start", STALE_START)
    hass.states.async_set("sensor.test_cpid_transaction_id", "4242")
    cp = _mk_cp(hass, connectors=1, entry=entry)
    await _settle(hass, cp)
    cs = _central(hass, cp)

    cp.on_meter_values(**_station_meter_values(context="Sample.Clock"))
    cp.on_meter_values(**_meter_values(4242, value=str(NOW_WH)))
    await hass.async_block_till_done()

    assert cp._metrics[(1, csess.meter_start)].value == START_WH / 1000
    assert cp._metrics[(1, csess.session_energy)].value == 3.901
    assert cs.get_metric("ok", csess.session_energy) == 3.901
    assert cs.get_metric("ok", csess.transaction_id) == 4242
    assert cp._metrics[(1, csess.session_time)].value == 60


async def test_restart_mid_session_with_connector_samples_first(
    hass, hass_storage, frozen_time
):
    """The same, when the connector's sample arrives before any station sample."""
    entry = _mk_entry(hass)
    key = _store_key(entry)
    hass_storage[key] = {
        "version": 1,
        "key": key,
        "data": {
            "last_tx_id": 4242,
            "connectors": {
                "1": {
                    "tx_id": 4242,
                    "started_at": NOW - 3600,
                    "meter_start": START_WH / 1000,
                }
            },
        },
    }
    cp = _mk_cp(hass, connectors=1, entry=entry)
    await _settle(hass, cp)

    cp.on_meter_values(**_meter_values(4242, value=str(NOW_WH)))
    await hass.async_block_till_done()

    assert cp._metrics[(1, csess.session_energy)].value == 3.901


async def test_a_persisted_meter_start_is_not_given_to_another_session(
    hass, hass_storage, frozen_time
):
    """A session that is not the persisted one keeps its own baseline."""
    entry = _mk_entry(hass)
    key = _store_key(entry)
    hass_storage[key] = {
        "version": 1,
        "key": key,
        "data": {
            "last_tx_id": 4242,
            "connectors": {
                "1": {
                    "tx_id": 4242,
                    "started_at": NOW - 3600,
                    "meter_start": START_WH / 1000,
                }
            },
        },
    }
    cp = _mk_cp(hass, connectors=1, entry=entry)
    await _settle(hass, cp)

    other = cp.on_start_transaction(1, "tag", NOW_WH).transaction_id
    cp.on_meter_values(**_meter_values(other, value=str(NOW_WH + 500)))
    await hass.async_block_till_done()

    assert cp._metrics[(1, csess.meter_start)].value == NOW_WH / 1000
    assert cp._metrics[(1, csess.session_energy)].value == 0.5


async def test_an_old_store_without_meter_start_still_loads(
    hass, hass_storage, frozen_time
):
    """Files written before meter start was persisted restore as before."""
    entry = _mk_entry(hass)
    key = _store_key(entry)
    hass_storage[key] = {
        "version": 1,
        "key": key,
        "data": {
            "last_tx_id": 4242,
            "connectors": {"1": {"tx_id": 4242, "started_at": NOW - 1800}},
        },
    }
    cp = _mk_cp(hass, connectors=1, entry=entry)
    await _settle(hass, cp)

    cp.on_meter_values(**_meter_values(4242, value=str(NOW_WH)))
    await hass.async_block_till_done()

    assert cp._persisted_meter_start == {}
    assert cp._metrics[(1, csess.session_time)].value == 30


async def test_a_stale_persisted_baseline_is_not_given_to_the_running_session(
    hass, hass_storage, frozen_time
):
    """A file left from an earlier session must not replace the running one's.

    A best-effort save can fail and leave transaction A on disk while B runs.
    B keeps the baseline restored from Home Assistant.
    """
    entry = _mk_entry(hass)
    key = _store_key(entry)
    hass_storage[key] = {
        "version": 1,
        "key": key,
        "data": {
            "last_tx_id": 4241,
            "connectors": {
                "1": {
                    "tx_id": 4241,
                    "started_at": NOW - 7200,
                    "meter_start": 100.0,
                }
            },
        },
    }
    hass.states.async_set("sensor.test_cpid_energy_meter_start", "200.0")
    hass.states.async_set("sensor.test_cpid_transaction_id", "4242")
    cp = _mk_cp(hass, connectors=1, entry=entry)
    await _settle(hass, cp)

    cp.on_meter_values(**_meter_values(4242, value="205000"))
    await hass.async_block_till_done()

    assert cp._metrics[(1, csess.meter_start)].value == 200.0
    assert cp._persisted_meter_start == {}


async def test_a_fallback_baseline_is_not_persisted(hass, hass_storage, frozen_time):
    """Only StartTransaction's meter start is stored as a session's baseline.

    A baseline taken from HA or from a sample after a restart may belong to an
    earlier session; storing it would make that guess outrank HA next time.
    """
    entry = _mk_entry(hass)
    key = _store_key(entry)
    hass_storage[key] = {
        "version": 1,
        "key": key,
        "data": {
            "last_tx_id": 4242,
            "connectors": {"1": {"tx_id": 4242, "started_at": NOW - 1800}},
        },
    }
    hass.states.async_set("sensor.test_cpid_energy_meter_start", STALE_START)
    cp = _mk_cp(hass, connectors=1, entry=entry)
    await _settle(hass, cp)

    cp.on_meter_values(**_meter_values(4242, value=str(NOW_WH)))
    await hass.async_block_till_done()

    assert cp._metrics[(1, csess.meter_start)].value == float(STALE_START)
    assert cp._tx_store_snapshot()["connectors"]["1"] == {
        "tx_id": 4242,
        "started_at": NOW - 1800,
    }


async def test_closing_values_after_a_restart_use_the_persisted_meter_start(
    hass, hass_storage, frozen_time
):
    """The final session energy counts from the session's own meter start."""
    entry = _mk_entry(hass)
    key = _store_key(entry)
    hass_storage[key] = {
        "version": 1,
        "key": key,
        "data": {
            "last_tx_id": 4242,
            "connectors": {
                "1": {
                    "tx_id": 4242,
                    "started_at": NOW - 3600,
                    "meter_start": START_WH / 1000,
                }
            },
        },
    }
    cp = _mk_cp(hass, connectors=1, entry=entry)
    await _settle(hass, cp)

    cp.on_meter_values(
        **_meter_values(4242, context="Transaction.End", value=str(NOW_WH))
    )
    await hass.async_block_till_done()

    assert cp._metrics[(1, csess.meter_start)].value == START_WH / 1000
    assert cp._metrics[(1, csess.session_energy)].value == 3.901


def _persisted_session(entry, hass_storage, tx_id, meter_start):
    """Store a session as it was persisted before a restart."""
    key = _store_key(entry)
    hass_storage[key] = {
        "version": 1,
        "key": key,
        "data": {
            "last_tx_id": tx_id,
            "connectors": {
                "1": {
                    "tx_id": tx_id,
                    "started_at": NOW - 3600,
                    "meter_start": meter_start,
                }
            },
        },
    }


@pytest.mark.parametrize("context", ["Transaction.End", "Sample.Periodic"])
async def test_late_closing_values_leave_the_running_session_its_meter_start(
    hass, hass_storage, frozen_time, context
):
    """Closing values of the persisted session must not touch the one after it.

    OCPP leaves the context optional, so they can look like a running sample.
    """
    entry = _mk_entry(hass)
    _persisted_session(entry, hass_storage, 4241, 100.0)
    hass.states.async_set("sensor.test_cpid_energy_meter_start", "200.0")
    hass.states.async_set("sensor.test_cpid_transaction_id", "4242")
    cp = _mk_cp(hass, connectors=1, entry=entry)
    await _settle(hass, cp)

    cp.on_meter_values(**_meter_values(4241, context=context, value="150000"))
    cp.on_meter_values(**_meter_values(4242, value="205000"))
    await hass.async_block_till_done()

    assert cp._metrics[(1, csess.meter_start)].value == 200.0
    assert cp._metrics[(1, csess.session_energy)].value == 5.0


@pytest.mark.parametrize("ha_tx", ["4242", "4241"])
@pytest.mark.parametrize("stop_first", [False, True])
async def test_a_stop_after_a_restart_uses_the_persisted_meter_start(
    hass, hass_storage, frozen_time, ha_tx, stop_first
):
    """The queued stop may precede the sample that restores HA's transaction."""
    entry = _mk_entry(hass)
    _persisted_session(entry, hass_storage, 4242, START_WH / 1000)
    hass.states.async_set("sensor.test_cpid_energy_meter_start", STALE_START)
    hass.states.async_set("sensor.test_cpid_transaction_id", ha_tx)
    cp = _mk_cp(hass, connectors=1, entry=entry)
    await _settle(hass, cp)

    if not stop_first:
        cp.on_meter_values(**_meter_values(0, value=str(NOW_WH)))
    cp.on_stop_transaction(NOW_WH, "2026-12-21T17:00:00Z", 4242)
    if stop_first:
        for status in ("Finishing", "Available"):
            cp.on_status_notification(1, "NoError", status)
        cp.on_meter_values(**_meter_values(0, value=str(NOW_WH)))
    await hass.async_block_till_done()

    assert cp._metrics[(1, csess.transaction_id)].value == 0
    assert cp._metrics[(1, csess.meter_start)].value == START_WH / 1000
    assert cp._metrics[(1, csess.session_energy)].value == pytest.approx(3.901)


@pytest.mark.parametrize("untagged_first", [False, True])
async def test_a_running_sample_outranks_a_stale_ha_transaction(
    hass, hass_storage, frozen_time, untagged_first
):
    """The store is right when Home Assistant's sensors are a session behind.

    The whole session is taken up, not only its meter start, and a late sample
    from the session before it changes nothing.
    """
    entry = _mk_entry(hass)
    _persisted_session(entry, hass_storage, 4242, START_WH / 1000)
    hass.states.async_set("sensor.test_cpid_energy_meter_start", STALE_START)
    hass.states.async_set("sensor.test_cpid_transaction_id", "4241")
    cp = _mk_cp(hass, connectors=1, entry=entry)
    await _settle(hass, cp)

    if untagged_first:
        cp.on_meter_values(**_meter_values(0, value=str(NOW_WH)))
        assert cp._active_tx[1] == 4241
    cp.on_meter_values(**_meter_values(4242, value=str(NOW_WH)))
    cp.on_meter_values(**_meter_values(4241, value="2959000"))
    await hass.async_block_till_done()

    assert cp._active_tx[1] == 4242
    assert cp.active_transaction_id == 4242
    assert cp._metrics[(1, csess.transaction_id)].value == 4242
    assert cp._metrics[(1, csess.meter_start)].value == START_WH / 1000
    assert cp._metrics[(1, csess.session_energy)].value == pytest.approx(3.901)
    assert cp._metrics[(1, csess.session_time)].value == 60
    assert cp._metrics[(1, csess.session_time)].extra_attr == {}


async def test_a_late_sample_does_not_replace_a_later_transaction(
    hass, hass_storage, frozen_time
):
    """The store can be the one behind, when its last save failed."""
    entry = _mk_entry(hass)
    _persisted_session(entry, hass_storage, 4241, 100.0)
    hass.states.async_set("sensor.test_cpid_energy_meter_start", "200.0")
    hass.states.async_set("sensor.test_cpid_transaction_id", "4242")
    cp = _mk_cp(hass, connectors=1, entry=entry)
    await _settle(hass, cp)

    cp.on_meter_values(**_meter_values(4241, value="150000"))
    await hass.async_block_till_done()

    assert cp._active_tx[1] == 4242
    assert cp._metrics[(1, csess.transaction_id)].value == 4242
    assert cp._metrics[(1, csess.meter_start)].value == 200.0


async def test_a_late_stop_keeps_the_later_session_its_meter_start(
    hass, hass_storage, frozen_time
):
    """Ending the session HA still showed must not cost the stored one its start."""
    entry = _mk_entry(hass)
    _persisted_session(entry, hass_storage, 4242, START_WH / 1000)
    hass.states.async_set("sensor.test_cpid_energy_meter_start", STALE_START)
    hass.states.async_set("sensor.test_cpid_transaction_id", "4241")
    cp = _mk_cp(hass, connectors=1, entry=entry)
    await _settle(hass, cp)

    cp.on_meter_values(**_meter_values(0, value=str(NOW_WH)))
    cp.on_stop_transaction(START_WH - 1000, "2026-12-21T17:00:00Z", 4241)
    cp.on_meter_values(**_meter_values(4242, value=str(NOW_WH)))
    await hass.async_block_till_done()

    assert cp._active_tx[1] == 4242
    assert cp._metrics[(1, csess.meter_start)].value == START_WH / 1000
    assert cp._metrics[(1, csess.session_energy)].value == pytest.approx(3.901)


@pytest.mark.parametrize("ha_tx", ["4241", "4242", "0"])
async def test_a_zero_meter_start_from_ha_does_not_set_the_energy_mode(
    hass, hass_storage, frozen_time, ha_tx
):
    """A meter start of 0 marks a charger that reports session energy itself.

    One restored from HA and then replaced by the session's own says nothing
    about the charger, and must not leave the register read as session energy.
    """
    entry = _mk_entry(hass)
    _persisted_session(entry, hass_storage, 4242, START_WH / 1000)
    hass.states.async_set("sensor.test_cpid_energy_meter_start", "0.0")
    hass.states.async_set("sensor.test_cpid_transaction_id", ha_tx)
    cp = _mk_cp(hass, connectors=1, entry=entry)
    await _settle(hass, cp)

    cp.on_meter_values(**_meter_values(0, value=str(NOW_WH)))
    cp.on_meter_values(**_meter_values(4242, value=str(NOW_WH)))
    await hass.async_block_till_done()

    assert cp._metrics[(1, csess.session_energy)].value == pytest.approx(3.901)


async def test_a_late_stop_does_not_bring_back_an_earlier_meter_start(
    hass, hass_storage, frozen_time
):
    """The store can be the one behind, when its last save failed."""
    entry = _mk_entry(hass)
    _persisted_session(entry, hass_storage, 4241, 100.0)
    hass.states.async_set("sensor.test_cpid_energy_meter_start", "200.0")
    hass.states.async_set("sensor.test_cpid_transaction_id", "4242")
    cp = _mk_cp(hass, connectors=1, entry=entry)
    await _settle(hass, cp)

    cp.on_meter_values(**_meter_values(0, value="205000"))
    cp.on_stop_transaction(150000, "2026-12-21T17:00:00Z", 4241)
    cp.on_meter_values(**_meter_values(4242, value="205000"))
    await hass.async_block_till_done()

    assert cp._metrics[(1, csess.meter_start)].value == 200.0
    assert cp._metrics[(1, csess.session_energy)].value == 5.0


@pytest.mark.parametrize(
    ("value", "unit"),
    [(None, "kWh"), (START_WH, "Wh"), ("unknown", "kWh"), (float("nan"), "kWh")],
)
async def test_an_unusable_meter_start_is_not_persisted(hass, frozen_time, value, unit):
    """The session is still stored, only without the meter start."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "tag", START_WH).transaction_id
    cp._metrics[(1, csess.meter_start)].value = value
    cp._metrics[(1, csess.meter_start)].unit = unit
    await hass.async_block_till_done()

    assert cp._tx_store_snapshot()["connectors"]["1"] == {
        "tx_id": tx,
        "started_at": NOW,
    }


async def test_queued_stop_survives_without_meter_start_and_cannot_end_next_session(
    hass, hass_storage, frozen_time
):
    """A legacy store identifies the session without a confirmed energy baseline."""
    entry = _mk_entry(hass)
    _persisted_session(entry, hass_storage, 4242, START_WH / 1000)
    key = _store_key(entry)
    del hass_storage[key]["data"]["connectors"]["1"]["meter_start"]
    hass.states.async_set("sensor.test_cpid_transaction_id", "4242")
    cp = _mk_cp(hass, connectors=1, entry=entry)
    await _settle(hass, cp)

    stop = (NOW_WH, "2026-12-21T17:00:00Z", 4242)
    cp.on_stop_transaction(*stop)
    cp.on_meter_values(**_meter_values(0, value=str(NOW_WH)))
    assert cp._metrics[(1, csess.transaction_id)].value == 0
    assert cp._metrics[(1, csess.session_energy)].value is None
    async_fire_time_changed(hass, datetime.now(tz=UTC).replace(year=2100))
    await hass.async_block_till_done()
    assert hass_storage[key]["data"]["connectors"] == {}

    new = cp.on_start_transaction(1, "tag", NOW_WH).transaction_id
    cp.on_stop_transaction(*stop)
    await hass.async_block_till_done()
    assert cp._metrics[(1, csess.transaction_id)].value == new
    assert cp._active_tx[1] == new


async def test_queued_stop_does_not_hide_newer_ha_session(
    hass, hass_storage, frozen_time
):
    """A stale store cannot override a newer session awaiting HA restoration."""
    entry = _mk_entry(hass)
    _persisted_session(entry, hass_storage, 4241, 100.0)
    hass.states.async_set("sensor.test_cpid_transaction_id", "4242")
    hass.states.async_set("sensor.test_cpid_energy_meter_start", "200.0")
    cp = _mk_cp(hass, connectors=1, entry=entry)
    await _settle(hass, cp)
    cp.on_stop_transaction(150000, "2026-12-21T17:00:00Z", 4241)
    cp.on_meter_values(**_meter_values(0, value="205000"))
    await hass.async_block_till_done()
    assert cp._metrics[(1, csess.transaction_id)].value == 4242
    assert cp._metrics[(1, csess.meter_start)].value == 200.0


@pytest.mark.parametrize("ha_tx", ["unavailable", "0", "invalid"])
async def test_queued_stop_without_usable_ha_id(hass, hass_storage, frozen_time, ha_tx):
    """The persisted session alone can identify the stop, but only once."""
    entry = _mk_entry(hass)
    _persisted_session(entry, hass_storage, 4242, START_WH / 1000)
    hass.states.async_set("sensor.test_cpid_transaction_id", ha_tx)
    cp = _mk_cp(hass, connectors=1, entry=entry)
    await _settle(hass, cp)
    cp.on_stop_transaction(NOW_WH, "2026-12-21T17:00:00Z", 4242)
    cp.on_stop_transaction(NOW_WH + 1000, "2026-12-21T17:00:01Z", 4242)
    await hass.async_block_till_done()
    assert cp._metrics[(1, csess.transaction_id)].value == 0
    assert cp._metrics[(1, csess.session_energy)].value == pytest.approx(3.901)


async def test_early_stop_does_not_guess_before_connector_discovery(
    hass, hass_storage, frozen_time
):
    """The default connector count cannot disambiguate duplicate saved IDs."""
    entry = _mk_entry(hass)
    _persisted_session(entry, hass_storage, 4242, START_WH / 1000)
    records = hass_storage[_store_key(entry)]["data"]["connectors"]
    records["2"] = dict(records["1"])
    cp = _mk_cp(hass, connectors=1, entry=entry)
    await _settle(hass, cp)
    cp.on_stop_transaction(NOW_WH, "2026-12-21T17:00:00Z", 4242)
    await hass.async_block_till_done()
    assert cp._metrics[(1, csess.transaction_id)].value is None
    assert cp._metrics[(1, csess.session_energy)].value is None


@pytest.mark.parametrize("voltage_first", [False, True])
async def test_old_sample_between_queued_stops_cannot_reopen_session(
    hass, hass_storage, frozen_time, voltage_first
):
    """Late telemetry cannot undo a confirmed stop or replay the end hook."""
    entry = _mk_entry(hass)
    _persisted_session(entry, hass_storage, 4242, START_WH / 1000)
    cp = _mk_cp(hass, connectors=1, entry=entry)
    await _settle(hass, cp)
    cs = _central(hass, cp)
    cp.session_controller = Mock()

    cp.on_stop_transaction(NOW_WH, "2026-12-21T17:00:00Z", 4242)
    cp.on_meter_values(**_meter_values(4241, value=str(START_WH - 1000)))
    assert cs.get_metric("ok", csess.transaction_id) == 0
    cp.on_stop_transaction(NOW_WH + 1000, "2026-12-21T17:00:01Z", 4242)
    await hass.async_block_till_done()
    cp.session_controller.on_transaction_end.assert_called_once_with(1, 4242)
    assert cs.get_metric("ok", csess.session_energy) == pytest.approx(3.901)
    assert cs.get_metric("ok", csess.transaction_id) == 0

    if voltage_first:
        first = _meter_values(4243, value="230")
        first["meter_value"][0]["sampled_value"][0].update(
            measurand="Voltage", unit="V"
        )
        cp.on_meter_values(**first)
        assert cs.get_metric("ok", csess.session_energy) == 0
    cp.on_meter_values(**_meter_values(4243, value=str(NOW_WH + 2000)))
    await hass.async_block_till_done()
    assert cs.get_metric("ok", csess.transaction_id) == 4243
    assert cs.get_metric("ok", csess.meter_start) == (NOW_WH + 2000) / 1000
    assert cs.get_metric("ok", csess.session_energy) == 0
    cp.on_meter_values(**_meter_values(4243, value=str(NOW_WH + 3000)))
    await hass.async_block_till_done()
    assert cs.get_metric("ok", csess.session_energy) == pytest.approx(1.0)


@pytest.mark.parametrize(
    ("start", "stop"),
    [(0.0, NOW_WH), (START_WH / 1000, NOW_WH), (4076.447, 153), (0.1, 4100)],
)
async def test_relative_successor_keeps_the_lifetime_register(
    hass, hass_storage, frozen_time, start, stop
):
    """A low first reading after recovery can already be session energy."""
    entry = _mk_entry(hass)
    _persisted_session(entry, hass_storage, 4242, start)
    cp = _mk_cp(hass, connectors=1, entry=entry)
    await _settle(hass, cp)
    cp.on_stop_transaction(stop, "2026-12-21T17:00:00Z", 4242)
    cp.on_meter_values(**_meter_values(0, value="4077447"))
    cp.on_meter_values(**_meter_values(4243, value="213"))
    await hass.async_block_till_done()
    cs = _central(hass, cp)
    assert cs.get_metric("ok", "Energy.Active.Import.Register") == 4077.447
    assert cs.get_metric("ok", csess.session_energy) == pytest.approx(0.213)
    cp.on_meter_values(**_meter_values(4243, value="313"))
    await hass.async_block_till_done()
    assert cs.get_metric("ok", csess.session_energy) == pytest.approx(0.313)
    assert cs.get_metric("ok", "Energy.Active.Import.Register") == 4077.447


async def test_station_reading_ahead_of_adopted_session(
    hass, hass_storage, frozen_time
):
    """A more recent station total cannot classify delayed cumulative samples."""
    entry = _mk_entry(hass)
    _persisted_session(entry, hass_storage, 4242, START_WH / 1000)
    cp = _mk_cp(hass, connectors=1, entry=entry)
    await _settle(hass, cp)
    cs = _central(hass, cp)
    cp.on_stop_transaction(NOW_WH, "2026-12-21T17:00:00Z", 4242)
    for tx, second, reading in [
        (0, 3, 2965000),
        (4243, 1, 2964000),
        (4243, 4, 2965000),
    ]:
        sample = _meter_values(tx, value=str(reading))
        sample["meter_value"][0]["timestamp"] = f"2026-12-21T17:00:0{second}Z"
        cp.on_meter_values(**sample)
    await hass.async_block_till_done()
    assert cs.get_metric("ok", csess.meter_start) == 2964
    assert cs.get_metric("ok", csess.session_energy) == 1


async def test_queued_stop_stays_closed_after_its_successor_ends(
    hass, hass_storage, frozen_time
):
    """The latest stop may belong to a different transaction by replay time."""
    entry = _mk_entry(hass)
    _persisted_session(entry, hass_storage, 4242, START_WH / 1000)
    cp = _mk_cp(hass, connectors=1, entry=entry)
    await _settle(hass, cp)
    cs = _central(hass, cp)
    stop = (NOW_WH, "2026-12-21T17:00:00Z", 4242)
    cp.on_stop_transaction(*stop)
    cp.on_meter_values(**_meter_values(4243, value=str(NOW_WH + 1000)))
    cp.on_stop_transaction(NOW_WH + 2000, "2026-12-21T17:02:00Z", 4243)
    cp.on_meter_values(**_meter_values(4242, value=str(NOW_WH)))
    cp.on_stop_transaction(*stop)
    await hass.async_block_till_done()
    assert cs.get_metric("ok", csess.transaction_id) == 0
    assert cs.get_metric("ok", csess.session_energy) == pytest.approx(1.0)


async def test_zero_start_alone_cannot_set_successor_mode(
    hass, hass_storage, frozen_time
):
    """A cumulative meter can start at zero on its first transaction."""
    entry = _mk_entry(hass)
    _persisted_session(entry, hass_storage, 4242, 0)
    cp = _mk_cp(hass, connectors=1, entry=entry)
    await _settle(hass, cp)
    cs = _central(hass, cp)
    cp.on_stop_transaction(99000, "2026-12-21T17:00:00Z", 4242)
    cp.on_meter_values(**_meter_values(4243, value="100000"))
    cp.on_meter_values(**_meter_values(4243, value="101000"))
    await hass.async_block_till_done()
    assert cs.get_metric("ok", csess.session_energy) == 1
    assert cs.get_metric("ok", "Energy.Active.Import.Register") == 101
