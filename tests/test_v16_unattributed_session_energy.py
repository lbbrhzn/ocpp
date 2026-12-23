"""Session energy in a sample not attributed to the running transaction (#2233).

An ABB Terra AC (firmware 1.8.37) reports session energy in
Energy.Active.Import.Register during a transaction (its meterStart is 0) and
its lifetime total in clock-aligned samples that carry no transaction id. On
2026-12-22 it sent two StartTransactions six seconds apart, then a periodic
sample of 0 Wh for the first one. That id no longer matched the connector's
transaction, so the sample was processed as a non-transaction reading and its
session value replaced the lifetime total: the register sensor read 0.0 once,
and Home Assistant's statistics counted the whole total (7,959 kWh) again when
the next clock-aligned sample brought it back. #2233 reports the same jumps,
with a session value every minute and the lifetime total every 15 minutes,
after a paused session is resumed.
"""

import pytest

from custom_components.ocpp.const import DEFAULT_MEASURAND
from custom_components.ocpp.enums import HAChargerSession as csess

from .test_v16_transaction_identity import (
    NOW,
    _meter_values,
    _mk_cp,
    _mk_entry,
    _settle,
    _store_key,
    frozen_time,  # noqa: F401
)

LIFETIME_WH = 7_959_117
LIFETIME_KWH = LIFETIME_WH / 1000


def _untagged(value: str, context: str = "Sample.Clock") -> dict:
    """Build a connector 1 sample with no transaction id, as the ABB sends its total."""
    values = _meter_values(0, context=context, value=value)
    values.pop("transaction_id")
    return values


def _with_clock_total(values: dict, total_wh: str) -> dict:
    """Add a clock-aligned total to the sample's group, after its own value."""
    values["meter_value"][0]["sampled_value"].append(
        {
            "measurand": "Energy.Active.Import.Register",
            "context": "Sample.Clock",
            "unit": "Wh",
            "value": total_wh,
        }
    )
    return values


def _register(cp):
    return cp._metrics[(1, DEFAULT_MEASURAND)].value


@pytest.fixture
async def abb(hass, frozen_time):  # noqa: F811
    """Return a single-connector charger that knows its lifetime total."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    cp.on_meter_values(**_untagged(str(LIFETIME_WH)))
    assert _register(cp) == LIFETIME_KWH
    return cp


async def test_a_sample_for_a_superseded_transaction_keeps_the_lifetime_total(
    hass,
    abb,
    frozen_time,  # noqa: F811
):
    """Two StartTransactions, then a sample for the first: the 2026-12-22 sequence."""
    first = abb.on_start_transaction(1, "tag", 0).transaction_id
    frozen_time["now"] += 6
    second = abb.on_start_transaction(1, "tag", 0).transaction_id
    assert first != second

    abb.on_meter_values(**_meter_values(first, value="0"))
    assert _register(abb) == LIFETIME_KWH

    # The running session still counts, and the next total is still taken.
    abb.on_meter_values(**_meter_values(second, value="199"))
    assert abb._metrics[(1, csess.session_energy)].value == pytest.approx(0.199)
    assert _register(abb) == LIFETIME_KWH
    abb.on_meter_values(**_untagged("7959675"))
    assert _register(abb) == pytest.approx(7959.675)


async def test_an_untagged_session_value_during_a_transaction_is_not_the_total(
    hass, abb
):
    """#2233: session values without the transaction's id between clock totals."""
    abb.on_start_transaction(1, "tag", 0)

    for value in ("0", "1500", "2500"):
        abb.on_meter_values(**_untagged(value, context="Sample.Periodic"))
        assert _register(abb) == LIFETIME_KWH

    abb.on_meter_values(**_untagged("7961617"))
    assert _register(abb) == pytest.approx(7961.617)


async def test_the_total_restored_from_home_assistant_guards_after_a_restart(
    hass,
    frozen_time,  # noqa: F811
):
    """Before the first clock total, Home Assistant's last state is the reference."""
    hass.states.async_set(
        "sensor.test_cpid_energy_active_import_register", str(LIFETIME_KWH)
    )
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    first = cp.on_start_transaction(1, "tag", 0).transaction_id
    frozen_time["now"] += 6
    cp.on_start_transaction(1, "tag", 0)

    cp.on_meter_values(**_meter_values(first, value="0"))
    assert _register(cp) is None


async def test_a_lower_clock_aligned_total_during_a_transaction_is_taken(hass, abb):
    """Clock-aligned readings are the lifetime total on these chargers: a new meter."""
    abb.on_start_transaction(1, "tag", 0)

    abb.on_meter_values(**_untagged("1101452"))
    assert _register(abb) == pytest.approx(1101.452)


async def test_a_lower_total_outside_any_transaction_is_still_taken(hass, abb):
    """With no transaction running, the reading may be a new or reset meter."""
    abb.on_meter_values(**_untagged("12000", context="Sample.Periodic"))
    assert _register(abb) == 12.0


async def test_a_lifetime_charger_takes_a_higher_total_and_not_a_stale_one(
    hass,
    frozen_time,  # noqa: F811
):
    """Without session-energy mode, a higher total of an unknown id is taken.

    A stale one, below the total already taken, is not the current total.
    """
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    first = cp.on_start_transaction(1, "tag", 2_959_900).transaction_id
    frozen_time["now"] += 6
    cp.on_start_transaction(1, "tag", 2_959_900)

    cp.on_meter_values(**_meter_values(first, value="2960000"))
    assert _register(cp) == 2960.0
    cp.on_meter_values(**_meter_values(first, value="2959950"))
    assert _register(cp) == 2960.0


async def test_an_idle_connectors_lower_total_is_taken_while_another_charges(
    hass,
    frozen_time,  # noqa: F811
):
    """Only a transaction on the reporting connector puts its samples in a session."""
    cp = _mk_cp(hass, connectors=2)
    await _settle(hass, cp)
    cp.on_start_transaction(1, "tag", 0)
    cp.on_meter_values(**_meter_values(0, value="1000"))  # session-energy mode
    assert cp._charger_reports_session_energy

    idle = _untagged("100000")
    idle["connector_id"] = 2
    cp.on_meter_values(**idle)
    reset = _untagged("12000", context="Sample.Periodic")
    reset["connector_id"] = 2
    cp.on_meter_values(**reset)
    assert cp._metrics[(2, DEFAULT_MEASURAND)].value == 12.0


async def test_session_energy_below_the_meter_start_is_kept_out_after_a_restart(
    hass,
    hass_storage,
    frozen_time,  # noqa: F811
):
    """A lifetime meter start, and no session-energy mode detected yet after a restart.

    Such a charger is recognised as reporting session energy only once a sample
    of its transaction comes in below the meter start. Until then, a sample
    below its own transaction's meter start still cannot be the lifetime total.
    """
    entry = _mk_entry(hass)
    key = _store_key(entry)
    hass_storage[key] = {
        "version": 1,
        "key": key,
        "data": {
            "last_tx_id": 4242,
            "connectors": {
                "1": {"tx_id": 4242, "started_at": NOW - 3600, "meter_start": 2959.9}
            },
        },
    }
    hass.states.async_set("sensor.test_cpid_transaction_id", "4242")
    hass.states.async_set("sensor.test_cpid_energy_active_import_register", "2963.801")
    cp = _mk_cp(hass, connectors=1, entry=entry)
    await _settle(hass, cp)

    cp.on_meter_values(**_meter_values(4241, value="1500"))
    assert not cp._charger_reports_session_energy
    assert _register(cp) is None


async def test_a_clock_total_beside_unattributed_session_energy_is_taken(
    hass,
    abb,
    frozen_time,  # noqa: F811
):
    """The session value is not the total, and the clock total in its group is."""
    abb.on_start_transaction(1, "tag", 0)
    abb.on_meter_values(
        **_with_clock_total(_untagged("1500", "Sample.Periodic"), "7959700")
    )
    assert _register(abb) == pytest.approx(7959.7)


async def test_a_clock_total_beside_session_energy_is_taken_after_a_restart(
    hass,
    hass_storage,
    frozen_time,  # noqa: F811
):
    """Before the mode is detected again, a lifetime meter start tells the two apart."""
    entry = _mk_entry(hass)
    key = _store_key(entry)
    hass_storage[key] = {
        "version": 1,
        "key": key,
        "data": {
            "last_tx_id": 4242,
            "connectors": {
                "1": {"tx_id": 4242, "started_at": NOW - 3600, "meter_start": 2959.9}
            },
        },
    }
    hass.states.async_set("sensor.test_cpid_transaction_id", "4242")
    hass.states.async_set("sensor.test_cpid_energy_active_import_register", "2963.801")
    cp = _mk_cp(hass, connectors=1, entry=entry)
    await _settle(hass, cp)

    cp.on_meter_values(
        **_with_clock_total(_untagged("1500", "Sample.Periodic"), "2964000")
    )
    assert _register(cp) == pytest.approx(2964.0)


async def test_session_energy_above_the_meter_start_is_kept_out_after_a_restart(
    hass,
    hass_storage,
    frozen_time,  # noqa: F811
):
    """Below the lifetime total is enough, whatever the meter start.

    A meter start of 5 kWh, a lifetime total of 13 kWh, and 8 kWh of session
    energy: above the meter start, but still not the lifetime total.
    """
    entry = _mk_entry(hass)
    key = _store_key(entry)
    hass_storage[key] = {
        "version": 1,
        "key": key,
        "data": {
            "last_tx_id": 4242,
            "connectors": {
                "1": {"tx_id": 4242, "started_at": NOW - 3600, "meter_start": 5.0}
            },
        },
    }
    hass.states.async_set("sensor.test_cpid_transaction_id", "4242")
    hass.states.async_set("sensor.test_cpid_energy_active_import_register", "13.0")
    cp = _mk_cp(hass, connectors=1, entry=entry)
    await _settle(hass, cp)

    cp.on_meter_values(**_meter_values(4241, value="8000"))
    assert _register(cp) is None


async def test_an_isolated_l1_session_value_is_not_the_total(
    hass,
    abb,
    frozen_time,  # noqa: F811
):
    """A single-phase charger's L1 tag is dropped, so its reading is checked too."""
    abb.on_start_transaction(1, "tag", 0)
    values = _untagged("1500", "Sample.Periodic")
    values["meter_value"][0]["sampled_value"][0]["phase"] = "L1"
    abb.on_meter_values(**_with_clock_total(values, "7959700"))
    assert _register(abb) == pytest.approx(7959.7)


@pytest.mark.parametrize(
    ("shown", "unit", "taken"),
    [
        # A register shown in Wh is converted before it is compared: 11 kWh
        # is above 10 kWh, so it is the total.
        ("10000", "Wh", 11.0),
        # Below 12 kWh shown in MWh, the reading is still kept out.
        ("0.012", "MWh", None),
        # A unit that can't be converted leaves no reference to keep it out.
        ("10000", "furlongs", 11.0),
    ],
)
async def test_the_restored_total_is_read_in_its_display_unit(
    hass,
    frozen_time,  # noqa: F811
    shown,
    unit,
    taken,
):
    """The register sensor's state is in the unit it is shown in."""
    hass.states.async_set(
        "sensor.test_cpid_energy_active_import_register",
        shown,
        {"unit_of_measurement": unit},
    )
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    first = cp.on_start_transaction(1, "tag", 9_000).transaction_id
    frozen_time["now"] += 6
    cp.on_start_transaction(1, "tag", 9_000)
    cp.on_meter_values(**_meter_values(first, value="11000"))
    assert _register(cp) == (pytest.approx(taken) if taken else None)


async def test_another_meters_restored_total_is_no_reference(
    hass,
    frozen_time,  # noqa: F811
):
    """On a charger with several connectors, the charger-wide sensor is not connector 2's."""
    hass.states.async_set("sensor.test_cpid_energy_active_import_register", "100")
    cp = _mk_cp(hass, connectors=2)
    await _settle(hass, cp)
    first = cp.on_start_transaction(2, "tag", 9_000).transaction_id
    frozen_time["now"] += 6
    cp.on_start_transaction(2, "tag", 9_000)
    values = _meter_values(first, value="11000")
    values["connector_id"] = 2
    cp.on_meter_values(**values)
    assert cp._metrics[(2, DEFAULT_MEASURAND)].value == pytest.approx(11.0)


async def test_an_unreadable_connector_count_counts_as_one_connector(
    hass,
    frozen_time,  # noqa: F811
):
    """A main-meter total is filed under connector 1 then, as on one connector."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    cp.num_connectors = "unknown"
    values = _untagged(str(LIFETIME_WH))
    values["connector_id"] = 0
    cp.on_meter_values(**values)
    assert _register(cp) == LIFETIME_KWH
