Debugging
=========

If you only see ping and pong times, you are looking at the integration log.
The **`ocpp`** logger shows the messages exchanged with the charger.
You can enable both loggers temporarily without restarting Home Assistant.

## Capture a short log

1. Note the time, time zone and current log levels for both loggers, including
   any inherited defaults. Keep the charger settings unchanged.
2. In **Developer tools → Actions**, switch to YAML mode and run the action below.

```yaml
action: logger.set_level
data:
  custom_components.ocpp: debug
  ocpp: debug
```

3. Observe one occurrence of the problem. For missing readings, wait for two
   sampling intervals during normal charging. With a 60-second interval,
   allow 3–5 minutes. If the charger is stable with fewer readings enabled,
   leave it that way.
4. Open **Settings → System → Logs**, select **Home Assistant Core**, then
   **Menu → Show raw logs**. Search for `[ocpp]` or the message name.
   Match the request and reply by their message ID. For example, if Home
   Assistant sends `SetChargingProfile` with ID `abc`, search for `abc` to
   find the reply under `receive message`. For `MeterValues` from the charger,
   look for `receive message` first and `send` second. See
   [what to collect](#what-to-collect) for your symptom.
5. Restore the previous log levels as soon as you have the excerpt.
   If both loggers normally use `warning`, run this in **Actions**.

```yaml
action: logger.set_level
data:
  custom_components.ocpp: warning
  ocpp: warning
```

**Before sharing anything**, [remove private data](#share-a-report-safely).
Debug logs can include messages from every charger on this Home Assistant instance.

## What to collect

Include the timestamp, connector or EVSE number, and the OCPP version used
for this connection. The [supported devices list](supported-devices.md)
may already describe a setting for your model.

### Charger does not connect

Note when Home Assistant became available and when the charger first tried
to reconnect. Look for a WebSocket connection, the negotiated protocol,
and any rejection or close code. Include `BootNotification` and its reply
if present. A charger can respond to a network ping while OCPP is offline.

If the connection attempt is missing from the integration log, enable
the WebSocket logger briefly in **Developer tools → Actions** after
noting its current level.

```yaml
action: logger.set_level
data:
  websockets.server.ocpp: debug
```

Restore its previous level afterwards using the same action. Share only the
connection outcome and relevant errors. Omit the handshake headers and URL.

### Charger disconnects or reboots

Capture the last successful exchange, the disconnect or timeout, and the
first messages after reconnecting. Include any `Heartbeat`, `StatusNotification`
or new `BootNotification` around the event. Say whether the charger itself
restarted or Home Assistant only showed it as unavailable.

### Missing sensor values

Name the missing sensor and include two consecutive messages for the same
outlet. Keep the timestamps, measurement names, values, units, phases and
context. If the message ends mid-value, mention whether the raw log also
ends there.

- **OCPP 1.6J** — Look for `MeterValues`, especially periodic samples
  with context `Sample.Periodic`. The context may be omitted.
- **OCPP 2.0.1 and 2.1** — Check the `meterValue` field in `TransactionEvent`
  during charging as well as separate `MeterValues` messages.

If there are no samples, include the [sampling settings](#read-charger-settings)
and any validation error. If a car manufacturer's app shows stale battery
data, say whether Home Assistant still receives current or power readings
and whether the charger sends `SoC` at all.

### Current limit has no effect

Identify the slider or action, the requested limit and its unit. Include the
`SetChargingProfile` request and reply, the profile purpose, stack level,
outlet and readings immediately before and after the change.

**Accepted** means the charger acknowledged the profile. Compare
`Current.Offered` with `Current.Import` or `Power.Active.Import` to see what
the car actually drew. A car already drawing less than the limit may show
no change. If a request caused a disconnect, include that event and avoid
repeating it.

### Charging will not start or stop

Include the command, its reply, and the next status and transaction messages.
Say whether charging actually began or ended.

- **OCPP 1.6J** — Look for `RemoteStartTransaction` or `RemoteStopTransaction`,
  then `StartTransaction` or `StopTransaction` and any `StatusNotification`.
- **OCPP 2.0.1 and 2.1** — Look for `RequestStartTransaction` or
  `RequestStopTransaction`, then `TransactionEvent` with event type
  `Started`, `Updated` or `Ended`.

### Session missing after a restart

Record whether charging continued during the restart. Include the first
status, meter and transaction messages after reconnection in their original
order. Mark when you tried to stop charging, especially if it was before
the first reading. Use consistent replacements for transaction IDs.

Temporary log levels do not survive a Home Assistant restart. To capture
startup, merge the relevant entries into the existing `logger` section of
`configuration.yaml` before the next planned restart. Use a single
`logger` section and keep your other settings.

```yaml
logger:
  logs:
    custom_components.ocpp: debug
    ocpp: debug
```

Remove the temporary entries after the capture and restore the running
log levels using [the action above](#capture-a-short-log). See the
[Home Assistant logger documentation](https://www.home-assistant.io/integrations/logger/).

### Incorrect session energy

Give the expected and displayed energy, including units. For 1.6J, include
`meterStart` and `meterStop` if available. For 2.0.1 and 2.1, include the
first and last readings in `TransactionEvent`. For either version, include
the relevant `Energy.Active.Import.Register` readings and note whether the
meter resets each session or accumulates across sessions.

## Read charger settings

Use **Developer tools → Actions** with `ocpp.get_configuration` to read one
setting at a time. Replace `charger` with the charger identifier configured
in Home Assistant. Copy the returned `value` or the exact error.

```yaml
action: ocpp.get_configuration
data:
  devid: charger
  ocpp_key: MeterValuesSampledData
```

For **OCPP 1.6J**, choose only the keys relevant to the problem.

- **Missing readings** — `MeterValuesSampledData` and `MeterValueSampleInterval`.
  For clock-aligned readings, use `MeterValuesAlignedData` and `ClockAlignedDataInterval`.
- **Missing outlets** — `NumberOfConnectors`.
- **Connection timing** — `HeartbeatInterval`.
- **Charging limits** — `SupportedFeatureProfiles`, `ChargeProfileMaxStackLevel`
  and `ChargingScheduleAllowedChargingRateUnit`.

For **OCPP 2.0.1 and 2.1**, use a component and variable name in the same
action. For example, set `ocpp_key` to `SampledDataCtrlr/TxUpdatedInterval`
to check the transaction update interval. Some chargers do not expose every
setting. Report an unsupported key or timeout separately from a returned zero.

## Share a report safely

Before posting in [Discussions](https://github.com/lbbrhzn/ocpp/discussions)
or [opening an issue](https://github.com/lbbrhzn/ocpp/issues/new/choose),
copy just the relevant exchanges into a text editor. Remove passwords,
authorization headers, tokens, RFID tags, serial numbers, network addresses
and private URLs. Do not upload a full log or a Home Assistant storage file.

Replace repeated identifiers consistently. For example, use `charger-A`
for one charger and `101` for one numeric transaction ID throughout. Keep
the order of messages, matching request and reply IDs, and the distinction
between a missing value and zero.

Copy this outline into your report and fill in the relevant details.

```text
Charger model and firmware:
Home Assistant Core and OCPP integration versions:
OCPP version, connection type and number of outlets:
Relevant settings and any recent changes:
What I did and when (include time zone):
What I expected:
What happened in Home Assistant and at the charger:
Relevant log excerpt with private data removed:
```

No Charge Control switch, and the charger cannot be started
-----------------------------------------------------------

**Symptom:** the charger's connector entities are missing — most visibly
`switch.<cpid>_charge_control`, so charging cannot be started or stopped from
Home Assistant. In *Developer tools / States* the entity either does not appear
at all, or appears as `unavailable` with a `restored: true` attribute (meaning
it is a leftover registry entry that the integration is not creating). There is
no error in the log. If the charger cannot complete its connection setup —
because it is offline, or failing partway through setup — then restarting Home
Assistant, reloading the integration and switching the charger between OCPP 1.6
and 2.0.1 all appear to change nothing, because the count is stored in the
config entry rather than held in runtime state.

**Cause:** the connector count stored in the config entry is `0`. The
per-connector entities are created from that number, so a stored `0` creates
none of them. Chargers whose OCPP 2.0.1 `GetBaseReport` inventory reports no
`Connector` components could produce a `0` on earlier versions, and because
the value is written into the config entry it survives restarts and updates.

**Check it** — in the *Terminal* add-on:

```bash
python3 -c "import json;d=json.load(open('/config/.storage/core.config_entries'));[print(k,v.get('num_connectors')) for e in d['data']['entries'] if e['domain']=='ocpp' for c in e['data'].get('cpids',[]) for k,v in c.items()]"
```

A charger reporting `0` is affected.

**Fix it.** Current versions correct the value automatically the next time a
charger connects and completes its setup, so reconnecting the charger is
usually enough. If the charger cannot complete setup, removing the
integration and adding it back also clears it.

Charger stays offline after a Home Assistant restart
----------------------------------------------------

The integration closes its server as soon as Home Assistant starts to stop.
Connected chargers are disconnected with close code 1001, and new connections
are refused until Home Assistant is running again. Chargers are expected to keep
retrying and reconnect on their own.

Older versions kept accepting connections during shutdown without always
answering them, and some chargers then stopped trying. If a charger is still
offline after updating and restarting, power-cycle it once.

Session time unit repair
------------------------

`Time Session` is measured in minutes (`min`). Its unit stays the same during
startup, disconnection and integration reloads. When the charger is offline,
the sensor is `unavailable` and retains its unit.

Older versions could lose the unit while live charger metrics were missing,
including before connector slots were initialised. If the stored statistics
have a blank unit, Home Assistant raises a `units_changed` warning for
`sensor.<cpid>_time_session` (or its per-connector equivalent) once the sensor
has a numeric value, possibly only after the next charging session.

The Repairs entry has no fix button; open **Developer tools → Statistics** to
apply the repair. Until the historical unit is corrected, Home Assistant does
not compile new long-term statistics for this sensor. When it proposes changing
the historical unit **from blank to `min`**, choose **"Update the unit of the
historic statistic values, without converting"** to retain the history: the
values were already minutes. Do not change `min` to a blank unit or delete the
history to work around this issue.
