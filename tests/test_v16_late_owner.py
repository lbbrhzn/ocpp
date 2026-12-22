"""Late stop ownership, changing evidence and replay protection."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.ocpp.enums import HAChargerSession as Session
from custom_components.ocpp.enums import HAChargerStatuses as Status

from .test_v16_transaction_identity import _meter_values, _mk_cp, _settle

STOP = "2026-12-18T07:15:00Z"


async def pending(hass):
    """Hold two live sessions for a stop with an unknown id."""
    cp = _mk_cp(hass, connectors=4)
    await _settle(hass, cp)
    cp.on_start_transaction(1, "A", 1000)
    cp.on_start_transaction(2, "B", 1000)
    cp.on_stop_transaction(5000, STOP, 4242, reason="Local")
    assert set(cp._tx_indeterminate) == {1, 2}
    return cp


def sample(cp, port, minute=14, closing=False):
    """Adopt the unknown id or update its timestamp."""
    data = _meter_values(
        4242,
        context="Transaction.End" if closing else "Sample.Periodic",
        value="9000" if closing else "1000",
    )
    data["connector_id"] = port
    data["meter_value"][0]["timestamp"] = f"2026-12-18T07:{minute}:00Z"
    cp.on_meter_values(**data)


@pytest.mark.parametrize("closing", [False, True])
async def test_newer_sample(hass, closing):
    """A newer closing reading must be just as decisive as a periodic one."""
    cp = await pending(hass)
    sample(cp, 3)
    cp._metrics[(3, Session.meter_start)].value = 1
    sample(cp, 3, 16, closing)
    energy = cp._metrics[(3, Session.session_energy)].value
    if closing:
        assert energy == 8
    cp.on_stop_transaction(5000, STOP, 4242)
    await hass.async_block_till_done()
    assert cp._metrics[(3, Session.session_energy)].value == energy
    if closing:
        assert cp._active_tx[3] == cp._metric_transaction(3) == 0
        assert cp._stop_owner(4242, allow_legacy=False) is None
    else:
        assert cp._active_tx[3] == 4242
        assert cp._stop_owner(4242, allow_legacy=False) == 3
    assert cp._tx_indeterminate == {1, 2}


@pytest.mark.parametrize("count", [0, 64])
async def test_delayed_settlement(hass, count):
    """Sealing the late owner must renew the original receipt."""
    cp = await pending(hass)
    sample(cp, 3)
    assert not cp._tx_indeterminate
    first = cp._active_tx[1]
    cp.on_status_notification(1, "NoError", "Available")
    assert cp._active_tx[1] == first
    cp.on_stop_transaction(6000, STOP, first)
    for i in range(count):
        tx = cp.on_start_transaction(4, "D", 0).transaction_id
        cp.on_stop_transaction(7000 + i, STOP, tx)
    cp.on_stop_transaction(9000, "2026-12-18T07:17:00Z", 4242)
    peer = cp._active_tx[2]
    assert peer and not cp._active_tx[3]
    cp.on_stop_transaction(5000, STOP, 4242)
    await hass.async_block_till_done()
    assert cp._active_tx[2] == peer


@pytest.mark.parametrize("adopt", [False, True])
async def test_ambiguous_idle_claim(hass, adopt):
    """Removing one ambiguous candidate cannot prove ownership of the other."""
    cp = await pending(hass)
    cp.on_stop_transaction(9000, STOP, 4343, reason="Local")
    cp.on_status_notification(1, "NoError", "Available")
    if adopt:
        sample(cp, 3)
    cp.on_status_notification(2, "NoError", "Available")
    await hass.async_block_till_done()
    assert not cp._active_tx[2]
    assert cp._metrics[(2, Session.session_energy)].value == 0
    assert cp._metrics[(2, "Stop.Reason")].value is None


@pytest.mark.parametrize("repeat", [False, True])
async def test_unique_owner_after_conflict(hass, repeat):
    """Retry must use current ownership even without a new sample."""
    cp = await pending(hass)
    sample(cp, 4, 16)
    sample(cp, 3)
    assert cp._active_tx[3] == cp._active_tx[4] == 4242
    cp.on_start_transaction(4, "new", 0)
    assert cp._active_tx[4] != 4242
    if repeat:
        sample(cp, 3)
    cp.on_stop_transaction(5000, STOP, 4242)
    await hass.async_block_till_done()
    assert not cp._active_tx[3]
    assert not cp._tx_indeterminate
    assert not cp._pending_stops


@pytest.mark.parametrize("minute", [13, 16])
async def test_refuted_owner(hass, minute):
    """Only a later timestamp can invalidate the provisional owner."""
    cp = await pending(hass)
    sample(cp, 3)
    assert not cp._tx_indeterminate
    sample(cp, 3, minute)
    cp.on_status_notification(2, "NoError", "Available")
    await hass.async_block_till_done()
    if minute > 15:
        assert not cp._active_tx[2]
        assert 2 not in cp._tx_indeterminate
    else:
        assert cp._active_tx[2] and 2 not in cp._tx_indeterminate


@pytest.mark.parametrize("replace", [False, True])
async def test_release_survives_peer_confirmation(hass, replace):
    """Refuting an owner cannot revive a settled or superseded candidate."""
    cp = await pending(hass)
    sample(cp, 3)
    if replace:
        cp.on_start_transaction(1, "new", 0)
    else:
        cp.on_status_notification(1, "NoError", "Charging")
    expected = cp._active_tx[1]
    sample(cp, 3, 16)
    assert cp._tx_indeterminate == {2}
    cp.on_status_notification(1, "NoError", "Available")
    await hass.async_block_till_done()
    assert cp._active_tx[1] == expected

    cp.on_status_notification(2, "NoError", "Available")
    await hass.async_block_till_done()
    assert not cp._active_tx[2]
    assert cp._metrics[(2, Session.session_energy)].value == 0
    assert cp._metrics[(2, "Stop.Reason")].value is None


async def test_sealing_many_keys_preserves_new_receipts(hass):
    """Late resolution of old stops must not evict newer completions."""
    cp = await pending(hass)
    for i in range(1, 64):
        cp.on_stop_transaction(5000 + i, STOP, 4242)
    sample(cp, 3)
    assert len(cp._pending_stops) == 64
    cp.on_stop_transaction(8000, STOP, cp._active_tx[1])
    tx = cp.on_start_transaction(4, "D", 0).transaction_id
    cp.on_stop_transaction(2000, STOP, tx)
    replacement = cp.on_start_transaction(4, "E", 0).transaction_id
    cp.on_stop_transaction(3000, STOP, replacement)
    cp.on_stop_transaction(9000, "2026-12-18T07:17:00Z", 4242)
    peer = cp._active_tx[2]
    assert peer and cp._live_connectors() == [2]
    cp.on_stop_transaction(2000, STOP, tx)
    await hass.async_block_till_done()
    assert cp._active_tx[2] == peer


@pytest.mark.parametrize("conflict", [False, True])
async def test_peers_confirm_before_retry(hass, conflict):
    """Confirmed peers do not prevent an exact owner from settling."""
    cp = await pending(hass)
    if conflict:
        sample(cp, 3)
        sample(cp, 4, 16)
        cp.on_start_transaction(4, "replacement", 0)
    for port in (1, 2):
        cp.on_status_notification(port, "NoError", "Charging")
    assert not cp._tx_indeterminate
    if not conflict:
        sample(cp, 3)
    cp.on_stop_transaction(5000, STOP, 4242)
    await hass.async_block_till_done()
    assert not cp._active_tx[3]
    assert cp._active_tx[1] and cp._active_tx[2]


@pytest.mark.parametrize("closed", ["before", "after", None])
async def test_restore_only_unresolved_peers(hass, closed):
    """Respect restored metric-only sessions and subsequent closing evidence."""
    cp = await pending(hass)
    first = cp._active_tx.pop(1)
    assert cp._metric_transaction(1) == first
    sample(cp, 3)
    if closed == "before":
        cp.on_meter_values(**_meter_values(first, context="Transaction.End"))
    sample(cp, 3, 16)
    if closed == "after":
        cp.on_meter_values(**_meter_values(first, context="Transaction.End"))
    await hass.async_block_till_done()
    assert cp._tx_indeterminate == ({2} if closed else {1, 2})
    if closed:
        assert cp._active_tx[1] == cp._metric_transaction(1) == 0
        assert cp._ended_tx[1] == first


async def test_retired_receipts_are_bounded(hass, monkeypatch):
    """Retain the latest retired receipt even after recent history rotates."""
    monkeypatch.setattr("custom_components.ocpp.ocppv16._MAX_PENDING_STOPS", 2)
    cp = await pending(hass)
    for tx in (4242, 4243, 4244):
        if tx != 4242:
            cp.on_stop_transaction(5000, STOP, tx)
        for port in (1, 2):
            cp.on_status_notification(port, "NoError", "Charging")
    assert len(cp._retired_stops) == 2
    for i in range(64):
        tx = cp.on_start_transaction(4, "D", 0).transaction_id
        cp.on_stop_transaction(7000 + i, STOP, tx)
    data = _meter_values(4244)
    data["connector_id"] = 3
    data["meter_value"][0]["timestamp"] = "2026-12-18T07:14:00Z"
    cp.on_meter_values(**data)
    assert cp._active_tx[3] == 4244
    cp.on_stop_transaction(5000, STOP, 4244)
    await hass.async_block_till_done()
    assert not cp._active_tx[3]
    assert cp._active_tx[1] and cp._active_tx[2]


async def test_provisional_owner_cannot_prove_another_reading(hass):
    """Reject an idle claim while a competing stop is only provisionally owned."""
    cp = await pending(hass)
    cp.on_stop_transaction(9000, STOP, 4343, reason="Local")
    sample(cp, 3)
    cp.on_status_notification(1, "NoError", "Available")
    sample(cp, 3, 16)
    await hass.async_block_till_done()
    assert not cp._active_tx[1]
    assert cp._metrics[(1, Session.session_energy)].value == 0
    assert cp._metrics[(1, "Stop.Reason")].value is None


@pytest.mark.parametrize("minute", [10, 17])
async def test_peer_sample_must_postdate_stop(hass, minute):
    """A delayed periodic reading does not establish continued charging."""
    cp = await pending(hass)
    sample(cp, 3)
    data = _meter_values(cp._active_tx[1])
    data["meter_value"][0]["timestamp"] = f"2026-12-18T07:{minute}:00Z"
    cp.on_meter_values(**data)
    sample(cp, 3, 16)
    await hass.async_block_till_done()
    assert cp._tx_indeterminate == ({1, 2} if minute == 10 else {2})


@pytest.mark.parametrize("first", [1, 2])
async def test_mixed_peer_status_after_conflict(hass, first):
    """The order of independent peer updates cannot decide an exact retry."""
    cp = await pending(hass)
    sample(cp, 3)
    sample(cp, 4, 16)
    cp.on_start_transaction(4, "replacement", 0)
    for port in (first, 3 - first):
        cp.on_status_notification(
            port, "NoError", "Charging" if port == 1 else "Available"
        )
    assert cp._active_tx[3] == 4242
    cp.on_stop_transaction(5000, STOP, 4242)
    await hass.async_block_till_done()
    assert not cp._active_tx[3]
    assert cp._active_tx[1] and cp._active_tx[4]
    assert not cp._active_tx[2]
    assert cp._metrics[(2, Session.session_energy)].value == 0


async def test_idle_uses_restored_identity(hass):
    """Remember the restored identity for subsequent closing samples."""
    cp = await pending(hass)
    first = cp._active_tx.pop(1)
    cp.on_status_notification(1, "NoError", "Available")
    await hass.async_block_till_done()
    assert cp._ended_tx[1] == first


@pytest.mark.parametrize("minute", [10, 17])
async def test_peer_sample_after_refutation(hass, minute):
    """A restored hold has the same time boundary as a provisional release."""
    cp = await pending(hass)
    sample(cp, 3)
    sample(cp, 3, 16)
    data = _meter_values(cp._active_tx[1])
    data["meter_value"][0]["timestamp"] = f"2026-12-18T07:{minute}:00Z"
    cp.on_meter_values(**data)
    await hass.async_block_till_done()
    assert cp._tx_indeterminate == ({1, 2} if minute == 10 else {2})


@pytest.mark.parametrize("change", ["start", "end", "idle"])
async def test_peer_changes_while_ownership_is_disputed(hass, change):
    """Losing a candidate cannot prevent a later exact match."""
    cp = await pending(hass)
    sample(cp, 4, 16)
    sample(cp, 3)
    if change == "start":
        cp.on_start_transaction(1, "new", 0)
    elif change == "end":
        cp.on_stop_transaction(6000, STOP, cp._active_tx[1])
    cp.on_start_transaction(4, "replacement", 0)
    if change == "idle":
        cp.on_status_notification(1, "NoError", "Available")
        assert cp._metrics[(1, Session.session_energy)].value == 0
    cp.on_stop_transaction(5000, STOP, 4242)
    await hass.async_block_till_done()
    assert not cp._active_tx[3]
    assert cp._active_tx[2] and cp._active_tx[4]


async def test_start_replaces_restored_owner(hass):
    """A restored metric alone still fences retries across replacement."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    cp.on_stop_transaction(5000, STOP, 4242)
    sample(cp, 1)
    cp._active_tx.pop(1)
    cp.on_start_transaction(1, "new", 0)
    sample(cp, 2)
    cp.on_stop_transaction(5000, STOP, 4242)
    await hass.async_block_till_done()
    assert cp._active_tx[2] == 4242


@pytest.mark.parametrize("status", ["Charging", "Available"])
async def test_old_peer_status_does_not_settle_stop(hass, status):
    """Apply the same time boundary to timestamped connector status."""
    cp = await pending(hass)
    stamp = "2026-12-18T07:10:00Z"
    cp.on_status_notification(1, "NoError", status, timestamp=stamp)
    assert cp._tx_indeterminate == {1, 2}
    sample(cp, 3)
    cp.on_status_notification(1, "NoError", status, timestamp=stamp)
    sample(cp, 3, 16)
    await hass.async_block_till_done()
    assert cp._tx_indeterminate == {1, 2}
    assert cp._active_tx[1]


@pytest.mark.parametrize("first", ["sample", "adoption"])
async def test_peer_between_two_stops(hass, first):
    """A sample can exclude an earlier stop independently of a later stop."""
    cp = await pending(hass)
    cp.on_stop_transaction(6000, "2026-12-18T07:17:00Z", 4343)
    peer = _meter_values(cp._active_tx[1])
    peer["meter_value"][0]["timestamp"] = "2026-12-18T07:16:00Z"
    adoption = _meter_values(4343)
    adoption["connector_id"] = 3
    adoption["meter_value"][0]["timestamp"] = "2026-12-18T07:16:30Z"
    ordered = [peer, adoption] if first == "sample" else [adoption, peer]
    for data in ordered:
        cp.on_meter_values(**data)
    await hass.async_block_till_done()
    assert cp._tx_indeterminate == {2}


@pytest.mark.parametrize("minute", [10, 17])
async def test_discarded_candidate_retains_time_boundary(hass, minute):
    """A superseded peer cannot make a stale measurement current."""
    cp = await pending(hass)
    cp.on_start_transaction(1, "new", 0)
    data = _meter_values(cp._active_tx[2])
    data["connector_id"] = 2
    data["meter_value"][0]["timestamp"] = f"2026-12-18T07:{minute}:00Z"
    cp.on_meter_values(**data)
    await hass.async_block_till_done()
    assert cp._tx_indeterminate == ({2} if minute == 10 else set())


async def test_claim_keeps_time_boundary_for_other_peer(hass):
    """Claiming a reading does not make earlier peer statuses current."""
    cp = await pending(hass)
    cp.on_status_notification(1, "NoError", "Available")
    cp.on_status_notification(
        2, "NoError", "Available", timestamp="2026-12-18T07:10:00Z"
    )
    await hass.async_block_till_done()
    assert cp._tx_indeterminate == {2}
    assert cp._active_tx[2]


@pytest.mark.parametrize("idle_first", [False, True])
async def test_dated_idle_before_or_after_refutation(hass, idle_first):
    """A dated idle status settles its peer independently of late evidence."""
    cp = await pending(hass)
    sample(cp, 3)
    if not idle_first:
        sample(cp, 3, 16)
    cp.on_status_notification(
        1, "NoError", "Available", timestamp="2026-12-18T07:17:00Z"
    )
    if idle_first:
        sample(cp, 3, 16)
    await hass.async_block_till_done()
    assert not cp._active_tx[1]
    assert cp._tx_indeterminate == {2}
    assert cp._metrics[(1, Session.session_energy)].value == 0


async def test_closing_one_duplicate_preserves_the_other_owner(hass):
    """Closing another port cannot seal an exact match on the remaining port."""
    cp = _mk_cp(hass, connectors=4)
    await _settle(hass, cp)
    cp.on_stop_transaction(5000, STOP, 4242)
    sample(cp, 3)
    sample(cp, 4, 16)
    cp.on_stop_transaction(6000, "2026-12-18T07:13:00Z", 4343)
    cp.on_status_notification(3, "NoError", "Charging")
    sample(cp, 4, 17, closing=True)
    assert not cp._active_tx[4] and cp._active_tx[3] == 4242
    cp.on_stop_transaction(5000, STOP, 4242)
    await hass.async_block_till_done()
    assert not cp._active_tx[3]


async def test_closing_owner_refutes_release_before_being_cleared(hass):
    """A later closing value is evidence even on a separately held port."""
    cp = await pending(hass)
    sample(cp, 3)
    cp.on_stop_transaction(6000, "2026-12-18T07:10:00Z", 4343)
    for port in (1, 2):
        cp.on_status_notification(
            port, "NoError", "Charging", timestamp="2026-12-18T07:12:00Z"
        )
    sample(cp, 3, 16, closing=True)
    await hass.async_block_till_done()
    assert not cp._active_tx[3]
    assert cp._tx_indeterminate == {1, 2}


async def test_undated_idle_cannot_erase_provisional_peer(hass):
    """Keep enough evidence for a later refutation and dated status."""
    cp = await pending(hass)
    sample(cp, 3)
    cp.on_status_notification(1, "NoError", "Available")
    assert cp._active_tx[1]
    sample(cp, 3, 16)
    assert cp._tx_indeterminate == {1, 2}
    cp.on_status_notification(
        1, "NoError", "Available", timestamp="2026-12-18T07:17:00Z"
    )
    await hass.async_block_till_done()
    assert not cp._active_tx[1]
    assert cp._tx_indeterminate == {2}
    assert cp._metrics[(1, Session.session_energy)].value == 0


@pytest.mark.parametrize("stage", [0, 1, 2, 3])
async def test_idle_between_two_releases(hass, stage):
    """A later stop cannot hide a dated idle report for an earlier peer."""
    cp = await pending(hass)
    cp.on_stop_transaction(6000, "2026-12-18T07:17:00Z", 4343)
    if stage in (1, 2):
        sample(cp, 3)
    other = _meter_values(4343)
    other["connector_id"] = 4
    other["meter_value"][0]["timestamp"] = "2026-12-18T07:16:30Z"
    if stage in (2, 3):
        cp.on_meter_values(**other)
    cp.on_status_notification(
        1, "NoError", "Available", timestamp="2026-12-18T07:16:00Z"
    )
    if stage in (0, 3):
        sample(cp, 3)
    if stage < 2:
        cp.on_meter_values(**other)
    cp.on_stop_transaction(5000, STOP, 4242)
    cp.on_stop_transaction(6000, "2026-12-18T07:17:00Z", 4343)
    await hass.async_block_till_done()
    assert cp._live_connectors() == [2]
    assert cp._metrics[(1, Session.session_energy)].value == 0
    assert not cp._tx_indeterminate


@pytest.mark.parametrize("restart", [0, 1, 2])
async def test_delayed_stop_for_settled_peer(hass, restart):
    """Late confirmation of an idle session cannot end another session."""
    cp = await pending(hass)
    first, second = cp._active_tx[1], cp._active_tx[2]
    sample(cp, 3)
    cp.on_status_notification(
        1, "NoError", "Available", timestamp="2026-12-18T07:17:00Z"
    )
    cp.on_stop_transaction(5000, STOP, 4242)
    assert cp._live_connectors() == [2]
    if restart:
        cp.on_start_transaction(1, "new", 0)
    if restart == 2:
        cp.on_stop_transaction(6000, STOP, 4343)
        cp.on_status_notification(1, "NoError", "Available")
        cp.on_status_notification(2, "NoError", "Charging")
        assert cp._live_connectors() == [2]
    cp.on_stop_transaction(8000, STOP, first, reason="Local")
    await hass.async_block_till_done()
    assert cp._active_tx[2] == second
    assert not cp._tx_indeterminate
    assert cp._metrics[(2, Session.session_energy)].value == 0


async def test_settled_peer_history_is_bounded(hass, monkeypatch):
    """Retain multiple recent IDs per connector without unbounded growth."""
    monkeypatch.setattr("custom_components.ocpp.ocppv16._MAX_PENDING_STOPS", 2)
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    peer = cp.on_start_transaction(2, "B", 0).transaction_id
    settled = []
    for i in range(3):
        settled.append(cp.on_start_transaction(1, "A", 0).transaction_id)
        cp.on_stop_transaction(5000, STOP, 4242 + i)
        cp.on_status_notification(1, "NoError", "Available")
        cp.on_status_notification(2, "NoError", "Charging")
    assert list(cp._settled_peers) == settled[-2:]
    for tx in settled[-2:]:
        cp.on_stop_transaction(6000, STOP, tx)
    await hass.async_block_till_done()
    assert cp._active_tx[2] == peer


@pytest.mark.parametrize("stage", ["before", "after", "both_discarded"])
async def test_idle_between_discarded_and_later_stop(hass, stage):
    """Retiring the earlier stop cannot erase the peer's time boundary."""
    cp = await pending(hass)
    cp.on_start_transaction(1, "replacement", 0)
    cp.on_stop_transaction(6000, "2026-12-18T07:17:00Z", 4343)
    other = _meter_values(4343)
    other["connector_id"] = 4
    other["meter_value"][0]["timestamp"] = "2026-12-18T07:16:30Z"
    if stage == "both_discarded":
        cp.on_start_transaction(1, "replacement2", 0)
    if stage == "after":
        cp.on_meter_values(**other)
    cp.on_status_notification(
        2, "NoError", "Available", timestamp="2026-12-18T07:16:00Z"
    )
    if stage != "after":
        cp.on_meter_values(**other)
    cp.on_stop_transaction(6000, "2026-12-18T07:17:00Z", 4343)
    await hass.async_block_till_done()
    assert cp._live_connectors() == [1]
    assert cp._metrics[(2, Session.session_energy)].value == 0
    assert not cp._tx_indeterminate


async def test_sequential_three(hass):
    """Settled stops leave timing evidence but no competing reading."""
    cp = _mk_cp(hass, connectors=3)
    await _settle(hass, cp)
    for port in (1, 2, 3):
        cp.on_start_transaction(port, "tag", 1000)
    cp.on_stop_transaction(5000, STOP, 4242, reason="Local")
    cp.on_status_notification(1, "NoError", "Available")
    cp.on_stop_transaction(8000, "2026-12-18T07:17:00Z", 4343, reason="Remote")
    cp.on_status_notification(2, "NoError", "Available")
    cp.on_status_notification(3, "NoError", "Charging")
    await hass.async_block_till_done()
    assert cp._metrics[(1, Session.session_energy)].value == 4
    assert cp._metrics[(2, Session.session_energy)].value == 7
    assert cp._metrics[(2, "Stop.Reason")].value == "Remote"
    assert not cp._tx_indeterminate


async def test_single_port_closing(hass):
    """Late adoption and closing must also reset the legacy stop target."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    cp.on_stop_transaction(5000, STOP, 4242)
    sample(cp, 1)
    assert cp.active_transaction_id == 4242
    sample(cp, 1, 16, closing=True)
    await hass.async_block_till_done()
    assert cp.active_transaction_id == cp._active_tx[1] == 0
    assert await cp.stop_transaction(connector_id=1)


@pytest.mark.parametrize("retired", [False, True])
async def test_closing_first_for_waiting_stop(hass, retired):
    """A delayed periodic reading cannot reopen a closed retry target."""
    cp = await pending(hass)
    if retired:
        for port in (1, 2):
            cp.on_status_notification(port, "NoError", "Charging")
    cp._metrics[(3, Session.meter_start)].value = 1
    sample(cp, 3, 16, closing=True)
    assert cp._metrics[(3, Session.session_energy)].value == 8
    sample(cp, 3, 14)
    cp.on_stop_transaction(5000, STOP, 4242)
    cp.on_status_notification(1, "NoError", "Available")
    await hass.async_block_till_done()
    assert not cp._active_tx.get(3)
    assert cp._metrics[(3, Session.session_energy)].value == 8
    assert cp._metrics[(1, Session.session_energy)].value == 0


async def test_closed_retries_are_bounded(hass, monkeypatch):
    """The oldest closed target expires without blocking a newer sample."""
    monkeypatch.setattr("custom_components.ocpp.ocppv16._MAX_PENDING_STOPS", 2)
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    for tx in (4242, 4243, 4244):
        cp.on_stop_transaction(5000, STOP, tx)
        data = _meter_values(tx, context="Transaction.End")
        data["meter_value"][0]["timestamp"] = STOP
        cp.on_meter_values(**data)
    assert len(cp._closed_retries) == 2
    data = _meter_values(4244)
    data["meter_value"][0]["timestamp"] = "2026-12-18T07:17:00Z"
    cp.on_meter_values(**data)
    await hass.async_block_till_done()
    assert cp._active_tx[1] == 4244


@pytest.mark.parametrize("boot", [False, True])
async def test_closed_retry_refresh(hass, boot):
    """Triggered boot reports preserve the latest closing timestamp."""
    cp = await pending(hass)
    cp._metrics[(3, Session.meter_start)].value = 1
    sample(cp, 3, 16, closing=True)
    if boot:
        cp.triggered_boot_notification = True
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
    else:
        sample(cp, 3, 18, closing=True)
    sample(cp, 3, 14 if boot else 17)
    await hass.async_block_till_done()
    assert not cp._active_tx.get(3)
    assert cp._metrics[(3, Session.session_energy)].value == 8


async def test_requested_boot_is_consumed(hass):
    """Only the requested notification preserves the closed retry window."""
    cp = await pending(hass)
    cp.post_connect_success = True
    cp.notify_ha = AsyncMock()
    sample(cp, 3, 16, closing=True)
    cp.triggered_boot_notification = True
    cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
    assert cp._closed_retries
    cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
    await hass.async_block_till_done()
    assert not cp._closed_retries


@pytest.mark.parametrize("status", ["Charging", "Available"])
async def test_same_second_status(hass, status):
    """Idle can coincide with a stop. Continued charging must postdate it."""
    cp = await pending(hass)
    cp.on_status_notification(1, "NoError", status, timestamp=STOP)
    await hass.async_block_till_done()
    if status == "Available":
        assert not cp._active_tx[1]
        assert cp._metrics[(1, Session.session_energy)].value == 4
        assert cp._tx_indeterminate == {2}
    else:
        assert cp._tx_indeterminate == {1, 2}


@pytest.mark.parametrize("response", ["early", "Rejected", "timeout"])
async def test_boot_request_order(hass, response):
    """The charger may report boot before the trigger caller resumes."""
    cp = await pending(hass)
    cp.post_connect_success = True
    cp.notify_ha = AsyncMock()
    sample(cp, 3, 16, closing=True)

    async def reply(request):
        if response == "timeout":
            raise TimeoutError
        if response == "early":
            cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
            return SimpleNamespace(status="Accepted")
        return SimpleNamespace(status=response)

    cp.call = reply
    if response == "timeout":
        with pytest.raises(TimeoutError):
            await cp.trigger_boot_notification()
    else:
        assert await cp.trigger_boot_notification() == (response == "early")
    await hass.async_block_till_done()
    assert cp._closed_retries
    assert not cp.triggered_boot_notification


@pytest.mark.parametrize("ended", [False, True])
async def test_delayed_closing_evidence(hass, ended):
    """An old closing report cannot supersede newer live or closed evidence."""
    cp = await pending(hass)
    cp._metrics[(3, Session.meter_start)].value = 1
    sample(cp, 3, 17, closing=ended)
    data = _meter_values(4242, context="Transaction.End", value="5000")
    data["connector_id"] = 3
    data["meter_value"][0]["timestamp"] = "2026-12-18T07:14:00Z"
    cp.on_meter_values(**data)
    cp.on_stop_transaction(5000, STOP, 4242)
    await hass.async_block_till_done()
    assert cp._active_tx[3] == (0 if ended else 4242)
    assert cp._metrics[(3, Session.session_energy)].value == (8 if ended else 0)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("first", [True, False])
async def test_mixed_retry_groups(hass, reverse, first):
    """A later periodic group cannot lend its timestamp to an older end."""
    cp = await pending(hass)
    if not first:
        sample(cp, 3, 17)
    end = _meter_values(4242, context="Transaction.End", value="5000")
    end["connector_id"] = 3
    end["meter_value"][0]["timestamp"] = "2026-12-18T07:14:00Z"
    live = _meter_values(4242)["meter_value"][0]
    live["timestamp"] = "2026-12-18T07:18:00Z"
    end["meter_value"].insert(0 if reverse else 1, live)
    cp.on_meter_values(**end)
    await hass.async_block_till_done()
    assert cp._active_tx[3] == 4242


async def test_first_closing_then_reboot(hass):
    """First-sighting end evidence cannot date a later boot's live session."""
    cp = await pending(hass)
    cp.post_connect_success = True
    cp.notify_ha = AsyncMock()
    sample(cp, 3, 16, closing=True)
    cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
    sample(cp, 3, 13)
    data = _meter_values(4242, value="4000")
    data["connector_id"] = 3
    data["meter_value"][0]["timestamp"] = "2026-12-18T07:14:00Z"
    cp.on_meter_values(**data)
    await hass.async_block_till_done()
    assert cp._active_tx[3] == 4242
    assert cp._metrics[(3, Session.session_energy)].value == 4


@pytest.mark.parametrize("adopted", [False, True])
async def test_later_sample_supersedes_repeated_end(hass, adopted):
    """The first newer periodic reading dates a reopened transaction."""
    cp = await pending(hass)
    if adopted:
        sample(cp, 3)
    sample(cp, 3, 16, closing=True)
    sample(cp, 3, 17)
    assert cp._active_tx[3] == 4242
    sample(cp, 3, 16, closing=True)
    await hass.async_block_till_done()
    assert cp._active_tx[3] == 4242


@pytest.mark.parametrize("reverse", [False, True])
async def test_latest_closing_energy(hass, reverse):
    """The newest final energy wins in either group order."""
    cp = await pending(hass)
    cp._metrics[(3, Session.meter_start)].value = 1
    end = _meter_values(4242, context="Transaction.End", value="9000")
    end["connector_id"] = 3
    end["meter_value"][0]["timestamp"] = "2026-12-18T07:18:00Z"
    live = _meter_values(4242, value="5000")["meter_value"][0]
    live["timestamp"] = "2026-12-18T07:14:00Z"
    end["meter_value"].insert(0 if reverse else 1, live)
    cp.on_meter_values(**end)
    await hass.async_block_till_done()
    assert cp._metrics[(3, Session.session_energy)].value == 8
    assert not cp._active_tx.get(3)


async def test_disconnected_boot_request(hass):
    """A missing triggered report must not mask a reboot after reconnect."""
    cp = await pending(hass)
    cp.post_connect_success = True
    cp.notify_ha = AsyncMock()
    sample(cp, 3, 16, closing=True)
    cp.call = AsyncMock(return_value=SimpleNamespace(status="Accepted"))
    assert await cp.trigger_boot_notification()
    cp._reset_protocol_generation_state()
    cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
    sample(cp, 3, 13)
    await hass.async_block_till_done()
    assert cp._active_tx[3] == 4242
    cp.notify_ha.assert_awaited_once()


async def test_changed_final_after_first_end(hass):
    """A distinct final reading for a closed retry target cannot end a peer."""
    cp = await pending(hass)
    other = cp._active_tx[2]
    sample(cp, 3, 16, closing=True)
    cp.on_status_notification(1, "NoError", "Available")
    cp.on_status_notification(2, "NoError", "Charging")
    cp.on_stop_transaction(6000, STOP, 4242)
    await hass.async_block_till_done()
    assert cp._active_tx[2] == other


async def test_bad_end_after_dated_sample(hass):
    """An invalid closing time cannot supersede known activity."""
    cp = await pending(hass)
    sample(cp, 3, 17)
    end = _meter_values(4242, context="Transaction.End", value="5000")
    end["connector_id"] = 3
    end["meter_value"][0]["timestamp"] = "invalid"
    cp.on_meter_values(**end)
    await hass.async_block_till_done()
    assert cp._active_tx[3] == 4242


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("retired", [False, True])
async def test_mixed_groups_on_released_peer(hass, reverse, retired):
    """The peer's own ID differs from the unknown stop under review."""
    cp = await pending(hass)
    tx = cp._active_tx[1]
    sample(cp, 3)
    if retired:
        cp.on_stop_transaction(5000, STOP, 4242)
    end = _meter_values(tx, context="Transaction.End", value="5000")
    end["meter_value"][0]["timestamp"] = "2026-12-18T07:14:00Z"
    live = _meter_values(tx)["meter_value"][0]
    live["timestamp"] = "2026-12-18T07:17:00Z"
    end["meter_value"].insert(0 if reverse else 1, live)
    cp.on_meter_values(**end)
    await hass.async_block_till_done()
    assert cp._active_tx[1] == tx
    assert cp._stop_owner(tx, allow_legacy=False) == 1


async def test_stop_after_reopened_retry(hass):
    """The next attributed stop must supersede the earlier closing boundary."""
    cp = await pending(hass)
    sample(cp, 3)
    sample(cp, 3, 16, closing=True)
    sample(cp, 3, 17)
    assert cp._active_tx[3] == 4242
    cp.on_stop_transaction(9000, "2026-12-18T07:18:00Z", 4242)
    sample(cp, 3, 17)
    await hass.async_block_till_done()
    assert not cp._active_tx.get(3)
    assert cp._stop_owner(4242, allow_legacy=False) is None


@pytest.mark.parametrize("context", [None, "Trigger"])
async def test_nonperiodic_does_not_override_end(hass, context):
    """Only explicit continued activity supersedes a closing context."""
    cp = await pending(hass)
    tx = cp._active_tx[1]
    sample(cp, 3)
    end = _meter_values(tx, context="Transaction.End")
    end["meter_value"][0]["timestamp"] = "2026-12-18T07:14:00Z"
    later = _meter_values(tx)["meter_value"][0]
    later["timestamp"] = "2026-12-18T07:17:00Z"
    if context is None:
        del later["sampled_value"][0]["context"]
    else:
        later["sampled_value"][0]["context"] = context
    end["meter_value"].append(later)
    cp.on_meter_values(**end)
    await hass.async_block_till_done()
    assert not cp._active_tx[1]


async def test_reopening_uses_consistent_precision(hass):
    """Identical sub-nanosecond timestamps do not prove renewed activity."""
    cp = await pending(hass)
    sample(cp, 3)
    sample(cp, 3, 16, closing=True)
    sample(cp, 3, 17)
    stamp = "2026-12-18T07:18:00.1234567891Z"
    cp.on_stop_transaction(9000, stamp, 4242)
    data = _meter_values(4242)
    data["connector_id"] = 3
    data["meter_value"][0]["timestamp"] = stamp
    cp.on_meter_values(**data)
    assert not cp._active_tx[3]
    data["meter_value"][0]["timestamp"] = "2026-12-18T07:18:01Z"
    cp.on_meter_values(**data)
    await hass.async_block_till_done()
    assert cp._active_tx[3] == 4242


@pytest.mark.parametrize("replacement", [False, True])
async def test_retired_peer_idle(hass, replacement):
    """Late idle settles the released session, never its replacement."""
    cp = await pending(hass)
    tx = cp._active_tx[1]
    sample(cp, 3)
    cp.on_stop_transaction(5000, STOP, 4242, reason="Local")
    if replacement:
        tx = cp.on_start_transaction(1, "new", 2000).transaction_id
    cp.on_status_notification(
        1, "NoError", "Available", timestamp="2026-12-18T07:14:00Z"
    )
    assert cp._active_tx[1] == tx
    cp.on_status_notification(
        1, "NoError", "Available", timestamp="2026-12-18T07:17:00Z"
    )
    assert cp._active_tx[1] == (tx if replacement else 0)
    assert cp._stop_owner(tx, allow_legacy=False) == (1 if replacement else None)
    assert cp._metrics[(1, Status.stop_reason)].value != "Local"


async def test_exact_idle_order(hass):
    """An earlier timestamp must not round up to equal the stop."""
    cp = _mk_cp(hass, connectors=2)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "A", 1000).transaction_id
    cp.on_start_transaction(2, "B", 1000)
    cp.on_stop_transaction(5000, STOP[:-1] + ".1234567892Z", 4242)
    cp.on_status_notification(
        1, "NoError", "Available", timestamp=STOP[:-1] + ".1234567891Z"
    )
    assert cp._active_tx[1] == tx
    cp.on_status_notification(
        1, "NoError", "Available", timestamp=STOP[:-1] + ".12345678920Z"
    )
    assert not cp._active_tx[1]


@pytest.mark.parametrize("refusal", ["Rejected", "timeout"])
async def test_early_unsolicited_boot(hass, refusal):
    """Notify once when a provisional report turns out to be unsolicited."""
    cp = await pending(hass)
    cp.post_connect_success = True
    cp.notify_ha = AsyncMock()
    sample(cp, 3, 16, closing=True)
    generation = cp.charger_generation

    async def reply(request):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        sample(cp, 4, 17, closing=True)
        if refusal == "timeout":
            raise TimeoutError
        return SimpleNamespace(status=refusal)

    cp.call = reply
    if refusal == "timeout":
        with pytest.raises(TimeoutError):
            await cp.trigger_boot_notification()
    else:
        assert not await cp.trigger_boot_notification()
    await hass.async_block_till_done()
    assert [port for port, _ in cp._closed_retries] == [4]
    data = _meter_values(4242, context="Trigger")
    data["connector_id"] = 4
    cp.on_meter_values(**data)
    assert not cp._active_tx.get(4)
    cp.notify_ha.assert_awaited_once()
    assert cp.charger_generation == generation + 1


async def test_overlapping_boot_requests(hass):
    """A refused trigger cannot consume a second accepted trigger."""
    cp = await pending(hass)
    cp.post_connect_success = True
    cp.notify_ha = AsyncMock()
    sample(cp, 3, 16, closing=True)
    replies = iter(["Rejected", "Accepted"])

    async def reply(request):
        status = next(replies)
        await asyncio.sleep(0)
        return SimpleNamespace(status=status)

    cp.call = reply
    assert await asyncio.gather(
        cp.trigger_boot_notification(), cp.trigger_boot_notification()
    ) == [False, True]
    cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
    await hass.async_block_till_done()
    assert cp._closed_retries
    cp.notify_ha.assert_not_awaited()


async def test_trigger_does_not_move_end(hass):
    """A later Trigger is not itself a closing timestamp."""
    cp = await pending(hass)
    data = _meter_values(4242, context="Transaction.End")
    data["connector_id"] = 3
    data["meter_value"][0]["timestamp"] = "2026-12-18T07:14:00Z"
    trigger = _meter_values(4242, context="Trigger")["meter_value"][0]
    trigger["timestamp"] = "2026-12-18T07:18:00Z"
    data["meter_value"].append(trigger)
    cp.on_meter_values(**data)
    sample(cp, 3, 17)
    assert cp._active_tx[3] == 4242


async def test_end_without_history(hass):
    """The first sighting of an end blocks Trigger but allows later periodic activity."""
    cp = _mk_cp(hass, connectors=4)
    await _settle(hass, cp)
    sample(cp, 3, 14, closing=True)
    data = _meter_values(4242, context="Trigger")
    data["connector_id"] = 3
    data["meter_value"][0]["timestamp"] = STOP
    cp.on_meter_values(**data)
    assert not cp._active_tx.get(3)
    sample(cp, 3, 16)
    assert cp._active_tx[3] == 4242
    cp._hold_discarded(range(1, 200), None)
    assert set(cp._discarded_candidates) == {1, 2, 3, 4}


async def test_equal_context_free_final(hass):
    """Keep corrected energy at the boundary without reactivating the session."""
    cp = await pending(hass)
    cp._metrics[(3, Session.meter_start)].value = 1
    sample(cp, 3, 16, closing=True)
    sample(cp, 3, 17)
    stamp = "2026-12-18T07:18:00.1234567892Z"
    cp.on_stop_transaction(5000, stamp, 4242)
    data = _meter_values(4242, value="9000")
    data["connector_id"] = 3
    group = data["meter_value"][0]
    del group["sampled_value"][0]["context"]
    group["timestamp"] = stamp[:-2] + "1Z"
    cp.on_meter_values(**data)
    assert cp._metrics[(3, Session.session_energy)].value == 4
    group["timestamp"] = stamp
    cp.on_meter_values(**data)
    assert cp._metrics[(3, Session.session_energy)].value == 8
    assert not cp._active_tx.get(3)


async def test_late_end_cannot_weaken_known_stop(hass):
    """A delayed end must not move an ordinary stop boundary backwards."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    sample(cp, 1, 14)
    cp.on_stop_transaction(5000, "2026-12-18T07:18:00Z", 4242)
    sample(cp, 1, 16, closing=True)
    sample(cp, 1, 17)
    assert not cp._active_tx[1]
    assert cp._stop_owner(4242, allow_legacy=False) is None


@pytest.mark.parametrize("response", ["Rejected", "Accepted", "timeout"])
async def test_clock_reset_during_boot_request(hass, response):
    """An unsolicited boot can roll the station clock back."""
    cp = await pending(hass)
    cp.post_connect_success = True
    cp.notify_ha = AsyncMock()
    sample(cp, 3, 16, closing=True)

    async def reply(request):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        sample(cp, 3, 13)
        assert not cp._active_tx.get(3)
        if response == "timeout":
            raise TimeoutError
        return SimpleNamespace(status=response)

    cp.call = reply
    if response == "timeout":
        with pytest.raises(TimeoutError):
            await cp.trigger_boot_notification()
    else:
        await cp.trigger_boot_notification()
    await hass.async_block_till_done()
    assert bool(cp._active_tx.get(3)) == (response != "Accepted")
    assert not cp._boot_samples


async def test_coalesce_outstanding_trigger(hass):
    """An accepted trigger needs just one boot report."""
    cp = await pending(hass)
    cp.call = AsyncMock(return_value=SimpleNamespace(status="Accepted"))
    assert await cp.trigger_boot_notification()
    assert await cp.trigger_boot_notification()
    cp.call.assert_awaited_once()
    cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
    assert not cp.triggered_boot_notification


async def test_quiet_stop_preserves_shared_history(hass):
    """Retrying a per-port receipt must not shorten another port's window."""
    cp = _mk_cp(hass, connectors=2)
    await _settle(hass, cp)
    first = cp.on_start_transaction(1, "A", 1000).transaction_id
    cp.on_stop_transaction(5000, STOP, first)
    cp.on_meter_values(**_meter_values(first, context="Transaction.End"))
    transactions = []
    for _ in range(64):
        tx = cp.on_start_transaction(2, "B", 1000).transaction_id
        transactions.append(tx)
        cp.on_stop_transaction(5000, STOP, tx)
    current = cp.on_start_transaction(2, "C", 1000).transaction_id
    cp.on_stop_transaction(5000, STOP, first)
    cp.on_stop_transaction(5000, STOP, transactions[0])
    assert cp._active_tx[2] == current


@pytest.mark.parametrize("order", ["end_first", "end_last", "newest_first"])
async def test_boot_replay_uses_latest_group(hass, order):
    """The latest dated end or periodic sample wins across the reboot."""
    cp = await pending(hass)
    cp.post_connect_success = True
    cp.notify_ha = AsyncMock()
    cp._metrics[(3, Session.meter_start)].value = 1
    sample(cp, 3, 16, closing=True)

    async def reply(request):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        old = _meter_values(4242, value="2000")["meter_value"][0]
        old["timestamp"] = "2026-12-18T07:13:00Z"
        latest = _meter_values(
            4242,
            context="Sample.Periodic" if order == "newest_first" else "Transaction.End",
            value="4000",
        )["meter_value"][0]
        latest["timestamp"] = "2026-12-18T07:14:00Z"
        if order == "newest_first":
            for group in (latest, old):
                cp.on_meter_values(3, [group], transaction_id=4242)
        else:
            cp.on_meter_values(
                3,
                [latest, old] if order == "end_first" else [old, latest],
                transaction_id=4242,
            )
        return SimpleNamespace(status="Rejected")

    cp.call = reply
    assert not await cp.trigger_boot_notification()
    await hass.async_block_till_done()
    assert bool(cp._active_tx.get(3)) == (order == "newest_first")
    assert cp._metrics[(3, Session.session_energy)].value == 3


@pytest.mark.parametrize("restored", [False, True])
async def test_duplicate_owner_excludes_unrelated_peer(hass, restored):
    """Consider restored and live IDs together, never a third unrelated owner."""
    cp = _mk_cp(hass, connectors=3)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "A", 1000).transaction_id
    cp._metrics[(2, Session.transaction_id)].value = tx
    if not restored:
        cp._active_tx[2] = tx
    third = cp.on_start_transaction(3, "B", 1000).transaction_id
    cp.on_stop_transaction(5000, STOP, tx, reason="Local")
    assert cp._tx_indeterminate == {1, 2}
    cp.on_status_notification(3, "NoError", "Available")
    assert cp._active_tx[1] == tx
    assert cp._active_tx[3] == third
    assert cp._metrics[(3, Session.session_energy)].value == 0


async def test_failed_stop_does_not_follow_replacement(hass):
    """A failed clear cannot repeat fallback against a new owner."""
    from unittest.mock import patch

    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "A", 1000).transaction_id
    with (
        patch.object(cp, "_zero_flow_measurands", side_effect=RuntimeError),
        pytest.raises(RuntimeError),
    ):
        cp.on_stop_transaction(5000, STOP, tx)
    new = cp.on_start_transaction(1, "B", 1000).transaction_id
    cp.on_stop_transaction(5000, STOP, tx)
    assert cp._active_tx[1] == new


async def test_failed_stop_then_duplicate(hass):
    """Retry must hold both candidates if a second owner has appeared."""
    from unittest.mock import patch

    cp = _mk_cp(hass, connectors=2)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "A", 1000).transaction_id
    with (
        patch.object(cp, "_zero_flow_measurands", side_effect=RuntimeError),
        pytest.raises(RuntimeError),
    ):
        cp.on_stop_transaction(5000, STOP, tx)
    cp._metrics[(2, Session.transaction_id)].value = tx
    cp.on_stop_transaction(5000, STOP, tx)
    assert cp._tx_indeterminate == {1, 2}
    cp._metrics[(2, Session.meter_start)].value = 1
    cp.on_status_notification(2, "NoError", "Available")
    assert cp._metrics[(1, Session.session_energy)].value == 0
    assert cp._metrics[(2, Session.session_energy)].value == 4


async def test_boot_sample_cannot_follow_successor(hass):
    """An old sample cannot inherit a replacement session's token."""
    cp = await pending(hass)
    cp.post_connect_success = True
    cp.notify_ha = AsyncMock()
    sample(cp, 3, 16, closing=True)

    async def reply(request):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        sample(cp, 3, 14)
        new = cp.on_start_transaction(3, "B", 1000).transaction_id
        cp.on_stop_transaction(5000, STOP, new)
        sample(cp, 3, 13, closing=True)
        return SimpleNamespace(status="Rejected")

    cp.call = reply
    assert not await cp.trigger_boot_notification()
    await hass.async_block_till_done()
    assert not cp._active_tx.get(3)


@pytest.mark.parametrize("order", ["normal", "reverse", "single", "tie"])
async def test_boot_replay_selects_latest_transaction(hass, order):
    """Only unambiguous post-boot evidence may reopen a stopped connector."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    cp.post_connect_success = True
    cp.notify_ha = AsyncMock()
    ids = []
    for _ in range(1 if order == "single" else 2):
        tx = cp.on_start_transaction(1, "A", 1000).transaction_id
        cp.on_stop_transaction(5000, STOP, tx)
        ids.append(tx)

    async def reply(request):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        for tx in reversed(ids) if order == "reverse" else ids:
            data = _meter_values(tx)
            minute = 14 if tx == ids[-1] or order == "tie" else 13
            data["meter_value"][0]["timestamp"] = f"2026-12-18T07:{minute}:00Z"
            cp.on_meter_values(**data)
        return SimpleNamespace(status="Rejected")

    cp.call = reply
    assert not await cp.trigger_boot_notification()
    await hass.async_block_till_done()
    assert cp._active_tx[1] == (0 if order == "tie" else ids[-1])


@pytest.mark.parametrize(
    "when",
    [
        "before",
        "after",
        "later_end",
        "after_end",
        "final",
        "bundle",
        "bundle_reverse",
        "two_before_end",
        "two_after_end",
    ],
)
async def test_boot_generation_order(hass, when):
    """The response time cannot decide ownership or undo a newer end."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    cp.post_connect_success = True
    cp.notify_ha = AsyncMock()
    sample(cp, 1, 12)
    cp.on_stop_transaction(5000, STOP, 4242)
    if when.startswith("two"):
        second = cp.on_start_transaction(1, "B", 1000).transaction_id
        cp.on_stop_transaction(5000, STOP, second)

    async def reply(request):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        if "after" not in when and not when.startswith("bundle"):
            sample(cp, 1, 13)
        if when.startswith("bundle"):
            old = _meter_values(4242)["meter_value"][0]
            old["timestamp"] = "2026-12-18T07:13:00Z"
            final = _meter_values(4242)["meter_value"][0]
            final["timestamp"] = STOP
            del final["sampled_value"][0]["context"]
            cp.on_meter_values(
                1,
                [old, final] if when == "bundle" else [final, old],
                transaction_id=4242,
            )
        if when == "final":
            data = _meter_values(4242)
            data["meter_value"][0]["timestamp"] = STOP
            del data["meter_value"][0]["sampled_value"][0]["context"]
            cp.on_meter_values(**data)
        if when.endswith("_end"):
            data = _meter_values(555, context="Transaction.End")
            data["meter_value"][0]["timestamp"] = "2026-12-18T07:16:00Z"
            cp.on_meter_values(**data)
        return SimpleNamespace(status="Rejected")

    cp.call = reply
    assert not await cp.trigger_boot_notification()
    if "after" in when:
        sample(cp, 1, 13)
    await hass.async_block_till_done()
    assert cp._active_tx[1] == (0 if when.endswith("_end") else 4242)


async def test_two_boot_reports_cancel_provisional_replay(hass):
    """No observation from the first report may cross the next boot."""
    cp = await pending(hass)
    cp.post_connect_success = True
    cp.notify_ha = AsyncMock()
    sample(cp, 3, 16, closing=True)

    async def reply(request):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        sample(cp, 3, 13)
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        return SimpleNamespace(status="Rejected")

    cp.call = reply
    assert not await cp.trigger_boot_notification()
    await hass.async_block_till_done()
    assert not cp._active_tx.get(3)
    assert cp._stop_owner(4242, allow_legacy=False) is None


async def test_context_free_end_after_boot(hass):
    """A missing context cannot reactivate a stopped transaction across boot."""
    cp = _mk_cp(hass, connectors=2)
    await _settle(hass, cp)
    cp.post_connect_success = True
    cp.notify_ha = AsyncMock()
    sample(cp, 1, 12)
    cp.on_stop_transaction(5000, STOP, 4242)
    cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
    sample(cp, 2, 14, closing=True)
    data = _meter_values(4242)
    del data["meter_value"][0]["sampled_value"][0]["context"]
    cp.on_meter_values(**data)
    assert not cp._active_tx.get(1)
    assert cp._stop_owner(4242, allow_legacy=False) is None
    sample(cp, 1, 13)
    await hass.async_block_till_done()
    assert cp._active_tx[1] == 4242


async def test_failed_fallback_with_new_peer(hass):
    """Retain the original candidate when single-port fallback becomes unsafe."""
    from unittest.mock import patch

    cp = _mk_cp(hass, connectors=2)
    await _settle(hass, cp)
    first = cp.on_start_transaction(1, "A", 1000).transaction_id
    with (
        patch.object(cp, "_zero_flow_measurands", side_effect=RuntimeError),
        pytest.raises(RuntimeError),
    ):
        cp.on_stop_transaction(5000, STOP, 4242)
    second = cp.on_start_transaction(2, "B", 1000).transaction_id
    await hass.async_block_till_done()
    cp.update = AsyncMock()
    cp.on_stop_transaction(5000, STOP, 4242)
    await hass.async_block_till_done()
    cp.update.assert_awaited_once()
    assert cp._tx_indeterminate == {1}
    assert first in cp._unsafe_transaction_ids()
    assert cp._stop_owner(second, allow_legacy=False) == 2
    cp.on_stop_transaction(6000, STOP, second)
    assert cp._active_tx[1] == first
    cp.on_stop_transaction(5000, STOP, 4242)
    assert cp._active_tx[1] == first
    assert cp._tx_indeterminate == {1}
    cp.on_status_notification(
        1, "NoError", "Charging", timestamp="2026-12-18T07:16:00Z"
    )
    assert not cp._tx_indeterminate
    cp.on_stop_transaction(5000, STOP, 4242)
    assert cp._active_tx[1] == first


async def test_live_peer_during_discovery(hass):
    """The discovery count can lag behind sessions already in use."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    first = cp.on_start_transaction(1, "A", 1000).transaction_id
    second = cp.on_start_transaction(2, "B", 1000).transaction_id
    cp.on_stop_transaction(5000, STOP, 4242)
    cp.on_stop_transaction(6000, STOP, first)
    data = _meter_values(second)
    data["connector_id"] = 2
    data["meter_value"][0]["timestamp"] = "2026-12-18T07:14:00Z"
    cp.on_meter_values(**data)
    assert cp._tx_indeterminate == {2}
    data["meter_value"][0]["timestamp"] = "2026-12-18T07:16:00Z"
    cp.on_meter_values(**data)
    assert not cp._tx_indeterminate


@pytest.mark.parametrize("stamp", ["2026-12-18T07:14:00Z", "bad", STOP])
async def test_held_closing_time(hass, stamp):
    """A newer unrelated sample cannot date a closing reading."""
    cp = await pending(hass)
    data = _meter_values(cp._active_tx[1], context="Transaction.End")
    data["meter_value"][0]["timestamp"] = stamp
    cp.on_meter_values(**data)
    assert bool(cp._active_tx[1]) == (stamp != STOP)
    assert (1 in cp._tx_indeterminate) == (stamp != STOP)


async def test_mixed_final_energy(hass):
    """Trigger voltage must not hide a context-free final register."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "A", 1000).transaction_id
    cp.on_stop_transaction(5000, STOP, tx)
    data = _meter_values(tx, value="9000")
    group = data["meter_value"][0]
    group["timestamp"] = "2026-12-18T07:16:00Z"
    del group["sampled_value"][0]["context"]
    group["sampled_value"].append(
        {"context": "Trigger", "measurand": "Voltage", "value": "231", "unit": "V"}
    )
    cp.on_meter_values(**data)
    assert cp._metrics[(1, Session.session_energy)].value == 8
    assert not cp._active_tx.get(1)


async def test_boot_end_orders_other_ids(hass):
    """An end on the new clock bounds older updates under different IDs."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    cp.post_connect_success = True
    cp.notify_ha = AsyncMock()
    sample(cp, 1, 12)
    cp.on_stop_transaction(5000, STOP, 4242)
    cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
    sample(cp, 1, 14, closing=True)
    data = _meter_values(555)
    data["meter_value"][0]["timestamp"] = "2026-12-18T07:13:00Z"
    cp.on_meter_values(**data)
    assert not cp._active_tx.get(1)
    data["meter_value"][0]["timestamp"] = "2026-12-18T07:16:00Z"
    cp.on_meter_values(**data)
    assert cp._active_tx[1] == 555


@pytest.mark.parametrize("response", ["Rejected", "Accepted"])
async def test_boot_outlives_transport(hass, response):
    """A replacement connection may stay silent after an early report."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    cp.post_connect_success = True
    cp.notify_ha = AsyncMock()
    sample(cp, 1, 12)
    cp.on_stop_transaction(5000, STOP, 4242)

    async def reply(request):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        cp._reset_protocol_generation_state()
        return SimpleNamespace(status=response)

    cp.call = reply
    await cp.trigger_boot_notification()
    await hass.async_block_till_done()
    assert cp.notify_ha.await_count == int(response == "Rejected")
    assert (1 in cp._reboot_ended) == (response == "Rejected")
    assert not cp.triggered_boot_notification


async def test_delayed_session_register(hass):
    """Report the final session energy without relaxing the stop boundary."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "A", 0).transaction_id
    data = _meter_values(tx, value="1000")
    data["meter_value"][0]["timestamp"] = "2026-12-18T07:10:00Z"
    cp.on_meter_values(**data)
    assert cp._charger_reports_session_energy
    cp.on_stop_transaction(5000, STOP, tx)
    closing = _meter_values(tx, context="Transaction.End", value="4000")
    closing["meter_value"][0]["timestamp"] = "2026-12-18T07:13:00Z"
    cp.on_meter_values(**closing)
    assert cp._metrics[(1, Session.session_energy)].value == 4
    data["meter_value"][0]["timestamp"] = "2026-12-18T07:14:00Z"
    cp.on_meter_values(**data)
    assert not cp._active_tx.get(1)
    closing["meter_value"][0]["timestamp"] = "2026-12-18T07:12:00Z"
    closing["meter_value"][0]["sampled_value"][0]["value"] = "2000"
    cp.on_meter_values(**closing)
    assert cp._metrics[(1, Session.session_energy)].value == 4


def _closing(minute, value="4000", *, voltage=False):
    """Build a closing register or a group without an energy reading."""
    group = _meter_values(4242, context="Transaction.End", value=value)["meter_value"][
        0
    ]
    group["timestamp"] = f"2026-12-18T07:{minute}:00Z"
    if voltage:
        group["sampled_value"][0].update(measurand="Voltage", unit="V", value="231")
    return group


async def _stopped_session(hass):
    cp = _mk_cp(hass, connectors=2)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "A", 0).transaction_id
    data = _meter_values(tx)
    data["meter_value"][0]["timestamp"] = "2026-12-18T07:10:00Z"
    cp.on_meter_values(**data)
    cp.on_stop_transaction(5000, STOP, tx)
    return cp, tx


@pytest.mark.parametrize("minute", [14, 16])
async def test_final_successor(hass, minute):
    """A newly adopted session must not inherit the previous final register."""
    cp, tx = await _stopped_session(hass)
    cp.on_meter_values(**_meter_values(tx + 1, value="2000"))
    lifetime = cp._metrics[(1, "Energy.Active.Import.Register")].value
    cp.on_meter_values(1, [_closing(minute)], transaction_id=tx)
    assert cp._metrics[(1, "Energy.Active.Import.Register")].value == lifetime
    assert cp._active_tx[1] == tx + 1


async def test_final_voltage_first(hass):
    """A voltage report does not settle the energy register."""
    cp, tx = await _stopped_session(hass)
    cp.on_meter_values(1, [_closing(16, voltage=True)], transaction_id=tx)
    cp.on_meter_values(1, [_closing(14)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 4


async def test_final_trigger(hass):
    """An accepted early boot preserves the closing energy on the old clock."""
    cp, tx = await _stopped_session(hass)
    cp.post_connect_success = True
    cp.notify_ha = AsyncMock()

    async def reply(request):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        cp.on_meter_values(1, [_closing(14)], transaction_id=tx)
        assert cp._metrics[(1, Session.session_energy)].value == 1
        return SimpleNamespace(status="Accepted")

    cp.call = reply
    assert await cp.trigger_boot_notification()
    await hass.async_block_till_done()
    assert cp._metrics[(1, Session.session_energy)].value == 4
    assert not cp._active_tx.get(1)
    cp.notify_ha.assert_not_awaited()


async def test_final_peer_mode(hass):
    """Late session energy cannot change how another port reports a cumulative meter."""
    cp, tx = await _stopped_session(hass)
    other = cp.on_start_transaction(2, "B", 100000).transaction_id
    cp.on_meter_values(1, [_closing(14)], transaction_id=tx)
    data = _meter_values(other, value="101000")
    data["connector_id"] = 2
    cp.on_meter_values(**data)
    assert cp._metrics[(1, Session.session_energy)].value == 4
    assert cp._metrics[(2, Session.session_energy)].value == 1


@pytest.mark.parametrize("bad", ["-1", "nan", "inf", "invalid"])
async def test_final_corrected_register(hass, bad):
    """An unusable register cannot consume a timestamp."""
    cp, tx = await _stopped_session(hass)
    cp.on_meter_values(1, [_closing(14, bad)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 1
    cp.on_meter_values(1, [_closing(14)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 4


async def test_final_unlabelled_voltage(hass):
    """A context-free voltage reading updates telemetry without reopening the session."""
    cp, tx = await _stopped_session(hass)
    group = _closing(16, voltage=True)
    del group["sampled_value"][0]["context"]
    cp.on_meter_values(1, [group], transaction_id=tx)
    assert cp._metrics[(1, "Voltage")].value == 231
    assert not cp._active_tx.get(1)


async def test_final_pending_energy(hass):
    """An exact late owner retains meterStop when the closing group lacks energy."""
    cp = await pending(hass)
    cp._metrics[(3, Session.meter_start)].value = 1
    sample(cp, 3)
    cp.on_meter_values(3, [_closing(15, voltage=True)], transaction_id=4242)
    cp.on_stop_transaction(5000, STOP, 4242)
    assert cp._metrics[(3, Session.session_energy)].value == 4
    assert not cp._active_tx.get(3)


@pytest.mark.parametrize("minute, register, expected", [(15, True, 8), (16, False, 0)])
async def test_final_pending_precedence(hass, minute, register, expected):
    """Do not replace an explicit register or apply meterStop to a later close."""
    cp = await pending(hass)
    cp._metrics[(3, Session.meter_start)].value = 1
    sample(cp, 3)
    cp.on_meter_values(
        3, [_closing(minute, "9000", voltage=not register)], transaction_id=4242
    )
    cp.on_stop_transaction(5000, STOP, 4242)
    assert cp._metrics[(3, Session.session_energy)].value == expected


@pytest.mark.parametrize(
    "context, expected",
    [("Transaction.End", 7), ("Transaction.Begin", 4), ("Sample.Periodic", 4)],
)
async def test_final_register_precedence(hass, context, expected):
    """Only real closing energy precludes an earlier delayed register."""
    cp, tx = await _stopped_session(hass)
    group = _closing(16, voltage=True)
    group["sampled_value"].append({"context": context, "value": "7000", "unit": "Wh"})
    cp.on_meter_values(1, [group], transaction_id=tx)
    cp.on_meter_values(1, [_closing(14)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == expected


@pytest.mark.parametrize("phase,expected", [(None, 4), ("L2", 4), ("L1", 3)])
async def test_pending_needs_closing_total(hass, phase, expected):
    """Only an isolated L1 register beside voltage counts as a closing total."""
    cp = await pending(hass)
    cp._metrics[(3, Session.meter_start)].value = 1
    sample(cp, 3)
    earlier = _closing(14)
    earlier["sampled_value"][0]["context"] = "Sample.Periodic"
    end = _closing(15, voltage=True)
    if phase:
        end["sampled_value"].append(dict(_closing(15)["sampled_value"][0], phase=phase))
    cp.on_meter_values(3, [earlier, end], transaction_id=4242)
    assert cp._metrics[(3, Session.session_energy)].value == expected
    assert not cp._active_tx.get(3)


@pytest.mark.parametrize("mixed", [False, True])
async def test_final_total_never_moves_backwards(hass, mixed):
    """Earlier post-stop energy cannot replace a newer total."""
    cp, tx = await _stopped_session(hass)
    newest = _closing(18, "7000")
    del newest["sampled_value"][0]["context"]
    cp.on_meter_values(1, [newest], transaction_id=tx)
    older = _closing(16)
    if mixed:
        older["sampled_value"].extend(_closing(16, voltage=True)["sampled_value"])
    cp.on_meter_values(1, [older], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 7
    if mixed:
        assert cp._metrics[(1, "Voltage")].value == 231


@pytest.mark.parametrize(
    "activity,minute_seen",
    [("Sample.Periodic", 14), ("Transaction.End", 14), ("Transaction.End", 16)],
)
async def test_requested_boot_keeps_energy_separate(hass, activity, minute_seen):
    """A later voltage report must not displace a buffered closing register."""
    cp, tx = await _stopped_session(hass)
    cp.post_connect_success = True
    cp.notify_ha = AsyncMock()

    async def reply(request):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        for minute, value in [(12, "3000"), (13, "4000"), (11, "1000")]:
            cp.on_meter_values(1, [_closing(minute, value)], transaction_id=tx)
        voltage = _closing(minute_seen, voltage=True)
        voltage["sampled_value"][0]["context"] = activity
        cp.on_meter_values(1, [voltage], transaction_id=tx)
        assert cp._metrics[(1, Session.session_energy)].value == 1
        return SimpleNamespace(status="Accepted")

    cp.call = reply
    assert await cp.trigger_custom_message("BootNotification")
    await hass.async_block_till_done()
    assert cp._metrics[(1, Session.session_energy)].value == 4
    assert not cp._active_tx.get(1)
    cp.notify_ha.assert_not_awaited()


async def test_mixed_meter_modes(hass):
    """Peer activity must not turn a cumulative register into session energy."""
    cp = _mk_cp(hass, connectors=2)
    await _settle(hass, cp)
    total = cp.on_start_transaction(2, "B", 100000).transaction_id
    direct = cp.on_start_transaction(1, "A", 0).transaction_id
    for port, tx, value in [(2, total, "101000"), (1, direct, "2000")]:
        group = _closing(10, value)
        group["sampled_value"][0]["context"] = "Sample.Periodic"
        cp.on_meter_values(port, [group], transaction_id=tx)
    cp.on_stop_transaction(104000, STOP, total)
    assert cp._metrics[(2, Session.session_energy)].value == 4
    cp.on_stop_transaction(2000, STOP, direct)
    cp.on_start_transaction(1, "C", 110000)
    cp.on_meter_values(2, [_closing(17, "104000")], transaction_id=total)
    assert cp._metrics[(2, Session.session_energy)].value == 4


async def test_adopted_meter_mode(hass):
    """The first report that adopts a session can also establish direct energy."""
    cp = _mk_cp(hass, connectors=2)
    await _settle(hass, cp)
    cp._active_tx[1] = 0
    cp._metrics[(1, Session.transaction_id)].value = 0
    cp._metrics[(1, Session.meter_start)].value = 0
    sample(cp, 1)
    cp.on_stop_transaction(5000, STOP, 4242)
    cp.on_meter_values(1, [_closing(14)], transaction_id=4242)
    assert cp._metrics[(1, Session.session_energy)].value == 4


async def test_final_parser_failure_can_retry(hass, monkeypatch):
    """Retry a register after the parser failed before writing it."""
    cp, tx = await _stopped_session(hass)
    with monkeypatch.context() as m:

        def fail(*args):
            raise RuntimeError("unavailable")

        m.setattr(cp, "process_measurands", fail)
        with pytest.raises(RuntimeError):
            cp.on_meter_values(1, [_closing(14)], transaction_id=tx)
    cp.on_meter_values(1, [_closing(14)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 4


async def test_final_periodic_retry(hass):
    """A repeated stale periodic report cannot reopen an ended transaction."""
    cp, tx = await _stopped_session(hass)
    final = _closing(18, "7000")
    del final["sampled_value"][0]["context"]
    cp.on_meter_values(1, [final], transaction_id=tx)
    for voltage in [False, True]:
        old = _closing(16, voltage=voltage)
        old["sampled_value"][0]["context"] = "Sample.Periodic"
        for _ in range(2):
            cp.on_meter_values(1, [old], transaction_id=tx)
            assert cp._ended_tx[1] == tx
            assert cp._metrics[(1, Session.session_energy)].value == 7


async def test_pending_same_time_periodic(hass):
    """A periodic register at the stop time does not settle a closing total."""
    cp = await pending(hass)
    cp._metrics[(3, Session.meter_start)].value = 1
    sample(cp, 3)
    periodic = _closing(15, "9000")
    periodic["sampled_value"][0]["context"] = "Sample.Periodic"
    cp.on_meter_values(3, [periodic, _closing(15, voltage=True)], transaction_id=4242)
    assert cp._metrics[(3, Session.session_energy)].value == 4


async def test_boot_replay_isolates_failed_ports(hass, monkeypatch, caplog):
    """Continue replaying the other port after a parser error on one port."""
    cp, tx = await _stopped_session(hass)
    other = cp.on_start_transaction(2, "B", 0).transaction_id
    periodic = _closing(10)
    periodic["sampled_value"][0]["context"] = "Sample.Periodic"
    cp.on_meter_values(2, [periodic], transaction_id=other)
    cp.on_stop_transaction(5000, STOP, other)
    cp.post_connect_success = True
    cp.notify_ha = AsyncMock()
    process = cp.process_measurands

    def process_peer(values, matches, port):
        if port == 1:
            raise RuntimeError("bad meter")
        process(values, matches, port)

    async def reply(request):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        cp.on_meter_values(1, [_closing(13)], transaction_id=tx)
        cp.on_meter_values(2, [_closing(14, "6000")], transaction_id=other)
        monkeypatch.setattr(cp, "process_measurands", process_peer)
        return SimpleNamespace(status="Accepted")

    cp.call = reply
    assert await cp.trigger_boot_notification()
    await hass.async_block_till_done()
    assert "Could not replay buffered meter values for connector 1" in caplog.text
    assert cp._metrics[(2, Session.session_energy)].value == 6


async def test_newer_periodic_register_reopens(hass):
    """Accept new periodic activity beyond the most recent final register."""
    cp, tx = await _stopped_session(hass)
    cp.on_meter_values(1, [_closing(16)], transaction_id=tx)
    cp.on_meter_values(1, [_closing(16)], transaction_id=tx)
    later = _closing(17, "7000")
    later["sampled_value"][0]["context"] = "Sample.Periodic"
    cp.on_meter_values(1, [later], transaction_id=tx)
    assert cp._active_tx[1] == tx
    assert cp._metrics[(1, Session.session_energy)].value == 7


async def test_non_boot_trigger_does_not_arm_boot(hass):
    """Other message triggers keep the generic request path."""
    cp, _ = await _stopped_session(hass)
    cp.call = AsyncMock(return_value=SimpleNamespace(status="Accepted"))
    assert await cp.trigger_custom_message("StatusNotification")
    assert not cp.triggered_boot_notification
    assert cp.call.await_args.args[0].requested_message == "StatusNotification"


async def test_foreign_close_cannot_advance_final_register(hass):
    """A different transaction cannot consume the displayed session's cutoff."""
    cp, tx = await _stopped_session(hass)
    cp.on_meter_values(1, [_closing(18, "7000")], transaction_id=tx + 1)
    old = _closing(16)
    old["sampled_value"][0]["context"] = "Sample.Periodic"
    cp.on_meter_values(1, [old], transaction_id=tx + 1)
    assert not cp._active_tx.get(1)
    cp.on_meter_values(1, [_closing(16)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 4


@pytest.mark.parametrize("minute", [16, 18])
@pytest.mark.parametrize("batch", [False, True])
async def test_final_beats_old_periodic(hass, batch, minute):
    """Delivery grouping does not turn older or equal activity into a restart."""
    cp, tx = await _stopped_session(hass)
    latest = _closing(18, "7000")
    del latest["sampled_value"][0]["context"]
    other = _closing(minute)
    other["sampled_value"][0]["context"] = "Sample.Periodic"
    for groups in [[latest, other]] if batch else [[latest], [other]]:
        cp.on_meter_values(1, groups, transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 7
    assert not cp._active_tx.get(1)


async def test_rejected_trigger_replays_on_reset_clock(hass):
    """The old final cutoff cannot discard periodic activity on a reset clock."""
    cp, tx = await _stopped_session(hass)
    cp.on_meter_values(1, [_closing(18, "7000")], transaction_id=tx)
    cp.post_connect_success = True
    cp.notify_ha = AsyncMock()

    async def reply(request):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        old = _closing(10)
        old["sampled_value"][0]["context"] = "Sample.Periodic"
        cp.on_meter_values(1, [old], transaction_id=tx)
        return SimpleNamespace(status="Rejected")

    cp.call = reply
    assert not await cp.trigger_boot_notification()
    await hass.async_block_till_done()
    assert cp._active_tx[1] == tx


async def test_displayed_register_outlives_retry_history(hass, monkeypatch):
    """The displayed total still orders activity after shared history eviction."""
    cp, tx = await _stopped_session(hass)
    cp.on_meter_values(1, [_closing(18, "7000")], transaction_id=tx)
    monkeypatch.setattr("custom_components.ocpp.ocppv16._MAX_PENDING_STOPS", 2)
    for _ in range(3):
        other = cp.on_start_transaction(2, "B", 100000).transaction_id
        cp.on_stop_transaction(101000, STOP, other)
    assert len(cp._closed_retries) == 2
    cp.on_meter_values(1, [_closing(16)], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 7
    later = _closing(19, "8000")
    later["sampled_value"][0]["context"] = "Sample.Periodic"
    cp.on_meter_values(1, [later], transaction_id=tx)
    assert cp._active_tx[1] == tx


async def test_station_telemetry_keeps_legacy_transaction(hass):
    """Reading connector zero must not erase the single active connector's ID."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "A", 100000).transaction_id
    cp.on_meter_values(0, [_closing(10, voltage=True)], transaction_id=tx)
    assert cp.active_transaction_id == tx


async def test_delayed_final_beats_unlabelled_pre_stop(hass):
    """Only a usable closing sample can supersede an earlier closing register."""
    cp, tx = await _stopped_session(hass)
    group = _closing(14, "9000")
    del group["sampled_value"][0]["context"]
    cp.on_meter_values(1, [_closing(13), group], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 4
    cp.on_meter_values(1, [_closing(18, "7000")], transaction_id=tx)
    cp.on_meter_values(1, [_closing(16, "invalid")], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 7


async def test_adopted_single_port_drops_old_mode(hass):
    """A positive restored baseline belongs to the new transaction."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "A", 0).transaction_id
    group = _closing(10, voltage=True)
    group["sampled_value"][0]["context"] = "Sample.Periodic"
    cp.on_meter_values(1, [group], transaction_id=tx)
    cp.on_stop_transaction(2000, STOP, tx)
    cp._metrics[(1, Session.meter_start)].value = 100
    cp.on_meter_values(1, [group], transaction_id=tx + 1)
    cp.on_stop_transaction(104000, STOP, tx + 1)
    assert cp._metrics[(1, Session.session_energy)].value == 4


@pytest.mark.parametrize("kind", ["aggregate", "mixed", "L1", "L1-N"])
@pytest.mark.parametrize("minute", [14, 16])
async def test_final_energy_phase_selection(hass, kind, minute):
    """Identify the aggregate before ranking closing contexts."""
    cp, tx = await _stopped_session(hass)
    group = _closing(minute)
    values = group["sampled_value"]
    if kind == "mixed":
        del values[0]["context"]
        for phase in ("L1", "L2"):
            values.append(
                dict(values[0], value="1500", phase=phase, context="Transaction.End")
            )
    elif kind != "aggregate":
        values[0]["phase"] = kind
    cp.on_meter_values(1, [group], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 4


async def test_reopen_direct_register(hass):
    """A resumed session retains its previously detected register mode."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "A", 5000).transaction_id
    for minute, value in [(10, "4900"), (17, "7000")]:
        group = _closing(minute, value)
        group["sampled_value"][0]["context"] = "Sample.Periodic"
        cp.on_meter_values(1, [group], transaction_id=tx)
        if minute == 10:
            assert cp._metrics[(1, Session.session_energy)].value == 4.9
            cp.on_stop_transaction(5000, STOP, tx)
    assert cp._active_tx[1] == tx
    assert cp._metrics[(1, Session.session_energy)].value == 7


@pytest.mark.parametrize("mode", ["Accepted", "Rejected", "timeout", "transient"])
@pytest.mark.parametrize("detected", [False, True])
async def test_boot_energy_recovery(hass, mode, detected):
    """Recover a buffered total across trigger outcomes and a transient failure."""
    if detected:
        cp = _mk_cp(hass, connectors=1)
        await _settle(hass, cp)
        tx = cp.on_start_transaction(1, "A", 5000).transaction_id
        early = _closing(10, "4900")
        early["sampled_value"][0]["context"] = "Sample.Periodic"
        cp.on_meter_values(1, [early], transaction_id=tx)
        cp.on_stop_transaction(5000, STOP, tx)
    else:
        cp, tx = await _stopped_session(hass)
    cp.post_connect_success = True
    cp.notify_ha = AsyncMock()
    process = cp.process_measurands
    count = 0

    def flaky(*args, **kwargs):
        nonlocal count
        count += 1
        if count == 1:
            raise RuntimeError("temporary")
        return process(*args, **kwargs)

    async def reply(request):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        cp.on_meter_values(1, [_closing(13, "7000")], transaction_id=tx)
        if mode == "transient":
            cp.process_measurands = flaky
        else:
            cp.on_meter_values(1, [_closing(14, voltage=True)], transaction_id=tx)
        if mode == "timeout":
            raise TimeoutError
        return SimpleNamespace(status="Accepted" if mode == "transient" else mode)

    cp.call = reply
    try:
        await cp.trigger_boot_notification()
    except TimeoutError:
        assert mode == "timeout"
    await hass.async_block_till_done()
    assert not cp._failed_boot_samples
    if mode == "transient":
        assert count == 2
    assert cp._metrics[(1, Session.session_energy)].value == 7


@pytest.mark.parametrize(
    "change", ["same", "successor", "generation", "triggered", "early", "persistent"]
)
async def test_boot_retry_ownership(hass, monkeypatch, change):
    """Retry a persistent failure only on the same connection and session."""
    cp, tx = await _stopped_session(hass)
    cp.post_connect_success = True
    cp.notify_ha = AsyncMock()
    process = cp.process_measurands

    def fail(*args):
        raise RuntimeError("unavailable")

    async def reply(request):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        cp.on_meter_values(1, [_closing(13)], transaction_id=tx)
        monkeypatch.setattr(cp, "process_measurands", fail)
        return SimpleNamespace(status="Accepted")

    cp.call = reply
    assert await cp.trigger_boot_notification()
    await hass.async_block_till_done()
    assert 1 in cp._failed_boot_samples
    monkeypatch.setattr(cp, "process_measurands", process)
    if change == "persistent":
        monkeypatch.setattr(cp, "process_measurands", fail)
        cp.triggered_boot_notification = True
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        assert 1 in cp._failed_boot_samples
        monkeypatch.setattr(cp, "process_measurands", process)
    if change == "successor":
        next_id = cp.on_start_transaction(1, "B", 0).transaction_id
        assert 1 not in cp._failed_boot_samples
        assert cp._active_tx[1] == next_id
        return
    if change == "generation":
        cp.charger_generation += 1
    if change == "early":

        async def accepted(request):
            cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
            return SimpleNamespace(status="Accepted")

        cp.call = accepted
        assert await cp.trigger_boot_notification()
    if change == "triggered":
        cp.triggered_boot_notification = True
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
    cp.on_meter_values(1, [_closing(16, voltage=True)], transaction_id=tx)
    assert 1 not in cp._failed_boot_samples
    assert cp._metrics[(1, Session.session_energy)].value == (
        4 if change in ("same", "triggered", "early", "persistent") else 1
    )


async def test_stale_total_cannot_promote_phase(hass):
    """Filtering out an old total must not turn a phase into a new total."""
    cp, tx = await _stopped_session(hass)
    cp.on_meter_values(1, [_closing(18, "7000")], transaction_id=tx)
    older = _closing(16)
    older["sampled_value"].append(
        dict(older["sampled_value"][0], phase="L1", value="1500")
    )
    cp.on_meter_values(1, [older], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 7


@pytest.mark.parametrize("reverse", [False, True])
async def test_split_final_total(hass, reverse):
    """Group boundaries within one timestamp do not determine the final total."""
    cp, tx = await _stopped_session(hass)
    total = _closing(14, "5000")
    del total["sampled_value"][0]["context"]
    phases = _closing(14, "2000")
    phases["sampled_value"][0]["phase"] = "L1"
    phases["sampled_value"].append(
        dict(phases["sampled_value"][0], phase="L2", value="2500")
    )
    cp.on_meter_values(
        1, [total, phases] if reverse else [phases, total], transaction_id=tx
    )
    assert cp._metrics[(1, Session.session_energy)].value == 5


@pytest.mark.parametrize(
    "context,value",
    [
        ("Transaction.Begin", "0"),
        ("Transaction.End", "1e999"),
        ("Sample.Periodic", "9000"),
        ("Sample.Clock", "9000"),
    ],
)
async def test_invalid_total_does_not_mask_l1(hass, context, value):
    """Only usable totals take precedence over a single phase."""
    cp, tx = await _stopped_session(hass)
    group = _closing(14)
    sample = group["sampled_value"][0]
    group["sampled_value"].append(dict(sample, context=context, value=value))
    sample["phase"] = "L1"
    cp.on_meter_values(1, [group], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 4


async def test_closing_energy_keeps_periodic_voltage(hass):
    """The energy cutoff does not invalidate voltage within the same group."""
    cp, tx = await _stopped_session(hass)
    group = _closing(16, voltage=True)
    group["sampled_value"][0]["context"] = "Sample.Periodic"
    group["sampled_value"].extend(_closing(16)["sampled_value"])
    cp.on_meter_values(1, [group], transaction_id=tx)
    assert cp._metrics[(1, "Voltage")].value == 231
    assert cp._metrics[(1, Session.session_energy)].value == 4


async def test_reset_clock_keeps_earlier_energy(hass):
    """A later voltage-only end cannot replace energy on the new clock."""
    cp, tx = await _stopped_session(hass)
    cp.post_connect_success = True
    cp.notify_ha = AsyncMock()
    cp.on_meter_values(1, [_closing(18, "9000")], transaction_id=tx)

    async def reply(request):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        cp.on_meter_values(1, [_closing(13, "7000")], transaction_id=tx)
        cp.on_meter_values(1, [_closing(14, voltage=True)], transaction_id=tx)
        return SimpleNamespace(status="Rejected")

    cp.call = reply
    assert not await cp.trigger_boot_notification()
    await hass.async_block_till_done()
    assert cp._metrics[(1, Session.session_energy)].value == 7
    assert cp._metrics[(1, "Voltage")].value == 231


async def test_stale_end_does_not_resume_on_voltage(hass):
    """Filtering the end context cannot make voltage evidence of a restart."""
    cp, tx = await _stopped_session(hass)
    group = _closing(16, voltage=True)
    group["sampled_value"][0]["context"] = "Sample.Periodic"
    group["sampled_value"].extend(_closing(16)["sampled_value"])
    newer = _closing(18, "7000")
    del newer["sampled_value"][0]["context"]
    cp.on_meter_values(1, [group, newer], transaction_id=tx)
    assert not cp._active_tx.get(1)
    assert cp._metrics[(1, Session.session_energy)].value == 7


@pytest.mark.parametrize("value", ["1e999", "invalid"])
async def test_unusable_total_cannot_override_live_phase(hass, value):
    """Invalid totals must not become zero or infinity in the live parser."""
    cp = _mk_cp(hass, connectors=1)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "A", 0).transaction_id
    group = _closing(10)
    sample = group["sampled_value"][0]
    group["sampled_value"].append(dict(sample, context="Sample.Clock", value=value))
    sample.update(phase="L1", context="Sample.Periodic")
    cp.on_meter_values(1, [group], transaction_id=tx)
    assert cp._metrics[(1, Session.session_energy)].value == 4


async def test_invalid_phase_cannot_restart_session(hass):
    """A nonfinite phase value cannot establish activity."""
    cp, tx = await _stopped_session(hass)
    group = _closing(18, "1e999")
    group["sampled_value"][0].update(phase="L1", context="Sample.Periodic")
    cp.on_meter_values(1, [group], transaction_id=tx)
    assert not cp._active_tx.get(1)


@pytest.mark.parametrize("kind", ["newer", "same", "failed", "superseded"])
async def test_early_boot_interleaved_end(hass, kind):
    """Order energy separately from voltage during a reset."""
    cp, tx = await _stopped_session(hass)
    cp.post_connect_success = True
    cp.notify_ha = AsyncMock()
    process = cp.process_measurands

    def fail(*args):
        raise RuntimeError("unavailable")

    async def reply(request):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        cp.on_meter_values(1, [_closing(13, "7000")], transaction_id=tx)
        if kind == "newer":
            cp.on_meter_values(1, [_closing(16, "9000")], transaction_id=tx)
        else:
            cp.on_meter_values(
                1,
                [_closing(13 if kind == "same" else 14, voltage=True)],
                transaction_id=tx,
            )
        if kind in ("failed", "superseded"):
            cp.process_measurands = fail
        return SimpleNamespace(status="Rejected")

    cp.call = reply
    assert not await cp.trigger_boot_notification()
    await hass.async_block_till_done()
    if kind in ("failed", "superseded"):

        def newer_only(*args, **kwargs):
            if any(sample.value != 9000 for bucket in args[0] for sample in bucket):
                raise RuntimeError("stale")
            return process(*args, **kwargs)

        cp.process_measurands = newer_only
        cp.on_meter_values(
            1, [_closing(16 if kind == "superseded" else 14, "9000")], transaction_id=tx
        )
        cp.process_measurands = process
        [pending] = cp._failed_boot_samples[1][3]
        assert pending["sampled_value"][0]["measurand"] == "Voltage"
        assert cp._replay_boot_sample(1, tx)
        assert not cp._failed_boot_samples
    if kind == "superseded":
        # A newer confirmed end also rules out stale voltage on replay.
        assert cp._metrics[(1, "Voltage")].value is None
    elif kind != "newer":
        assert cp._metrics[(1, "Voltage")].value == 231
    assert cp._metrics[(1, Session.session_energy)].value == (
        7 if kind == "same" else 9
    )


@pytest.mark.parametrize("with_voltage", [False, True])
async def test_supersede_failed_energy_only(hass, with_voltage):
    """Replacing buffered energy keeps any unprocessed telemetry in the bucket."""
    cp, tx = await _stopped_session(hass)
    process = cp.process_measurands
    old = _closing(16, "7000")
    if with_voltage:
        old["sampled_value"].extend(_closing(16, voltage=True)["sampled_value"])
    cp._failed_boot_samples[1] = (
        cp._session_tokens.get(1),
        cp.charger_generation,
        tx,
        [old],
    )

    def fail_old(values, *args):
        if any(s.value == 7000 for bucket in values for s in bucket):
            raise RuntimeError("unavailable")
        return process(values, *args)

    cp.process_measurands = fail_old
    cp.on_meter_values(1, [_closing(16, "9000")], transaction_id=tx)
    assert (1 in cp._failed_boot_samples) == with_voltage
    cp.process_measurands = process
    assert cp._replay_boot_sample(1, tx)
    assert not cp._failed_boot_samples
    assert cp._metrics[(1, Session.session_energy)].value == 9
    if with_voltage:
        assert cp._metrics[(1, "Voltage")].value == 231


@pytest.mark.parametrize("response", ["Accepted", "Rejected"])
@pytest.mark.parametrize("order", ["together", "split", "reverse", "phases"])
async def test_boot_phase_fragments(hass, response, order):
    """Preserve phase identity until the trigger resolves."""
    cp, tx = await _stopped_session(hass)
    cp.post_connect_success = True
    cp.notify_ha = AsyncMock()

    async def reply(request):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        if order == "phases":
            cp.on_meter_values(1, [_closing(13)], transaction_id=tx)
        groups = []
        for phase, value in [("L1", "2000"), ("L2", "2500"), (None, "5000")]:
            group = _closing(14, value)
            if phase:
                group["sampled_value"][0]["phase"] = phase
            elif order == "phases":
                continue
            else:
                del group["sampled_value"][0]["context"]
            groups.append(group)
        if order == "reverse":
            groups.reverse()
        for batch in [groups] if order == "together" else [[g] for g in groups]:
            cp.on_meter_values(1, batch, transaction_id=tx)
        return SimpleNamespace(status=response)

    cp.call = reply
    await cp.trigger_boot_notification()
    await hass.async_block_till_done()
    assert not cp._active_tx.get(1)
    if order != "phases":
        assert cp._metrics[(1, Session.session_energy)].value == 5
    else:
        assert cp._metrics[(1, Session.session_energy)].value == 4


@pytest.mark.parametrize("energy_first", [False, True])
async def test_boot_group_budget(hass, energy_first):
    """Retries are idempotent and distinct samples cannot grow without bound."""
    cp, tx = await _stopped_session(hass)
    cp.post_connect_success = True

    async def reply(request):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        repeated = _closing(14, voltage=not energy_first)
        for _ in range(8):
            cp.on_meter_values(1, [repeated], transaction_id=tx)
        assert len(next(iter(cp._boot_samples.values()))[2][0]["sampled_value"]) == 1
        group = _closing(14, voltage=True)
        group["sampled_value"] = [
            dict(group["sampled_value"][0], value=str(n)) for n in range(100)
        ]
        cp.on_meter_values(1, [group], transaction_id=tx)
        if not energy_first:
            cp.on_meter_values(1, [_closing(14)], transaction_id=tx)
        for buffer in (cp._boot_samples, cp._boot_registers):
            assert len(next(iter(buffer.values()))[2][0]["sampled_value"]) <= 64
        return SimpleNamespace(status="Accepted")

    cp.call = reply
    assert await cp.trigger_boot_notification()
    await hass.async_block_till_done()
    assert cp._metrics[(1, Session.session_energy)].value == 4


async def test_invalid_register_scan(hass, monkeypatch):
    """Malformed values share one availability check per bucket."""
    cp = _mk_cp(hass)
    await _settle(hass, cp)
    tx = cp.on_start_transaction(1, "A", 0).transaction_id
    usable = cp._usable_register
    calls = 0

    def counted(sample):
        nonlocal calls
        calls += 1
        return usable(sample)

    monkeypatch.setattr(cp, "_usable_register", counted)
    group = _meter_values(tx, value="")["meter_value"][0]
    group["sampled_value"] *= 6
    cp.on_meter_values(1, [group], transaction_id=tx)
    assert 0 < calls <= 6
    assert cp._metrics[(1, Session.session_energy)].value == 0
    cp.on_meter_values(
        1, [_meter_values(tx, value="4500")["meter_value"][0]], transaction_id=tx
    )
    assert cp._metrics[(1, Session.session_energy)].value == 4.5


@pytest.mark.parametrize("timeout", [True, False])
async def test_context_free_total_cannot_displace_activity(hass, timeout):
    """Only dated activity may reopen a session after a clock reset."""
    cp, tx = await _stopped_session(hass)
    cp.post_connect_success = True
    cp.notify_ha = AsyncMock()

    async def reply(request):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        periodic = _closing(13)
        periodic["sampled_value"][0]["context"] = "Sample.Periodic"
        cp.on_meter_values(1, [periodic], transaction_id=tx)
        aggregate = _closing(14)
        del aggregate["sampled_value"][0]["context"]
        cp.on_meter_values(1, [aggregate], transaction_id=tx)
        if timeout:
            raise TimeoutError
        return SimpleNamespace(status="Rejected")

    cp.call = reply
    if timeout:
        with pytest.raises(TimeoutError):
            await cp.trigger_boot_notification()
    else:
        assert not await cp.trigger_boot_notification()
    await hass.async_block_till_done()
    assert cp._active_tx[1] == tx


@pytest.mark.parametrize("timeout", [True, False])
@pytest.mark.parametrize("reserved", [False, True])
async def test_boot_budget_preserves_end_marker(hass, timeout, reserved):
    """A full telemetry buffer must not hide a matching end."""
    cp, tx = await _stopped_session(hass)
    cp.post_connect_success = True
    cp.notify_ha = AsyncMock()

    async def reply(request):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        group = _closing(14, voltage=not reserved)
        sample = group["sampled_value"][0]
        if reserved:
            contexts = (
                "Sample.Periodic",
                "Sample.Clock",
                "Trigger",
                "Other",
                "Interruption.Begin",
                "Interruption.End",
            )
            phases = (
                "L1",
                "L2",
                "L3",
                "N",
                "L1-N",
                "L2-N",
                "L3-N",
                "L1-L2",
                "L2-L3",
                "L3-L1",
            )
            group["sampled_value"] = [
                dict(sample, context=context, **phase)
                for context in contexts
                for phase in [{}, *({"phase": name} for name in phases)]
            ][:64]
        else:
            group["sampled_value"] = [
                dict(sample, context="Sample.Periodic", value=str(n)) for n in range(64)
            ]
        cp.on_meter_values(1, [group], transaction_id=tx)
        cp.on_meter_values(1, [_closing(14, voltage=True)], transaction_id=tx)
        buffered = next(iter(cp._boot_samples.values()))[2][0]["sampled_value"]
        assert len(buffered) == 64
        if timeout:
            raise TimeoutError
        return SimpleNamespace(status="Rejected")

    cp.call = reply
    if timeout:
        with pytest.raises(TimeoutError):
            await cp.trigger_boot_notification()
    else:
        assert not await cp.trigger_boot_notification()
    await hass.async_block_till_done()
    assert not cp._active_tx.get(1)
    assert cp._metrics[(1, "Voltage")].value == 231


@pytest.mark.parametrize("case", ["voltage", "interleaved", "unmarked"])
async def test_boot_requires_closing_energy(hass, case):
    """Neither unrelated telemetry nor a delayed phase replaces a valid end."""
    cp, tx = await _stopped_session(hass)
    cp.post_connect_success = True

    async def reply(request):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        cp.on_meter_values(1, [_closing(12)], transaction_id=tx)
        if case == "voltage":
            group = _closing(14, "5000")
            del group["sampled_value"][0]["context"]
            group["sampled_value"].extend(_closing(14, voltage=True)["sampled_value"])
            cp.on_meter_values(1, [group], transaction_id=tx)
        else:
            for phase in ("L2", None, "L1"):
                group = _closing(13 if phase else 14, "2000")
                if phase:
                    group["sampled_value"][0]["phase"] = phase
                elif case == "unmarked":
                    del group["sampled_value"][0]["context"]
                else:
                    group["sampled_value"][0]["context"] = "Sample.Periodic"
                cp.on_meter_values(1, [group], transaction_id=tx)
        return SimpleNamespace(status="Accepted")

    cp.call = reply
    assert await cp.trigger_boot_notification()
    await hass.async_block_till_done()
    assert cp._metrics[(1, Session.session_energy)].value == 4
    assert not cp._active_tx.get(1)


@pytest.mark.parametrize(
    ("value", "unit", "expected"), [("5000", "Wh", 5), ("6", "kWh", 6), ("3", "kWh", 4)]
)
async def test_full_boot_buffer_energy_priority(hass, value, unit, expected):
    """The parser's best register must survive a full timestamp group."""
    cp, tx = await _stopped_session(hass)
    cp.post_connect_success = True

    async def reply(request):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        group = _closing(14)
        voltage = _closing(14, voltage=True)["sampled_value"][0]
        group["sampled_value"].extend(dict(voltage, value=str(n)) for n in range(63))
        cp.on_meter_values(1, [group], transaction_id=tx)
        later = _closing(14, value)
        later["sampled_value"][0]["unit"] = unit
        cp.on_meter_values(1, [later], transaction_id=tx)
        return SimpleNamespace(status="Accepted")

    cp.call = reply
    assert await cp.trigger_boot_notification()
    await hass.async_block_till_done()
    assert cp._metrics[(1, Session.session_energy)].value == expected


@pytest.mark.parametrize("timeout", [True, False])
async def test_reset_voltage_does_not_confirm_unmarked_total(hass, timeout):
    """Separate voltage and unmarked energy cannot replace a known end."""
    cp, tx = await _stopped_session(hass)
    cp.post_connect_success = True
    cp.notify_ha = AsyncMock()

    async def reply(request):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        cp.on_meter_values(1, [_closing(13)], transaction_id=tx)
        total = _closing(14, "5000")
        del total["sampled_value"][0]["context"]
        cp.on_meter_values(1, [total], transaction_id=tx)
        cp.on_meter_values(1, [_closing(14, voltage=True)], transaction_id=tx)
        if timeout:
            raise TimeoutError
        return SimpleNamespace(status="Rejected")

    cp.call = reply
    if timeout:
        with pytest.raises(TimeoutError):
            await cp.trigger_boot_notification()
    else:
        assert not await cp.trigger_boot_notification()
    await hass.async_block_till_done()
    assert cp._metrics[(1, Session.session_energy)].value == 4
    assert cp._metrics[(1, "Voltage")].value == 231


@pytest.mark.parametrize("accepted", [False, True])
async def test_previous_failure_waits_for_trigger_outcome(hass, accepted):
    """Only a confirmed requested boot may carry failures to another generation."""
    cp, tx = await _stopped_session(hass)
    cp.post_connect_success = True
    cp.notify_ha = AsyncMock()
    process = cp.process_measurands

    def fail(*args):
        raise RuntimeError("unavailable")

    async def first(request):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        cp.on_meter_values(1, [_closing(13)], transaction_id=tx)
        cp.process_measurands = fail
        return SimpleNamespace(status="Rejected")

    async def second(request):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        assert 1 in cp._failed_boot_samples
        return SimpleNamespace(status="Accepted" if accepted else "Rejected")

    cp.call = first
    assert not await cp.trigger_boot_notification()
    await hass.async_block_till_done()
    cp.call = second
    assert await cp.trigger_boot_notification() == accepted
    assert (1 in cp._failed_boot_samples) == accepted
    cp.process_measurands = process
    cp.on_meter_values(1, [_closing(16, voltage=True)], transaction_id=tx)
    await hass.async_block_till_done()
    assert cp._metrics[(1, Session.session_energy)].value == (4 if accepted else 1)


@pytest.mark.parametrize("timeout", [True, False])
async def test_boot_end_beats_periodic_total(hass, timeout):
    """Select the isolated closing phase before a simultaneous periodic total."""
    cp, tx = await _stopped_session(hass)
    cp.post_connect_success = True
    cp.notify_ha = AsyncMock()

    async def reply(request):
        cp.on_boot_notification(charge_point_vendor="A", charge_point_model="B")
        end = _closing(14)
        end["sampled_value"][0]["phase"] = "L1"
        periodic = _closing(14, "9000")
        periodic["sampled_value"][0]["context"] = "Sample.Periodic"
        cp.on_meter_values(1, [end, periodic], transaction_id=tx)
        if timeout:
            raise TimeoutError
        return SimpleNamespace(status="Rejected")

    cp.call = reply
    if timeout:
        with pytest.raises(TimeoutError):
            await cp.trigger_boot_notification()
    else:
        assert not await cp.trigger_boot_notification()
    await hass.async_block_till_done()
    assert cp._metrics[(1, Session.session_energy)].value == 4
    assert not cp._active_tx.get(1)


@pytest.mark.parametrize(
    "phases,expected",
    [((), 3.5), (("L1",), 3.5), (("L1-N",), 3.5), (("L2",), 4), (("L1", "L2"), 4)],
)
async def test_exact_owner_closing_register(hass, phases, expected):
    """Only a closing total at the stop time takes precedence over meterStop."""
    cp = await pending(hass)
    cp._metrics[(3, Session.meter_start)].value = 1.0
    sample(cp, 3)
    assert cp._active_tx[3] == 4242
    groups = []
    for phase in phases or (None,):
        group = _closing(15, "4500")
        if phase:
            group["sampled_value"][0]["phase"] = phase
        groups.append(group)
    cp.on_meter_values(3, groups, transaction_id=4242)
    await hass.async_block_till_done()
    assert not cp._active_tx[3]
    assert cp._metrics[(3, Session.session_energy)].value == pytest.approx(expected)


@pytest.mark.parametrize("split", [True, False])
async def test_exact_owner_mixed_closing_register(hass, split):
    """Do not publish a periodic register instead of a simultaneous closing L1."""
    cp = await pending(hass)
    cp._metrics[(3, Session.meter_start)].value = 1.0
    sample(cp, 3)
    end = _closing(15, "4500")
    end["sampled_value"][0]["phase"] = "L1"
    periodic = _closing(15, "9000")
    periodic["sampled_value"][0]["context"] = "Sample.Periodic"
    if not split:
        end["sampled_value"].extend(periodic["sampled_value"])
    cp.on_meter_values(3, [end, periodic] if split else [end], transaction_id=4242)
    await hass.async_block_till_done()
    assert cp._metrics[(3, Session.session_energy)].value == pytest.approx(3.5)


@pytest.mark.parametrize("reverse", [False, True])
async def test_exact_owner_keeps_total_and_phase(hass, reverse):
    """Preserve the complete register and its phase breakdown in either order."""
    cp = await pending(hass)
    cp._metrics[(3, Session.meter_start)].value = 1.0
    sample(cp, 3)
    phase = _closing(15, "1500")
    phase["sampled_value"][0]["phase"] = "L2"
    groups = [phase, _closing(15, "4500")]
    earlier = _closing(14, "1000")
    earlier["sampled_value"][0].update(phase="L2", context="Sample.Periodic")
    earlier["sampled_value"].append(
        {"phase": "L3", "value": "1000", "context": "Sample.Periodic"}
    )
    cp.on_meter_values(
        3, [earlier, *(groups[::-1] if reverse else groups)], transaction_id=4242
    )
    await hass.async_block_till_done()
    register = cp._metrics[(3, "Energy.Active.Import.Register")]
    assert register.value == pytest.approx(4.5)
    assert "L3" not in register.extra_attr
    assert register.extra_attr["L2"] == pytest.approx(1.5)
    assert register.extra_attr["unit"] == "kWh"
    assert cp._metrics[(3, Session.session_energy)].value == pytest.approx(3.5)


@pytest.mark.parametrize(
    "field,value", [("unit", "A"), ("format", "SignedData"), ("value", "")]
)
@pytest.mark.parametrize("phase", ["L1", None])
async def test_exact_owner_invalid_phase_total(hass, field, value, phase):
    """Use meterStop when the register cannot be decoded as energy."""
    cp = await pending(hass)
    cp._metrics[(3, Session.meter_start)].value = 1.0
    sample(cp, 3)
    end = _closing(15, "4500")
    register = cp._metrics[(3, "Energy.Active.Import.Register")]
    before = register.value, register.unit
    end["sampled_value"][0][field] = value
    if phase:
        end["sampled_value"][0]["phase"] = phase
    cp.on_meter_values(3, [end], transaction_id=4242)
    await hass.async_block_till_done()
    assert cp._metrics[(3, Session.session_energy)].value == pytest.approx(4)
    assert (register.value, register.unit) == before


async def test_exact_owner_invalid_secondary_phase(hass):
    """An invalid secondary phase must not mask a valid single-phase end."""
    cp = await pending(hass)
    cp._metrics[(3, Session.meter_start)].value = 1.0
    sample(cp, 3)
    end = _closing(15, "4500")
    end["sampled_value"][0]["phase"] = "L1"
    end["sampled_value"].append(dict(end["sampled_value"][0], phase="L2", unit="A"))
    cp.on_meter_values(3, [end], transaction_id=4242)
    await hass.async_block_till_done()
    assert cp._metrics[(3, Session.session_energy)].value == pytest.approx(3.5)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("split", [False, True])
async def test_exact_owner_meter_location(hass, reverse, split):
    """Select the outlet independently of inlet order and group boundaries."""
    cp = await pending(hass)
    cp._metrics[(3, Session.meter_start)].value = 1.0
    sample(cp, 3)
    groups = [_closing(15, "4500"), _closing(15, "9000")]
    groups[0]["sampled_value"][0].update(location="Outlet", phase="L1")
    groups[1]["sampled_value"][0]["location"] = "Inlet"
    if reverse:
        groups.reverse()
    if not split:
        groups[0]["sampled_value"].extend(groups.pop()["sampled_value"])
    cp.on_meter_values(3, groups, transaction_id=4242)
    await hass.async_block_till_done()
    assert cp._metrics[(3, Session.session_energy)].value == pytest.approx(3.5)


async def test_exact_owner_newer_phase(hass):
    """A later closing group supersedes the phase at the stop boundary."""
    cp = await pending(hass)
    cp._metrics[(3, Session.meter_start)].value = 1.0
    sample(cp, 3)
    first, last = _closing(15, "1500"), _closing(16, "2000")
    for group in (first, last):
        group["sampled_value"][0]["phase"] = "L2"
    cp.on_meter_values(3, [first, _closing(15, "4500"), last], transaction_id=4242)
    await hass.async_block_till_done()
    attrs = cp._metrics[(3, "Energy.Active.Import.Register")].extra_attr
    assert attrs["L2"] == (2 if attrs["unit"] == "kWh" else 2000)


@pytest.mark.parametrize("reverse", [False, True])
async def test_exact_owner_split_low_phase(hass, reverse):
    """A low first leg of a multiphase end must not change reporting mode."""
    cp = await pending(hass)
    cp._metrics[(3, Session.meter_start)].value = 1.0
    sample(cp, 3)
    groups = [_closing(15, "500"), _closing(15, "4500")]
    for phase, group in zip(("L1", "L2"), groups, strict=True):
        group["sampled_value"][0]["phase"] = phase
    cp.on_meter_values(3, groups[::-1] if reverse else groups, transaction_id=4242)
    await hass.async_block_till_done()
    assert cp._metrics[(3, Session.session_energy)].value == pytest.approx(4)


async def test_signed_end_does_not_move_cutoff(hass):
    """An undecoded final reading must not exclude an earlier usable one."""
    cp, tx = await _stopped_session(hass)
    invalid = _closing(18, "9000")
    invalid["sampled_value"][0]["format"] = "SignedData"
    cp.on_meter_values(1, [invalid], transaction_id=tx)
    cp.on_meter_values(1, [_closing(17, "7000")], transaction_id=tx)
    await hass.async_block_till_done()
    assert cp._metrics[(1, Session.session_energy)].value == pytest.approx(7)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("other_location", [False, True])
async def test_exact_owner_phase_units_and_locations(hass, reverse, other_location):
    """Sum only comparable legs and convert each leg before adding."""
    cp = await pending(hass)
    cp._metrics[(3, Session.meter_start)].value = 1.0
    sample(cp, 3)
    groups = [_closing(15, "1500"), _closing(15, "2.5")]
    groups[0]["sampled_value"][0].update(phase="L3", location="Outlet")
    groups[1]["sampled_value"][0].update(
        phase="L2", unit="kWh", location="Inlet" if other_location else "Outlet"
    )
    cp.on_meter_values(3, groups[::-1] if reverse else groups, transaction_id=4242)
    await hass.async_block_till_done()
    register = cp._metrics[(3, "Energy.Active.Import.Register")]
    assert register.unit == "kWh"
    assert register.value == pytest.approx(1.5 if other_location else 4)
    assert register.extra_attr["L3"] == pytest.approx(1.5)
    assert ("L2" in register.extra_attr) == (not other_location)
    assert cp._metrics[(3, Session.session_energy)].value == pytest.approx(4)


@pytest.mark.parametrize("voltage", ["231", ""])
async def test_exact_owner_voltage_is_not_phase_energy(hass, voltage):
    """Keep simultaneous voltage telemetry out of the energy breakdown."""
    cp = await pending(hass)
    cp._metrics[(3, Session.meter_start)].value = 1.0
    sample(cp, 3)
    end = _closing(15, "1500")
    end["sampled_value"][0]["phase"] = "L2"
    end["sampled_value"].append(
        {
            "context": "Transaction.End",
            "measurand": "Voltage",
            "unit": "V",
            "phase": "L1",
            "value": voltage,
        }
    )
    cp.on_meter_values(3, [end], transaction_id=4242)
    await hass.async_block_till_done()
    attrs = cp._metrics[(3, "Energy.Active.Import.Register")].extra_attr
    assert "L1" not in attrs
    assert attrs["L2"] == pytest.approx(1.5)
    assert cp._metrics[(3, Session.session_energy)].value == pytest.approx(4)
