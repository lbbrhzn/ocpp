"""Partial phase readings must not replace the lifetime energy register."""

import pytest

from custom_components.ocpp.enums import HAChargerSession as Session

from .test_v16_transaction_identity import _mk_cp, _settle
from .test_v201_connector_charge_state import _mk_cp as _mk_cp201

REGISTER = "Energy.Active.Import.Register"
PHASES = ("L1", "L2", "L3")


def _sample(value, phase=None, **extra):
    return {
        "measurand": REGISTER,
        "value": str(value),
        "unit": "kWh",
        "phase": phase,
        **extra,
    }


def _report(cp, *buckets, tx=None, port=1):
    cp.on_meter_values(
        port,
        [
            {"timestamp": "2026-12-19T17:04:57Z", "sampled_value": samples}
            for samples in buckets
        ],
        **({"transaction_id": tx} if tx else {}),
    )


async def _charger(hass, total=101):
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    if total is not None:
        _report(cp, [_sample(total)])
    return cp, cp._metrics[(1, REGISTER)]


@pytest.mark.parametrize("port", [0, 1])
@pytest.mark.parametrize("phases", [("L2",), ("L1", "L2"), ("L2-N", "L3-N")])
async def test_partial_energy_keeps_total(hass, port, phases):
    """Individual phases remain visible without resetting the total."""
    cp, register = await _charger(hass)
    _report(cp, [_sample(32000, p, unit="Wh") for p in phases], port=port)
    await hass.async_block_till_done()
    assert (register.value, register.unit) == (101, "kWh")
    for phase in phases:
        assert register.extra_attr[phase] == 32


async def test_partial_energy_is_logged_once(hass, caplog):
    """A meter with two phases explains once why its total stands still."""
    cp, _ = await _charger(hass)
    for value in (32, 33):
        _report(cp, [_sample(value, p) for p in ("L1", "L2")])
    await hass.async_block_till_done()
    assert caplog.text.count("was reported for phases L1, L2 without a total") == 1


@pytest.mark.parametrize("phases", [PHASES, ("L1-N", "L2-N", "L3-N")])
@pytest.mark.parametrize(
    ("start", "reading", "expected", "energy"),
    [(100000, 1, 101, 3), (100000, 35, 105, 5), (0, 1, 101, 3)],
)
async def test_transaction_phase_sum_uses_session_rules(
    hass, phases, start, reading, expected, energy
):
    """A complete group follows the same session detection as one total."""
    cp, register = await _charger(hass)
    tx = cp.on_start_transaction(1, "A", start).transaction_id
    _report(cp, [_sample(reading, p, context="Sample.Clock") for p in phases], tx=tx)
    await hass.async_block_till_done()
    assert register.value == expected
    assert cp._metrics[(1, Session.session_energy)].value == energy


@pytest.mark.parametrize(
    ("total", "readings", "registers", "sessions"),
    [
        # Rounded: 3 x 33.33 is less than the meter start of 100.017.
        (100.01, (33.33, 33.4, 35), (100.01, 100.2, 105), (0, 0.183, 4.983)),
        (None, (33.33, 33.4, 35), (99.99, 100.2, 105), (0, 0.183, 4.983)),
        # Delayed: 3 x 33.3 was read before the first group.
        (100.01, (35, 33.3, 36), (105, 105, 108), (4.983, 4.983, 7.983)),
    ],
)
async def test_phase_sum_just_below_start_is_not_session_energy(
    hass, total, readings, registers, sessions
):
    """Rounding or delay keeps the lifetime total and the stop reading in use."""
    cp, register = await _charger(hass, total)
    tx = cp.on_start_transaction(1, "A", 100017).transaction_id
    session = cp._metrics[(1, Session.session_energy)]
    for reading, lifetime, energy in zip(readings, registers, sessions, strict=True):
        _report(cp, [_sample(reading, p) for p in PHASES], tx=tx)
        assert register.value == pytest.approx(lifetime)
        assert session.value == pytest.approx(energy)
    cp.on_stop_transaction(110017, "2026-12-19T18:04:57Z", tx)
    await hass.async_block_till_done()
    assert session.value == pytest.approx(10)


async def test_first_session_sum_above_half_of_the_start(hass):
    """A large first session reading on a new meter is not an old total."""
    cp, register = await _charger(hass, 10)
    tx = cp.on_start_transaction(1, "A", 10000).transaction_id
    for reading in (2, 4, 7):
        _report(cp, [_sample(reading, p) for p in PHASES], tx=tx)
        assert cp._metrics[(1, Session.session_energy)].value == 3 * reading
        assert register.value == 10
    cp.on_stop_transaction(31000, "2026-12-19T18:04:57Z", tx)
    await hass.async_block_till_done()
    assert cp._metrics[(1, Session.session_energy)].value == 21


async def test_phase_sum_far_below_start_is_session_energy(hass):
    """Session energy by phase stays in session mode through the stop."""
    cp, register = await _charger(hass)
    tx = cp.on_start_transaction(1, "A", 100017).transaction_id
    # Session energy passes half of the meter start only after it is recognised.
    for reading in (0.5, 10, 20, 40):
        _report(cp, [_sample(reading, p) for p in PHASES], tx=tx)
        assert cp._metrics[(1, Session.session_energy)].value == 3 * reading
        assert register.value == 101
    cp.on_stop_transaction(220017, "2026-12-19T18:04:57Z", tx)
    await hass.async_block_till_done()
    assert cp._metrics[(1, Session.session_energy)].value == 120


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("context", 101),
        ("location", 101),
        ("duplicate", 101),
        ("mixed_labels", 101),
        ("begin", 101),
        ("explicit", 104),
        ("mixed_units", 105),
    ],
)
async def test_energy_phase_group_boundaries(hass, case, expected):
    """Only combine comparable samples in one bucket."""
    cp, register = await _charger(hass)
    samples = [_sample(35, p) for p in PHASES]
    if case == "context":
        samples[0]["context"] = "Sample.Clock"
    elif case == "location":
        samples[0]["location"] = "Inlet"
    elif case == "duplicate":
        samples.append(_sample(36, "L2"))
    elif case == "mixed_labels":
        samples[2]["phase"] = "L3-N"
    elif case == "begin":
        for sample in samples:
            sample["context"] = "Transaction.Begin"
    elif case == "explicit":
        samples.append(_sample(104))
    else:
        samples[0].update(value="35000", unit="Wh")
    _report(cp, samples)
    await hass.async_block_till_done()
    assert register.value == expected


async def test_default_periodic_group_without_transaction(hass):
    """The OCPP defaults are periodic import energy in Wh."""
    cp, register = await _charger(hass, total=None)
    _report(cp, [{"phase": p, "value": "35000"} for p in PHASES])
    await hass.async_block_till_done()
    assert (register.value, register.unit) == (105, "kWh")
    assert "location" not in register.extra_attr


@pytest.mark.parametrize("bad", ["", "garbage", "NaN", "-1", "inf"])
async def test_invalid_phase_is_not_a_zero_reading(hass, bad):
    """A malformed phase leaves the group incomplete."""
    cp, register = await _charger(hass)
    _report(cp, [_sample(35, "L1"), _sample(35, "L2"), _sample(bad, "L3")])
    await hass.async_block_till_done()
    assert register.value == 101
    assert "L3" not in register.extra_attr


@pytest.mark.parametrize("split", [False, True])
async def test_multiphase_meter_never_promotes_l1(hass, split):
    """L1 on its own is a total only on a meter without other phases."""
    cp, register = await _charger(hass)
    l1, l2 = [_sample(35, "L1")], [_sample(32, "L2")]
    if split:
        _report(cp, l1, l2)
    else:
        _report(cp, l2)
        _report(cp, l1)
    await hass.async_block_till_done()
    assert register.value == 101


@pytest.mark.parametrize("phase", ["L1", "L1-N"])
async def test_single_phase_meter_reports_its_total(hass, phase):
    """A meter that only ever reports L1 keeps updating the register."""
    cp, register = await _charger(hass)
    _report(cp, [_sample(102, phase)])
    await hass.async_block_till_done()
    assert register.value == 102


@pytest.mark.parametrize("reverse", [False, True])
async def test_outlet_group_precedes_inlet_group(hass, reverse):
    """The outlet carries the vehicle energy regardless of sample order."""
    cp, register = await _charger(hass)
    samples = [
        _sample(value, p, location=location)
        for location, value in (("Inlet", 36), ("Outlet", 35))
        for p in PHASES
    ]
    if reverse:
        samples.reverse()
    _report(cp, samples)
    await hass.async_block_till_done()
    assert register.value == 105
    assert register.extra_attr["L1"] == 35


async def test_partial_outlet_does_not_describe_inlet(hass):
    """Phase attributes stay with the meter that supplied the total."""
    cp, register = await _charger(hass, total=None)
    _report(cp, [_sample(125, location="Inlet")])
    _report(cp, [_sample(32, "L2")])
    await hass.async_block_till_done()
    assert register.value == 125
    assert "L2" not in register.extra_attr


async def test_unattributed_phase_sum_keeps_total(hass):
    """Session energy split by phase is still not the lifetime total."""
    cp, register = await _charger(hass)
    cp.on_start_transaction(1, "A", 0)
    _report(cp, [_sample(1, p) for p in PHASES])
    await hass.async_block_till_done()
    assert register.value == 101
    assert "L1" not in register.extra_attr


async def test_v201_partial_keeps_total_and_complete_group_updates_it(hass):
    """OCPP 2.0.1 shares the register rules, not the 1.6 session rules."""
    cp = _mk_cp201(hass)

    def report(event, values):
        cp._set_meter_values(
            event,
            [
                {
                    "sampled_value": [
                        {"value": v, "phase": p, "unit_of_measure": {"unit": "kWh"}}
                        for p, v in values.items()
                    ]
                }
            ],
            1,
            1,
        )

    report("Started", {None: 100})
    report("Updated", {"L2": 33})
    register = cp._metrics[(1, REGISTER)]
    assert register.value == 100
    report("Updated", dict.fromkeys(PHASES, 35))
    assert (register.value, register.unit) == (105, "kWh")
    assert cp._metrics[(1, Session.session_energy)].value == 0
    await hass.async_block_till_done()


@pytest.mark.parametrize("field", ["context", "location"])
@pytest.mark.parametrize("phase", [None, "L2"])
async def test_malformed_metadata_beside_phases(hass, field, phase):
    """Metadata that skips schema validation cannot stop meter processing."""
    cp, register = await _charger(hass)
    _report(
        cp,
        [
            _sample(200, phase, **{field: ["invalid"]}),
            *(_sample(35, p, context="Transaction.End") for p in PHASES),
        ],
    )
    await hass.async_block_till_done()
    assert register.value == 105


@pytest.mark.parametrize(
    "other",
    [_sample(35, "L2", location="Inlet"), _sample("", "L2")],
    ids=["other_meter", "invalid"],
)
async def test_single_phase_meter_survives_unrelated_phase(hass, other):
    """Only a valid phase of the same meter shows that L1 is not its total."""
    cp, register = await _charger(hass, total=None)
    for samples, expected in [
        ([_sample(101, "L1")], 101),
        ([other], 101),
        ([_sample(102, "L1")], 102),
    ]:
        _report(cp, samples)
        assert register.value == expected
    await hass.async_block_till_done()


@pytest.mark.parametrize("scalar", [False, True])
@pytest.mark.parametrize("first,second", [("Inlet", None), ("Outlet", "Inlet")])
async def test_total_from_another_meter_replaces_its_details(
    hass, first, second, scalar
):
    """Location and phase attributes follow the meter of the total."""

    def at(location, value, phases):
        extra = {"location": location} if location else {}
        return [_sample(value, phase, **extra) for phase in phases]

    cp, register = await _charger(hass, total=None)
    _report(cp, at(first, 35, PHASES))
    assert (register.value, register.extra_attr["location"]) == (105, first)
    _report(cp, at(second, 108, [None]) if scalar else at(second, 36, PHASES))
    assert register.value == 108
    assert register.extra_attr.get("location") == second
    expected = [None] * 3 if scalar else [36] * 3
    assert [register.extra_attr.get(p) for p in PHASES] == expected
    _report(cp, at(first, 37, ["L2"]))
    await hass.async_block_till_done()
    assert register.value == 108
    assert [register.extra_attr.get(p) for p in PHASES] == expected


@pytest.mark.parametrize("value", ["1e308", "1e305"])
async def test_overflowing_phase_sum_is_not_a_total(hass, value):
    """Finite phases can still add up to a total the sensor cannot represent."""
    cp, register = await _charger(hass)
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    _report(cp, [_sample(value, p) for p in PHASES], [_sample(102)], tx=tx)
    await hass.async_block_till_done()
    assert register.value == 102
    assert cp._metrics[(1, Session.session_energy)].value == 2


async def test_starting_phases_show_a_multiphase_meter(hass):
    """Transaction.Begin is no live total, but it does show the phases."""
    cp, register = await _charger(hass)
    _report(cp, [_sample(34, p, context="Transaction.Begin") for p in PHASES])
    assert register.value == 101
    _report(cp, [_sample(35, "L1")])
    await hass.async_block_till_done()
    assert register.value == 101


@pytest.mark.parametrize("reverse", [False, True])
async def test_single_phase_outlet_beside_three_phase_inlet(hass, reverse):
    """Each meter location decides for itself whether L1 is its total."""
    cp, register = await _charger(hass)
    samples = [
        _sample(102, "L1", location="Outlet"),
        *(_sample(40, p, location="Inlet") for p in PHASES),
    ]
    if reverse:
        samples.reverse()
    _report(cp, samples)
    await hass.async_block_till_done()
    assert register.value == 102
    assert register.extra_attr["location"] == "Outlet"


async def test_neutral_does_not_hide_a_single_phase_total(hass):
    """A neutral reading is not another line phase."""
    cp, register = await _charger(hass)
    _report(cp, [_sample(102, "L1"), _sample(0, "N")])
    await hass.async_block_till_done()
    assert register.value == 102


@pytest.mark.parametrize(
    "bad",
    [
        {"value": ""},
        {"value": "garbage"},
        {"value": "NaN"},
        {"value": "1", "unit": "W"},
        {"value": "500", "unit": "varh"},
        {"value": "1e306"},
    ],
)
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(("phases", "expected"), [(("L2",), 101), (PHASES, 105)])
async def test_unusable_total_beside_phases(hass, bad, reverse, phases, expected):
    """An unusable total neither replaces the register nor hides a sum."""
    cp, register = await _charger(hass)
    samples = [{**_sample(0), **bad}, *(_sample(35, p) for p in phases)]
    _report(cp, samples[::-1] if reverse else samples)
    await hass.async_block_till_done()
    assert (register.value, register.unit) == (expected, "kWh")
    for phase in phases:
        assert register.extra_attr[phase] == 35


@pytest.mark.parametrize("reverse", [False, True])
async def test_empty_total_in_another_bucket(hass, reverse):
    """An empty total is not a zero reading in a message with phases."""
    cp, register = await _charger(hass)
    empty, l2 = [_sample("")], [_sample(32, "L2")]
    _report(cp, *([l2, empty] if reverse else [empty, l2]))
    await hass.async_block_till_done()
    assert register.value == 101


async def test_zero_total_beside_partial_phases(hass):
    """A new meter can report a genuine zero."""
    cp, register = await _charger(hass, total=None)
    _report(cp, [_sample(0), _sample(0, "L2")])
    await hass.async_block_till_done()
    assert (register.value, register.unit) == (0, "kWh")


async def test_partial_groups_at_two_locations(hass):
    """L1 is not a total while another location reports phases without L1."""
    cp, register = await _charger(hass)
    _report(cp, [_sample(102, "L1"), _sample(32, "L2", location="Inlet")])
    await hass.async_block_till_done()
    assert register.value == 101
    _report(cp, [_sample(103)])
    await hass.async_block_till_done()
    assert register.value == 103


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    "outlet, inlet", [(PHASES, None), ((None,), PHASES), (PHASES, PHASES)]
)
async def test_session_energy_at_outlet_does_not_hide_inlet(
    hass, outlet, inlet, reverse
):
    """An outlet reading of session energy must not discard a valid inlet total."""
    cp, register = await _charger(hass)
    cp.on_start_transaction(1, "A", 101000)
    samples = [_sample(3 / len(outlet), phase) for phase in outlet]
    inlet = inlet or (None,)
    samples += [_sample(102 / len(inlet), p, location="Inlet") for p in inlet]
    _report(cp, samples[::-1] if reverse else samples)
    await hass.async_block_till_done()
    assert register.value == 102
    assert register.extra_attr["location"] == "Inlet"


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("location", ["Inlet", "Outlet"])
@pytest.mark.parametrize("phases", [("L1",), ("L1", "L2"), PHASES])
async def test_redundant_phases_do_not_switch_meter(hass, phases, location, reverse):
    """Two explicit totals are chosen between as they are without phases."""
    cp, register = await _charger(hass, total=None)
    for outlet, inlet, extra in ((101, 125, ()), (102, 126, phases), (103, 127, ())):
        samples = [
            _sample(outlet, location="Outlet"),
            _sample(inlet, location="Inlet"),
            *(_sample(35, p, location=location) for p in extra),
        ]
        _report(cp, samples[::-1] if reverse else samples)
        assert register.value == inlet
    await hass.async_block_till_done()


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("explicit, other", [("Inlet", "Outlet"), ("Outlet", "Inlet")])
@pytest.mark.parametrize("context", ["Sample.Periodic", "Transaction.End"])
async def test_session_energy_ignores_phases_of_another_meter(
    hass, context, explicit, other, reverse
):
    """Phases of one meter do not affect a session measured on another."""
    cp, register = await _charger(hass, total=None)
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    samples = [
        _sample(102, location=explicit),
        *(_sample(42, p, location=other, context=context) for p in PHASES),
    ]
    _report(cp, samples[::-1] if reverse else samples, tx=tx)
    await hass.async_block_till_done()
    assert register.value == 102
    assert cp._metrics[(1, Session.session_energy)].value == 2


async def test_v201_session_ignores_phases_of_another_meter(hass):
    """A higher sum elsewhere cannot hold back session energy."""
    cp = _mk_cp201(hass)

    def report(event, total, phase_kwh):
        samples = [{"value": total, "location": "Outlet"}] + [
            {"value": phase_kwh, "phase": p, "location": "Inlet"} for p in PHASES
        ]
        for sample in samples:
            sample["unit_of_measure"] = {"unit": "kWh"}
        cp._set_meter_values(event, [{"sampled_value": samples}], 1, 1)

    cp._set_meter_values(
        "Started",
        [{"sampled_value": [{"value": 100, "unit_of_measure": {"unit": "kWh"}}]}],
        1,
        1,
    )
    report("Updated", 102, 42)
    assert cp._metrics[(1, REGISTER)].value == 102
    assert cp._metrics[(1, Session.session_energy)].value == 2
    await hass.async_block_till_done()


@pytest.mark.parametrize("reverse", [False, True])
async def test_excluded_total_does_not_hide_phase_sum(hass, reverse):
    """Unattributed session energy cannot be the total, so the phases are."""
    cp, register = await _charger(hass)
    cp.on_start_transaction(1, "A", 101000)
    samples = [_sample(3), *(_sample(35, p) for p in PHASES)]
    _report(cp, samples[::-1] if reverse else samples)
    await hass.async_block_till_done()
    assert register.value == 105


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    "unusable",
    [
        [_sample(0)],
        [_sample(0, p) for p in PHASES],
        [_sample(200, context="Sample.Clock", location=["invalid"])],
    ],
    ids=["zero", "zero_phases", "malformed"],
)
async def test_unusable_total_does_not_replace_phase_sum(hass, unusable, reverse):
    """Nothing but a usable total can outrank a sum in another context."""
    cp, register = await _charger(hass)
    samples = [*unusable, *(_sample(35, p, context="Sample.Clock") for p in PHASES)]
    _report(cp, samples[::-1] if reverse else samples)
    await hass.async_block_till_done()
    assert register.value == 105


async def test_unknown_locations_are_not_collected_forever(hass):
    """Without schema validation, a charger can send any location."""
    cp, register = await _charger(hass)
    for number in range(50):
        _report(cp, [_sample(1, "L2", location=f"Meter {number}")])
    _report(cp, [_sample(32, "L1", location="Meter 49")])
    assert register.value == 101
    await hass.async_block_till_done()
    assert len(cp._multiphase_registers[1]) < 20


def _report_v201(cp, event, values):
    samples = [
        {"value": v, "phase": p, "unit_of_measure": {"unit": "kWh"}}
        for p, v in values.items()
    ]
    cp._set_meter_values(event, [{"sampled_value": samples}], 1, 1)


async def test_v201_session_energy_by_phase_keeps_total(hass):
    """A sum of session energy cannot replace the lifetime total."""
    cp = _mk_cp201(hass)
    register = cp._metrics[(1, REGISTER)]
    register.value, register.unit = 101, "kWh"
    _report_v201(cp, "Started", {None: 0})
    _report_v201(cp, "Updated", dict.fromkeys(PHASES, 1))
    assert register.value == 101
    await hass.async_block_till_done()


@pytest.mark.parametrize("start", [(0, 50, 51), (50, 51, 0)])
async def test_v201_unused_phase_is_not_a_session_start(hass, start):
    """A phase without energy does not mean that the charger started at zero."""
    cp = _mk_cp201(hass)
    _report_v201(cp, "Started", dict(zip(PHASES, start, strict=True)))
    assert cp._metrics[(1, Session.meter_start)].value > 0
    _report_v201(cp, "Updated", dict(zip(PHASES, (50, 53, 0), strict=True)))
    assert cp._metrics[(1, REGISTER)].value == 103
    await hass.async_block_till_done()


@pytest.mark.parametrize("total", [0, 100])
@pytest.mark.parametrize("total_first", [False, True])
async def test_v201_session_starts_from_the_total(hass, total, total_first):
    """Phases in the same sample cannot replace the total as the start."""
    cp = _mk_cp201(hass)
    phases = dict(zip(PHASES, (49, 51, 0), strict=True))
    start = {None: total, **phases} if total_first else {**phases, None: total}
    _report_v201(cp, "Started", start)
    assert cp._metrics[(1, Session.meter_start)].value == total
    await hass.async_block_till_done()
