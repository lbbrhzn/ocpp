"""Test additional chargepoint paths."""

import asyncio
import contextlib
from types import SimpleNamespace

import pytest
import websockets
from websockets.protocol import State


from custom_components.ocpp.chargepoint import ChargePoint as BaseCP, MeasurandValue
from custom_components.ocpp.ocppv16 import ChargePoint as CPv16
from custom_components.ocpp.const import DEFAULT_MEASURAND, DOMAIN
from unittest.mock import MagicMock, AsyncMock
from ocpp.v16.enums import Measurand, Phase

# Reuse the client helpers & fixtures from your main v16 test module.
from .test_charge_point_v16 import wait_ready, ChargePoint


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "setup_config_entry",
    [{"port": 9410, "cp_id": "CP_cov_base_defaults", "cms": "cms_services"}],
    indirect=True,
)
@pytest.mark.parametrize("cp_id", ["CP_cov_base_defaults"])
@pytest.mark.parametrize("port", [9410])
async def test_base_default_methods_return_values(
    hass, socket_enabled, cp_id, port, setup_config_entry, monkeypatch
):
    """Covers 299, 307, 315, 413, 417, 425, 429, 433, 451–453, 455–457: base defaults & no-op behaviors."""
    cs = setup_config_entry
    async with websockets.connect(
        f"ws://127.0.0.1:{port}/{cp_id}", subprotocols=["ocpp1.6"]
    ) as ws:
        client = ChargePoint(f"{cp_id}_client", ws)
        task = asyncio.create_task(client.start())
        try:
            await client.send_boot_notification()
            await wait_ready(cs.charge_points[cp_id])
            srv = cs.charge_points[cp_id]

            # Use the base-class implementations explicitly to cover the base lines,
            # even though v16 overrides some of these.
            assert (
                await BaseCP.get_number_of_connectors(srv) == srv.num_connectors
            )  # L299
            assert await BaseCP.get_supported_measurands(srv) == ""  # L307
            assert (
                await BaseCP.get_supported_features(srv) == 0
            )  # L315 (prof.NONE is 0)

            assert await BaseCP.set_availability(srv, True) is False  # L413
            assert await BaseCP.start_transaction(srv, 1) is False  # L417
            assert await BaseCP.stop_transaction(srv) is False  # L425
            assert await BaseCP.reset(srv) is False  # L429
            assert await BaseCP.unlock(srv, 1) is False  # L433

            assert await BaseCP.get_configuration(srv, "Foo") is None  # L451–453
            assert await BaseCP.configure(srv, "Foo", "Bar") is None  # L455–457
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await ws.close()


@pytest.mark.timeout(5)
@pytest.mark.parametrize(
    "setup_config_entry",
    [{"port": 9413, "cp_id": "CP_cov_handle_call", "cms": "cms_services"}],
    indirect=True,
)
@pytest.mark.parametrize("cp_id", ["CP_cov_handle_call"])
@pytest.mark.parametrize("port", [9413])
async def test_handle_call_notimplemented_sends_call_error(
    hass, socket_enabled, cp_id, port, setup_config_entry, monkeypatch
):
    """Covers 520–526: wrapper catches ocpp.exceptions.NotImplementedError and sends CallError JSON."""
    cs = setup_config_entry
    async with websockets.connect(
        f"ws://127.0.0.1:{port}/{cp_id}", subprotocols=["ocpp1.6"]
    ) as ws:
        client = ChargePoint(f"{cp_id}_client", ws)
        task = asyncio.create_task(client.start())
        try:
            await client.send_boot_notification()
            await wait_ready(cs.charge_points[cp_id])
            srv = cs.charge_points[cp_id]

            # Patch the exact base alias used by the subclass, and raise the *OCPP* NotImplementedError.
            import custom_components.ocpp.chargepoint as cp_mod
            from ocpp.exceptions import NotImplementedError as OcppNotImplementedError

            async def boom(self, msg):
                # Raise the OCPP exception class that the wrapper actually catches.
                raise OcppNotImplementedError(details={"cause": "nyi"})

            captured = {"payload": None}

            async def fake_send(self, payload):
                # _handle_call builds a JSON string via to_json(), then calls _send(...)
                captured["payload"] = (
                    payload.to_json() if hasattr(payload, "to_json") else payload
                )

            # Patch on the cp alias (the base class your subclass imports as `cp`).
            monkeypatch.setattr(cp_mod.cp, "_handle_call", boom, raising=True)
            monkeypatch.setattr(cp_mod.cp, "_send", fake_send, raising=True)

            class Msg:
                """Minimal message stub compatible with msg.create_call_error(e)."""

                def create_call_error(self, *_, **__):
                    from types import SimpleNamespace

                    # Return an object with to_json() so wrapper turns it into a JSON string.
                    return SimpleNamespace(to_json=lambda: '{"error":"NotImplemented"}')

            # Invoke: the wrapper should catch the OCPP NotImplementedError and call _send with JSON.
            await srv._handle_call(Msg())

            assert captured["payload"] == '{"error":"NotImplemented"}'
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await ws.close()


@pytest.mark.timeout(5)
@pytest.mark.parametrize(
    "setup_config_entry",
    [{"port": 9414, "cp_id": "CP_cov_run_paths", "cms": "cms_services"}],
    indirect=True,
)
@pytest.mark.parametrize("cp_id", ["CP_cov_run_paths"])
@pytest.mark.parametrize("port", [9414])
async def test_run_handles_timeout_and_other_exception(
    hass, socket_enabled, cp_id, port, setup_config_entry, monkeypatch
):
    """Covers 537 and 540–541: run() swallows TimeoutError and logs other exceptions, then stops."""
    cs = setup_config_entry
    async with websockets.connect(
        f"ws://127.0.0.1:{port}/{cp_id}", subprotocols=["ocpp1.6"]
    ) as ws:
        client = ChargePoint(f"{cp_id}_client", ws)
        task = asyncio.create_task(client.start())
        try:
            await client.send_boot_notification()
            await wait_ready(cs.charge_points[cp_id])
            srv = cs.charge_points[cp_id]

            # srv.run() below is called directly (bypassing start()) to exercise
            # its exception-handling paths in isolation. That overwrites
            # srv.tasks, so the original start()/monitor_connection() tasks
            # from the real connection would otherwise never get cancelled
            # (gather() does not cancel siblings when one raises). Keep a
            # reference so they can be cleaned up explicitly in `finally`.
            original_tasks = list(srv.tasks)

            stopped = {"count": 0}

            async def fake_stop_session(session):
                """Count finalization of the runner's captured session."""
                stopped["count"] += 1

            monkeypatch.setattr(srv, "_stop_session", fake_stop_session, raising=True)

            async def raises_timeout():
                await asyncio.sleep(0)
                raise TimeoutError("simulated")

            async def raises_other():
                await asyncio.sleep(0)
                raise ValueError("simulated")

            # TimeoutError path -> should be swallowed (L537) and then stop() called.
            await srv.run([raises_timeout()])
            assert stopped["count"] >= 1

            # Other exception path -> should be logged via L540–541 and then stop() called again.
            await srv.run([raises_other()])
            assert stopped["count"] >= 2
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            for original_task in original_tasks:
                original_task.cancel()
            for original_task in original_tasks:
                with contextlib.suppress(asyncio.CancelledError):
                    await original_task
            await ws.close()


@pytest.mark.timeout(5)
@pytest.mark.parametrize(
    "setup_config_entry",
    [{"port": 9415, "cp_id": "CP_cov_update_early", "cms": "cms_services"}],
    indirect=True,
)
@pytest.mark.parametrize("cp_id", ["CP_cov_update_early"])
@pytest.mark.parametrize("port", [9415])
async def test_update_returns_early_when_root_device_missing(
    hass, socket_enabled, cp_id, port, setup_config_entry, monkeypatch
):
    """Covers 602: update() returns early if the root device cannot be found in the device registry."""
    cs = setup_config_entry
    async with websockets.connect(
        f"ws://127.0.0.1:{port}/{cp_id}", subprotocols=["ocpp1.6"]
    ) as ws:
        client = ChargePoint(f"{cp_id}_client", ws)
        task = asyncio.create_task(client.start())
        try:
            await client.send_boot_notification()
            await wait_ready(cs.charge_points[cp_id])
            srv = cs.charge_points[cp_id]

            # Fake registries: no device returned. The fakes implement only
            # what update() itself touches - patching the shared helper
            # modules swaps the registries for ALL of Home Assistant, so the
            # patches must not outlive this block. Left installed (as they
            # were until HA 2026.8), core's config-entry teardown hits the
            # fakes and fails on registry surface they don't implement.
            import custom_components.ocpp.chargepoint as mod

            class FakeDR:
                """Fake DR: only what update()'s early-return path touches."""

                def async_get_device(self, identifiers):
                    return None

                def async_get_devices(
                    self, *, identifiers=None, connections=None, config_entry_id=None
                ):
                    dev = self.async_get_device(identifiers)
                    return [dev] if dev is not None else []

                @property
                def devices(self):
                    """Fake devices."""
                    return {}

            class FakeER:
                """Fake ER: only ever passed to the patched entries_for_device."""

            def fake_entries_for_device(_er, _dev_id):
                # No entities to update; the loop is exercised anyway.
                return []

            dispatched = []

            # Patch HA helpers & dispatcher for the update() call only.
            # Still a module-global patch while it lasts: any concurrent HA
            # task that resolves a registry inside this await sees the fakes.
            originals = (
                mod.device_registry.async_get,
                mod.entity_registry.async_get,
                mod.entity_registry.async_entries_for_device,
                mod.async_dispatcher_send,
            )
            with monkeypatch.context() as mp:
                mp.setattr(
                    mod.device_registry, "async_get", lambda _: FakeDR(), raising=True
                )
                mp.setattr(
                    mod.entity_registry, "async_get", lambda _: FakeER(), raising=True
                )
                mp.setattr(
                    mod.entity_registry,
                    "async_entries_for_device",
                    fake_entries_for_device,
                    raising=True,
                )
                mp.setattr(
                    mod,
                    "async_dispatcher_send",
                    lambda _hass, _sig, payload: dispatched.append(payload),
                    raising=True,
                )

                # Should exit early without error (L602).
                await srv.update(srv.settings.cpid)

            # The leak guard: on the pinned harness the fakes are harmless at
            # teardown, so nothing else fails if this scoping regresses. The
            # helpers being restored right here is the actual contract.
            assert originals == (
                mod.device_registry.async_get,
                mod.entity_registry.async_get,
                mod.entity_registry.async_entries_for_device,
                mod.async_dispatcher_send,
            )
            # Early return means no dispatch at all - not an empty one.
            assert dispatched == []
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await ws.close()


@pytest.mark.timeout(5)
@pytest.mark.parametrize(
    "setup_config_entry",
    [{"port": 9416, "cp_id": "CP_cov_update_walk", "cms": "cms_services"}],
    indirect=True,
)
@pytest.mark.parametrize("cp_id", ["CP_cov_update_walk"])
@pytest.mark.parametrize("port", [9416])
async def test_update_traverses_children_and_skips_visited(
    hass, socket_enabled, cp_id, port, setup_config_entry, monkeypatch
):
    """Covers 612 and 623–624: skips already visited IDs and appends children discovered via via_device_id."""
    cs = setup_config_entry
    async with websockets.connect(
        f"ws://127.0.0.1:{port}/{cp_id}", subprotocols=["ocpp1.6"]
    ) as ws:
        client = ChargePoint(f"{cp_id}_client", ws)
        task = asyncio.create_task(client.start())
        try:
            await client.send_boot_notification()
            await wait_ready(cs.charge_points[cp_id])
            srv = cs.charge_points[cp_id]

            # Build a tiny fake device graph:
            # root -> child (twice in the values() list to create a duplicate push)
            import custom_components.ocpp.chargepoint as mod

            class Dev:
                """Fake Dev."""

                def __init__(self, id, via=None):
                    self.id = id
                    self.via_device_id = via
                    # update() only keeps devices owned by its config entry.
                    self.config_entries = {srv.entry.entry_id}

            root = Dev("root", via=None)
            child = Dev("child", via="root")

            class FakeDR:
                """Fake DR: only what update()'s traversal touches (see above)."""

                def async_get_device(self, identifiers):
                    return root

                def async_get_devices(
                    self, *, identifiers=None, connections=None, config_entry_id=None
                ):
                    dev = self.async_get_device(identifiers)
                    return [dev] if dev is not None else []

            class FakeER:
                """Fake ER: only ever passed to the patched entries_for_device."""

            def ent(entity_id, disabled_by=None):
                return SimpleNamespace(
                    entity_id=entity_id, disabled=False, disabled_by=disabled_by
                )

            # Each device carries one live entity plus one that a filter must
            # drop: root's second entity is registry-disabled (but HAS a
            # state, so only the disabled check can exclude it); child's
            # second is enabled but never gets a state, so only the
            # states-lookup check can exclude it.
            ents_by_dev = {
                "root": [
                    ent("sensor.root_live"),
                    ent("sensor.root_disabled", disabled_by="user"),
                ],
                "child": [ent("sensor.child_live"), ent("sensor.child_nostate")],
            }
            hass.states.async_set("sensor.root_live", "on")
            hass.states.async_set("sensor.root_disabled", "on")
            hass.states.async_set("sensor.child_live", "on")

            entity_lookup_device_ids = []
            dispatched = []

            def fake_entries_for_device(_er, _dev_id):
                entity_lookup_device_ids.append(_dev_id)
                return ents_by_dev.get(_dev_id, [])

            # Patch HA helpers & dispatcher for the update() call only -
            # the module-level patch must not leak into entry teardown.
            # Still a module-global patch while it lasts: any concurrent HA
            # task that resolves a registry inside this await sees the fakes.
            originals = (
                mod.device_registry.async_get,
                mod.device_registry.async_entries_for_config_entry,
                mod.entity_registry.async_get,
                mod.entity_registry.async_entries_for_device,
                mod.async_dispatcher_send,
            )
            with monkeypatch.context() as mp:
                mp.setattr(
                    mod.device_registry, "async_get", lambda _: FakeDR(), raising=True
                )
                # Duplicate the child to force the same ID to be appended
                # twice -> the second pop hits the visited 'continue'.
                mp.setattr(
                    mod.device_registry,
                    "async_entries_for_config_entry",
                    lambda _dr, _entry_id: [root, child, child],
                    raising=True,
                )
                mp.setattr(
                    mod.entity_registry, "async_get", lambda _: FakeER(), raising=True
                )
                mp.setattr(
                    mod.entity_registry,
                    "async_entries_for_device",
                    fake_entries_for_device,
                    raising=True,
                )
                mp.setattr(
                    mod,
                    "async_dispatcher_send",
                    lambda _hass, _sig, payload: dispatched.append(payload),
                    raising=True,
                )

                await srv.update(srv.settings.cpid)

            # The leak guard: on the pinned harness the fakes are harmless at
            # teardown, so nothing else fails if this scoping regresses. The
            # helpers being restored right here is the actual contract.
            assert originals == (
                mod.device_registry.async_get,
                mod.device_registry.async_entries_for_config_entry,
                mod.entity_registry.async_get,
                mod.entity_registry.async_entries_for_device,
                mod.async_dispatcher_send,
            )

            # The traversal appends 'child' twice (neither copy is in
            # 'visited' at append time); the second pop must hit the
            # 'continue', so 'child' gets exactly one registry lookup.
            # This lookup ORDER is a proxy for the visit order - kept
            # because the dispatched payload is a set of entity_ids and
            # cannot see a double visit (same ids re-added change nothing).
            assert entity_lookup_device_ids == ["root", "child"]

            # update()'s actual product: one dispatch carrying exactly the
            # enabled-with-state entities - the disabled and stateless ones
            # must have been dropped by their respective filters.
            assert dispatched == [{"sensor.root_live", "sensor.child_live"}]
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await ws.close()


def _run_update_with_fake_registry(monkeypatch, devices_by_ident):
    """Run ChargePoint.update() against a fake registry keyed by identifier.

    Returns (looked_up, traversed, dispatched): the identifier sets passed to
    async_get_device, the device ids whose entities were collected, and the
    payloads dispatched. The fake mimics the real singular lookup: it returns
    ONE device even when several of the given identifiers match (the first
    match in sorted order stands in for the registry's arbitrary set order).
    """
    import custom_components.ocpp.chargepoint as mod

    entry = SimpleNamespace(entry_id="this_entry")
    fake_hass = SimpleNamespace(states=SimpleNamespace(get=lambda _eid: object()))
    srv = BaseCP(
        "cp_b",
        SimpleNamespace(state=State.CLOSED),
        SimpleNamespace(value="1.6"),
        fake_hass,
        entry,
        SimpleNamespace(
            websocket_ping_interval=0,
            websocket_ping_timeout=0,
            websocket_ping_tries=0,
        ),
        SimpleNamespace(cpid="cp_a"),
    )

    looked_up = []
    traversed = []
    dispatched = []

    class FakeDR:
        """Fake DR: singular lookup only (async_get_devices does not exist)."""

        devices = []

        def async_get_device(self, identifiers):
            looked_up.append(set(identifiers))
            for ident in sorted(identifiers):
                if devices_by_ident.get(ident) is not None:
                    return devices_by_ident[ident]
            return None

    def entries_for_device(_er, dev_id):
        traversed.append(dev_id)
        return [SimpleNamespace(entity_id=f"sensor.{dev_id}", disabled_by=None)]

    with monkeypatch.context() as mp:
        mp.setattr(mod.device_registry, "async_get", lambda _: FakeDR())
        mp.setattr(mod.entity_registry, "async_get", lambda _: object())
        mp.setattr(mod.entity_registry, "async_entries_for_device", entries_for_device)
        mp.setattr(
            mod,
            "async_dispatcher_send",
            lambda _h, _s, payload: dispatched.append(payload),
        )
        asyncio.run(srv.update("cp_a"))
    return looked_up, traversed, dispatched


def _dev(dev_id, *entry_ids):
    return SimpleNamespace(id=dev_id, via_device_id=None, config_entries=set(entry_ids))


CPID_IDENT = (DOMAIN, "cp_a")
ID_IDENT = (DOMAIN, "cp_b")


def test_update_skips_foreign_device_and_uses_second_identifier(monkeypatch):
    """The cpid identifier resolves to another config entry's device: fall back to self.id's."""
    looked_up, traversed, dispatched = _run_update_with_fake_registry(
        monkeypatch,
        {
            CPID_IDENT: _dev("foreign", "other_entry"),
            ID_IDENT: _dev("mine", "this_entry"),
        },
    )
    assert traversed == ["mine"]
    assert dispatched == [{"sensor.mine"}]
    assert looked_up == [{CPID_IDENT}, {ID_IDENT}]


def test_update_prefers_cpid_identifier_when_both_belong_to_entry(monkeypatch):
    """Both identifiers resolve to this entry: cpid wins, deterministically."""
    looked_up, traversed, _ = _run_update_with_fake_registry(
        monkeypatch,
        {
            CPID_IDENT: _dev("by_cpid", "this_entry"),
            ID_IDENT: _dev("by_id", "this_entry"),
        },
    )
    assert traversed == ["by_cpid"]
    assert looked_up == [{CPID_IDENT}]


def test_update_returns_when_no_device_belongs_to_entry(monkeypatch):
    """Every candidate belongs to another entry: nothing is traversed or sent."""
    looked_up, traversed, dispatched = _run_update_with_fake_registry(
        monkeypatch,
        {
            CPID_IDENT: _dev("foreign_a", "other_entry"),
            ID_IDENT: _dev("foreign_b", "other_entry"),
        },
    )
    assert traversed == []
    assert dispatched == []
    assert looked_up == [{CPID_IDENT}, {ID_IDENT}]


def test_update_uses_second_identifier_when_first_resolves_nothing(monkeypatch):
    """The cpid identifier resolves to no device (None): the self.id one is used."""
    looked_up, traversed, _ = _run_update_with_fake_registry(
        monkeypatch, {ID_IDENT: _dev("by_id", "this_entry")}
    )
    assert traversed == ["by_id"]
    assert looked_up == [{CPID_IDENT}, {ID_IDENT}]


@pytest.mark.timeout(5)
async def test_process_measurands_defaults_and_session_energy_v2x(hass, monkeypatch):
    """Covers 830–832, 836, 881–887: default EAIR measurand/unit and Energy.Session handling for 2.x."""
    # Minimal CP instance not bound to a real socket.
    version = SimpleNamespace(value="2.0.1")
    fake_hass = SimpleNamespace(
        async_create_task=lambda c: asyncio.create_task(c),
        helpers=SimpleNamespace(
            entity_component=SimpleNamespace(async_update_entity=lambda eid: None)
        ),
    )
    fake_entry = SimpleNamespace(entry_id="dummy", data={})
    fake_central = SimpleNamespace(
        websocket_ping_interval=0,
        websocket_ping_timeout=0,
        websocket_ping_tries=0,
    )
    fake_settings = SimpleNamespace(cpid="cpid_dummy", response_timeout=10)
    fake_conn = SimpleNamespace(state=State.CLOSED)

    srv = BaseCP(
        "cp_dummy",
        fake_conn,
        version,
        fake_hass,
        fake_entry,
        fake_central,
        fake_settings,
    )
    srv._ocpp_version = "2.0.1"  # ensure 2.x path

    # 1) Missing measurand -> defaults to EAIR; missing unit -> defaults to Wh then normalized to kWh.
    samples1 = [[MeasurandValue(None, 12345.0, None, None, None, None)]]
    srv.process_measurands(
        samples1, is_transaction=True, connector_id=1
    )  # <-- no await

    eair = srv._metrics[(1, "Energy.Active.Import.Register")]
    assert eair.unit == "kWh"
    assert pytest.approx(eair.value, rel=1e-6) == 12.345

    esess = srv._metrics[(1, "Energy.Session")]
    assert esess.unit == "kWh"
    assert (esess.value or 0.0) == 0.0

    # 2) Next periodic EAIR sample increases by 100 Wh -> session delta = 0.1 kWh.
    samples2 = [[MeasurandValue(None, 12445.0, None, None, None, None)]]
    srv.process_measurands(
        samples2, is_transaction=True, connector_id=1
    )  # <-- no await

    eair2 = srv._metrics[(1, "Energy.Active.Import.Register")]
    esess2 = srv._metrics[(1, "Energy.Session")]
    assert pytest.approx(eair2.value, rel=1e-6) == 12.445
    assert pytest.approx(esess2.value or 0.0, rel=1e-6) == 0.1


@pytest.mark.timeout(5)
async def test_session_and_lifetime_eair_distinction(hass):
    """Ensure correct EAIR handling for session vs lifetime readings.

    When the charger reports session energy directly in EAIR:
    - an in-transaction EAIR reading (5000 Wh => 5.0 kWh) updates Energy.Session but NOT the lifetime EAIR metric,
    - a separate non-transaction EAIR reading (123450 Wh => 123.45 kWh) updates the lifetime EAIR metric.

    When the charger does NOT report session energy in EAIR:
    - both an in-transaction EAIR reading and a non-transaction EAIR reading write the lifetime EAIR metric.
    - a single-phase EAIR reading tagged with "L1" has its phase stripped to derive session energy correctly.
    """

    # ------ First scenario: charger reports session energy ------
    # Minimal CP instance not bound to a real socket.
    version = SimpleNamespace(value="1.6")
    fake_hass = SimpleNamespace(
        async_create_task=lambda c: asyncio.create_task(c),
        helpers=SimpleNamespace(
            entity_component=SimpleNamespace(async_update_entity=lambda eid: None)
        ),
    )
    fake_entry = SimpleNamespace(entry_id="dummy", data={})
    fake_central = SimpleNamespace(
        websocket_ping_interval=0,
        websocket_ping_timeout=0,
        websocket_ping_tries=0,
    )
    fake_settings = SimpleNamespace(cpid="cpid_dummy", response_timeout=10)
    fake_conn = SimpleNamespace(state=State.CLOSED)

    srv = BaseCP(
        "cp_dummy",
        fake_conn,
        version,
        fake_hass,
        fake_entry,
        fake_central,
        fake_settings,
    )
    srv._ocpp_version = "1.6"

    # Simulate charger that reports session energy directly (meter_start == 0).
    srv._charger_reports_session_energy = True

    # 1) In-transaction EAIR reading (5000 Wh -> 5.0 kWh).
    tx_samples = [[MeasurandValue(None, 5000.0, None, None, None, None)]]
    srv.process_measurands(tx_samples, is_transaction=True, connector_id=1)

    # Session must be updated to 5.0 kWh, main EAIR must NOT be overwritten by this call.
    sess = srv._metrics[(1, "Energy.Session")]
    main_after_tx = srv._metrics[(1, "Energy.Active.Import.Register")].value
    assert pytest.approx(sess.value, rel=1e-6) == 5.0
    # main might be None or unchanged; ensure it was NOT set to 5.0 by the tx call
    assert pytest.approx(main_after_tx, rel=1e-6) != 5.0

    # 2) Non-transaction EAIR reading representing lifetime meter (123450 Wh -> 123.45 kWh).
    life_samples = [[MeasurandValue(None, 123450.0, None, None, None, None)]]
    srv.process_measurands(life_samples, is_transaction=False, connector_id=1)

    # Now the lifetime EAIR metric must equal 123.45 kWh, and session must still be 5.0 kWh.
    main = srv._metrics[(1, "Energy.Active.Import.Register")]
    sess = srv._metrics[(1, "Energy.Session")]

    assert pytest.approx(main.value, rel=1e-6) == 123.45
    assert main.unit == "kWh"
    assert pytest.approx(sess.value, rel=1e-6) == 5.0
    assert sess.unit == "kWh"

    # ------ Second scenario: charger does NOT report session energy ------
    # New CP instance (clean metrics) to test the other branch.
    srv2 = BaseCP(
        "cp_dummy2",
        fake_conn,
        version,
        fake_hass,
        fake_entry,
        fake_central,
        fake_settings,
    )
    srv2._ocpp_version = "1.6"
    srv2._charger_reports_session_energy = False

    # 1) In-transaction EAIR reading (5000 Wh -> 5.0 kWh) should write lifetime EAIR metric.
    tx_samples2 = [[MeasurandValue(None, 5000.0, None, None, None, None)]]
    srv2.process_measurands(tx_samples2, is_transaction=True, connector_id=1)

    main_after_tx2 = srv2._metrics[(1, "Energy.Active.Import.Register")].value
    # Because charger does NOT report session energy, main should be written with 5.0 kWh.
    assert pytest.approx(main_after_tx2, rel=1e-6) == 5.0

    # 2) Non-transaction EAIR reading representing lifetime meter (123450 Wh -> 123.45 kWh).
    life_samples2 = [[MeasurandValue(None, 123450.0, None, None, None, None)]]
    srv2.process_measurands(life_samples2, is_transaction=False, connector_id=1)

    main_after_life2 = srv2._metrics[(1, "Energy.Active.Import.Register")].value
    # Lifetime EAIR should be updated to 123.45 kWh.
    assert pytest.approx(main_after_life2, rel=1e-6) == 123.45

    # ------ Third scenario: single-phase charger sending L1 tag on main EAIR ------
    # New CP instance to test the L1 stripping logic.
    srv3 = BaseCP(
        "cp_dummy3",
        fake_conn,
        version,
        fake_hass,
        fake_entry,
        fake_central,
        fake_settings,
    )
    srv3._ocpp_version = "1.6"
    srv3._charger_reports_session_energy = False

    # 1) Set baseline meter_start (Car plugged in at 10.0 kWh)
    # The correct string key is "Energy.Meter.Start"
    srv3._metrics[(1, "Energy.Meter.Start")].value = 10.0
    srv3._metrics[(1, "Energy.Meter.Start")].unit = "kWh"

    # 2) Send in-transaction EAIR reading with an isolated L1 phase (10500 Wh -> 10.5 kWh)
    l1_samples = [
        [
            MeasurandValue(
                measurand="Energy.Active.Import.Register",
                value=10500.0,
                phase="L1",
                unit="Wh",
                context=None,
                location=None,
            )
        ]
    ]
    srv3.process_measurands(l1_samples, is_transaction=True, connector_id=1)

    # 3) Lifetime EAIR should update to 10.5 kWh
    main_l1 = srv3._metrics[(1, "Energy.Active.Import.Register")]
    assert pytest.approx(main_l1.value, rel=1e-6) == 10.5

    # 4) Session Energy should derive to 0.5 kWh (10.5 - 10.0)
    sess_l1 = srv3._metrics[(1, "Energy.Session")]
    assert sess_l1.value == pytest.approx(0.5, rel=1e-6)


@pytest.mark.asyncio
async def test_process_phases_neutral_shield():
    """Test that isolated Neutral (N) phases do not overwrite main sensors with 0.0."""
    from custom_components.ocpp.chargepoint import ChargePoint as BaseCP, MeasurandValue
    from unittest.mock import MagicMock

    # 1. Setup Mock ChargePoint
    cp = MagicMock(spec=BaseCP)

    class MockMetric:
        def __init__(self):
            self.value = None
            self.unit = None
            self.extra_attr = {}

    # Pre-populate the main Voltage bucket
    cp._metrics = {(1, Measurand.voltage.value): MockMetric()}

    # 2. PASS 1: The Valid L1-N Payload (Positional format: measurand, value, phase, unit, context, location)
    payload_l1n = [
        MeasurandValue(
            Measurand.voltage.value,
            241.5,
            Phase.l1_n.value,
            "V",
            None,
            None,
        )
    ]
    BaseCP.process_phases(cp, payload_l1n, connector_id=1)

    assert cp._metrics[(1, Measurand.voltage.value)].value == 241.5

    # 3. PASS 2: The Isolated "N" Payload (The Saboteur)
    payload_n = [
        MeasurandValue(
            Measurand.voltage.value,
            2.1,
            Phase.n.value,
            "V",
            None,
            None,
        )
    ]
    BaseCP.process_phases(cp, payload_n, connector_id=1)

    # Shield should protect the 241.5 value!
    assert cp._metrics[(1, Measurand.voltage.value)].value == 241.5


@pytest.mark.timeout(5)
async def test_ocppv16_clean_measurands_logic():
    """Test that get_supported_measurands strips illegal phases and drops garbage."""

    # 1. Setup Mock v1.6 ChargePoint
    cp = MagicMock(spec=CPv16)
    cp.id = "test_charger"
    cp.settings = MagicMock()
    # Force the non-autodetect path to keep the test fast and isolated
    cp.settings.monitored_variables = ""
    cp.settings.monitored_variables_autoconfig = False
    cp.configure = AsyncMock()

    # Scenario A: Real-world messy data from a broken firmware charger
    dirty_string = (
        "Voltage.L1-N, Voltage.N, Temperature, Current.Offered.L1, "
        "Current.Import.L1, Power.Active.Import.L1, , "
        "Energy.Active.Import.Register.L1, GarbageText.L2, "
        "Current.Export.L2, Current.Export.L3, "
    )
    cp.get_configuration = AsyncMock(return_value=dirty_string)

    result_a = await CPv16.get_supported_measurands(cp)

    result_set = set(result_a.split(","))
    assert result_set == {
        "Voltage",
        "Temperature",
        "Current.Offered",
        "Current.Import",
        "Power.Active.Import",
        "Energy.Active.Import.Register",
        "Current.Export",
    }
    assert "GarbageText" not in result_set

    # Scenario B: Complete garbage (Should fall back to DEFAULT_MEASURAND)
    cp.get_configuration = AsyncMock(return_value="TotalGarbage.L1, Random.String.N")
    result_b = await CPv16.get_supported_measurands(cp)

    assert result_b == DEFAULT_MEASURAND

    # Scenario C: Empty string / None
    cp.get_configuration = AsyncMock(return_value="")
    result_c = await CPv16.get_supported_measurands(cp)

    assert result_c == ""


@pytest.mark.timeout(10)
@pytest.mark.parametrize(
    "setup_config_entry",
    [{"port": 9417, "cp_id": "CP_real_registry", "cms": "cms_services"}],
    indirect=True,
)
@pytest.mark.parametrize("cp_id", ["CP_real_registry"])
@pytest.mark.parametrize("port", [9417])
@pytest.mark.parametrize("legacy_mapping", [False, True])
async def test_update_real_registry_includes_child_device(
    hass, socket_enabled, cp_id, port, setup_config_entry, legacy_mapping
):
    """Regression for #2227: update() walks a real registry's child devices.

    Older HA exposes ``DeviceRegistry.devices`` as a mapping whose iteration
    yields device-id strings; newer HA yields DeviceEntry. ``legacy_mapping``
    swaps in the real underlying mapping to reproduce the older behaviour.
    """
    from homeassistant.helpers import device_registry as dr, entity_registry as er
    from homeassistant.helpers.dispatcher import async_dispatcher_connect

    from custom_components.ocpp.const import DATA_UPDATED, DOMAIN

    cs = setup_config_entry
    async with websockets.connect(
        f"ws://127.0.0.1:{port}/{cp_id}", subprotocols=["ocpp1.6"]
    ) as ws:
        client = ChargePoint(f"{cp_id}_client", ws)
        task = asyncio.create_task(client.start())
        try:
            await client.send_boot_notification()
            await wait_ready(cs.charge_points[cp_id])
            srv = cs.charge_points[cp_id]

            # Real registries (no fakes): a connector child device linked to
            # the charger via via_device_id, holding one live entity.
            dev_reg = dr.async_get(hass)
            if legacy_mapping:
                if not hasattr(dev_reg, "_devices"):
                    pytest.skip(
                        "registry has no _devices: this HA's real registry is "
                        "already legacy, so the legacy_mapping=False case "
                        "reproduces the crash"
                    )
                dev_reg.devices = dev_reg._devices
            root = next(
                iter(
                    dev_reg.async_get_devices(
                        identifiers={(DOMAIN, srv.settings.cpid), (DOMAIN, srv.id)},
                        config_entry_id=srv.entry.entry_id,
                    )
                )
            )
            child = dev_reg.async_get_or_create(
                config_entry_id=srv.entry.entry_id,
                identifiers={(DOMAIN, f"{srv.settings.cpid}-conn1")},
                via_device_id=root.id,
            )
            ent = er.async_get(hass).async_get_or_create(
                "sensor",
                DOMAIN,
                "child_unique",
                config_entry=srv.entry,
                device_id=child.id,
            )
            hass.states.async_set(ent.entity_id, "on")

            dispatched = []
            unsub = async_dispatcher_connect(
                hass, DATA_UPDATED, lambda ids: dispatched.append(ids)
            )
            try:
                await srv.update(srv.settings.cpid)
                await hass.async_block_till_done()
            finally:
                unsub()

            assert ent.entity_id in dispatched[-1]
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            await ws.close()
