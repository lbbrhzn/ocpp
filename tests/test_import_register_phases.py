"""Phase details and transaction energy must not replace the lifetime meter."""

import pytest

from custom_components.ocpp.enums import HAChargerSession as Session

from .test_v16_boot_recovery import _trigger
from .test_v16_transaction_identity import _mk_cp, _settle
from .test_v201_connector_charge_state import _mk_cp as _mk_cp201

REGISTER = "Energy.Active.Import.Register"


def _sample(value, phase=None, **extra):
    return {
        "measurand": REGISTER,
        "value": str(value),
        "unit": "kWh",
        "phase": phase,
        **extra,
    }


def _report(cp, samples, tx=None, port=1):
    cp.on_meter_values(
        port,
        [{"timestamp": "2026-12-19T17:04:57Z", "sampled_value": samples}],
        **({"transaction_id": tx} if tx else {}),
    )


@pytest.mark.parametrize("port", [0, 1])
@pytest.mark.parametrize("phases", [("L2",), ("L1", "L2"), ("L2-N", "L3-N")])
async def test_partial_energy_keeps_total(hass, port, phases):
    """Individual phases remain visible without resetting the total."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    _report(cp, [_sample(101)])
    _report(cp, [_sample(32000, p, unit="Wh") for p in phases], port=port)
    await hass.async_block_till_done()
    register = cp._metrics[(1, REGISTER)]
    assert (register.value, register.unit) == (101, "kWh")
    for phase in phases:
        assert register.extra_attr[phase] == 32


@pytest.mark.parametrize("phases", [("L1", "L2", "L3"), ("L1-N", "L2-N", "L3-N")])
@pytest.mark.parametrize(
    ("start", "reading", "expected", "energy"),
    [(100000, 1, 101, 3), (100000, 35, 105, 5), (0, 1, 101, 3)],
)
async def test_transaction_phase_sum_uses_session_rules(
    hass, phases, start, reading, expected, energy
):
    """Use normal session detection for a complete clock sample."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    _report(cp, [_sample(101)])
    tx = cp.on_start_transaction(1, "A", start).transaction_id
    _report(
        cp, [_sample(reading, phase, context="Sample.Clock") for phase in phases], tx
    )
    await hass.async_block_till_done()
    assert cp._metrics[(1, REGISTER)].value == expected
    assert cp._metrics[(1, Session.session_energy)].value == energy
    _report(cp, [_sample(36, phase) for phase in phases])
    await hass.async_block_till_done()
    assert cp._metrics[(1, REGISTER)].value == 108


@pytest.mark.parametrize(
    "case",
    ["context", "location", "duplicate", "begin", "explicit", "mixed_units", "default"],
)
async def test_energy_phase_group_boundaries(hass, case):
    """Only combine comparable samples in one bucket."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    _report(cp, [_sample(101)])
    samples = [_sample(35, p) for p in ("L1", "L2", "L3")]
    if case == "context":
        samples[0]["context"] = "Sample.Clock"
    elif case == "location":
        samples[0]["location"] = "Inlet"
    elif case == "duplicate":
        samples.append(_sample(36, "L2"))
    elif case == "begin":
        for sample in samples:
            sample["context"] = "Transaction.Begin"
    elif case == "explicit":
        samples.append(_sample(104))
    elif case == "mixed_units":
        samples[0].update(value="35000", unit="Wh")
    else:
        for sample in samples:
            del sample["measurand"]
    _report(cp, samples)
    await hass.async_block_till_done()
    assert cp._metrics[(1, REGISTER)].value == {
        "explicit": 104,
        "mixed_units": 105,
        "default": 105,
    }.get(case, 101)


async def test_v201_phase_baseline(hass):
    """Use the whole EVSE register for both the baseline and its update."""
    cp = _mk_cp201(hass)

    def report(event, phases):
        cp._set_meter_values(
            event,
            [
                {
                    "sampled_value": [
                        {
                            "value": value,
                            "phase": phase,
                            "unit_of_measure": {"unit": "Wh", "multiplier": 3},
                        }
                        for phase, value in phases.items()
                    ]
                }
            ],
            1,
            1,
        )

    report("Started", {"L1": 30, "L2": 32, "L3": 38})
    assert cp._metrics[(1, Session.meter_start)].value == 100
    report("Updated", {"L2": 33})
    assert cp._metrics[(1, REGISTER)].value == 100
    report("Updated", {"L1": 31, "L2": 33, "L3": 39})
    assert cp._metrics[(1, Session.session_energy)].value == 3
    await hass.async_block_till_done()


@pytest.mark.parametrize("context", ["Transaction.Begin", "Sample.Periodic"])
@pytest.mark.parametrize("reverse", [True, False])
async def test_v201_phase_context_order(hass, context, reverse):
    """The first session baseline must not depend on sample order."""
    cp = _mk_cp201(hass)
    samples = [
        {
            "phase": phase,
            "context": kind,
            "value": value,
            "unit_of_measure": {"unit": "kWh"},
        }
        for kind, values in ((context, (30, 32, 38)), ("Sample.Clock", (30, 32, 37)))
        for phase, value in zip(("L1", "L2", "L3"), values, strict=True)
    ]
    if reverse:
        samples.reverse()
    cp._set_meter_values("Started", [{"sampled_value": samples}], 1, 1)
    assert cp._metrics[(1, Session.meter_start)].value == 100
    cp._set_meter_values("Updated", [{"sampled_value": [{"value": 103000}]}], 1, 1)
    assert cp._metrics[(1, Session.session_energy)].value == 3
    await hass.async_block_till_done()


async def test_v201_partial_register_discovery(hass):
    """A phase detail still identifies the measurand that was received."""
    cp = _mk_cp201(hass)
    cp._set_meter_values(
        "Started", [{"sampled_value": [{"phase": "L2", "value": 32000}]}], 1, 1
    )
    assert REGISTER in cp._received_measurands
    assert cp._metrics[(1, Session.meter_start)].value is None
    await hass.async_block_till_done()


@pytest.mark.parametrize("bad", ["", "NaN", "-1", "inf"])
async def test_invalid_phase_does_not_create_partial_total(hass, bad):
    """Invalid phase data cannot turn a partial sum into session energy."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    _report(cp, [_sample(101)])
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    _report(cp, [_sample(35, "L1"), _sample(35, "L2"), _sample(bad, "L3")], tx)
    assert cp._metrics[(1, REGISTER)].value == 101
    _report(cp, [_sample(102)], tx)
    assert cp._metrics[(1, Session.session_energy)].value == 2
    await hass.async_block_till_done()


@pytest.mark.parametrize("reverse", [False, True])
async def test_v201_begin_precedes_aligned_history(hass, reverse):
    """Transaction.Begin takes priority even when the clock sample arrives first."""
    cp = _mk_cp201(hass)
    groups = [
        {
            "sampled_value": [
                {"phase": p, "value": kwh * 1000, "context": ctx}
                for p in ("L1", "L2", "L3")
            ]
        }
        for ctx, kwh in (("Sample.Clock", 33), ("Transaction.Begin", 34))
    ]
    if reverse:
        groups.reverse()
    cp._set_meter_values("Started", groups, 1, 1)
    cp._set_meter_values("Updated", [{"sampled_value": [{"value": 105000}]}], 1, 1)
    assert cp._metrics[(1, Session.meter_start)].value == 102
    assert cp._metrics[(1, Session.session_energy)].value == 3
    await hass.async_block_till_done()


@pytest.mark.parametrize("reverse", [False, True])
async def test_prefer_outlet_phase_total(hass, reverse):
    """The outlet carries the vehicle energy regardless of sample order."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    samples = [
        _sample(value, phase, location=location)
        for location, value in (("Inlet", 36), ("Outlet", 35))
        for phase in ("L1", "L2", "L3")
    ]
    if reverse:
        samples.reverse()
    _report(cp, samples)
    assert cp._metrics[(1, REGISTER)].value == 105
    assert cp._metrics[(1, REGISTER)].extra_attr["L1"] == 35
    await hass.async_block_till_done()


async def test_v201_new_partial_session(hass):
    """Wait for a complete baseline when a new session opens with a detail."""
    cp = _mk_cp201(hass)
    cp._set_meter_values("Started", [{"sampled_value": [{"value": 102000}]}], 1, 1)
    cp._set_meter_values("Ended", [{"sampled_value": [{"value": 104000}]}], 1, 1)
    cp._set_meter_values(
        "Started", [{"sampled_value": [{"value": 34000, "phase": "L2"}]}], 1, 1
    )
    assert cp._metrics[(1, Session.meter_start)].value is None
    cp._set_meter_values("Updated", [{"sampled_value": [{"value": 111000}]}], 1, 1)
    assert cp._metrics[(1, Session.session_energy)].value == 0
    await hass.async_block_till_done()


async def test_v201_clock_total_above_start(hass):
    """Compare the aligned sum with the baseline, never each individual phase."""
    cp = _mk_cp201(hass)
    cp._set_meter_values(
        "Started",
        [
            {"sampled_value": [{"value": 102000, "context": "Transaction.Begin"}]},
            {
                "sampled_value": [
                    {"value": 35000, "phase": p, "context": "Sample.Clock"}
                    for p in ("L1", "L2", "L3")
                ]
            },
        ],
        1,
        1,
    )
    assert cp._metrics[(1, Session.session_energy)].value == 3
    await hass.async_block_till_done()


async def test_v201_first_periodic_baseline(hass):
    """Later periodic totals in one event represent energy already delivered."""
    cp = _mk_cp201(hass)
    cp._set_meter_values(
        "Started",
        [
            {
                "sampled_value": [
                    {"value": value, "phase": p} for p in ("L1", "L2", "L3")
                ]
            }
            for value in (34000, 35000)
        ],
        1,
        1,
    )
    assert cp._metrics[(1, Session.meter_start)].value == 102
    assert cp._metrics[(1, Session.session_energy)].value == 3
    await hass.async_block_till_done()


@pytest.mark.parametrize("case", ["aligned", "isolated", "inlet", "single"])
@pytest.mark.parametrize("reverse", [False, True])
async def test_v201_phase_evidence(hass, case, reverse):
    """Use a stable outlet baseline across different shapes of meter evidence."""
    cp = _mk_cp201(hass)

    def phases(value):
        return [{"phase": p, "value": value} for p in ("L1", "L2", "L3")]

    samples = phases(34000)
    groups = [{"sampled_value": samples}]
    if case == "aligned":
        groups.append({"sampled_value": [{"value": 99000, "context": "Sample.Clock"}]})
    elif case == "inlet":
        samples.append({"value": 108000, "location": "Inlet"})
    elif case == "single":
        samples[:] = [
            {"phase": "L1", "value": 102000, "context": "Transaction.Begin"},
            {"phase": "L1", "value": 105000},
        ]
    if reverse:
        groups.reverse()
        samples.reverse()
    cp._set_meter_values("Started", groups, 1, 1)
    if case == "isolated":
        cp._set_meter_values(
            "Updated", [{"sampled_value": [{"phase": "L1", "value": 35000}]}], 1, 1
        )
    if case != "single":
        cp._set_meter_values("Updated", [{"sampled_value": phases(35000)}], 1, 1)
    assert cp._metrics[(1, Session.meter_start)].value == 102
    assert cp._metrics[(1, Session.session_energy)].value == 3
    await hass.async_block_till_done()


async def test_empty_phases_cannot_promote_l1(hass):
    """Invalid phase values still indicate a multiphase meter."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    _report(cp, [_sample(101)])
    _report(cp, [_sample(35, "L1"), _sample("", "L2"), _sample("", "L3")])
    assert cp._metrics[(1, REGISTER)].value == 101
    _report(cp, [_sample(35, "L1")])
    assert cp._metrics[(1, REGISTER)].value == 101
    await hass.async_block_till_done()


@pytest.mark.parametrize("reverse", [True, False])
async def test_v201_full_event_phase_evidence(hass, reverse):
    """A later full group disambiguates the initial L1 sample."""
    cp = _mk_cp201(hass)
    groups = [
        {
            "sampled_value": [
                {"phase": "L1", "context": "Transaction.Begin", "value": 34000}
            ]
        },
        {"sampled_value": [{"phase": p, "value": 35000} for p in ("L1", "L2", "L3")]},
    ]
    if reverse:
        groups.reverse()
    cp._set_meter_values("Started", groups, 1, 1)
    assert cp._metrics[(1, Session.meter_start)].value == 105
    assert cp._metrics[(1, Session.session_energy)].value == 0
    await hass.async_block_till_done()


@pytest.mark.parametrize("second", [1, 3])
async def test_v201_clock_timestamp(hass, second):
    """Only clock samples predating the start are historical."""
    cp = _mk_cp201(hass)
    cp._set_meter_values(
        "Started",
        [
            {
                "timestamp": "2026-01-01T10:00:02Z",
                "sampled_value": [{"context": "Transaction.Begin", "value": 100000}],
            },
            {
                "timestamp": f"2026-01-01T10:00:0{second}Z",
                "sampled_value": [
                    {"phase": p, "context": "Sample.Clock", "value": 1000}
                    for p in ("L1", "L2", "L3")
                ],
            },
        ],
        1,
        1,
    )
    if second == 3:
        assert cp._metrics[(1, Session.session_energy)].value == 3
    cp._set_meter_values(
        "Updated",
        [{"sampled_value": [{"value": 104000 if second == 1 else 3000}]}],
        1,
        1,
    )
    assert cp._metrics[(1, Session.session_energy)].value == (4 if second == 1 else 3)
    await hass.async_block_till_done()


async def test_v201_session_mode_is_local(hass):
    """Direct session energy on one EVSE leaves its neighbor unchanged."""
    cp = _mk_cp201(hass)
    cp._evse_to_global = {(1, 1): 1, (2, 1): 2}
    for port in (1, 2):
        cp._set_meter_values(
            "Started", [{"sampled_value": [{"value": 100000 * port}]}], port, 1
        )
    cp._set_meter_values(
        "Updated",
        [{"sampled_value": [{"phase": p, "value": 1000} for p in ("L1", "L2", "L3")]}],
        1,
        1,
    )
    cp._set_meter_values("Updated", [{"sampled_value": [{"value": 202000}]}], 2, 1)
    assert cp._metrics[(1, Session.session_energy)].value == 3
    assert cp._metrics[(2, Session.session_energy)].value == 2
    await hass.async_block_till_done()


@pytest.mark.parametrize(
    "bad", [{"unit": "W"}, {"phase": "N"}, {"location": 42}, {"context": 42}]
)
async def test_invalid_phase_metadata_does_not_complete_a_total(hass, bad):
    """Reject malformed or incompatible phase metadata without losing valid legs."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    _report(cp, [_sample(101)])
    third = _sample(35, "L3")
    third.update(bad)
    _report(cp, [_sample(35, "L1"), _sample(35, "L2"), third])
    await hass.async_block_till_done()
    register = cp._metrics[(1, REGISTER)]
    assert register.value == 101
    assert register.extra_attr["L2"] == 35
    assert "L3" not in register.extra_attr


def _phases(value):
    return [{"phase": p, "value": value} for p in ("L1", "L2", "L3")]


@pytest.mark.parametrize("location", ["Outlet", "Inlet"])
async def test_invalid_total(hass, location):
    """A negative scalar cannot suppress a complete phase group."""
    cp = _mk_cp201(hass)
    cp._set_meter_values(
        "Started", [{"sampled_value": [{"value": 100000, "location": location}]}], 1, 1
    )
    phases = [{**item, "location": location} for item in _phases(35000)]
    cp._set_meter_values(
        "Updated",
        [{"sampled_value": [{"value": -1, "location": location}, *phases]}],
        1,
        1,
    )
    await hass.async_block_till_done()
    assert cp._metrics[(1, REGISTER)].value == 105
    assert cp._metrics[(1, Session.session_energy)].value == 5


async def test_inlet_l1(hass):
    """Keep the one-phase outlet baseline independent of an inlet scalar."""
    cp = _mk_cp201(hass)
    cp._set_meter_values(
        "Started",
        [
            {
                "sampled_value": [
                    {"value": 100000, "location": "Inlet"},
                    {"value": 105000, "phase": "L1"},
                ]
            }
        ],
        1,
        1,
    )
    cp._set_meter_values(
        "Updated", [{"sampled_value": [{"value": 106000, "phase": "L1"}]}], 1, 1
    )
    await hass.async_block_till_done()
    assert cp._metrics[(1, Session.session_energy)].value == 1


async def test_known_topology(hass):
    """A new session does not turn a multiphase meter into one phase."""
    cp = _mk_cp201(hass)
    cp._set_meter_values("Started", [{"sampled_value": _phases(35000)}], 1, 1)
    cp._set_meter_values(
        "Started", [{"sampled_value": [{"value": 36000, "phase": "L1"}]}], 1, 1
    )
    await hass.async_block_till_done()
    assert cp._metrics[(1, REGISTER)].value == 105
    assert cp._metrics[(1, Session.meter_start)].value is None


@pytest.mark.parametrize("boot", [False, True, "ended"])
async def test_mode_retirement(hass, boot):
    """A new baseline cannot inherit the previous direct reporting mode."""
    cp = _mk_cp201(hass)

    def event(kind, seq, tx, samples):
        cp.on_transaction_event(
            kind,
            f"2026-01-01T00:00:0{seq}Z",
            "MeterValuePeriodic",
            seq,
            {"transaction_id": tx},
            evse={"id": 1, "connector_id": 1},
            meter_value=[{"sampled_value": samples}],
        )

    event("Started", 1, "A", [{"value": 100000}])
    event("Updated", 2, "A", _phases(1000))
    assert cp._metrics[(1, Session.session_energy)].value == 3
    if boot == "ended":
        event("Ended", 3, "A", [])
    elif boot:
        cp.post_connect_success = True
        cp.on_boot_notification({"vendor_name": "test", "model": "test"}, "PowerUp")
    event("Updated", 4, "A" if boot is True else "B", [{"value": 120000}])
    await hass.async_block_till_done()
    assert cp._metrics[(1, REGISTER)].value == 120
    assert cp._metrics[(1, Session.session_energy)].value == 0


async def test_signed_phase_preserves_topology(hass):
    """Raw details still identify a multiphase outlet alongside opaque data."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    _report(cp, [_sample(101)])
    _report(
        cp,
        [_sample(34, "L1"), _sample(35, "L2"), _sample(35, "L3", format="SignedData")],
    )
    assert cp._metrics[(1, REGISTER)].extra_attr["L1"] == 34
    _report(cp, [_sample(36, "L1")])
    await hass.async_block_till_done()
    metric = cp._metrics[(1, REGISTER)]
    assert metric.value == 101
    assert metric.extra_attr["L2"] == 35
    assert "L3" not in metric.extra_attr


async def test_mixed_clock_keeps_topology(hass):
    """The first derived clock total establishes multiphase operation."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    _report(
        cp,
        [_sample(35, p, context="Sample.Clock") for p in ("L1", "L2", "L3")]
        + [_sample(36, "L1")],
        tx,
    )
    _report(cp, [_sample(37, "L1")], tx)
    await hass.async_block_till_done()
    assert cp._metrics[(1, REGISTER)].value == 105
    assert cp._metrics[(1, Session.session_energy)].value == 5


@pytest.mark.parametrize("phase", ["L2", "L1-L2"])
async def test_signed_phase_label_preserves_topology(hass, phase):
    """A signed phase label identifies the meter but does not supply a numeric value."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    _report(cp, [_sample(101)])
    _report(cp, [_sample(34, "L1"), _sample(35, phase, format="SignedData")])
    _report(cp, [_sample(36, "L1")])
    await hass.async_block_till_done()
    metric = cp._metrics[(1, REGISTER)]
    assert metric.value == 101
    assert phase not in metric.extra_attr


@pytest.mark.parametrize("fmt", ["Raw", "SignedData"])
async def test_foreign_phase(hass, fmt):
    """Late evidence from a different transaction cannot change mode."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    _report(cp, [_sample(101)], tx)
    _report(cp, [_sample(30, "L2", format=fmt)], tx + 1)
    cp.on_meter_values(
        1,
        [{"timestamp": "2026-12-19T17:04:58Z", "sampled_value": [_sample(102, "L1")]}],
        transaction_id=tx,
    )
    await hass.async_block_till_done()
    assert cp._metrics[(1, REGISTER)].value == 102


async def test_existing_baseline_uses_all_phases_in_update(hass):
    """Later phases in the same event prevent treating L1 as a total."""
    cp = _mk_cp201(hass)
    cp._set_meter_values("Started", [{"sampled_value": [{"value": 100000}]}], 1, 1)
    cp._set_meter_values(
        "Updated",
        [
            {"sampled_value": [{"phase": "L1", "value": 34000}]},
            {"sampled_value": _phases(35000)},
        ],
        1,
        1,
    )
    await hass.async_block_till_done()
    assert cp._metrics[(1, REGISTER)].value == 105
    assert cp._metrics[(1, Session.session_energy)].value == 5


def _timed(second, samples):
    return {"timestamp": f"2026-01-01T10:00:{second:02d}Z", "sampled_value": samples}


@pytest.mark.parametrize("second,expected", [(10, 1), (35, 101)])
async def test_v201_clock_across_events(hass, second, expected):
    """Only historical totals must be excluded from direct reporting."""
    cp = _mk_cp201(hass)
    cp._set_meter_values(
        "Started",
        [_timed(30, [{"value": 100000, "context": "Transaction.Begin"}])],
        1,
        1,
    )
    phases = [dict(s, context="Sample.Clock") for s in _phases(33000)]
    cp._set_meter_values("Updated", [_timed(second, phases)], 1, 1)
    cp._set_meter_values("Updated", [_timed(40, [{"value": 101000}])], 1, 1)
    await hass.async_block_till_done()
    assert cp._metrics[(1, Session.session_energy)].value == expected
    assert cp._metrics[(1, REGISTER)].value == (101 if second < 30 else None)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("live,other", [("Outlet", "Inlet"), ("Inlet", "Outlet")])
async def test_v201_meter_location_before_context(hass, reverse, live, other):
    """A Begin reading from another meter cannot anchor the live session."""
    cp = _mk_cp201(hass)
    samples = [
        {"context": "Transaction.Begin", "location": other, "value": 100000},
        {"phase": "L1", "location": live, "value": 105000},
    ]
    cp._set_meter_values(
        "Started", [_timed(30, samples[::-1] if reverse else samples)], 1, 1
    )
    cp._set_meter_values(
        "Updated",
        [_timed(40, [{"phase": "L1", "value": 106000, "location": live}])],
        1,
        1,
    )
    await hass.async_block_till_done()
    assert cp._metrics[(1, Session.meter_start)].value == 105
    assert cp._metrics[(1, Session.session_energy)].value == 1


async def test_v201_retained_topology_clock_detail(hass):
    """A lone clock leg on a known three-phase meter remains a detail."""
    cp = _mk_cp201(hass)
    cp._set_meter_values(
        "Started",
        [
            _timed(
                30,
                [
                    {"value": 100000, "context": "Transaction.Begin"},
                    {"phase": "L2", "value": 34000},
                ],
            ),
            _timed(10, [{"phase": "L1", "value": 33000, "context": "Sample.Clock"}]),
        ],
        1,
        1,
    )
    await hass.async_block_till_done()
    assert cp._metrics[(1, REGISTER)].extra_attr["L1"] == 33
    assert cp._metrics[(1, Session.meter_start)].value == 100


@pytest.mark.parametrize("bound", [True, False])
async def test_v16_early_or_unbound_phases(hass, bound):
    """Protect the register from session totals and stale clock groups."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    _report(cp, [_sample(100)])
    tx = cp.on_start_transaction(
        1, "A", 100000, timestamp="2026-01-01T10:00:30Z"
    ).transaction_id
    phases = [
        dict(s, context="Sample.Clock" if bound else "Sample.Periodic")
        for s in _phases(33000 if bound else 1000)
    ]
    if bound:
        phases.append({"phase": "L2", "value": "32000", "context": "Sample.Periodic"})
    cp.on_meter_values(
        1,
        [_timed(10 if bound else 35, phases)],
        **({"transaction_id": tx} if bound else {}),
    )
    if bound:
        cp.on_meter_values(1, [_timed(40, [_sample(105)])], transaction_id=tx)
        assert cp._metrics[(1, Session.session_energy)].value == 5
    else:
        assert cp._metrics[(1, REGISTER)].value == 100
        _report(cp, _phases(35000))
    await hass.async_block_till_done()
    assert cp._metrics[(1, REGISTER)].value == 105


@pytest.mark.parametrize("port", [0, 1])
async def test_v16_zero_start_unbound_phases(hass, port):
    """Preserve the known lifetime meter while still allowing a later total."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    _report(cp, [_sample(7959.117)])
    cp.on_start_transaction(1, "A", 0)
    _report(cp, _phases(1000), port=port)
    assert cp._metrics[(1, REGISTER)].value == 7959.117
    _report(cp, [_sample(7959.675, context="Sample.Clock")], port=port)
    assert cp._metrics[(1, REGISTER)].value == 7959.675
    await hass.async_block_till_done()


async def test_v201_session_meter_across_events(hass):
    """Another meter must not change the reporting mode of this session."""
    cp = _mk_cp201(hass)
    for event, place, value in [
        ("Started", "Inlet", 100000),
        ("Updated", "Outlet", 90000),
        ("Updated", "Outlet", 109000),
        ("Updated", "Inlet", 101000),
    ]:
        cp._set_meter_values(
            event, [{"sampled_value": [{"location": place, "value": value}]}], 1, 1
        )
        if place == "Outlet":
            assert cp._metrics[(1, REGISTER)].value == 100
    assert cp._metrics[(1, Session.session_energy)].value == 1
    assert cp._metrics[(1, REGISTER)].value == 101
    cp._set_meter_values("Started", [{"sampled_value": [{"value": 109000}]}], 1, 1)
    assert cp._metrics[(1, Session.meter_start)].value == 109
    await hass.async_block_till_done()


async def test_empty_scalar_with_valid_phases(hass):
    """A malformed scalar cannot suppress a complete phase total."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    _report(cp, [_sample(101)])
    _report(cp, [_sample("")] + _phases(35000))
    await hass.async_block_till_done()
    assert cp._metrics[(1, REGISTER)].value == 105


@pytest.mark.parametrize("case", ["aligned", "foreign", "mixed", "reverse"])
async def test_v201_location_and_clock_scope(hass, case):
    """Use only the selected meter's clock and phase evidence."""
    cp = _mk_cp201(hass)
    first = [
        {
            "value": 100000,
            "context": "Sample.Clock" if case == "aligned" else "Transaction.Begin",
        }
    ]
    if case in ("mixed", "reverse"):
        first = [{"value": 100000, "phase": "L1"}] + [
            dict(s, location="Inlet") for s in _phases(40000)
        ]
        if case == "reverse":
            first.reverse()
    cp._set_meter_values("Started", [_timed(30, first)], 1, 1)
    if case in ("aligned", "foreign"):
        clocks = [{"value": 99000, "context": "Sample.Clock"}]
        if case == "foreign":
            clocks.append(
                {"value": 120000, "context": "Sample.Clock", "location": "Inlet"}
            )
        cp._set_meter_values(
            "Updated", [_timed(30 if case == "foreign" else 10, clocks)], 1, 1
        )
    cp._set_meter_values("Updated", [_timed(40, [{"value": 101000}])], 1, 1)
    await hass.async_block_till_done()
    assert cp._metrics[(1, Session.meter_start)].value == 100
    assert cp._metrics[(1, Session.session_energy)].value == 1
    assert cp._metrics[(1, REGISTER)].value == 101


@pytest.mark.parametrize("bad", ["", "garbage", "NaN"])
async def test_bad_clock_after_established_register(hass, bad):
    """Invalid aligned samples cannot set the reporting mode to direct."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    for second, sample in enumerate(
        [_sample(101), _sample(bad, context="Sample.Clock"), _sample(102)], 1
    ):
        cp.on_meter_values(1, [_timed(second, [sample])], transaction_id=tx)
    await hass.async_block_till_done()
    assert cp._metrics[(1, REGISTER)].value == 102
    assert cp._metrics[(1, Session.session_energy)].value == 2


@pytest.mark.parametrize("position", [0, 1, 2])
async def test_bad_clock_in_recovery_batch(hass, position):
    """Only valid readings establish the baseline in a recovery batch."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    samples = [_sample(101), _sample(102)]
    samples.insert(position, _sample("garbage", context="Sample.Clock"))
    cp.on_meter_values(
        1, [_timed(i, [s]) for i, s in enumerate(samples, 1)], transaction_id=3
    )
    await hass.async_block_till_done()
    assert cp._metrics[(1, Session.meter_start)].value == 101
    assert cp._metrics[(1, REGISTER)].value == 102
    assert cp._metrics[(1, Session.session_energy)].value == 1


@pytest.mark.parametrize("start", [0, 120000])
@pytest.mark.parametrize("location", ["Outlet", None])
async def test_independent_meter_change(hass, start, location):
    """Only apply a lifetime floor at the meter that supplied it."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    _report(cp, [_sample(120, location="Inlet")])
    cp.on_start_transaction(1, "A", start)
    extra = {"location": location} if location else {}
    for value, expected in [(105, 105), (106, 106), (1, 106)]:
        _report(cp, [_sample(value, **extra)])
        assert cp._metrics[(1, REGISTER)].value == expected
    await hass.async_block_till_done()


async def test_boot_forgets_phase_layout(hass):
    """A charger can return with a single-phase meter after reboot."""
    cp = _mk_cp201(hass)
    cp.post_connect_success = True
    cp._set_meter_values("Started", [_timed(1, _phases(35000))], 1, 1)
    cp.on_boot_notification({"vendor_name": "test", "model": "test"}, "PowerUp")
    cp._set_meter_values(
        "Started", [_timed(2, [{"value": 100000, "phase": "L1"}])], 1, 1
    )
    await hass.async_block_till_done()
    assert cp._metrics[(1, Session.meter_start)].value == 100


async def test_late_clock_cannot_undo_periodic_total(hass):
    """A clock sample can postdate the start yet trail an applied register."""
    cp = _mk_cp201(hass)
    cp._set_meter_values(
        "Started",
        [_timed(1, [{"value": 100000, "context": "Transaction.Begin"}])],
        1,
        1,
    )
    cp._set_meter_values("Updated", [_timed(3, [{"value": 110000}])], 1, 1)
    cp._set_meter_values(
        "Updated", [_timed(2, [{"value": 105000, "context": "Sample.Clock"}])], 1, 1
    )
    await hass.async_block_till_done()
    assert cp._metrics[(1, REGISTER)].value == 110
    assert cp._metrics[(1, Session.session_energy)].value == 10


async def test_new_end_without_start_uses_own_meter(hass):
    """A completed Inlet transaction cannot hide a new Outlet total."""
    cp = _mk_cp201(hass)
    for seq, (kind, tx, location, value) in enumerate(
        [
            ("Started", "A", "Inlet", 100000),
            ("Ended", "A", "Inlet", 101000),
            ("Ended", "B", "Outlet", 120000),
        ]
    ):
        cp.on_transaction_event(
            kind,
            f"2026-01-01T00:00:0{seq}Z",
            "MeterValuePeriodic",
            seq,
            {"transaction_id": tx},
            evse={"id": 1, "connector_id": 1},
            meter_value=[{"sampled_value": [{"value": value, "location": location}]}],
        )
        assert cp._metrics[(1, REGISTER)].value == value / 1000
    await hass.async_block_till_done()


@pytest.mark.parametrize("start", [0, 120000])
async def test_unbound_meter_floors_survive_location_changes(hass, start):
    """An intervening Inlet report must not erase the Outlet floor."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    _report(cp, [_sample(120, location="Inlet")])
    cp.on_start_transaction(1, "A", start)
    for location, value, expected in [
        ("Outlet", 105, 105),
        ("Inlet", 121, 121),
        ("Outlet", 1, 121),
        ("Outlet", 106, 106),
    ]:
        _report(cp, [_sample(value, location=location)])
        assert cp._metrics[(1, REGISTER)].value == expected
    await hass.async_block_till_done()


@pytest.mark.parametrize("clock", [False, True])
async def test_start_floor_survives_interleaved_readings(hass, clock):
    """Neither an Inlet transaction nor a clock replay can lower the Outlet floor."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    _report(cp, [_sample(120)])
    tx = cp.on_start_transaction(1, "A", 120000).transaction_id
    if clock:
        _report(cp, [_sample(90, context="Sample.Clock")])
    else:
        _report(cp, [_sample(125, location="Inlet")], tx)
    metric = cp._metrics[(1, REGISTER)]
    previous = metric.value
    assert previous == (90 if clock else 125)
    _report(cp, [_sample(91 if clock else 1)])
    assert metric.value == previous
    assert metric.extra_attr["location"] == ("Outlet" if clock else "Inlet")
    assert metric.unit == "kWh"
    await hass.async_block_till_done()


async def test_rejected_outlet_cannot_publish_its_phases(hass):
    """An Inlet total must keep its own details when a low Outlet is rejected."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    _report(cp, [_sample(120)])
    tx = cp.on_start_transaction(1, "A", 120000).transaction_id
    _report(cp, [_sample(125, location="Inlet")], tx)
    metric = cp._metrics[(1, REGISTER)]
    previous = dict(metric.extra_attr)
    _report(cp, _phases(1000))
    assert metric.value == 125
    assert metric.extra_attr == previous
    _report(cp, _phases(42000))
    assert metric.value == 126
    assert metric.extra_attr["L1"] == 42
    await hass.async_block_till_done()


@pytest.mark.parametrize("complete", [False, True])
async def test_clock_phases_follow_selected_meter_after_mixed_start(hass, complete):
    """Only a selected cumulative Outlet total resolves a mixed start."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    mixed = [_sample(0.2), _sample(102, location="Inlet")]
    cp.on_meter_values(1, [_timed(1, mixed)], transaction_id=tx)
    samples = (
        _phases("35000")
        if complete
        else [_sample(102, location="Inlet"), _sample(103, "L1")]
    )
    clocks = [dict(s, context="Sample.Clock") for s in samples]
    clocks.append({"measurand": "Voltage", "unit": "V", "value": "230"})
    cp.on_meter_values(1, [_timed(2, clocks)], transaction_id=tx)
    assert cp._metrics[(1, "Voltage")].value == 230
    assert cp._metrics[(1, Session.session_energy)].value == (5 if complete else 0.2)
    assert cp._metrics[(1, REGISTER)].value == (105 if complete else None)
    cp.on_meter_values(1, [_timed(3, [_sample(106)])], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 6
    await hass.async_block_till_done()


@pytest.mark.parametrize("final_wh, expected", [("34000", 100.002), ("34001", 0)])
@pytest.mark.parametrize("boot", [False, True])
async def test_mixed_clock_phase_sum_at_meter_start(hass, final_wh, expected, boot):
    """Distinguish a one Wh difference from phase conversion roundoff."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "A", 100003).transaction_id
    mixed = [_sample(0.2), _sample(102, location="Inlet")]
    cp.on_meter_values(1, [_timed(1, mixed)], transaction_id=tx)
    clocks = [dict(s, context="Sample.Clock") for s in _phases("33001")]
    clocks[-1]["value"] = final_wh

    async def report():
        cp.on_meter_values(1, [_timed(2, clocks)], transaction_id=tx)

    if boot:
        cp.post_connect_success = True
        await _trigger(hass, cp, report)
    else:
        await report()
    assert cp._metrics[(1, Session.session_energy)].value == pytest.approx(expected)
    await hass.async_block_till_done()


@pytest.mark.parametrize("boot", [False, True])
@pytest.mark.parametrize("trigger", [False, True])
@pytest.mark.parametrize("context", ["Sample.Clock", "Sample.Periodic"])
async def test_mixed_clock_leg_is_not_promoted_after_filtering(
    hass, boot, trigger, context
):
    """Filtering Inlet must not turn a single phase into a full Outlet total."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    cp.post_connect_success = True
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    mixed = [_sample(0.2), _sample(102, location="Inlet")]
    cp.on_meter_values(1, [_timed(10, mixed)], transaction_id=tx)

    async def report():
        samples = [
            _sample(120, location="Inlet", context=context),
            _sample(103, "L1", context="Sample.Clock"),
        ]
        if trigger:
            samples.append(_sample(0.4, context="Trigger"))
        readings = [
            _timed(1 if boot else 11, [_sample(0.3)]),
            _timed(2 if boot else 12, samples),
        ]
        cp.on_meter_values(1, readings, transaction_id=tx)

    if boot:
        await _trigger(hass, cp, report)
    else:
        await report()
    assert cp._metrics[(1, Session.session_energy)].value == (0.4 if trigger else 0.3)
    assert cp._metrics[(1, REGISTER)].value is None
    cp.on_meter_values(1, [_timed(13, [_sample(105)])], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 5
    await hass.async_block_till_done()


@pytest.mark.parametrize("invalid", [False, True])
@pytest.mark.parametrize("inlet", [False, True])
async def test_mixed_partial_clock_details(hass, invalid, inlet):
    """Keep useful telemetry and partial phases without inventing a total."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    mixed = [_sample(0.2), _sample(102, location="Inlet")]
    cp.on_meter_values(1, [_timed(1, mixed)], transaction_id=tx)
    samples = [
        _sample(33, "L1", context=["invalid"] if invalid else "Sample.Clock"),
        _sample(34, "L2", context="Sample.Clock"),
        {"measurand": "Voltage", "unit": "V", "value": "230"},
    ]
    if inlet:
        samples.append(_sample(120, location="Inlet", context="Sample.Clock"))
    cp.on_meter_values(1, [_timed(2, samples)], transaction_id=tx)
    assert cp._metrics[(1, "Voltage")].value == 230
    assert cp._metrics[(1, Session.session_energy)].value == 0.2
    attrs = cp._metrics[(1, REGISTER)].extra_attr
    assert attrs["L2"] == 34
    assert attrs.get("L1") == (None if invalid else 33)
    await hass.async_block_till_done()


@pytest.mark.parametrize("reverse", [True, False])
async def test_unbound_inlet_fallback_after_outlet_rejection(hass, reverse):
    """Use a valid independent meter if the preferred phase sum is stale."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    _report(cp, _phases(40000))
    cp.on_start_transaction(1, "A", 120000)
    group = [*_phases(1000), _sample(125, location="Inlet")]
    _report(cp, list(reversed(group)) if reverse else group)
    meter = cp._metrics[(1, REGISTER)]
    assert (meter.value, meter.extra_attr["location"]) == (125, "Inlet")
    assert "L1" not in meter.extra_attr
    _report(cp, [*_phases(42000), _sample(140, location="Inlet")])
    assert (meter.value, meter.extra_attr["location"]) == (126, "Outlet")
    await hass.async_block_till_done()


@pytest.mark.parametrize(
    "held,reply", [(False, "Accepted"), (True, "Accepted"), (False, "Rejected")]
)
async def test_boot_retained_total_protects_lifetime(hass, held, reply):
    """Boot settlement must protect the total it leaves visible."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    cp.post_connect_success = True
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    cp.on_meter_values(1, [_timed(1, [_sample(101)])], transaction_id=tx)

    async def report():
        if held:
            cp.on_meter_values(
                1,
                [_timed(0, [_sample(0.98, context="Sample.Clock")])],
                transaction_id=tx,
            )
        cp.on_meter_values(1, [_timed(2, [_sample(102)])], transaction_id=tx)
        if held:
            assert cp._metrics[(1, REGISTER)].value == 101

    await _trigger(hass, cp, report, reply=reply)
    assert cp._metrics[(1, REGISTER)].value == 102
    _report(cp, [_sample(101.5)])
    assert cp._metrics[(1, REGISTER)].value == 102


async def test_spontaneous_boot_independent_meter(hass):
    """A fresh independent meter must not inherit the previous clock's floor."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    cp.post_connect_success = True
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    _report(cp, [_sample(105)], tx)
    cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
    _report(cp, [_sample(20)])
    assert cp._metrics[(1, REGISTER)].value == 105
    # A clock-aligned total can establish a lower post-boot reference.
    _report(cp, [_sample(20, context="Sample.Clock")])
    assert cp._metrics[(1, REGISTER)].value == 20
    _report(cp, [_sample(19)])
    assert cp._metrics[(1, REGISTER)].value == 20
    await hass.async_block_till_done()


async def test_superseding_transaction_uses_new_floor(hass, monkeypatch):
    """An older HA snapshot cannot bound the newly adopted meter."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    saved = {Session.transaction_id: 71, Session.meter_start: 100}
    monkeypatch.setattr(
        cp, "get_ha_metric", lambda metric, connector_id: saved.get(metric)
    )
    cp._persisted_tx[1] = (72, 1797699600.0)
    cp._persisted_meter_start[1] = (72, 15)
    _report(cp, [_sample(101)], 71)
    _report(cp, [_sample(16)], 72)
    assert cp._metrics[(1, Session.session_energy)].value == 1
    _report(cp, [_sample(17)])
    assert cp._metrics[(1, REGISTER)].value == 17
    await hass.async_block_till_done()


@pytest.mark.parametrize("boot", [False, True])
async def test_v201_offline_update_cannot_choose_reboot_meter(hass, boot):
    """The first live update after boot owns the resumed session's baseline."""
    cp = _mk_cp201(hass)

    def event(seq, location, value, offline=False):
        cp.on_transaction_event(
            "Started" if seq == 1 else "Updated",
            f"2026-01-01T10:00:0{seq}Z",
            "MeterValuePeriodic",
            seq,
            {"transaction_id": "A"},
            evse={"id": 1, "connector_id": 1},
            meter_value=[]
            if value is None
            else [_timed(seq, [{"value": value, "location": location}])],
            offline=offline,
        )

    if not boot:
        event(1, "Outlet", None)
        event(2, "Outlet", 100000, offline=True)
        event(3, "Outlet", 101000, offline=True)
        event(4, "Outlet", 102000)
        await hass.async_block_till_done()
        assert cp._metrics[(1, Session.session_energy)].value == 2
        return

    event(1, "Inlet", 100000)
    cp.post_connect_success = True
    cp.on_boot_notification({"vendor_name": "test", "model": "test"}, "PowerUp")
    event(2, "Inlet", 101000, offline=True)
    event(3, "Outlet", 120000)
    event(4, "Outlet", 121000)
    await hass.async_block_till_done()
    assert cp._metrics[(1, REGISTER)].value == 121
    assert cp._metrics[(1, Session.session_energy)].value == 1


async def test_v201_lower_clock_after_cumulative_progress(hass):
    """A later clock timestamp alone cannot establish a change of meter mode."""
    cp = _mk_cp201(hass)
    cp._set_meter_values(
        "Started",
        [_timed(1, [{"value": 100000, "context": "Transaction.Begin"}])],
        1,
        1,
    )
    cp._set_meter_values("Updated", [_timed(2, [{"value": 101000}])], 1, 1)
    phases = [dict(s, context="Sample.Clock") for s in _phases(1000)]
    cp._set_meter_values("Updated", [_timed(3, phases)], 1, 1)
    await hass.async_block_till_done()
    assert cp._metrics[(1, REGISTER)].value == 101
    assert cp._metrics[(1, Session.session_energy)].value == 1


async def test_boot_independent_supersedes_provisional_floor(hass):
    """An independent update before acceptance owns the settled floor."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    cp.post_connect_success = True
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    cp.on_meter_values(1, [_timed(1, [_sample(101)])], transaction_id=tx)

    async def report():
        cp.on_meter_values(1, [_timed(2, [_sample(102)])], transaction_id=tx)
        _report(cp, [_sample(101.5)])
        assert cp._metrics[(1, REGISTER)].value == 102
        _report(cp, [_sample(101.5, context="Sample.Clock")])

    await _trigger(hass, cp, report, reply="Accepted")
    _report(cp, [_sample(101.6)])
    assert cp._metrics[(1, REGISTER)].value == 101.6
    _report(cp, [_sample(101.4)])
    assert cp._metrics[(1, REGISTER)].value == 101.6


@pytest.mark.parametrize("field", ["context", "location"])
async def test_malformed_independent_meter_key(hass, field):
    """Malformed meter keys cannot mask a valid independent reading."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    _report(cp, [_sample(120)])
    cp.on_start_transaction(1, "A", 120000)
    _report(cp, [_sample(155, **{field: ["invalid"]}), _sample(121)])
    assert cp._metrics[(1, REGISTER)].value == 121
    await hass.async_block_till_done()


async def test_independent_phase_sum_without_v16_floor(hass):
    """The shared parser keeps independent phase totals on other protocols."""
    from custom_components.ocpp.chargepoint import MeasurandValue

    cp = _mk_cp201(hass)
    phases = [
        MeasurandValue(REGISTER, 35, phase, "kWh", "Sample.Periodic", "Outlet")
        for phase in ("L1", "L2", "L3")
    ]
    cp.process_measurands([phases], False, 1)
    assert cp._metrics[(1, REGISTER)].value == 105
    await hass.async_block_till_done()


async def test_unattributed_phase_sum_cannot_mask_clock_total(hass):
    """Reject session phases before ranking a clock total in the same bucket."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    _report(cp, [_sample(101)])
    cp.on_start_transaction(1, "A", 0)
    phases = [_sample(1, phase) for phase in ("L1", "L2", "L3")]
    register = cp._metrics[(1, REGISTER)]
    _report(cp, phases)
    assert register.value == 101
    assert "L1" not in register.extra_attr
    _report(cp, [*phases, _sample(102, context="Sample.Clock")])
    await hass.async_block_till_done()
    assert register.value == 102
    assert "L1" not in register.extra_attr


async def test_default_periodic_group_without_transaction(hass):
    """The OCPP defaults are periodic import energy in Wh."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    _report(cp, [{"phase": p, "value": "35000"} for p in ("L1", "L2", "L3")])
    await hass.async_block_till_done()
    assert cp._metrics[(1, REGISTER)].value == 105


async def test_first_direct_sum_keeps_meter_start_floor(hass):
    """A first direct sample does not invalidate the lifetime baseline."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    for value, owner in [(1, tx), (2, None)]:
        _report(cp, [_sample(value, p) for p in ("L1", "L2", "L3")], owner)
    await hass.async_block_till_done()
    assert cp._metrics[(1, Session.session_energy)].value == 3
    assert cp._metrics[(1, REGISTER)].value is None


async def test_sub_wh_progress_guards_clock_history(hass):
    """A rounded display of zero does not mean the register stood still."""
    cp = _mk_cp201(hass)
    cp._set_meter_values("Started", [_timed(1, [{"value": 100000}])], 1, 1)
    cp._set_meter_values("Updated", [_timed(2, [{"value": 100000.4}])], 1, 1)
    cp._set_meter_values(
        "Updated", [_timed(3, [{"value": 1000, "context": "Sample.Clock"}])], 1, 1
    )
    cp._set_meter_values("Updated", [_timed(4, [{"value": 101000}])], 1, 1)
    await hass.async_block_till_done()
    assert cp._metrics[(1, Session.session_energy)].value == 1


async def test_partial_outlet_does_not_describe_inlet(hass):
    """Keep attributes on the meter that supplied the published total."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    _report(cp, [_sample(125, location="Inlet")])
    _report(cp, [_sample(32, "L2")])
    await hass.async_block_till_done()
    assert "L2" not in cp._metrics[(1, REGISTER)].extra_attr


async def test_new_implicit_outlet_drops_inlet_details(hass):
    """The new scalar meter cannot inherit Inlet phases."""
    cp = _mk_cp201(hass)
    inlet = [dict(s, location="Inlet") for s in _phases(35000)]
    cp._set_meter_values("Started", [_timed(1, inlet)], 1, 1)
    cp._set_meter_values("Started", [_timed(2, [{"value": 120000}])], 1, 1)
    await hass.async_block_till_done()
    metric = cp._metrics[(1, REGISTER)]
    assert metric.value == 120
    assert metric.extra_attr.get("location", "Outlet") == "Outlet"
    assert "L1" not in metric.extra_attr


async def test_direct_mode_releases_cumulative_clock_floor(hass):
    """Clock reports after a mode switch carry session energy."""
    cp = _mk_cp201(hass)
    for second, value in enumerate([100000, 101000, 1500, 2000], 1):
        item = {"value": value}
        if second == 4:
            item["context"] = "Sample.Clock"
        cp._set_meter_values(
            "Started" if second == 1 else "Updated", [_timed(second, [item])], 1, 1
        )
    await hass.async_block_till_done()
    assert cp._metrics[(1, Session.session_energy)].value == 2


async def test_direct_outlet_keeps_inlet_phase_details(hass):
    """A session-only Outlet total cannot describe a lifetime Inlet register."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    _report(cp, [_sample(125, location="Inlet")])
    tx = cp.on_start_transaction(1, "A", 0).transaction_id
    _report(cp, [_sample(1, p) for p in ("L1", "L2", "L3")], tx)
    await hass.async_block_till_done()
    metric = cp._metrics[(1, REGISTER)]
    assert cp._metrics[(1, Session.session_energy)].value == 3
    assert metric.value == 125
    assert "L1" not in metric.extra_attr


async def test_direct_clock_behind_periodic_in_same_event(hass):
    """An earlier clock sample cannot undo the latest periodic update."""
    cp = _mk_cp201(hass)
    cp._set_meter_values("Started", [_timed(1, [{"value": 0}])], 1, 1)
    cp._set_meter_values(
        "Updated",
        [
            _timed(3, [{"value": 3000}]),
            _timed(2, [{"value": 2000, "context": "Sample.Clock"}]),
        ],
        1,
        1,
    )
    await hass.async_block_till_done()
    assert cp._metrics[(1, Session.session_energy)].value == 3


async def test_outlet_replaces_populated_inlet_phases(hass):
    """A selected outlet must replace all previously visible inlet phases."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    _report(cp, [_sample(40, p, location="Inlet") for p in ("L1", "L2", "L3")])
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    _report(
        cp, [_sample(110), _sample(35, "L1"), _sample(36, "L2"), _sample(39, "L3")], tx
    )
    await hass.async_block_till_done()
    metric = cp._metrics[(1, REGISTER)]
    assert metric.value == 110
    assert [metric.extra_attr[p] for p in ("L1", "L2", "L3")] == [35, 36, 39]
