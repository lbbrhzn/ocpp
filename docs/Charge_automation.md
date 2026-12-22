# Dynamically Adjusting EV Charge Current: A Smart Approach

Dynamically adjusting the charge current of an electric vehicle (EV) within a home automation system offers significant advantages:

* **Preventing Overload:**
    * By monitoring real-time energy consumption, you can automatically reduce the EV's charging rate to prevent overloading the household's electrical circuits and potentially tripping the main fuse.

* **Optimizing Solar Power Usage:**
    * When the solar panel production is available in Home Assistant, you can prioritize charging the EV with excess solar energy.

* **Demand Response:**
    * When you have dynamic energy pricing, you can adjust charging rates based on time-of-use electricity pricing.

This page provides several examples and hints to illustrate some of the many potential use cases. They are examples to adapt, not a finished installation: the values that depend on your supply and your charger are called out as you go.

## Entity names used on this page

`<cpid>` is the charge point id you configured for your charger. The examples use the entity names of a **single-connector** charger.

If your charger reports more than one connector, the sensors below are created per connector and their old flat entries are removed. Use the sensor for the connector that matches the `conn_id` you pass to the action. Maximum Current stays on the charger device, with one station-wide slider for every charger. These are default entity ids; any existing user rename of the flat Maximum Current entity is preserved:

| Single connector | Two or more connectors |
| --- | --- |
| `sensor.<cpid>_transaction_id` | `sensor.<cpid>_connector_1_transaction_id` |
| `sensor.<cpid>_current_import` | `sensor.<cpid>_connector_1_current_import` |
| `number.<cpid>_maximum_current` | `number.<cpid>_maximum_current` |
| `number.<cpid>_session_current_limit` | `number.<cpid>_connector_1_session_current_limit` |

## Adjusting the charge current

When the OCPP integration is added to your Home Assistant, you get a slider to control the maximum charge current named:
`number.<cpid>_maximum_current`

The slider sets a ceiling for the entire charging station. On **OCPP 1.6** it sends only a `ChargePointMaxProfile` on connector 0. On **OCPP 2.0.1** it sends a `ChargingStationMaxProfile` on EVSE 0; at or above the configured maximum it clears profiles of that purpose instead. On 1.6, setting the slider to its maximum still sends a profile. A refused request is shown as an error and the slider returns to its last confirmed value, or unknown if there is none. There is no transaction-profile fallback. On chargers that reject the station profile, limit each connector with [Session Current Limit](#session-current-limit) instead, or with its [default profile option](#session-current-limit-as-a-default-profile) on chargers that accept only a connector `TxDefaultProfile`.

While using this entity in an automation might seem logical, do not assume it is safe to update at control-loop frequency.
OCPP defines the profile's behaviour, but not where a charger stores it. Some charger firmware persists station-wide profiles in non-volatile memory; other firmware does not. If a charger writes every update to EEPROM or flash, a fast control loop can wear that storage. There is no universal safe update rate or lifetime estimate: confirm the implementation and supported update frequency with the charger manufacturer.

⚠️ **Warning**: Do not use the maximum-current slider as a high-frequency control loop unless the charger manufacturer confirms that repeated profile updates are safe. Debounce ordinary changes, require a meaningful change before sending another profile, and retain the ability to send an immediate safety reduction.

### Maximum Current upgrade notes

This is a breaking change for multi-connector chargers: the old `number.<cpid>_connector_N_maximum_current` entities are removed, including renamed or disabled entries, and replaced by one station-wide master. Update dashboards, scripts and automations that reference the old entities. Existing flat Maximum Current entities keep their registry identity, customisations and restored values. A newly created master starts at the configured maximum without treating a removed entity's value as confirmed; that initial display is not evidence of the charger's current limit.

The slider-side fallback is also removed on **single-connector OCPP 1.6 chargers**. A charger that rejects `ChargePointMaxProfile` now reports an error on slider changes, even if a transaction profile previously worked. The `ocpp.set_charge_rate` action no longer falls back either; see [its upgrade note](#what-ocppset_charge_rate-does-with-limit_amps).

The upgrade does not clear stored charging profiles. Moving the master updates only the station maximum; existing transaction or default profiles may continue imposing lower limits. On 1.6, `ocpp.clear_profile` clears **all charging profiles, including custom profiles**. On 2.0.1 it clears **all profiles with purpose `ChargingStationMaxProfile`**, including any custom profiles of that purpose, and leaves transaction/default profiles in place.

### TxProfile

For session-scoped control, use a profile that is active exclusively during the current charging session. This allows you to adjust the charge current downwards while still respecting the upper limit defined by the ChargePointMaxProfile.

### Starting with a limit (OCPP 1.6)

Before sending an RFID ID, use a [secure WebSocket connection](installation.md#secure-connection) (`wss://`) with certificate validation to protect the ID in transit, even on a local network. Configure a unique [authorization key for each charger](installation.md#charger-authentication) so another device cannot receive commands just by connecting with the same charger ID. The action does not enforce either setting. Without TLS, both the tag and any Basic authentication credentials travel in clear text.

To attribute a remote start to a vehicle, pass the exact ID reported by the charger for its RFID card. Use the unique Home Assistant charger ID for `devid`. Tagged starts reject raw-only or ambiguous addresses. Quote numeric IDs to preserve leading zeroes. This applies only to this OCPP 1.6 request and can be combined with a limit.

```yaml
action: ocpp.start_transaction
data:
  devid: garage
  conn_id: 1
  id_tag: "001234AB"
```

OCPP 1.6 permits up to 20 characters. Some chargers echo an overlong ID in `StopTransaction` when given exactly 20 characters, which can cause the stop message to be rejected. On affected models, use a shorter registered ID or omit `id_tag` to use the generated 16-character ID. Never truncate a card ID for accounting.

Omit `id_tag` for the default remote ID. The supplied ID must pass the integration's authorization policy, including its default for unlisted tags. This does not register a card or prove possession. Check the ID in the subsequent StartTransaction and the charger's own report before relying on it for accounting. Some chargers may ignore the supplied ID. Treat automation traces and protocol logs as sensitive.

Use `ocpp.start_transaction` to send a limit **in** the remote start request. This avoids waiting for a transaction id before requesting a limit. The Charge Control switch keeps its existing behavior.

For example, request a 6,900 W limit for the entire transaction:

```yaml
action: ocpp.start_transaction
data:
  devid: garage_charger
  conn_id: 1
  limit_watts: 6900
```

Or request 10 A for the first minute:

```yaml
action: ocpp.start_transaction
data:
  devid: garage_charger
  limit_amps: 10
  duration: 60
```

* On OCPP 1.6, a remote start waiting to be sent fails if the charger reconnects, announces a new boot or becomes unavailable. Check the current charger state before requesting another start. This also applies to the Charge Control switch.
* Identify the charger with `devid`. The connector defaults to 1. Without either limit the action sends a plain remote start.
* Supply at most one positive limit, in whole watts or amps with up to one decimal place. The integration uses the same [unit conversion](#what-ocppset_charge_rate-does-with-limit_amps) as managed limits.
* A limit requires Smart Charging. Its optional `duration` is a positive whole number of seconds from transaction start. **Charging can continue at a higher rate after expiry.** Keep an independent station ceiling where needed.
* The action sends a relative `TxProfile` at stack level 0 with id `4000+n` for connector `n`. The charger associates it with the new transaction. The [Session Current Limit](#session-current-limit) slider does not display the initial limit. A later slider adjustment uses its own profile id and takes priority at a higher stack level, or replaces the profile at the same level.

A rejection or missing reply fails the action. The integration never retries without the limit. A timeout leaves the outcome unknown, so check the connector before retrying. Acceptance alone does not confirm that charging started or that the charger is enforcing the limit.

### Session Current Limit

`Session Current Limit` is a number per connector that limits only the transaction the connector is running. It is available while the charger is connected with SmartCharging, the connector reads Charging or Suspended, and a transaction id is displayed for it; on OCPP 1.6 it is also withheld for the few seconds after a StopTransaction the integration could not attribute (#2128), until the charger's next report settles the connector. Its value is the last limit the charger accepted for the displayed transaction and nothing else: it starts unknown, it is not restored across a restart, and it goes back to unknown when the transaction id changes, because the charger discards a `TxProfile` when its transaction ends.

On OCPP 1.6, a queued session limit stays bound to the original connection and transaction. If the charger reconnects, reboots or changes transactions before the limit is sent, the operation fails. Check the current session before retrying. This check also applies while waiting for an earlier slider change.

Moving the slider sends one `SetChargingProfile`: a `TxProfile` of kind `Relative` bound to the displayed transaction id, at the stack level the charger reports as its maximum (`ChargeProfileMaxStackLevel` on 1.6, `SmartChargingCtrlr/ProfileStackLevel` on 2.0.1; see [Charging profile stack level](#charging-profile-stack-level)), in amps or, on a watt-only station, in watts using the voltage and phase count described below. It uses profile id `3000+n`, where `n` is the connector. The maximum is a limit like any other: the same profile is sent with the maximum current, and nothing is cleared, because the charger discards the profile when the transaction ends. The slider moves while the request is in flight and returns to the last accepted value on anything but an Accepted reply, with the charger's status in the error.

What this control does not do, so that automations do not assume it:

* It trusts the displayed transaction id. A compliant charger rejects a `TxProfile` whose transaction id no longer matches, which is the safety net; a charger that does not validate the id could apply the profile to its next transaction.
* A request that times out but was applied by the charger leaves the slider showing the previous value until it is moved again. Use the current or power sensors, not the slider, when an automation needs the delivered current.
* After a restart the slider is available for the running transaction but cannot know about a profile set before the restart.
* Once moved, the slider's profile stays on the charger until the transaction ends; the slider cannot remove it. At the maximum it still takes precedence over a `TxDefaultProfile` or a `TxProfile` at a lower stack level rather than handing control back to it. On a watt-only station the maximum is converted to watts like any other value, so if fewer phases are counted than the supply has, it caps the session below what it could draw. Phases are counted from the per-phase meter values, and the count is one until any arrive, as after a restart. With **Charger is fed three-phase** on in the charger options, the count is always three.
* A custom `TxProfile` sent with the same stack level and connector replaces the slider's profile under the SetChargingProfile replacement rule, and the slider does not learn of it. When creating custom profiles, avoid the stack level the session slider uses, which is the charger's reported maximum (one below it with the [stack level option](#charging-profile-stack-level) on 1.6), and its profile id. `ChargePointMaxProfile` remains a ceiling over everything regardless of stack level, so the station and session sliders never compete: the applied limit is the lower of the two.

### Charging profile stack level

Every charging profile the integration manages (the station-wide maximum, `TxProfile` and `TxDefaultProfile`) is sent at the maximum stack level the charger reports: `ChargeProfileMaxStackLevel` on 1.6, `SmartChargingCtrlr/ProfileStackLevel` on 2.0.1. The 2.0.1 `ChargingStationMaxProfile` is the exception and uses level 0. Profiles passed to `ocpp.set_charge_rate` as `custom_profile` keep their own stack level. On 1.6 a new profile replaces any existing one with the same purpose and stack level, so a custom `TxDefaultProfile` at the level the integration uses is overwritten when the integration sets a default limit on that connector; put custom profiles at a lower level.

OCPP 1.6 describes `ChargeProfileMaxStackLevel` both as the highest level and as the number of levels. Some chargers take it as the number, so they reject every profile at the value they report (Timxon A0 and Morek MEV11 report 5 and accept up to 4; ABB Terra AC reports 3 and accepts up to 2). For those, enable **Charger accepts only stack levels below its reported maximum** in the charge point's options (Settings -> Devices & Services -> OCPP -> configure the charger). Every managed profile is then sent one level lower, never below 0. OCPP 2.0.1 defines the value unambiguously, so the option has no effect there.

When the charger refuses a profile, the error names the stack level that was sent. On 1.6, while the option is off, a `Rejected` or `NotSupported` reply also mentions the option, unless the charger has already accepted a profile at that level since Home Assistant started.

On 1.6 the integration reads `ChargeProfileMaxStackLevel` and `ChargingScheduleAllowedChargingRateUnit` when it first sets a managed limit, then keeps them:

* They are read again only after Home Assistant restarts or the integration reloads. Reload it after a firmware update that changes them.
* A read that fails, or a stack level answer without a value, fails that limit. The next limit reads again.
* A charger that answers that it does not know `ChargeProfileMaxStackLevel` is sent level 1, as earlier releases did, or 0 with the stack level option. OCPP 1.6 requires the key for smart charging, so a warning is logged.
* Any other stack level that is not a number fails every managed limit, instead of a guessed level: a profile below one the charger already holds would be accepted without effect.
* A charger that does not report the rate unit is sent amps.

Upgrade notes:

* Earlier releases sent the 1.6 `TxDefaultProfile`, and the default-profile session limit below, one level below the reported maximum. That happened to work around the chargers above. Now every managed profile uses the same level, so on those chargers enable the option.
* After enabling or disabling the option, set each limit once. The managed profiles keep their ids (`1000`, `2000+n`, `3000+n`), so each new profile replaces the one left at the old level. There is no need for `ocpp.clear_profile`, which on 1.6 also removes custom and vendor profiles.
* Disable the option before installing release 0.12.0 or older. Those releases fail to start a charger whose configuration has a setting they do not know. Release 0.12.1 and later ignore it. The option is stored only while it is enabled, so a charger that never used it is unaffected.

### Session Current Limit as a default profile

When the slider is available, automations can read the `profile_purpose` attribute of `Session Current Limit` to distinguish a limit for the current transaction (`TxProfile`) from a connector default that can affect future sessions (`TxDefaultProfile`). This attribute describes what the slider writes. If it is missing, treat the scope as unknown.

Some chargers refuse both the station-wide `ChargePointMaxProfile` and a transaction-bound `TxProfile`, but accept a `TxDefaultProfile` on the connector and apply it to the running transaction too (#2158: Timxon A0, ABB Terra AC, Morek MEV11). Those three reject profiles at their reported maximum stack level, so try the [stack level option](#charging-profile-stack-level) first. For chargers that still need it, enable **Send Session Current Limit as a default profile** in the charge point's options. The option changes only how `Session Current Limit` works:

* Moving the slider sends one `SetChargingProfile`: a `TxDefaultProfile` of kind `Relative` with no transaction id, on the slider's connector (1.6) or on that connector's EVSE (2.0.1). It uses profile id `2000+n`, where `n` is the connector, at the same stack level as the `TxProfile` (see [Charging profile stack level](#charging-profile-stack-level)).
* The slider is available whenever the charger is connected with SmartCharging, whether or not a transaction is running. On 2.0.1 it also waits until the charger has reported which EVSE the connector is on, so a profile that outlives the request is never sent to a guessed EVSE. Its value is the last limit the charger accepted for the connector. It is kept across transactions and restored after a restart, because the charger keeps the profile. A value left over from before the option was enabled is not restored.
* The profile stays on the charger after the option is turned off. To lift it, set the slider to the maximum before turning the option off. On 1.6, `ocpp.clear_profile` also removes it, together with every other profile on the charger. On 2.0.1 it does not: that action clears only the station-wide `ChargingStationMaxProfile`, so raise the slider first.
* On a 2.0.1 charger with more than one connector on an EVSE, the connectors' sliders target the same EVSE with different profile ids at the same stack level. OCPP 2.0.1 forbids that combination (K01.FR.06), so expect the charger to reject the second connector's limit. One connector per EVSE, the usual layout, is unaffected.
* Turn the option off before installing an older release of the integration. Releases before it do not know the setting, and fail to start a charger whose configuration has it switched on. A charger that never had it on stores nothing, so it is unaffected.

Essentially, the slider in your GUI maintains control over the absolute maximum current the charger can utilize.

### What `ocpp.set_charge_rate` does with `limit_amps`

Before writing a profile by hand it is worth knowing what the built-in action does, because it is not simply a session-scoped limit.

On **OCPP 1.6** it sends a station-wide `ChargePointMaxProfile` on connector 0, the same profile the Maximum Current slider writes, and nothing else. If the charger refuses it, the action fails with the charger's status. `conn_id` only selects the connector whose voltage and phases convert between amps and watts. The Maximum Current slider does not learn of a value the action set.

So on a charger that accepts the station-wide profile, calling this on a short interval repeatedly exercises whatever storage path that firmware uses, and the limit can outlive the transaction rather than being session-scoped.

On **OCPP 2.0.1** a limit below the maximum writes a `ChargingStationMaxProfile` to EVSE 0, as the specification requires for a station-wide profile. A limit at or above the configured maximum current, or 22 kW for a watt limit, clears that profile instead of sending one. A call with no limit and no `custom_profile` sends nothing. There is no TxProfile fallback. The profile always goes to EVSE 0: `conn_id` only selects the connector whose voltage and phases convert between amps and watts, and the EVSE for a `custom_profile`.

Upgrade note: earlier releases fell back on 1.6 to a `TxProfile` on the running transaction plus a `TxDefaultProfile` on the connector when the charger refused the station profile, and reported success either way. The action now fails instead, and so does any request the charger does not accept, including a rejected `custom_profile`. A request that times out also fails the action, although the charger may still have applied it. If an automation relied on the fallback, replace it according to what it limited:

* **The running session:** call `number.set_value` on the connector's [Session Current Limit](#session-current-limit), which sends a `TxProfile` and shows what the charger accepted. If the charger refuses it, enable the [stack level option](#charging-profile-stack-level). The slider is available only while a transaction is shown for the connector, and Home Assistant skips an unavailable entity without an error, so check that it is available first or the call does nothing.
* **Future sessions:** enable the [default profile option](#session-current-limit-as-a-default-profile), which makes Session Current Limit send a `TxDefaultProfile` and keeps it available between sessions, or send your own `TxDefaultProfile` with `custom_profile` as described in [Limiting future sessions](#limiting-future-sessions).

If the fallback ever ran on your charger, because the station profile was refused or timed out, it may have left a `TxDefaultProfile` (id `2000+n`) that keeps capping new sessions below the limit you set. In that case run `ocpp.clear_profile` once, then set the limits you use again.

```yaml
- action: ocpp.set_charge_rate
  data:
    devid: <cpid>
    conn_id: 0
    limit_amps: 16
```

It remains the right tool for an occasional limit change, and it handles the details below for you. A hand-written `TxProfile` gives session scope, but OCPP does **not** guarantee that a charger keeps it out of non-volatile storage. Confirm the charger's behaviour before updating any profile frequently.

### Remote stops in the OCPP 1.6 queue

A remote stop can wait behind another request. Immediately before sending,
the integration checks that the original connection and transaction still
belong to the selected connector. If that check fails, Home Assistant reports
an error and no stop is sent. A global stop never switches to a different
transaction while waiting. A pause or a new meter reading alone does not
invalidate the stop. With only a station-wide transaction ID and no connector
evidence, a stop requires a single-connector station.

### Read meter values for the current transaction

Use `ocpp.get_transaction_meter_values` to check which measurements belong
to the transaction on a particular connector. For example, just after a car
starts charging, a power sensor may still show the previous car's last reading.
This action reads memory in Home Assistant. It sends no OCPP request.

```yaml
- action: ocpp.get_transaction_meter_values
  data:
    devid: garage
    conn_id: 1
  response_variable: reading
```

Supply the Home Assistant charger ID or OCPP ID in `devid`. The positive
`conn_id` defaults to 1 and uses Home Assistant's connector numbering.
A station-wide query (`0`) is invalid. An unknown or unavailable charger
raises an action error. A configured Home Assistant charger ID remains
reserved while its charger is offline, even if another charger uses the
same text as its raw OCPP ID.

| Status | Meaning |
| --- | --- |
| `no_transaction` | No current transaction is known for this connector. |
| `no_matching_sample` | A transaction is displayed, but no matching measurements are available or its identity is unresolved. |
| `available` | The response includes measurements attributed to the current transaction. |

Example response with one time group

```yaml
status: available
connector_id: 1
transaction_id: "102"
connection_open: true
start_observed: true
session_key: "c23e5c4dffc4bbf9a87cb0210464db9d"
transaction_started_at: "2026-12-17T20:00:00+00:00"
received_at: "2026-12-17T20:01:01.123000+00:00"
meter_values:
  - timestamp: "2026-12-17T20:01:01Z"
    sampled_value:
      - measurand: Power.Active.Import
        value: 11040.0
        unit: W
```

The transaction ID is a string for both protocols. Compare the opaque
`session_key` for equality only. It can be available before the first
measurement and changes on a new session, reconnect or reboot. Unknown
fields are null. In particular, an estimated start is reported as null.
This includes starts restored from older versions that did not distinguish
observed starts from estimates. They still contribute to session duration.
Without measurements, `meter_values` is empty and `received_at` is null.

`connection_open` reports the websocket state at read time. `start_observed`
indicates an online start seen on this connection since the last reset.
A transaction adopted after reconnect may provide measurements with
`start_observed: false`. Use these flags when your automation requires
an uninterrupted session.

OCPP 1.6 readings require a connector in `Charging` and an explicit
matching transaction ID in `MeterValues`. On 2.0.1 only online `TransactionEvent` measurements with
an identifiable EVSE and connector qualify. Standalone 2.0.1 `MeterValues`
cannot identify the transaction. An explicit non-charging state suppresses
2.0.1 readings until the charger reports `Charging` again. Closing samples
are excluded. A reconnect clears the readings and changes the session key.
For a continuing transaction the timestamp cutoff and any known suspension
survive the reconnect. On stations with multiple connectors, events without
an EVSE can update a uniquely identified ongoing transaction but cannot
supply new readings to this action. After a charger reboot the displayed
ID alone cannot establish connector ownership. A transaction with an
unknown target cannot be stopped through a specific connector until
the charger supplies sufficient information. When only the connector
number is missing, a unique current transaction on that EVSE can still
be identified. A connector fault clears the current readings. An offline
pause also suppresses readings for a continuing transaction until the
charger reports charging again.

**Test coverage:** This action has been tested with simulated OCPP 1.6 and
2.0.1 messages. No physical OCPP 2.0.1 charger was available for validation.

The action retains newly dated groups from the latest qualifying message,
ordered by charger timestamp. Each group contains its own numeric samples.
The 2.0.1 unit multiplier is applied to the value. An omitted unit defaults
to Wh on 1.6 and for energy on 2.0.1. Other unitless 2.0.1 samples return
`null` for the unit. Readings without a time
zone, before a known start, after receipt, or no newer than the previous
message's latest observed group are skipped. A non-numeric, signed or
otherwise unusable sample invalidates its whole timestamp, including
duplicates. A newer invalid group cannot refresh an older message.
A charger clock ahead of Home Assistant can therefore prevent updates.

**Check freshness separately.** An available reading may be old. Compare
the source `timestamp` and Home Assistant's `received_at` against your
automation's needs. Use measurements from one group when comparing phases.
The transaction can still change after you read the response.

### Read the composite schedule

Use `ocpp.get_composite_schedule` to ask the charger how it combines the limits
that apply over a time interval. The action sends one read-only request.
It does not set or clear profiles, start charging, or poll the charger.

While a schedule request is still queued, remote stops and
`SetChargingProfile` calls on the same charger go first. If the charger
reconnects before the request is sent, the read fails.

A remote stop or a change to a charging limit cannot interrupt a schedule
request already sent to the same charger. It may have to wait for the reply
or for the read to time out. The one-second timeout covers the entire read,
including time spent in the command queue. Other commands keep their configured
timeouts.

While a read is pending, a second schedule read for the same charger fails
immediately. You can still query other chargers independently.

In a Home Assistant script or automation, save the response in a variable:

```yaml
- action: ocpp.get_composite_schedule
  data:
    devid: charger
    conn_id: 1
    duration: 60
    charging_rate_unit: W
  response_variable: schedule
```

| Field | Meaning |
| --- | --- |
| `devid` | HA charger ID or OCPP ID. Specify it when you have more than one charger. |
| `conn_id` | Connector number (default 1). Use 0 for the entire station. On OCPP 2.0.1 a positive number selects the connector's EVSE. The action fails if its mapping is unknown. |
| `duration` | Requested interval in seconds (at least 1, default 3600). |
| `charging_rate_unit` | Optional `A` or `W`. Omit it to let the charger select the unit. |

For example, a charger might report the following schedule:

```yaml
status: Accepted
connector_id: 1
reported_connector_id: 1
schedule_start: "2026-01-01T10:00:00Z"
charging_schedule:
  duration: 60
  charging_rate_unit: W
  charging_schedule_period:
    - start_period: 0
      limit: 14000
    - start_period: 1
      limit: 11040
```

Here the first second has a 14,000 W limit. The limit then drops to 11,040 W.
Each `start_period` is an offset in seconds from `schedule_start`.
Check the returned unit and time range before using the periods. This is the
charger's calculation, not a measurement of power drawn by the vehicle.

`connector_id` identifies the requested connector. On OCPP 1.6,
`reported_connector_id` is the connector ID in the reply, or `null` if
the charger omitted it. Zero means the whole station. If your automation
requires explicit confirmation, check that `reported_connector_id` equals
`connector_id` before using the schedule. A conflicting ID raises an action
error.

OCPP 2.0.1 also returns
`evse_id` and preserves any `status_info`, `custom_data` and EVSE schedule fields.
A charger can reply with `status: Rejected` and no schedule. Check
`schedule.status == 'Accepted'` and that `schedule.charging_schedule` contains
periods before using them. A timeout, protocol error or unavailable charger
raises an action error.

### Writing your own profile

Everything below sends a raw profile through `custom_profile`, exactly as you write it. Pass `custom_profile` as a mapping, not as a JSON string under `custom_profile: |`. Keeping the profile structured preserves its field types and avoids reparsing charger-originated values as JSON.

That escape hatch hands you three things the managed path was handling:

* **The profile id.** A charger replaces an existing profile that has the same id. On OCPP 1.6 the integration uses `1000` for ChargePointMaxProfile, `2000+n` for TxDefaultProfile, `3000+n` for the session slider and `4000+n` for a remote start limit, where `n` is the connector. On 2.0.1 it uses id `1` for the `ChargingStationMaxProfile` the slider writes. **Reusing `1` on 2.0.1 can replace the slider's ceiling with your session profile, which then disappears when the transaction ends.** Maintain your own charger-wide inventory and use a different integer for every connector and purpose.
* **The stack level.** Among overlapping profiles of the same purpose, a higher supported level takes precedence. A profile can therefore be accepted but have no effect when another profile is above it. Do not assume that level 2 is valid or sufficient. On OCPP 1.6, query `ChargeProfileMaxStackLevel`; on 2.0.1, inspect the charger's smart-charging device-model variables. Coordinate the chosen level with every other system that writes profiles, and keep it within the maximum the charger reports.
* **The rate unit and phase count.** See below.

The examples take the ids and stack level as variables. The placeholders below are deliberately non-numeric, so an unedited snippet is rejected by schema validation instead of silently installing a colliding default. Replace them with integer values chosen for your charger. A rejected profile fails the action on both protocols.

```yaml
variables:
  # Replace these with different charger-wide integer ids.
  tx_profile_id: <unique_integer_for_this_connector_and_purpose>
  tx_default_profile_id: <different_unique_integer_for_this_connector_and_purpose>
  # Replace this with an integer the charger supports and that is
  # coordinated with every other profile writer.
  stack_level: <supported_integer_stack_level>
```

Two more things apply to every action example below:

* **Always pass `devid`.** Without it the action falls back to whichever charger happens to be first in the integration's internal ordering, which is not necessarily the one your template just read; with more than one central system configured, an omitted `devid` fails the call outright.
* **The profile shape differs between OCPP 1.6 and 2.0.1.** The two are not interchangeable. After replacing the deliberately invalid integer placeholders, both shapes below validate against the OCPP schemas the integration uses.

The snippets show only the action. `charge_current` is whatever your automation calculated - see [Designing your automation](#designing-your-automation) for the decisions that go into it.

#### OCPP 1.6

```yaml
- action: ocpp.set_charge_rate
  data:
    devid: <cpid>
    conn_id: 1
    custom_profile:
      transactionId: "{{ states('sensor.<cpid>_transaction_id') | int }}"
      chargingProfileId: "{{ tx_profile_id }}"
      stackLevel: "{{ stack_level }}"
      chargingProfilePurpose: TxProfile
      chargingProfileKind: Relative
      chargingSchedule:
        chargingRateUnit: A
        chargingSchedulePeriod:
          - startPeriod: 0
            limit: "{{ charge_current | float }}"
```

#### OCPP 2.0.1

On 2.0.1 the profile id field is `id` (not `chargingProfileId`), `chargingSchedule` is a **list**, and `transactionId` is a **string** — a number there is rejected by the schema before anything reaches the charger.

Home Assistant normally converts a template containing only `"0"` to the number `0`. Because `"0"` is a valid string transaction id on 2.0.1, this example renders the complete mapping in one expression. That preserves the transaction id as a string while still delivering a dictionary, rather than a JSON string, to the integration. The charger-originated id is a dictionary value and cannot add or replace profile fields.

```yaml
- action: ocpp.set_charge_rate
  data:
    devid: <cpid>
    conn_id: 1
    custom_profile: >-
      {{ {
        'id': tx_profile_id,
        'stackLevel': stack_level,
        'chargingProfilePurpose': 'TxProfile',
        'chargingProfileKind': 'Relative',
        'transactionId': states('sensor.<cpid>_transaction_id'),
        'chargingSchedule': [{
          'id': 1,
          'chargingRateUnit': 'A',
          'chargingSchedulePeriod': [{
            'startPeriod': 0,
            'limit': charge_current | float
          }]
        }]
      } }}
```

#### Check which rate unit your charger accepts

The profiles above request a limit in amps (`"chargingRateUnit": "A"`). Not every charger accepts that: some are power-only and want watts. The integration negotiates this for the limits it sends itself, but a **custom profile is forwarded exactly as you wrote it**, so an unsupported unit is simply rejected.

Ask the charger rather than assuming. `ocpp.get_configuration` answers with a response rather than changing anything, so the easiest place to run it is **Developer Tools → Actions**, which shows you the result. In an automation a response-only action must be given a `response_variable`, or Home Assistant refuses it:

```yaml
- action: ocpp.get_configuration
  data:
    devid: <cpid>
    ocpp_key: ChargingScheduleAllowedChargingRateUnit
  response_variable: allowed_units
```

That configuration key is **OCPP 1.6**. On 2.0.1 the same question is asked of the device model, and `ocpp_key` must be a `Component/Variable` path — the smart charging controller is `SmartChargingCtrlr` — so check your charger's device model for the variable it exposes. A key without a `/` is rejected on 2.0.1.

If the charger reports power only, use `"chargingRateUnit": "W"` and convert your figure using the same voltage and phase count as below: watts = amps × voltage × phases.

Say the phase count in the profile as well, with `"numberPhases": 1` (or 3) in the schedule period. Converting for one phase and then omitting the field does not tell the charger anything: an AC station that sees no `numberPhases` may assume three, divide your watts across them, and end up below the minimum current it will charge at.

#### Only send a TxProfile when there is a transaction

A `TxProfile` is bound to the running transaction. If the transaction sensor is `unknown` or `unavailable` — which happens around restarts and telemetry hiccups — there is nothing to bind to, and a profile sent anyway is rejected by the charger.

The action then fails, so the automation stops at that step unless it continues on error. Check for a transaction before sending, rather than letting a template substitute a placeholder value.

On **OCPP 1.6** transaction ids are numbers and the integration writes `0` when a transaction ends, so zero means "no session":

```yaml
condition:
  - condition: template
    value_template: >-
      {{ states('sensor.<cpid>_transaction_id') | int(0) > 0 }}
```

On **OCPP 2.0.1** the id is an arbitrary string chosen by the charger, and `"0"` is a perfectly valid one — excluding it would silence every update for that session. Check only that there is a value:

```yaml
condition:
  - condition: template
    value_template: >-
      {{ has_value('sensor.<cpid>_transaction_id')
         and states('sensor.<cpid>_transaction_id') not in ['None', ''] }}
```

### Limiting future sessions

`transactionId` only means something for a `TxProfile`. To limit **future** sessions, send a `TxDefaultProfile` with no transaction binding at all — do not take the profile above and change only the purpose, as the leftover `transactionId` can get the profile rejected:

```yaml
- action: ocpp.set_charge_rate
  data:
    devid: <cpid>
    conn_id: 1
    custom_profile:
      chargingProfileId: "{{ tx_default_profile_id }}"
      stackLevel: "{{ stack_level }}"
      chargingProfilePurpose: TxDefaultProfile
      chargingProfileKind: Relative
      chargingSchedule:
        chargingRateUnit: A
        chargingSchedulePeriod:
          - startPeriod: 0
            limit: "{{ charge_current | float }}"
```

For OCPP 2.0.1, use the 2.0.1 shape above with `"chargingProfilePurpose": "TxDefaultProfile"` and the `transactionId` line removed.

## Units, voltage and phases

The examples below convert power to a current, so they depend on three things you must set to match your installation:

* **Units.** A power sensor may report W or kW. Check which, and convert: the examples note the unit they expect.
* **Voltage.** The voltage the *charger* is fed at, which is not always what your meter reports per phase. On a line-to-neutral supply it is the phase voltage, e.g. 230 V in much of the EU. On a North American split-phase circuit the charger sits across two legs, so it sees 240 V even though each leg measures 120 V to neutral.
* **Phases.** A charge current limit is **per phase**. On a balanced three-phase supply, a total power of P watts corresponds to `P / (3 × voltage)` amps per phase, not `P / voltage`.

There are two easy ways to get this wrong, and both ask for more current than you meant:

* Treating a three-phase supply as single-phase: 4600 W becomes `4600 / 230 = 20 A` instead of `4600 / (3 × 230) ≈ 6.7 A` — three times too much.
* Using the line-to-neutral voltage on a split-phase circuit: a 7.2 kW charger becomes `7200 / 120 = 60 A` instead of `7200 / 240 = 30 A` — twice too much.

Set `voltage` and `phases` in the examples below to match how your charger is actually fed: 230 and 1 for a single-phase EU supply, 230 and 3 for three-phase, 240 and 1 for North American split-phase. These formulas assume a balanced supply; if yours is not, measure the phase you are actually limiting.

## Solar current

The solar system usually reports its production in Watts or kW. To convert this to amps available for your EV charger, divide the watts by the line voltage and by the number of phases.

You can create a template sensor for this. The `availability` template is what keeps a missing input from being read as a genuine zero — the sensor goes unavailable instead of quietly reporting 0 A:

```yaml
template:
  - sensor:
      - name: "Solar charge current"
        unique_id: solar_charge_current
        unit_of_measurement: "A"
        device_class: current
        state_class: measurement
        # is_number rejects unknown, unavailable and a meter that reports
        # something like "error"; the age check catches one that has
        # simply stopped publishing while still looking available.
        availability: >-
          {{ is_number(states('sensor.solaredge_power'))
             and (now() - states.sensor.solaredge_power.last_reported).total_seconds() < 900 }}
        state: >-
          {% set phases = 3 %}
          {% set voltage = 230 %}
          {% set solar_w = states('sensor.solaredge_power') | float(0) %}
          {{ (solar_w / (voltage * phases)) | round(0, 'floor') }}
```

This sensor contains the solar current in amps per phase, rounded down so it never asks for more than is actually available.

## Smart-meter

The paragraph above suggests that nearly all the solar current is prioritized for the EV charger. However, this can lead to situations where other high-demand appliances, such as a washing machine or hot tub, still draw power from the grid even when solar energy is available.

To avoid this, you can use the data provided by your smart meter sensors. By integrating smart meter data into your home automation system, you can dynamically adjust the EV charging rate based on real-time energy consumption. This ensures that the EV primarily charges using excess solar power while minimizing reliance on grid electricity during periods of high household demand.

For this it is important to know the current you deliver or receive from the grid. Depending on your smart meter sensors you might have this current available in a sensor, or you might have it as power. The example below uses power to and from the grid (in kW) and converts it to a current which is negative when receiving from the grid.

Every input is checked in `availability`, not just defaulted in `state`. `is_number` is used rather than `has_value` because a meter can stay "available" while publishing something that is not a number at all. Each input carries its own `last_reported` age because they can freeze independently: an export reading stuck at 5 kW while import keeps ticking looks entirely healthy if you timestamp only one of them. `last_reported` is used instead of `last_updated` so repeated reports of the same valid value count as fresh.

This example assumes the meter reports at least every 10 seconds. It allows 30 seconds without a report and runs a watchdog every 10 seconds, so a frozen input becomes unavailable less than 40 seconds after its last report. Change both figures to match the real reporting interval, allowing only a small number of missed samples. The state triggers react immediately to changed readings; the watchdog also catches a sensor that simply stops publishing. A renamed or dropped import sensor would otherwise read as `0 kW` — indistinguishable from a house drawing nothing — and the correction would quietly stop working. The voltage is range-checked too: a meter that publishes a literal `0 V` while restarting converts perfectly well to the number zero, so `| float(230)` would not save you from dividing by it.

```yaml
template:
  - triggers:
      - trigger: state
        entity_id:
          - sensor.p1_meter_p1_voltage
          - sensor.p1_meter_p1_returned
          - sensor.p1_meter_p1_power
      - trigger: time_pattern
        seconds: "/10"
    sensor:
      # The current still available to use; negative means you are
      # already importing from the grid.
      - name: "Grid current available"
        unique_id: grid_current_available
        unit_of_measurement: "A"
        device_class: current
        state_class: measurement
        availability: >-
          {% set max_age_seconds = 30 %}
          {{ is_number(states('sensor.p1_meter_p1_voltage'))
             and is_number(states('sensor.p1_meter_p1_returned'))
             and is_number(states('sensor.p1_meter_p1_power'))
             and states('sensor.p1_meter_p1_voltage') | float(0) > 100
             and states('sensor.p1_meter_p1_voltage') | float(0) < 300
             and (now() - states.sensor.p1_meter_p1_voltage.last_reported).total_seconds() < max_age_seconds
             and (now() - states.sensor.p1_meter_p1_returned.last_reported).total_seconds() < max_age_seconds
             and (now() - states.sensor.p1_meter_p1_power.last_reported).total_seconds() < max_age_seconds }}
        state: >-
          {% set phases = 3 %}
          {% set voltage = states('sensor.p1_meter_p1_voltage') | float(230) %}
          {% set exported_kw = states('sensor.p1_meter_p1_returned') | float(0) %}
          {% set imported_kw = states('sensor.p1_meter_p1_power') | float(0) %}
          {{ ((exported_kw - imported_kw) * 1000 / (voltage * phases)) | round(1) }}
```

A positive value means you can increase the EV charge current by that much; a negative value means you need to decrease it.

(designing-your-automation)=
## Designing your automation

The pieces above are deliberately building blocks rather than a finished control loop. What to do with the numbers depends on your supply, your charger and your tolerance for getting it wrong, and the details that decide whether such an automation is safe cannot be captured in a snippet. Before you wire one up, work through these:

* **Fail safe, not open.** Decide what happens when a sensor is unavailable. Falling back to "leave the limit where it was" is the wrong direction for overload protection: the moment you cannot see the grid is the moment to be cautious. Send a current your supply can always carry instead, and make sure every input the calculation uses is checked — including the charger's own current sensor, which is just as capable of going unavailable as the meter is.

* **Do not let a safety update be dropped.** An automation triggered only by the meter never runs when the meter stops updating, and `mode: single` discards a new trigger while a previous run is still waiting on the charger. Trigger when the derived safety sensor becomes unavailable, add a periodic watchdog, trigger on the transaction as well as the meter, choose the mode deliberately, and test what happens when the charger is slow to answer.

* **Control retries and update volume.** Coalesce superseded increases, allow only one profile write to be in flight, and use a minimum change and a minimum interval for ordinary adjustments. Do not delay an overload reduction behind that interval. After a timeout, use bounded retries with backoff and jitter; an unbounded retry loop can keep a charger and Home Assistant busy throughout an outage while still leaving the old limit active.

* **Clamp to what the installation allows.** Most chargers refuse to charge below about 6 A, so a calculated 4 A is not a gentle reduction — it is a rejected profile and the previous limit staying in force. Cap the upper end at the supply's per-phase rating too, and decide explicitly whether "below the minimum" means suspend the session or leave it at the minimum.

* **An accepted profile is a request, not a confirmation.** A rejected profile fails the action, but an accepted one may still have no effect, for example under a profile at a higher stack level. Watching `sensor.<cpid>_current_import` afterwards can tell you a limit is being *exceeded*, but it cannot confirm one is in effect: a car that is tapering, paused, or simply charging slowly sits below the limit whether or not the charger ever installed it.

* **Match the protocol version.** The two profile shapes above are not interchangeable, and neither is the transaction id's type.

## Maximum charge

A similar solution could be used to check how much power is still available from the grid, subtracting all power used by other appliances in your house. This way you can charge your EV as fast as possible without overloading your main fuse.

Whatever you compute, clamp the result to what your installation and charger actually allow — the supply's per-phase rating and the charger's own minimum and maximum current. Most chargers will not charge below about 6 A.

How long a supply tolerates a given overload before its protection opens depends on the device — fuse class, breaker curve, ambient temperature, conductor and termination ratings — and on local rules, so there is no universal figure to design against. Treat the rated current as the limit for normal operation rather than something to exceed briefly, and take any timing assumption from the data sheet of the device actually installed, or from a qualified electrician.

That matters more than it sounds: if the protection does open, it takes Home Assistant, your network and the charger with it, so nothing is left to correct the overload.
