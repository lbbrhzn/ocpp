"""Retries of incoming OCPP 1.6 stops must not affect other transactions."""

import json
from unittest.mock import Mock, patch

import pytest

from custom_components.ocpp.enums import HAChargerSession as Session

from .test_v16_transaction_identity import _meter_values, _mk_cp, _settle

STOPPED = "2026-12-18T07:15:00Z"


@pytest.mark.parametrize("other", ["running", "new", "both", "none"])
async def test_stop_retry(hass, monkeypatch, other):
    """Retry after the original connector was cleared, possibly reused."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    first = cp.on_start_transaction(1, "tag-a", 1000).transaction_id
    expected = {1: 0}
    if other in ("running", "both"):
        expected[2] = cp.on_start_transaction(2, "tag-b", 2000).transaction_id
    cp.on_stop_transaction(5000, STOPPED, first, reason="Local")
    assert cp._metrics[(1, Session.session_energy)].value == 4.0
    if other in ("new", "both"):
        expected[1] = cp.on_start_transaction(1, "tag-c", 6000).transaction_id
    await hass.async_block_till_done()
    assert cp._active_tx == expected
    end = Mock()
    save = Mock()
    monkeypatch.setattr(cp, "_report_transaction_end", end)
    monkeypatch.setattr(cp, "_schedule_tx_store_save", save)
    response = cp.on_stop_transaction(5000, STOPPED, first, reason="Local")
    await hass.async_block_till_done()
    assert response.id_tag_info["status"] == "Accepted"
    assert cp._active_tx == expected
    assert not cp._tx_indeterminate
    assert not cp._pending_stops
    end.assert_not_called()
    save.assert_not_called()
    for connector, tx in expected.items():
        assert cp._metrics[(connector, Session.transaction_id)].value == tx
        if tx:
            assert cp._metrics[(connector, Session.session_energy)].value == 0.0
            assert cp._metrics[(connector, "Stop.Reason")].value == ""


async def test_retry_while_stop_pending(hass):
    """A second copy must not turn one pending stop into two candidates."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    cp.on_start_transaction(1, "tag-a", 1000)
    second = cp.on_start_transaction(2, "tag-b", 2000).transaction_id
    for _ in range(2):
        response = cp.on_stop_transaction(5000, STOPPED, 9999, reason="Local")
        assert response.id_tag_info["status"] == "Accepted"
    assert len(cp._pending_stops) == 1
    cp.on_status_notification(1, "NoError", "Available")
    cp.on_status_notification(2, "NoError", "Charging")
    assert cp._metrics[(1, Session.session_energy)].value == 4.0
    assert cp._metrics[(1, "Stop.Reason")].value == "Local"
    cp.on_stop_transaction(5000, STOPPED, 9999, reason="Local")
    await hass.async_block_till_done()
    assert cp._active_tx == {1: 0, 2: second}
    assert not cp._tx_indeterminate
    assert not cp._pending_stops


@pytest.mark.parametrize("field", ["transaction", "timestamp", "meter"])
async def test_distinct_stop(hass, field):
    """A change to any mandatory field distinguishes a new stop."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    cp.on_stop_transaction(5000, STOPPED, 42)
    tx = 43 if field == "transaction" else 42
    cp._active_tx[2] = tx
    cp._metrics[(2, Session.transaction_id)].value = tx
    timestamp = "2026-12-18T08:15:00Z" if field == "timestamp" else STOPPED
    cp.on_stop_transaction(5100 if field == "meter" else 5000, timestamp, tx)
    await hass.async_block_till_done()
    assert cp._active_tx[2] == 0


async def test_retry_initially_idle(hass):
    """A retry received after a new start must not claim that session."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    cp.on_stop_transaction(5000, STOPPED, 42)
    tx = cp.on_start_transaction(1, "tag", 7000).transaction_id
    response = cp.on_stop_transaction(5000, STOPPED, 42)
    await hass.async_block_till_done()
    assert response.id_tag_info["status"] == "Accepted"
    assert cp._active_tx[1] == tx


async def test_pending_stop_outlives_recent_history(hass):
    """Retries must not add another candidate even after recent history fills."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    cp.on_start_transaction(1, "tag-a", 0)
    cp.on_start_transaction(2, "tag-b", 0)
    for tx in range(1, 66):
        cp.on_stop_transaction(5000, STOPPED, tx)
    assert len(cp._recent_stops) == 64
    assert len(cp._pending_stops) == 65
    before = tuple(cp._recent_stops)
    cp.on_stop_transaction(5000, STOPPED, 1)
    await hass.async_block_till_done()
    assert tuple(cp._recent_stops) == before
    assert len(cp._pending_stops) == 65


async def test_stop_retry_with_new_call_id(hass):
    """Reply to both CALLs using their own IDs, applying only the first stop."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    first = cp.on_start_transaction(1, "tag-a", 1000).transaction_id
    second = cp.on_start_transaction(2, "tag-b", 2000).transaction_id
    replies = []

    async def send(message):
        replies.append(json.loads(message))

    cp._connection.send = send
    payload = {"transactionId": first, "meterStop": 5000, "timestamp": STOPPED}
    for call_id in ("original", "retry"):
        await cp.route_message(json.dumps([2, call_id, "StopTransaction", payload]))
    await hass.async_block_till_done()
    assert replies == [
        [3, "original", {"idTagInfo": {"status": "Accepted"}}],
        [3, "retry", {"idTagInfo": {"status": "Accepted"}}],
    ]
    assert cp._active_tx == {1: 0, 2: second}


async def test_stop_retry_after_failed_processing(hass, monkeypatch):
    """An exception before processing cannot make a later retry disappear."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "tag-a", 0).transaction_id
    with monkeypatch.context() as patch:
        patch.setattr(cp, "_resolve_stop_connector", Mock(side_effect=RuntimeError))
        with pytest.raises(RuntimeError):
            cp.on_stop_transaction(5000, STOPPED, tx)
    cp.on_stop_transaction(5000, STOPPED, tx)
    await hass.async_block_till_done()
    assert cp._active_tx[1] == 0


async def test_retry_after_owner_cleared(hass, monkeypatch):
    """A failure after attribution must not allow the same stop to end B."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    first = cp.on_start_transaction(1, "tag-a", 1000).transaction_id
    second = cp.on_start_transaction(2, "tag-b", 2000).transaction_id
    with monkeypatch.context() as patch:
        patch.setattr(cp, "_schedule_tx_store_save", Mock(side_effect=RuntimeError))
        with pytest.raises(RuntimeError):
            cp.on_stop_transaction(5000, STOPPED, first)
    assert cp._metrics[(1, Session.session_energy)].value == 4.0
    third = cp.on_start_transaction(1, "tag-c", 6000).transaction_id
    response = cp.on_stop_transaction(5000, STOPPED, first)
    await hass.async_block_till_done()
    assert response.id_tag_info["status"] == "Accepted"
    assert cp._active_tx == {1: third, 2: second}
    assert cp.active_transaction_id == third
    assert not cp._tx_indeterminate
    assert not cp._pending_stops


async def test_oldest_recent_stop_at_capacity(hass):
    """Retain 64 distinct stops even if the latest stop is retried."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    for tx in range(1, 65):
        cp._active_tx[1] = tx
        cp._metrics[(1, Session.transaction_id)].value = tx
        cp.on_stop_transaction(5000, STOPPED, tx)
    cp.on_stop_transaction(5000, STOPPED, 64)
    current = cp.on_start_transaction(1, "tag", 7000).transaction_id
    cp.on_stop_transaction(5000, STOPPED, 1)
    await hass.async_block_till_done()
    assert cp._active_tx == {1: current}
    assert cp.active_transaction_id == current


async def test_retry_after_energy_failure(hass, monkeypatch):
    """Retry with the original owner if the final reading could not be applied."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    first = cp.on_start_transaction(1, "tag-a", 1000).transaction_id
    second = cp.on_start_transaction(2, "tag-b", 2000).transaction_id
    with monkeypatch.context() as patch:
        patch.setattr(cp, "_apply_stop_energy", Mock(side_effect=RuntimeError))
        with pytest.raises(RuntimeError):
            cp.on_stop_transaction(5000, STOPPED, first)
    assert cp._active_tx == {1: first, 2: second}
    response = cp.on_stop_transaction(5000, STOPPED, first)
    await hass.async_block_till_done()
    assert response.id_tag_info["status"] == "Accepted"
    assert cp._metrics[(1, Session.session_energy)].value == 4.0
    assert cp._active_tx == {1: 0, 2: second}


async def test_quiet_connector_outlives_busy_neighbour(hass):
    """Traffic on another connector cannot evict this connector's last stop."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    first = cp.on_start_transaction(1, "tag-a", 1000).transaction_id
    cp.on_stop_transaction(5000, STOPPED, first)
    for tx in range(1, 65):
        cp._active_tx[2] = tx
        cp._metrics[(2, Session.transaction_id)].value = tx
        cp.on_stop_transaction(6000, STOPPED, tx)
    current = cp.on_start_transaction(2, "tag-b", 7000).transaction_id
    cp.on_stop_transaction(5000, STOPPED, first)
    await hass.async_block_till_done()
    assert cp._active_tx == {1: 0, 2: current}


async def test_invalid_meter_value_with_validation_disabled(hass):
    """A malformed meter reading must not break the existing stop response."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    first = cp.on_start_transaction(1, "tag-a", 1000).transaction_id
    second = cp.on_start_transaction(2, "tag-b", 2000).transaction_id
    for _ in range(2):
        response = cp.on_stop_transaction([], STOPPED, first)
        assert response.id_tag_info["status"] == "Accepted"
    await hass.async_block_till_done()
    assert cp._active_tx == {1: 0, 2: second}


@pytest.mark.parametrize("tx", [4242, 2147483646, 2147483647])
async def test_exact_owner_becomes_known(hass, tx):
    """A retry can finish an adopted session without fallback."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    stop = (5000, "2026-12-18T07:15:00Z", tx)
    assert cp.on_stop_transaction(*stop).id_tag_info["status"] == "Accepted"
    message = _meter_values(tx)
    message["meter_value"][0]["timestamp"] = "2026-12-18T07:14:00Z"
    cp.on_meter_values(**message)
    assert cp._active_tx[1] == tx
    assert cp.on_stop_transaction(*stop).id_tag_info["status"] == "Accepted"
    await hass.async_block_till_done()
    assert not cp._active_tx.get(1)


async def test_bounded_pending(hass, monkeypatch):
    """Dropping a stop must not turn an ambiguous reading into a unique one."""
    monkeypatch.setattr("custom_components.ocpp.ocppv16._MAX_PENDING_STOPS", 1)
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    cp.on_start_transaction(1, "a", 0)
    cp.on_start_transaction(2, "b", 0)
    cp.on_stop_transaction(5000, STOPPED, 42)
    cp.on_stop_transaction(6000, "x" * 10000, 43)
    assert len(cp._pending_stops) == 1
    assert all(len(k) == 32 for k in cp._recent_stops)
    cp.on_status_notification(1, "NoError", "Available")
    cp.on_status_notification(2, "NoError", "Charging")
    await hass.async_block_till_done()
    assert cp._metrics[(1, Session.session_energy)].value != 5
    assert not cp._discarded_candidates


async def test_unowned_retry_reused_local_id(hass):
    """A later local start is not the previously unknown session."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    cp.on_stop_transaction(5000, STOPPED, 4242)
    cp._last_tx_id = 4241
    with patch("custom_components.ocpp.ocppv16.time.time", return_value=4242):
        assert cp.on_start_transaction(1, "a", 0).transaction_id == 4242
    _adopt(cp)
    cp.on_stop_transaction(5000, STOPPED, 4242)
    await hass.async_block_till_done()
    assert cp._active_tx[1] == 4242


async def test_fallback_seals_adopted_id(hass):
    """A fallback end also closes retries for the actual owner."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    cp.on_stop_transaction(5000, STOPPED, 4242)
    _adopt(cp)
    assert cp._active_tx[1] == 4242
    cp.on_stop_transaction(7000, STOPPED, 9999)
    assert not cp._active_tx[1]
    cp._active_tx[1] = 4242
    cp._metrics[(1, Session.transaction_id)].value = 4242
    _adopt(cp)
    cp.on_stop_transaction(5000, STOPPED, 4242)
    await hass.async_block_till_done()
    assert cp._active_tx[1] == 4242


async def test_malformed_adopted_end(hass):
    """An unusable reading must preserve the previous energy on retry."""
    from custom_components.ocpp.enums import HAChargerStatuses

    cp = _mk_cp(hass)
    await _settle(hass, cp)
    cp.on_stop_transaction([], STOPPED, 4242)
    _adopt(cp)
    cp._metrics[(1, Session.meter_start)].value = 1
    cp._metrics[(1, Session.session_energy)].value = 3
    cp.on_stop_transaction([], STOPPED, 4242, reason="x" * 10000)
    await hass.async_block_till_done()
    assert not cp._active_tx[1]
    assert cp._metrics[(1, Session.session_energy)].value == 3
    assert cp._metrics[(1, HAChargerStatuses.stop_reason)].value is None


def _adopt(cp, stamp="2026-12-18T07:14:00Z"):
    message = _meter_values(4242)
    message["meter_value"][0]["timestamp"] = stamp
    cp.on_meter_values(**message)
    assert cp._active_tx[1] == 4242


@pytest.mark.parametrize(
    "stamp", ["2026-12-18T08:00:00Z", "invalid", "2026-12-18T07:14:00"]
)
async def test_unknown_or_later_reading_blocks_retry(hass, stamp):
    """ID equality alone cannot establish that the retry belongs to this session."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    cp.on_stop_transaction(5000, STOPPED, 4242)
    _adopt(cp, stamp)
    assert (
        cp.on_stop_transaction(5000, STOPPED, 4242).id_tag_info["status"] == "Accepted"
    )
    await hass.async_block_till_done()
    assert cp._active_tx[1] == 4242


async def test_completion_refreshes_retention(hass):
    """A delayed completion gets the same retry protection as a direct end."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    cp.on_stop_transaction(5000, STOPPED, 4242)
    for tx in range(1, 64):
        cp.on_stop_transaction(5000, STOPPED, tx)
    _adopt(cp)
    cp.on_stop_transaction(5000, STOPPED, 4242)
    assert not cp._active_tx[1]
    second = cp.on_start_transaction(1, "b", 6000).transaction_id
    cp.on_stop_transaction(7000, STOPPED, second)
    current = cp.on_start_transaction(1, "c", 8000).transaction_id
    cp.on_stop_transaction(5000, STOPPED, 4242)
    await hass.async_block_till_done()
    assert cp._active_tx[1] == current


@pytest.mark.parametrize("traffic", [63, 64, 65])
async def test_pending_completion_refreshes_retention(hass, traffic):
    """Late attribution on one connector survives turnover on both."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    cp.on_start_transaction(1, "a", 0)
    cp.on_start_transaction(2, "b", 0)
    cp.on_stop_transaction(5000, STOPPED, 4242)
    cp.on_status_notification(2, "NoError", "Charging")
    for tx in range(1, traffic + 1):
        cp._active_tx[2] = tx
        cp._metrics[(2, Session.transaction_id)].value = tx
        cp.on_stop_transaction(6000, STOPPED, tx)
    cp.on_status_notification(1, "NoError", "Available")
    assert cp._metrics[(1, Session.session_energy)].value == 5
    second = cp.on_start_transaction(1, "b", 6000).transaction_id
    cp.on_stop_transaction(7000, STOPPED, second)
    current = cp.on_start_transaction(1, "c", 8000).transaction_id
    for tx in range(100, 162):
        cp._active_tx[2] = tx
        cp._metrics[(2, Session.transaction_id)].value = tx
        cp.on_stop_transaction(9000, STOPPED, tx)
    assert len(cp._recent_stops) == 64
    with patch.object(cp, "_report_transaction_end") as end:
        assert (
            cp.on_stop_transaction(5000, STOPPED, 4242).id_tag_info["status"]
            == "Accepted"
        )
        end.assert_not_called()
    await hass.async_block_till_done()
    assert cp._active_tx[1] == current


@pytest.mark.parametrize("conflict", [True, False])
async def test_invalid_retry_evidence(hass, conflict):
    """Neither an invalid stop timestamp nor conflicting IDs prove ownership."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    timestamp = STOPPED if conflict else "invalid"
    cp.on_stop_transaction(5000, timestamp, 4242)
    _adopt(cp)
    if conflict:
        cp._metrics[(1, Session.transaction_id)].value = 4243
    with patch.object(cp, "_report_transaction_end") as end:
        response = cp.on_stop_transaction(5000, timestamp, 4242)
        assert response.id_tag_info["status"] == "Accepted"
        end.assert_not_called()
    await hass.async_block_till_done()
    assert cp._active_tx[1] == 4242
    assert cp._metrics[(1, Session.transaction_id)].value == (
        4243 if conflict else 4242
    )


async def test_unrelated_meter_cannot_authorize_stop(hass):
    """Keep a different adopted session running when the original stop repeats."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    cp.on_stop_transaction(5000, STOPPED, 4242)
    cp.on_meter_values(**_meter_values(43))
    assert cp._active_tx[1] == 43
    with patch.object(cp, "_report_transaction_end") as end:
        response = cp.on_stop_transaction(5000, STOPPED, 4242)
        assert response.id_tag_info["status"] == "Accepted"
        end.assert_not_called()
    await hass.async_block_till_done()
    assert cp._active_tx[1] == 43
