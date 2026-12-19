"""Check OCPP 1.6 stop ownership and retention through the protocol router."""

import json
from unittest.mock import patch

import pytest

from custom_components.ocpp.enums import HAChargerSession as Session
from .test_v16_transaction_identity import _mk_cp, _settle

STOP = "2026-12-18T07:15:00Z"
READING = "2026-12-18T07:14:00Z"


async def _station(hass, size, bypass):
    cp = _mk_cp(hass, connectors=size)
    await _settle(hass, cp)
    for route in cp.route_map.values():
        route["_skip_schema_validation"] = bypass
    replies = []

    async def send(message):
        replies.append(json.loads(message))

    async def call(action, payload):
        uid = str(len(replies))
        await cp.route_message(json.dumps([2, uid, action, payload]))
        reply = replies[-1]
        assert reply[:2] == [3, uid], reply
        if action == "StopTransaction":
            assert reply[2]["idTagInfo"]["status"] == "Accepted"

    cp._connection.send = send
    return cp, call


async def _sample(call, port, tx, stamp=READING):
    await call(
        "MeterValues",
        {
            "connectorId": port,
            "transactionId": tx,
            "meterValue": [
                {"timestamp": stamp, "sampledValue": [{"value": "1000", "unit": "Wh"}]}
            ],
        },
    )


async def _stop(call, tx, stamp=STOP):
    await call(
        "StopTransaction",
        {
            "transactionId": tx,
            "timestamp": stamp,
            "meterStop": 5000,
            "reason": "Local",
        },
    )


@pytest.mark.parametrize("peers", [0, 2])
@pytest.mark.parametrize("bypass", [False, True])
async def test_late_exact_owner(hass, peers, bypass):
    """Late adoption must not leave the identified owner active."""
    cp, call = await _station(hass, 3, bypass)
    live = {
        i: cp.on_start_transaction(i, "tag", 0).transaction_id
        for i in range(1, peers + 1)
    }
    await _stop(call, 4242)
    assert cp._tx_indeterminate == set(live)
    cp._metrics[(3, Session.meter_start)].value = 1.0
    await _sample(call, 3, 4242)
    assert cp._active_tx[3] == cp._metric_transaction(3) == 4242
    with patch.object(
        cp, "_report_transaction_end", wraps=cp._report_transaction_end
    ) as ended:
        await _stop(call, 4242)
        retry = cp._active_tx[3]
        await call(
            "StatusNotification",
            {"connectorId": 3, "errorCode": "NoError", "status": "Available"},
        )
        await hass.async_block_till_done()
        assert {k: cp._active_tx[k] for k in live} == live
        result = (
            retry,
            cp._active_tx[3],
            cp._metrics[(3, Session.session_energy)].value,
            ended.call_count,
        )
        assert not cp._pending_stops
        assert not cp._tx_indeterminate
        assert result == (0, 0, 4.0, 1)


@pytest.mark.parametrize("bypass", [False, True])
@pytest.mark.parametrize("field", ["standard", "reading", "stop", "offset", "newer"])
async def test_time_qualified_retry(hass, bypass, field):
    """Only newer evidence should prevent a retry for an adopted owner here."""
    cp, call = await _station(hass, 1, bypass)
    stop = STOP[:-1] + "z" if field == "stop" else STOP
    stamp = {
        "reading": READING[:-1] + "z",
        "offset": READING[:-1] + "+00:00",
        "newer": "2026-12-18T07:16:00Z",
    }.get(field, READING)
    await _stop(call, 4242, stop)
    await _sample(call, 1, 4242, stamp)
    assert cp._active_tx[1] == cp._metric_transaction(1) == 4242
    await _stop(call, 4242, stop)
    retry = cp._active_tx[1]
    await call(
        "StatusNotification",
        {"connectorId": 1, "errorCode": "NoError", "status": "Available"},
    )
    await hass.async_block_till_done()
    expected = 4242 if field == "newer" else 0
    assert (retry, cp._active_tx[1]) == (expected, expected)


@pytest.mark.parametrize("bypass", [False, True])
async def test_last_stop_history_scope(hass, bypass):
    """The per-connector retry history should not grow with nonexistent ports."""
    cp, call = await _station(hass, 2, bypass)
    for port in range(11, 77):
        tx = 4000 + port
        await _sample(call, port, tx)
        if cp._active_tx.get(port) == tx:
            await _stop(call, tx)
            assert not cp._active_tx.get(port)
    await hass.async_block_till_done()

    assert not cp._last_stop_by_connector
    assert len(cp._recent_stops) == 64


async def test_late_owner_stop_never_claimed_by_peer(hass):
    """The stop assigned to connector 3 cannot also supply connector 1's energy."""
    cp, call = await _station(hass, 3, False)
    cp.on_start_transaction(1, "tag", 0)
    second = cp.on_start_transaction(2, "tag", 0).transaction_id
    original = cp._metrics[(1, Session.session_energy)].value
    await _stop(call, 4242)
    cp._metrics[(3, Session.meter_start)].value = 1.0
    await _sample(call, 3, 4242)
    await _stop(call, 4242)
    await call(
        "StatusNotification",
        {"connectorId": 2, "errorCode": "NoError", "status": "Charging"},
    )
    await call(
        "StatusNotification",
        {"connectorId": 1, "errorCode": "NoError", "status": "Available"},
    )
    await hass.async_block_till_done()
    assert cp._active_tx[2] == second
    readings = tuple(cp._metrics[(i, Session.session_energy)].value for i in [1, 3])
    assert readings[0] == original
    assert readings[1] == 4.0


async def test_independent_pending_stops(hass):
    """Only release peers once neither pending stop can belong to them."""
    cp, call = await _station(hass, 4, False)
    for port in (1, 2):
        cp.on_start_transaction(port, "tag", 0)
    await _stop(call, 4242)
    await _stop(call, 4243)
    await _sample(call, 3, 4242)
    await _stop(call, 4242)
    assert cp._tx_indeterminate == {1, 2}
    assert len(cp._pending_stops) == 1
    await _sample(call, 4, 4243)
    assert not cp._tx_indeterminate
    await _stop(call, 4243)
    assert not cp._pending_stops
    assert cp._active_tx[3] == cp._active_tx[4] == 0


async def test_pending_stop_cannot_end_new_local_session(hass):
    """Locally allocating an unknown ID closes the retry window."""
    cp, call = await _station(hass, 3, False)
    for port in (1, 2):
        cp.on_start_transaction(port, "tag", 0)
    tx = cp._last_tx_id + 1000
    await _stop(call, tx)
    cp._last_tx_id = tx - 1
    assert cp.on_start_transaction(3, "tag", 0).transaction_id == tx
    await _sample(call, 3, tx)
    await _stop(call, tx)
    assert cp._active_tx[3] == tx


async def test_invalid_port_cannot_supply_retry_evidence(hass):
    """An unconfigured port gets no dedicated retry state."""
    cp, call = await _station(hass, 2, False)
    await _stop(call, 4242)
    await _sample(call, 3, 4242)
    assert not cp._retry_evidence


@pytest.mark.parametrize(
    "stamp",
    [
        "2026-12-18T07:16:00Z",
        "bad",
        "2026-12-18X07:14:00Z",
        "2026-02-31T07:14:00Z",
        None,
        "2026-12-18T07:14:00",
    ],
)
async def test_unqualified_evidence_preserves_holds(hass, stamp):
    """A later or undated sample cannot release either original candidate."""
    cp, call = await _station(hass, 3, True)
    for port in (1, 2):
        cp.on_start_transaction(port, "tag", 0)
    await _stop(call, 4242)
    await _sample(call, 3, 4242, stamp)
    await _stop(call, 4242)
    assert cp._tx_indeterminate == {1, 2}
    assert cp._active_tx[3] == 4242


async def test_adoption_preserves_receipt_order(hass):
    """Resolving old candidates must not evict the most recent receipt."""
    cp, call = await _station(hass, 4, False)
    for port in (1, 2):
        cp.on_start_transaction(port, "tag", 0)
    for reading in range(64):
        cp.on_stop_transaction(reading, STOP, 4242)
    await _stop(call, 4243)
    await _sample(call, 3, 4243)
    await _sample(call, 3, 4243, "2026-12-18T07:16:00Z")
    await _sample(call, 4, 4242)
    await _stop(call, 4243)
    assert cp._active_tx[3] == 4243
    await call(
        "StopTransaction", {"transactionId": 4242, "timestamp": STOP, "meterStop": 0}
    )
    assert cp._active_tx[4] == 0
    # The later reading on 3 refuted ownership of 4243. Settling 4242
    # cannot release its peers until they confirm their own sessions.
    assert cp._tx_indeterminate == {1, 2}
    for port in (1, 2):
        cp.on_status_notification(port, "NoError", "Charging")
    assert not cp._tx_indeterminate


@pytest.mark.parametrize(
    "fraction,expected", [("1234569", 4242), ("1234560", 0), ("1234561001", 4242)]
)
async def test_submicrosecond_order(hass, fraction, expected):
    """Do not truncate a later reading to the stop time."""
    cp, call = await _station(hass, 1, True)
    stop = STOP[:-1] + ".1234561z"
    await _stop(call, 4242, stop)
    await _sample(call, 1, 4242, STOP[:-1] + "." + fraction + "Z")
    await _stop(call, 4242, stop)
    assert cp._active_tx[1] == expected


async def test_discarded_stop_still_requires_status(hass):
    """Adopting one ID cannot resolve an unrelated discarded stop."""
    cp, call = await _station(hass, 4, False)
    for port in (1, 2):
        cp.on_start_transaction(port, "tag", 0)
    await _stop(call, 4242)
    third = cp.on_start_transaction(3, "tag", 0).transaction_id
    await _stop(call, 4243)
    await _stop(call, third)
    await _sample(call, 4, 4242)
    await _stop(call, 4242)
    assert cp._tx_indeterminate == {1, 2}
    cp.on_status_notification(1, "NoError", "Charging")
    assert cp._tx_indeterminate == {2}


async def test_rejected_meter_report_cannot_prove_ownership(hass):
    """A failed meter handler must not authorize a retry."""
    cp, call = await _station(hass, 3, True)
    for port in (1, 2):
        cp.on_start_transaction(port, "tag", 0)
    await _stop(call, 4242)
    with (
        patch.object(cp, "process_measurands", side_effect=ValueError("rejected")),
        pytest.raises(ValueError, match="rejected"),
    ):
        cp.on_meter_values(
            connector_id=3,
            transaction_id=4242,
            meter_value=[{"timestamp": READING, "sampled_value": [{"value": "1000"}]}],
        )
    await _stop(call, 4242)
    assert cp._tx_indeterminate == {1, 2}
    assert cp._active_tx[3] == 4242


async def test_invalid_stop_time_preserves_holds(hass):
    """A valid reading cannot compensate for a non-RFC 3339 stop time."""
    cp, call = await _station(hass, 3, True)
    for port in (1, 2):
        cp.on_start_transaction(port, "tag", 0)
    stamp = STOP.replace("T", "X")
    await _stop(call, 4242, stamp)
    await _sample(call, 3, 4242)
    await _stop(call, 4242, stamp)
    assert cp._tx_indeterminate == {1, 2}
    assert cp._active_tx[3] == 4242
