Supported devices
=================

The integration supports **OCPP 1.6J**, **OCPP 2.0.1** and **OCPP 2.1** (experimental). Chargers that comply with OCPP 1.6J should work even if they are not listed below. Available features vary by model and firmware.

Find your charger below and select its name for setup instructions and known issues. Where only the model is listed, the link goes to the manufacturer.

**Reported to work** summarizes user reports for the models and firmware described on this page. A dash means no specific functions were reported. Other functions may also work.

**Should work** means an owner has tested this model with another OCPP system. The features in those reports still need confirmation with this integration.

**Verified on** links to a tested integration version and its source, or to the pull request or commit used for the test. If the version is unclear, the date links to the owner’s report and shows when it was posted. A dash means no test with this integration was found for that model.

| Charger | Reported to work | Good to know | Verified on |
| --- | --- | --- | --- |
| [ABB Terra AC](#abb-terra-ac-chargers) | Meter readings, [profile accepted at 2](https://github.com/lbbrhzn/ocpp/issues/2195#issuecomment-6074992313) | Manual measurands, lower stack level [#2238](https://github.com/lbbrhzn/ocpp/pull/2238) | [v0.11.4](https://github.com/lbbrhzn/ocpp/releases/tag/v0.11.4) ([#2158](https://github.com/lbbrhzn/ocpp/issues/2158#issuecomment-5796262451)) |
| [Alfen Eve Single Pro-line](https://alfen.com/en/ev-charge-points/alfen-product-range) | — |  | [v0.5.0](https://github.com/lbbrhzn/ocpp/releases/tag/v0.5.0) ([#1031](https://github.com/lbbrhzn/ocpp/issues/1031)) |
| [Alfen Eve Single S-line](https://alfen.com/en/ev-charge-points/alfen-product-range) | — |  | [21 Jul 2021](https://github.com/lbbrhzn/ocpp/issues/19#issuecomment-884265953) |
| [Autel MaxiCharger](#autel-maxicharger) | Start, stop, limits | Absolute station schedule [#2154](https://github.com/lbbrhzn/ocpp/pull/2154) | [v0.10.15](https://github.com/lbbrhzn/ocpp/releases/tag/v0.10.15) ([#1523](https://github.com/lbbrhzn/ocpp/issues/1523#issuecomment-4320366945)) |
| Charge Amps Aura | Charging on connector 1 | Only the first outlet worked in this test | [11 Oct 2024](https://github.com/lbbrhzn/ocpp/discussions/816#discussioncomment-10915678) |
| Charge Amps Dawn | Connection, messages | Charging controls unconfirmed | [06 Jun 2023](https://github.com/lbbrhzn/ocpp/discussions/816#discussioncomment-6104054) |
| [Charge Amps Halo](#charge-amps-halo) | Diagnostics, meter readings | Current can read half the actual value [#2356](https://github.com/lbbrhzn/ocpp/pull/2356) | [v0.8.4](https://github.com/lbbrhzn/ocpp/releases/tag/v0.8.4) ([#1576](https://github.com/lbbrhzn/ocpp/issues/1576)) |
| [Charge Amps Luna](#charge-amps-luna) | Connection, meter readings | Check individual phase currents [#2356](https://github.com/lbbrhzn/ocpp/pull/2356) | [22 Jul 2026](https://github.com/lbbrhzn/ocpp/discussions/816#discussioncomment-17731351) |
| [CTEK Chargestorm Connected 1](#ctek-chargestorm-connected-1-dual-connectors) | — | Setup guide | [PR #1689](https://github.com/lbbrhzn/ocpp/pull/1689) |
| [CTEK Chargestorm Connected 2](#ctek-chargestorm-connected-2) | — | Setup guide | [9 Jan 2022](https://github.com/lbbrhzn/ocpp/issues/287) |
| DazeBox Home | Diagnostics, Charge Control | Ethernet, current limit failed (0.10.13) | [26 Feb 2026](https://github.com/lbbrhzn/ocpp/discussions/1836#discussioncomment-15936626) |
| [Easee Home](#easee-home) | Remote start | Tested with a registered RFID card | [PR #2326](https://github.com/lbbrhzn/ocpp/pull/2326) ([#2317](https://github.com/lbbrhzn/ocpp/issues/2317#issuecomment-7918421111)) |
| Elecq Home | [Start, stop, some readings](https://github.com/lbbrhzn/ocpp/discussions/1721) | Maximum Current was unreliable | [25 Oct 2025](https://github.com/lbbrhzn/ocpp/issues/1780) |
| [EN+ Caro](#en-caro-series-home-wallbox) | Meter readings | Some sensors stay unknown | [19 Feb 2025](https://github.com/lbbrhzn/ocpp/issues/1517) |
| [EntraTek Power Dot Fix](#entratek-power-dot-fix-iocharger-ioch10-22t) | Start, stop, current limits | Select measurands if only voltage appears | [29 Mar 2024](https://github.com/lbbrhzn/ocpp/issues/1124) |
| [Etrel Inch Pro](#etrel---inch-pro) | — | Allow central authorization | — |
| [EVBox Elvi](https://evbox.com/en/ev-chargers/elvi) | — |  | [v0.9.0](https://github.com/lbbrhzn/ocpp/releases/tag/v0.9.0) ([#1744](https://github.com/lbbrhzn/ocpp/issues/1744)) |
| [EVBox Livo](#evbox-livo-tested-three-phase-16-a-ocpp-201-over-wss) | Charging, RFID, remote stop | OCPP 2.0.1, energy readings only | [PR #2336](https://github.com/lbbrhzn/ocpp/pull/2336) |
| [EVEC VEC01](#evec-vec01) | Start, stop, reset, meter readings | Use Ethernet for OCPP | [v0.10.9](https://github.com/lbbrhzn/ocpp/releases/tag/v0.10.9) ([#1802](https://github.com/lbbrhzn/ocpp/discussions/1802)) |
| [Evnex E and X](#evnex-e-series--x-series-charging-stations) | Brief connection | Custom server support is being phased out | E7-T2S only, [v0.3.10](https://github.com/lbbrhzn/ocpp/releases/tag/v0.3.10) ([#154](https://github.com/lbbrhzn/ocpp/issues/154)) |
| [FastAmps Alpha 7 (A7)](#fastamps-alpha-7-a7) | Start, stop, pause, resume, meter readings | Remote stop fixed in core 0.61 | [v0.14.0](https://github.com/lbbrhzn/ocpp/releases/tag/v0.14.0) ([#1826](https://github.com/lbbrhzn/ocpp/discussions/1826#discussioncomment-20546971)) |
| [FoxESS A-series](#foxess-a-series-tested-a022kp1-firmware-110106) | Start, stop, limits, metering | Use OCPP 1.6J | Patched [v0.10.17](https://github.com/lbbrhzn/ocpp/releases/tag/v0.10.17) ([#2050](https://github.com/lbbrhzn/ocpp/issues/2050)) |
| [Fronius Wattpilot Home 22J](#fronius-wattpilot-home-22j) | Connection | Some entities stay unknown | [8 Sep 2025](https://github.com/lbbrhzn/ocpp/issues/1711) |
| [Garo Entity Pro](https://www.garo.se/en/professional/products/e-mobility/wallbox/entity-pro/wallbox-entity-pro-22-sigi-o) | Phase switching |  | [PR #1050](https://github.com/lbbrhzn/ocpp/pull/1050) ([#1035](https://github.com/lbbrhzn/ocpp/issues/1035#issuecomment-1912829361)) |
| [go-e Charger PRO](#go-e-charger-pro) | **Should work** | Phase switching failed in the test | — |
| [Grizzl-E](#united-chargers-inc---grizzl-e) | 03.09.0 accepted but ignored limits | [Skip OCPP schema validation](https://github.com/lbbrhzn/ocpp/pull/362) [(5.x partial)](https://github.com/lbbrhzn/ocpp/issues/442#issuecomment-1077816308) | [v0.4.36](https://github.com/lbbrhzn/ocpp/releases/tag/v0.4.36) ([#675](https://github.com/lbbrhzn/ocpp/pull/675)) |
| [Grizzl-E GRU 48A 2024](#grizzl-e-gru-48a-2024) | Readings, start | Optional StartChargingAfterConnect | [v0.15.0](https://github.com/lbbrhzn/ocpp/releases/tag/v0.15.0) ([#2358](https://github.com/lbbrhzn/ocpp/issues/2358)) |
| Growatt THOR 03AS | Start, stop | [Measured current stayed at 16 A](https://github.com/lbbrhzn/ocpp/discussions/775#discussioncomment-5242982) | [21 Feb 2023](https://github.com/lbbrhzn/ocpp/discussions/775) |
| [Growatt THOR 22AS](#growatt-thor-22as) | Meter readings | No battery state of charge reported | [v0.8.2](https://github.com/lbbrhzn/ocpp/releases/tag/v0.8.2) ([#1514](https://github.com/lbbrhzn/ocpp/issues/1514#issuecomment-2704848580)) |
| [Hager Witty](#hager-witty) | Readings, start (Witty One) | Manual measurands on XVL122C | One, [25 Nov 2025](https://github.com/lbbrhzn/ocpp/issues/1811#issuecomment-3575568854) / XVL122C, [v0.10.15](https://github.com/lbbrhzn/ocpp/releases/tag/v0.10.15) ([#1983](https://github.com/lbbrhzn/ocpp/issues/1983#issuecomment-4812390444)) |
| Hager Witty Plus | Charging | May reboot on first charge after idle | [06 Oct 2026](https://github.com/lbbrhzn/ocpp/discussions/2189) |
| [Huawei SCharger](#huawei-scharger-fusioncharge) | Start, stop, measured power response | Three-phase supply option for 22KT [#2254](https://github.com/lbbrhzn/ocpp/pull/2254) | [7bd6938](https://github.com/lbbrhzn/ocpp/commit/7bd69389d1d660e1b79811a4aceed56698012900) ([PR #2272](https://github.com/lbbrhzn/ocpp/pull/2272)) |
| IYILO RA48 | Owner reports normal use | Firmware 1.2.9, 1.2.10 and 1.3.29 | [14 Aug 2026](https://github.com/lbbrhzn/ocpp/discussions/2074) |
| KEBA P30 | Charging, [6 A accepted, still drawing 6.6 A](https://github.com/lbbrhzn/ocpp/issues/2312) | [Default profile](https://github.com/lbbrhzn/ocpp/issues/2312#issuecomment-7911486389) during charging, v0.14.0 [#2272](https://github.com/lbbrhzn/ocpp/pull/2272) | [18 Dec 2026](https://github.com/lbbrhzn/ocpp/issues/2312) |
| [Legrand Green’Up](#legrand-greenup) | Current limits | Check the IP kit firmware | [23 Sep 2024](https://github.com/lbbrhzn/ocpp/issues/1248#issuecomment-2367315640) |
| Malmberg Evon One | Use with EV Smart Charging | Individual commands unconfirmed | [25 Jun 2025](https://github.com/lbbrhzn/ocpp/discussions/1645) |
| [MaXpeedingrods](https://www.maxpeedingrods.com/category/ev-charger.html) | Charging power adjustment |  | [25 Dec 2023](https://github.com/lbbrhzn/ocpp/issues/1022) |
| [Mennekes Amtron Charge Control](https://www.mennekes.de/emobility/produkte/charge-control/) | — |  | [12 Mar 2025](https://github.com/lbbrhzn/ocpp/pull/1575) |
| [Morek Smart AC](#morek-smart-ac-charger) | Connection, [MEV11 accepted level 4](https://github.com/lbbrhzn/ocpp/issues/2195#issuecomment-6063570399) | FW 2.0.9+, idle interval 0, lower stack level [#2238](https://github.com/lbbrhzn/ocpp/pull/2238) | [19 May 2025](https://github.com/lbbrhzn/ocpp/pull/1628) |
| [myenergi Zappi 2](#myenergi-zappi-2) | Readings, measured 16, 10 and 24 A | [Longer timeout](https://github.com/lbbrhzn/ocpp/commit/aad2886f6), custom TxDefaultProfile | Patched [v0.13.0](https://github.com/lbbrhzn/ocpp/releases/tag/v0.13.0) ([#2290](https://github.com/lbbrhzn/ocpp/issues/2290)) |
| myenergi Zappi Glo | Communication | The charger rejected current changes | [30 Apr 2026](https://github.com/lbbrhzn/ocpp/discussions/1951) |
| [NEcharge Pro](#necharge-pro) | **Should work** | Fixed current steps | — |
| Ocular IQ Home 7 kW | Connection, basic controls | No energy sensors in the initial test | [23 Nov 2026](https://github.com/lbbrhzn/ocpp/discussions/2274) |
| Ocular IQ Wallbox IOCAH10-22S | Energy, power, session data, controls | [Manual measurands](https://github.com/lbbrhzn/ocpp/discussions/789#discussioncomment-15303420). Resets reported | [10 Mar 2023](https://github.com/lbbrhzn/ocpp/discussions/789) |
| [Ocular LTE Plus v3](#ocular-lte-plus-v3-tested-reports-as-bs-ev22-firmware-44832510q03197) | Charging | ONLINE, [Skip OCPP schema validation](https://github.com/lbbrhzn/ocpp/pull/362) [(stop)](https://github.com/lbbrhzn/ocpp/discussions/1976#discussioncomment-17415484) | [PR #2075](https://github.com/lbbrhzn/ocpp/pull/2075) |
| Project EV APEX-7.3 | Connection | Controls unconfirmed | [07 Oct 2025](https://github.com/lbbrhzn/ocpp/discussions/1757) |
| Project EV EVA-07S-SE | Charging control | Several months of use reported | [30 Nov 2022](https://github.com/lbbrhzn/ocpp/discussions/693) |
| Raedian NEO | Charging | Current regulation unconfirmed | [21 Aug 2026](https://github.com/lbbrhzn/ocpp/discussions/2085) |
| [Rheidon PC200 Pro (11 kW)](#rheidon-pc200-pro-11-kw) | **Should work** | External control required | — |
| [Rolec EVO](#rolec-evo) | Charging | The app can cap Maximum Current | [21 Aug 2025](https://github.com/lbbrhzn/ocpp/issues/1692) |
| [Schneider Charge EVH5A](#schneider-charge-evh5a) | Current adjustment | Check readings on your model | [17 Feb 2025](https://github.com/lbbrhzn/ocpp/issues/1429#issuecomment-2662917114) |
| [Schneider EVlink ProAC](#schneider-electric-evlink-proac) | RFID authorization | Set the Supervision URL | [PR #2087](https://github.com/lbbrhzn/ocpp/pull/2087) |
| [Schneider EVlink Wallbox Plus](#schneider-electric-evlink-wallbox-plus) | — | Discontinued | — |
| Sigenergy AC EV | Connection | Vendor setup, [unreliable start and stop](https://github.com/lbbrhzn/ocpp/discussions/1691#discussioncomment-15979561) | [19 Aug 2025](https://github.com/lbbrhzn/ocpp/discussions/1691) |
| [Sigenergy Sigen EV DC](#sigenergy-sigen-ev-dc-charger-tested-sigen-evdc-25-75s2) | Charge and discharge readings | No current control in the test | [v0.12.0](https://github.com/lbbrhzn/ocpp/releases/tag/v0.12.0) ([test](#sigenergy-sigen-ev-dc-charger-tested-sigen-evdc-25-75s2)) |
| [Simpson & Partners](#simpson--partners) | Basic functions |  | [v0.9.0](https://github.com/lbbrhzn/ocpp/releases/tag/v0.9.0) ([#1749](https://github.com/lbbrhzn/ocpp/issues/1749)) |
| [SolaX X3-HAC](#solax-x3-hac) | Start, current adjustment | Phase switching unconfirmed | [18 Feb 2025](https://github.com/lbbrhzn/ocpp/discussions/1516) |
| StarCharge Aurora 7 | Start, stop, some readings | No state of charge on v0.4.39 | [23 Jun 2023](https://github.com/lbbrhzn/ocpp/issues/857) |
| Sungrow AC011E-01 | Owner reports lower power | Increases unreliable on v0.10.8 | [29 Oct 2025](https://github.com/lbbrhzn/ocpp/issues/1789) |
| [Sungrow AC22E-01](#sungrow-ac22e-01-tested-firmware-le-011e100110150) | Connection, energy readings | [Skip OCPP schema validation](https://github.com/lbbrhzn/ocpp/pull/362) [(blanks show 0)](https://github.com/lbbrhzn/ocpp/pull/2217) | [v0.13.0](https://github.com/lbbrhzn/ocpp/releases/tag/v0.13.0) ([#2285](https://github.com/lbbrhzn/ocpp/issues/2285#issuecomment-7492913346)) |
| [SyncEV Compact](#syncev-compact-evcp) | Limits, meter readings | Force SMART, select and request readings | [v0.9.0](https://github.com/lbbrhzn/ocpp/releases/tag/v0.9.0) ([#1884](https://github.com/lbbrhzn/ocpp/issues/1884#issuecomment-3922471597)) |
| [Teison Smart MINI](#teison-smart-mini-wallbox) | Meter readings | May need manual reconnection | [v0.8.4](https://github.com/lbbrhzn/ocpp/releases/tag/v0.8.4) ([#1617](https://github.com/lbbrhzn/ocpp/issues/1617#issuecomment-2816897752)) |
| [Teltonika TeltoCharge EVC16150](#teltonika-teltocharge-evc16150) | Measured limit at 5, no effect at 4 | Level 4 accepted. Keep level 5 [#2238](https://github.com/lbbrhzn/ocpp/pull/2238) | [v0.13.0](https://github.com/lbbrhzn/ocpp/releases/tag/v0.13.0) ([#2300](https://github.com/lbbrhzn/ocpp/issues/2300)) |
| [Timxon EAW-A007S (A0)](#timxon-eaw-a007s-a0) | Offered current, draw unverified | Lower stack level [#2238](https://github.com/lbbrhzn/ocpp/pull/2238) (5 → 4) | [v0.11.4](https://github.com/lbbrhzn/ocpp/releases/tag/v0.11.4) ([#2158](https://github.com/lbbrhzn/ocpp/issues/2158)) |
| [V2C Trydan](https://v2charge.com/trydan) | — |  | [10 Jul 2022](https://github.com/lbbrhzn/ocpp/pull/563#issuecomment-1179782887) |
| [Vestel EVC04-AC22SW](https://www.vestel-echarger.com/EVC04_HomeSmart22kW.html) | — |  | — |
| [Wallbox Commander 2](#wallbox-commander-2) | Energy, current, power, voltage | Select measurands if only energy appears | [v0.12.3](https://github.com/lbbrhzn/ocpp/releases/tag/v0.12.3) ([#2258](https://github.com/lbbrhzn/ocpp/issues/2258)) |
| [Wallbox Pulsar and Copper SB](#wallbox-pulsar--copper-sb) | Verified by users |  | Pulsar Plus, [v0.4.42](https://github.com/lbbrhzn/ocpp/releases/tag/v0.4.42) ([#1150](https://github.com/lbbrhzn/ocpp/issues/1150)) / Copper SB, [19 Apr 2024](https://github.com/lbbrhzn/ocpp/issues/1136) |
| [Webasto NEXT](#webasto-next) | Start, stop, current limits | Power units: proposed fix [#2279](https://github.com/lbbrhzn/ocpp/pull/2279) | [28 Dec 2026](https://github.com/lbbrhzn/ocpp/pull/2279#issuecomment-8147452943) |
| [ZJ Beny BCP-A2N-P](#zj-beny-bcp-a2n-p) | — | OCPP availability varies by model | [18 Nov 2022](https://github.com/lbbrhzn/ocpp/discussions/690) |

Running several of these at once? See [Multiple central systems](https://github.com/lbbrhzn/ocpp/blob/main/docs/multiple-central-systems.md) for how actions are routed when more than one central system is configured.

## ABB Terra AC chargers

ABB Terra AC chargers with firmware version 1.8.21 and earlier fail to respond correctly when OCPP measurands are automatically detected by the OCPP integration. As of this writing, ABB has been notified, but no corresponding firmware fix is available.

### Issue Description

When automatic measurand detection is used in the OCPP integration with ABB Terra AC chargers:

1. The charger responds as if it supports all proposed measurands.
2. The integration then asks for all measurands to be reported.
3. When the integration tries to query which measurands are available after this configuration, the ABB Terra AC reboots.

As a result, the ABB charger becomes unusable with the OCPP integration, as the integration checks for available measurands on every charger boot, leading to a boot loop.

For more details and symptoms, see [Issue #1275](https://github.com/lbbrhzn/ocpp/issues/1275).

### Workaround

Fortunately, it is possible to configure the charger using manual configuration and to restore correct settings.

To use these chargers:

1. Disable "Automatic detection of OCPP Measurands".
   - Note: Automatic detection is enabled by default. Until configuration changes can be made online, you may need to remove the devices from this integration and add them again.
   - If "Automatic detection of OCPP Measurands" is disabled during configuration, you will be presented with a list of possible measurands.

2. When presented with the list of measurands, select only the following:
   - `Current.Import`
   - `Current.Offered`
   - `Energy.Active.Import.Register`
   - `Power.Active.Import`
   - `Voltage`

This list is based on the overview of OCPP 1.6 implementation for ABB Terra AC (firmware 1.6.6).

### Charging profiles rejected at the reported stack level

The charger rejects charging profiles at the `ChargeProfileMaxStackLevel` it reports ([Issue #1737](https://github.com/lbbrhzn/ocpp/issues/1737)). Enable **Charger accepts only stack levels below its reported maximum** in the charger options (see [Charging profile stack level](Charge_automation.md#charging-profile-stack-level)).

### [ABB Terra AC-W7-G5-R-0](https://new.abb.com/products/6AGC082156/tac-w7-g5-r-0)

### [ABB Terra AC-W11-G5-R-0](https://new.abb.com/products/6AGC082156/tac-w11-g5-r-0)

### [ABB Terra AC-W22-T-0](https://new.abb.com/products/6AGC081279/tac-w22-t-0)

### [ABB Terra TAC-W22-T-RD-MC-0](https://new.abb.com/products/6AGC081281/tac-w22-t-rd-mc-0)

## [Alfen - Eve Single Pro-line](https://alfen.com/en/ev-charge-points/alfen-product-range)

## [Alfen - Eve Single S-line](https://alfen.com/en/ev-charge-points/alfen-product-range)

## [Autel MaxiCharger](https://autelenergy.us/pages/residential)
The MaxiCharger works with the OCPP integration, but the community has run into a few quirks - see [Issue #1523](https://github.com/lbbrhzn/ocpp/issues/1523) for the full discussion.

Confirmed working on units reporting `MaxiChargerAC` as their model over `BootNotification` (vendor `Autel`, firmware `PFA0102|V0.00.00|V1.38.00||2.4.3.0`), speaking OCPP 1.6-J. Worth stating explicitly because Autel support has told at least one owner that their unit does not support OCPP and that only the AC Smart Elite does; that is not the case.

On a local network no TLS setup is needed - a plain `ws://<home-assistant-ip>:9000` server URL in the charger's OCPP settings is enough. The section below applies only if you are terminating TLS with a reverse proxy.

### Station-wide maximum current (`number.<cpid>_maximum_current`) is rejected

The MaxiCharger rejects the `ChargePointMaxProfile` that the integration normally sends to enforce a whole-station charging ceiling (e.g. from `number.<cpid>_maximum_current` or the `set_charge_rate` action) because that profile is `Relative` by default, and Autel's firmware does not honour a relative schedule there - see [Issue #1565](https://github.com/lbbrhzn/ocpp/issues/1565).

Enable **Send the station charging limit as an absolute schedule** in the charge point's options (Settings -> Devices & Services -> OCPP -> configure the charger) to work around this. It makes the integration send that same profile as an `Absolute` schedule anchored at a fixed, arbitrary past timestamp instead, which the MaxiCharger accepts. Per-connector limits (`TxDefaultProfile`/`TxProfile`, used while a session is active) are unaffected either way.

### Getting `wss://` (TLS) working behind a reverse proxy (e.g. Traefik)

If you're terminating TLS with a reverse proxy such as Traefik (e.g. using Let's Encrypt), the "certificate" field in the Autel's OCPP server setup is required. The charger will silently drop the `wss://` connection if you do not provide a certificate file.

You can either upload the self-generated certificate, or the root CA. An example for Let's Encrypt:

1. Download the ISRG Root X1 certificate from https://letsencrypt.org/certs/isrgrootx1.pem
2. Verify the chain validates against it before touching the charger:
   ```bash
   openssl s_client -connect your.ocpp.host:PORT \
     -servername your.ocpp.host \
     -CAfile isrg-root-x1.pem
   ```
   If you see `Verify return code: 0 (ok)`, uploading that certificate to the Autel will work.
3. Upload the certificate to the Autel's OCPP server configuration (the "certificate" field), along with your `wss://` server URL.

### Automation quirks

When writing automations against the MaxiCharger:

- Start/stop charging via `switch.<cpid>_charge_control`, not a remote-start service call.
- If a session is stopped via `switch.<cpid>_charge_control` while the car stays plugged in (e.g. leaving an off-peak window), the connector sits in `Finishing` rather than going back to `Available`. It won't accept a new session on its own when charging should resume (e.g. the next off-peak window) - press `button.<cpid>_reset` to start a new session without unplugging the car.
- Gate on `sensor.<cpid>_status_connector`, not `sensor.<cpid>_status`. The latter can read `Available` while a car is plugged in and simply not drawing current; the connector sensor reported `SuspendedEV` for the same charger at the same moment.

## Charge Amps Halo

An owner with [two Halos on a single-phase supply](https://github.com/lbbrhzn/ocpp/issues/2348) sometimes saw about 12.6 A in `Current.Import` while the car was drawing 25.2 A. Check the individual phase readings before using the average for load balancing. [PR #2356](https://github.com/lbbrhzn/ocpp/pull/2356) excludes phase readings within 0.1 A of zero from the average.

## Charge Amps Luna

On 22 Jul 2026, an owner [reported a successful connection and sensor readings](https://github.com/lbbrhzn/ocpp/discussions/816#discussioncomment-17731351) on firmware 1.7.5.

If the average current looks too low, check the individual phases. In a [two-phase charging example reported on 27 Dec 2026](https://github.com/lbbrhzn/ocpp/pull/2356), the idle phase reported −0.001 A. Including it reduced the average from 12.69 A to 8.46 A. The fix in that PR excludes readings within 0.1 A of zero from the average.

## [CTEK Chargestorm Connected 1, dual connectors](https://www.ctek.com/uk/ev-charging/chargestorm-connected-1)
See CTEK Chargestorm Connected 2 below for getting started instructions.

## [CTEK Chargestorm Connected 2](https://www.ctek.com/uk/ev-charging/chargestorm%C2%AE-connected-2)
[Jonas Karlsson](https://github.com/jonasbkarlsson) has written a [getting started guide](https://github.com/jonasbkarlsson/ocpp/wiki/CTEK-Chargestorm-Connected-2) for connecting CTEK Chargestorm Connected 2.

## Easee Home

A user tested `ocpp.start_transaction` with an existing RFID card ID in `id_tag` using the [#2326 test build](https://github.com/lbbrhzn/ocpp/pull/2326). [Easee assigned the session to the correct user account](https://github.com/lbbrhzn/ocpp/issues/2317#issuecomment-7918421111). The user [also confirmed remote starts with a second car](https://github.com/lbbrhzn/ocpp/issues/2317#issuecomment-7922576059).

During some early attempts, Home Assistant reported `Rejected` even though charging started. Check whether the car is already charging before retrying.

## [EN+ Caro Series Home Wallbox](https://www.en-plustech.com/product/caro-series-wallbox/)
This charger is often white-labelled by other vendors, including [cord](https://www.cord-ev.com/cord-one.html) and [EV Switch](https://www.evswitchstore.com.au/pages/ev-charger-range).

Note the charger's serial number - this is the number that you need to specify for the `Charge point identity` when you configure the OCPP integration in Home Assistant if the OCPP integration does not discover your charger, and also to request a firmware update for versions earlier than 1.0.25.130.

For firmware versions earlier than 1.0.25.130 the only way you can update firmware is by connecting to the evchargo OCPP server at `wss://ocpp16.evchargo.com:33033/` and emailing your serial number to `support@en-plus.com.cn` requesting that your firmware is updated.

You will probably want to update your firmware if it is earlier than 1.0.25.130 before configuring your charger to connect to your own OCPP server.

Firmware 1.0.25.130 has a firmware update option on the configuration interface (on IP address 192.168.4.1) which you can access by power-cycling the charger and connecting to its access point (see below).

If you have already installed the OCPP integration and have the default `charger` charge point installed, then you will need to re-configure this with the correct charge point identity (by removing and re-adding the OCPP integration) to change from the default `charger` charge point identity before configuring the charger.

Connect to the charger's access point (AP) by powering down the charger (i.e. switch off the charger's isolator or circuit breaker) and powering it back on a few seconds later.  The charger's access point becomes available for 15 minutes, and the SSID matches the charger's serial number (starting with SN).  Log in to the configuration interface on the IP address 192.168.4.1.

If doing this from a phone, you may need to set the phone to _Flight Mode_ first, and enable WiFi if required to enable the rest of the configuration to complete.

The username and password for the web interface are provided in the charger manual (case sensitive).

Configure the network mode to WiFi or Ethernet, and (in the field with an icon that looks like a router with three aerials) enter the address of your Home Assistant server including the port and protocol (e.g. `ws://myhomeassistant.tld:9000` or `wss://myhomeassistant.tld:9000` if you are using secure sockets).

The charger user interface will append the serial number when you leave the field - this is correct and expected.

Save, and the charger will reboot.

Reconnect to the charger's SSID, and log in again to 192.168.4.1 to confirm that the Network Status is online.  This confirms that the charger has an internet connection via Ethernet or WiFi and is connected to your OCPP server in Home Assistant.  Once enabled, the charger doesn't connect to the vendor server anymore and can be controlled only from Home Assistant or locally via Bluetooth.

Even though the device accepts all measurands, the key working ones are
   - `Current.Import`
   - `Current.Offered`
   - `Energy.Active.Import.Register`
   - `Voltage` - although this shows a constant voltage or zero unless a charging session is in progress.
   - `Transaction.ID`

You may wish to disable sensors that show `Unknown` after you've completed a charging session, as they will never provide data with the current firmware 1.0.25.130.

## EntraTek Power Dot Fix (IOCharger IOCH10-22T)

An owner could [start and stop charging and adjust the three-phase current from 6 A up to the maximum](https://github.com/lbbrhzn/ocpp/issues/1124). If you [only see voltage](https://github.com/lbbrhzn/ocpp/issues/1150#issuecomment-2212399432), try [selecting measurands manually](installation.md#measurands).

## [Etrel - Inch Pro](https://etrel.com/charging-solutions/inch-pro/)
To allow a custom OCPP server such as HA to set up a transaction ID, it is necessary to set under Users > Charging Authorization the
authorization type to either `Central system only` or `Charger whitelist and central system` otherwise the OCPP integration won't
match transactions and it won't report some meter values such as session time.

## [EVBox Elvi](https://evbox.com/en/ev-chargers/elvi)

## EVBox Livo (tested: three-phase, 16 A, OCPP 2.0.1 over `wss`)

Connecting, charging, RFID authorization and remote stop work. During a session the charger only reports energy, so Power, Current and Voltage stay `Unknown`. RFID is only checked after enabling `AuthCtrlr.Enabled` on the charger.

## EVEC VEC01

On 12 Nov 2025, an owner [reported using the VEC01 over Ethernet](https://github.com/lbbrhzn/ocpp/discussions/1802) with integration version [0.10.9](https://github.com/lbbrhzn/ocpp/releases/tag/v0.10.9). The app used Wi-Fi, but the OCPP connection required the internal Ethernet port.

**Charge Control** started and stopped charging, although the switch took a few seconds to update. The owner could reset the charger and read voltage, current, power and temperature.

## [Evnex E Series & X Series Charging Stations](https://www.evnex.com/)
(Ability to configure a custom OCPP server such as HA is being discontinued)

## FastAmps Alpha 7 (A7)

An [owner report from 19 Dec 2026](https://github.com/lbbrhzn/ocpp/discussions/1826#discussioncomment-20546971) covers a single-phase A7 in Full control mode over OCPP 1.6J with core firmware 0.61, communications firmware 0.9.27 and integration version [0.14.0](https://github.com/lbbrhzn/ocpp/releases/tag/v0.14.0).

- Remote start and stop worked without unplugging the car. On earlier firmware the charger had reported `Finishing` while the car continued charging.
- A 0 A limit paused charging. Clearing the charging profiles resumed it. On OCPP 1.6, `ocpp.clear_profile` without a connector ID clears all profiles, including custom limits.
- Automatic detection found only energy. Selecting measurands manually also gave current, offered current, power, temperature and voltage. Check the selection after a charger reboot.

## [FoxESS A-series](https://www.fox-ess.com/) (tested: A022KP1, firmware 1.10/1.06)

Works well on OCPP 1.6J: remote start/stop, status, metering and the `Maximum Current` control all behave. The firmware's OCPP 2.0.1 support has several defects, all reproduced on the wire and confirmed by FoxESS support as protocol-level firmware defects, logged with their engineering team (no fix timeline yet). **Until fixed firmware ships, FoxESS's own guidance matches ours: run this charger on 1.6J.** On 2.0.1:

* `Maximum Current` does not work. The firmware validates 2.0.1 requests against its 1.6 schema and rejects every spec-valid `SetChargingProfile` with `PropertyConstraintViolation: csChargingProfiles validation failed` (a 1.6 field name), so the slider has no effect on the charger.
* Restarting a stopped charge can knock the charger offline. A `RequestStartTransaction` sent within a few minutes of a `RequestStopTransaction` is accepted and opens a transaction, but no power is ever offered to the vehicle (the charger reports `SuspendedEV`), and the charger then drops offline entirely. Automations that stop and later restart charging - tariff windows, state-of-charge limits - hit this path.
* Only session energy is reported by default (`TxUpdatedMeasurands = Energy.Active.Import.Register`), so Power/Current/Voltage sensors stay unavailable unless additional measurands are configured on the charger itself.
* `connectorStatus: Available` is reported after every transaction ends even with the cable still plugged in (on 1.6 the same firmware correctly reports `Finishing`/`Preparing`), so plug detection via the status sensor is unreliable.
* If the charger's app is left on protocol *auto* while the integration pins 2.0.1, the firmware sends 1.6-shaped messages over the negotiated `ocpp2.0.1` connection.

Reconnection (either protocol): the charger's OCPP client does not reliably redial after an established connection drops. After a Home Assistant restart or an integration reload, silent gaps of ~6 to 19+ minutes before the next connection attempt have been observed (occasionally it reconnects immediately), while a *refused* handshake - e.g. a protocol mismatch - is retried every ~10 seconds indefinitely. If the charger's entities stay unavailable after an HA restart, re-apply the protocol setting in the FoxESS app: that forces a reconnect within ~90 seconds.

## Fronius Wattpilot Home 22J

With firmware 42.5, the charger [connected over OCPP 1.6J](https://github.com/lbbrhzn/ocpp/issues/1711). Home Assistant created entities, but some stayed `Unknown`. The report does not cover charging controls.

## [Garo Entity Pro](https://www.garo.se/en/professional/products/e-mobility/wallbox/entity-pro/wallbox-entity-pro-22-sigi-o)

## Growatt THOR 22AS

With firmware `THOR_22AS-V2.2.16-20240902`, an owner saw [voltage, current, power and temperature](https://github.com/lbbrhzn/ocpp/issues/1514) in Home Assistant after upgrading to integration version 0.8.2. [Battery state of charge remained unavailable](https://github.com/lbbrhzn/ocpp/issues/1514#issuecomment-2705706089).

## Hager Witty

- **Witty One**. An owner saw [voltage and offered current after charging](https://github.com/lbbrhzn/ocpp/issues/1811#issuecomment-3574280370) and [started charging with Charge Control](https://github.com/lbbrhzn/ocpp/issues/1811#issuecomment-3575568854) when the connector entered `Preparing`. Another owner reported [unexpected reboots interrupting sessions](https://github.com/lbbrhzn/ocpp/issues/2276) on model XVR107STP1 with firmware V1.2.2.9.
- **XVL122C**. On firmware V1.2.2.2, [selecting measurands manually](https://github.com/lbbrhzn/ocpp/issues/1983#issuecomment-4811733600) restored the readings.

## Huawei SCharger (FusionCharge)

Power-only: the charger reports `ChargingScheduleAllowedChargingRateUnit` as `Power`, so the integration converts current limits to watts. A three-phase Huawei won't charge below about 4140 W, 6 A on each phase ([Issue #1810](https://github.com/lbbrhzn/ocpp/issues/1810)). On a three-phase model such as the SCharger-22KT, enable **Charger is fed three-phase** in the charger options, then set Maximum Current again. Otherwise a limit set before any per-phase meter values arrive, as after a restart, is converted for one phase, so a limit below 18 A goes out under 4140 W and the charger ends the session ([Issue #2224](https://github.com/lbbrhzn/ocpp/issues/2224)). With it on, every limit is converted for three phases, so a single-phase car can draw up to three times the current set. Unless the charger reports its voltage between phases, the conversion takes each phase as fed to neutral, so on a supply without neutral, such as a 230 V IT network, the charger can draw about 1.7 times the current set. Leave it off on the single-phase SCharger-7KS.

**Verified with OCPP 1.6:** SCharger-22KT-S0, firmware `V100R023C10SPC231`, and integration commit [`7bd6938`](https://github.com/lbbrhzn/ocpp/commit/7bd69389d1d660e1b79811a4aceed56698012900). On a three-phase installation with a Volvo EX30 capped at 10 A, `ocpp.set_charge_rate` with `limit_watts` applied a 4,830 W station limit before remote start. The charger accepted changes to 6,900 W and back to 4,830 W within the same transaction. `MeterValues` reported 6.97 → 9.96 → 6.97 A offered on each phase and 3.69 → 5.93 → 3.71 kW of actual charging power. The charger sent `StopTransaction` after a remote stop.

## Legrand Green’Up

If the car draws no more than 16 A even when you set a higher limit, check the firmware on the wallbox and its IP communication kit. On 23 Sep 2024, an owner [reported that the update resolved the 16 A limit](https://github.com/lbbrhzn/ocpp/issues/1248#issuecomment-2367315640) and identified the release as `KitCom.V01.17.28`.

## [MaXpeedingrods Ev Charger](https://www.maxpeedingrods.com/category/ev-charger.html)

## [Mennekes Amtron Charge Control](https://www.mennekes.de/emobility/produkte/charge-control/)

## [Morek Smart AC Charger](https://ev.morek.eu/products-morek-quick-charge-11-22-kw/)
Successful connection requires firmware version **A0-MEV-V2.0.9** or newer.

The "Charger idle sampling interval" is not supported. Set this to **0** to avoid a "ClockAlignedDataInterval is read-only" warning.

The MEV11 (firmware A0-MEV-V2.1.8) reports `ChargeProfileMaxStackLevel` 5 but rejects charging profiles at level 5. Enable **Charger accepts only stack levels below its reported maximum** in the charger options (see [Charging profile stack level](Charge_automation.md#charging-profile-stack-level)).

## myenergi Zappi 2

An owner [tested a single-phase Zappi 2](https://github.com/lbbrhzn/ocpp/issues/2290) with firmware 5.560 through the myenergi cloud over OCPP 1.6J.

- Configuration and charging profile changes took tens of seconds to confirm. The owner used a local patch to raise the timeout to 90 seconds. The integration now provides **Charger response timeout (seconds)** in the charger options.
- For charging without payment in this setup, the owner set `FreeCharging` to `True` before enabling `CommercialMode`. Enabling commercial mode first left the charger waiting for authorization.
- The charger rejected **Maximum Current**. The measured current followed 16, 10 and 24 A limits sent with `ocpp.set_charge_rate` using a custom `TxDefaultProfile` on connector 1. See [Session Current Limit as a default profile](Charge_automation.md#session-current-limit-as-a-default-profile) for a related option.

## [Ocular LTE Plus v3](https://evse.com.au/) (tested: reports as BS-EV22, firmware 448.3251.0Q03197)
Works, with some firmware quirks worth knowing about. The same behaviour has been seen on the BS-EV07, so it likely applies to other chargers reporting the vendor `BS AC EV Charger`.

- In the charger's app, set MODE to ONLINE and enter the address without a scheme, for example `192.168.1.10:9000/central`. The examples shown in the app do not work.
- The charger sends its closing meter reading after StopTransaction rather than before. This is handled.
- After a remote stop the connector stays in `Finishing` until the cable is unplugged, and it rejects a remote start while it is in that state. To pause and resume a charge without unplugging, leave the session running and set the maximum current to 0 instead of stopping it.
- Firmware 448.3251.0Q03197 returns a corrupted ID tag, truncates configuration values, and occasionally sends a malformed connection request. These have been reported to the vendor.

## [Rolec EVO](https://www.rolecserv.com/ev-products/evo)
Tested single phase 7kW model (ROLEC5011) with firmware 1.2.7, appears to be working fine.

Need to configure the OCPP server using the **Rolec Connect** mobile app, and
set the current to the maximum (32A), otherwise the exposed `Maximum Current`
entity in HA will be capped.

You can still connect with the EVO app via Bluetooth after setting the OCPP server,
but certain features (eg. scheduling) may not work.

## Schneider Charge EVH5A

On 17 Feb 2025, an owner [reported adjusting the current in 1 A steps](https://github.com/lbbrhzn/ocpp/issues/1429#issuecomment-2662917114) to follow surplus solar production. The owner later [confirmed that a custom profile worked](https://github.com/lbbrhzn/ocpp/issues/1429#issuecomment-2667344854) with `ocpp.set_charge_rate`.

Check the readings before using them in automations. Other owners reported [zero readings during charging on the EVH5A22N2S](https://github.com/lbbrhzn/ocpp/issues/1429#issuecomment-3268925741) and [brief power spikes on a Schneider Charge](https://github.com/lbbrhzn/ocpp/discussions/1988).

## [Schneider Electric EVlink ProAC](https://www.se.com/uk/en/product-range/23107242-evlink-pro-ac/)
"Supervision URL" setting must be set to the OCPP server address using eSetup mobile app or EcoStruxure Charging Configuration Tool (ECCT) PC software.

## [Schneider Electric EVlink Wallbox Plus](https://www.se.com/nl/en/product/EVH3S22P0CK/evlink-wallbox-plus-t2-attached-cable-3-phase-32a-22kw/)
Model is discontinued by the manufacturer.

## Sigenergy Sigen EV DC charger (tested: SIGEN EVDC 25 7.5S2)

Tested on 4 October 2026 with reported vendor `SIGEN`, model `EVDC 25 7.5S2`,
firmware `V100R001C21SPC117`, one connector, and integration release `v0.12.0`
(tag commit `848407c`). This is a charging and discharge telemetry report,
not a claim that all charger functions work. The negotiated OCPP version was
not independently verified during this test.

### Confirmed observations

- Connector status, transaction ID, session duration, meter start, session
  energy and stop reason were exposed. Connector history included `Preparing`,
  `Charging` and `Finishing`.
- Use `sensor.<cpid>_status_connector` for connector state. The charger-level
  status was `unknown` while the connector correctly reported `Charging`.
- After enabling the corresponding integration entities,
  `Energy.Active.Import.Register` supplied cumulative kWh readings with
  `Sample.Periodic` context at approximately 60-second intervals during charging.

The following measurands had changing numeric readings in Home Assistant
history during the 12:08 to 12:18 AEST charging window on 4 October 2026. Each
carried `Sample.Periodic` context; units below are those displayed by the
integration, not a claim about the original wire units.

| Measurand | Displayed unit | Observed behaviour |
| --- | --- | --- |
| `Energy.Active.Import.Register` | kWh | Cumulative imported energy increased during charging |
| `Power.Active.Import` | kW | Charging power varied |
| `Current.Import` | A | Charging current varied |
| `Voltage` | V | Voltage varied |
| `SoC` | % | Reported state of charge increased |

`Power.Offered` also had a numeric reading with `Sample.Periodic` context, but
remained at 25 kW throughout this window. It is not included in the changing
measurands above, and does not establish that a charging limit can be controlled.

### Vehicle discharge (V2G) observations

In a subsequent vehicle discharge session on 4 October 2026, the tester reported
the following behaviour on the same setup:

| Measurand or session field | Observed behaviour during discharge |
| --- | --- |
| `Power.Active.Import` | Negative power, matching the Sigenergy discharge-power reading within about 1% |
| `Current.Import` | Remained at 0 A rather than reporting negative current |
| `Energy.Active.Import.Register` | Remained flat during discharge |
| Connector status and transaction ID | Connector remained `Charging` with the same transaction ID |
| Export measurands | No export measurands appeared during the observed discharge session |

The approximately 1% agreement is a comparison reported for this session, not a
calibrated accuracy specification. These observations show discharge through
signed `Power.Active.Import`; `Charging` status and the transaction ID alone
did not distinguish charging from discharge. Zero `Current.Import` did not
mean that no energy was flowing.

The flat import register did not account for exported energy, and no usable
export-energy register was demonstrated. Integrating negative power over time
would be a separate energy estimate, not a charger-reported export register.
This telemetry observation does not establish OCPP control of V2G or verified
bidirectional energy accounting.

### Measurand auto-detection limitation

Automatic detection did not identify the supported measurands in this test.
Do not rely on auto-detection to establish which readings this firmware can
supply. If using this setup, configure the required measurands manually and
enable the corresponding Home Assistant entities, then check for live readings
during a charging session.

Measurand configuration and entity enablement are separate steps: enabling an
entity alone does not make the charger report that measurement. The numeric
readings listed above were observed; export and interval-energy reporting were
not established. This limitation is reported for the tested firmware, not all
Sigenergy models or firmware versions.

### Limits of this test

- `Energy.Active.Export.Register` was enabled but remained `unknown` in the
  observed charging window. Import and export interval-energy entities also
  remained `unknown`. Enabling an entity does not establish that the charger
  supplies its measurand.
- The discharge observations above establish negative import-power reporting,
  not export-energy register support. Zero-valued current and absent export
  measurands must not be treated as proof that no discharge occurred.
  Bidirectional energy accounting remains unverified.
- Features reported `CORE`, and current-limit controls were unavailable at the
  inspected snapshot. Smart charging, charging-profile enforcement and V2G
  control were not verified.

## [Simpson & Partners](https://simpson-partners.com/home-ev-charger/)
All basic functions work properly

## SolaX X3-HAC

On 18 Feb 2025, an owner [reported successful starts and current adjustments](https://github.com/lbbrhzn/ocpp/discussions/1516) with this integration. The report leaves open whether the charger can switch between one and three phases during a session.

## Sungrow AC22E-01 (tested: firmware LE-01.1E1.001.101.50)

On 27 Dec 2026, an owner [confirmed that the charger worked with schema validation disabled](https://github.com/lbbrhzn/ocpp/pull/2217#issuecomment-8132359641). The [test notes in #2217](https://github.com/lbbrhzn/ocpp/pull/2217) cover reconnection and energy readings.

Works over OCPP 1.6J on plain `ws://`, with some firmware quirks:

- Enable **Skip OCPP schema validation** in the OCPP charge point settings. Values the charger leaves blank, such as `SoC`, appear as `0` in Home Assistant.
- With `FreeVendModeEn` set to `true` the charger starts charging as soon as a car is plugged in. Set it to `false` with `ocpp.configure` to control charging from Home Assistant.
- A current limit set in the vendor app is stored as a charging profile and caps any limit set from Home Assistant. Remove it with `ocpp.clear_profile`.

## [SyncEV Compact EVCP](https://sync.energy/support/instruction-manuals)
These are a discontinued (but cheap) 7kw 1PH smart charger, with an OCPP implementation that's seemingly quite close to standard, and tolerent.
Mine works well with the plugin, OCPP setup is done through the local AP-Wifi. The admin panel password is admin.
A few plugin tweaks to get full functionality...
   - Force SMART mode, to allow setting charge rates (use action ocpp.set_charge_rate) and retreiving meter values (use action ocpp.trigger_custom_message)
   - Manually specify the Measurands
      - Voltage
      - Temperature
      - Current.Offered
      - Current.Import
      - Power.Active.Import
      - Energy.Active.Import.Register
   - Create an automation triggering action: ocpp.trigger_custom_message with requested_message set to MeterValues on a schedule of your choice to retrieve the Measurands.
   - Optionally create an automation updating the hearbeat interval (you have to set a value different to the one in the chargepoint) when the chargepoint reboots.
   - I haven't tested using secure mode.
   - If you have problems with charging profiles, check your firmware version is 1.6.3 (the latest in Mar 2025)
   - Firmware updates can be done through the app, by reconnecting the charger to the original OCPP backend (wss://cpc.uk.charge.ampeco.tech:443/syncev/) and if it says you're on the latest, call them (+44 1952 983 940) to get it updated.

## [Teison Smart MINI Wallbox](https://www.teison.com/ac_smart_mini_ev_wallbox.html)
Use *My Teison* app to enable webSocket. In the socket URL field enter the address of your Home Assistant server including the port. In the socket port field enter *ocpp1.6* for insecure connection or *socpp1.6* for secure connection with certificates. Once enabled, charger doesn't connect to the vendor server anymore and can be controlled only from Home Assistant or locally via Bluetooth.

Even though the device accepts all measurands, the working ones are
   - `Current.Import`
   - `Energy.Active.Import.Register`
   - `Power.Active.Import`
   - `Temperature`
   - `Voltage`

If the devices loses connection to Home Assistant (due to Wi-Fi disconnection or update, for example) it doesn't seem to reconnect automatically. It is necessary to reboot the charger via Bluetooth for it to reconnect.

## Teltonika TeltoCharge EVC16150

On 13 Dec 2026, an owner [tested a single-phase EVC16150](https://github.com/lbbrhzn/ocpp/issues/2300) with firmware 1.16.4, OCPP 1.6J and integration version [0.13.0](https://github.com/lbbrhzn/ocpp/releases/tag/v0.13.0).

**Maximum Current** limited charging to about 15–16 A at stack level 5. With **Charger accepts only stack levels below its reported maximum** enabled, the charger accepted the limit at level 4 but ignored it. The owner also saw no change in current with either a `TxProfile` or a `TxDefaultProfile` during charging.

## Timxon EAW-A007S (A0)

On a single-phase unit with firmware A0-V2.2.4, [Current Offered followed the limit in integration version 0.11.4](https://github.com/lbbrhzn/ocpp/issues/2158). In 0.12.0 the charger rejected **Maximum Current**. If limits fail, first check the [charging profile stack level](Charge_automation.md#charging-profile-stack-level), then see [Session Current Limit as a default profile](Charge_automation.md#session-current-limit-as-a-default-profile).

## [United Chargers Inc. - Grizzl-E](https://grizzl-e.com/about/)

Grizzl-E chargers with firmware 3.x.x work mostly without issue, such as the following:
* Grizzl-E Mini Connect 2024
* Grizzl-E Ultimate

Known issue: In firmware 03.09.0 amperage changes are accepted but not applied. This is due to the firmware accepting but not handling a value of `ChargePointMaxProfile` in `ChargerProfilePurpose`. United Chargers has stated that this will be addressed in firmware version 03.11.0.

Supported OCPP requests for the 3.x.x firmware are documented in a PDF on their site in under https://grizzl-e.com/connect-to-third-party-ocpp-backend/

Other Grizzl-E chargers on the 5.x.x firmware have some defects in OCPP implementation, which can be worked around. See [User Guide](https://github.com/lbbrhzn/ocpp/blob/main/docs/user-guide.md) section in Documentation for details.)

Grizzl-E has now locked OCPP support behind a $200 paywall https://grizzl-e.com/ocpp-access/ (support may [unlock](https://community.home-assistant.io/t/grizzl-e-charger-and-has-ocpp-integration/804698/23) access for devices purchased before Sept 2025).

### Grizzl-E GRU 48A 2024

An owner [reported](https://github.com/lbbrhzn/ocpp/issues/2358) the following behaviour with firmware `ULGRW000A-03.07.0` and OCPP 1.6.

**Meter readings**

The charger does not recognise `MeterValuesSampledData` or `ClockAlignedDataInterval`. Despite the startup warning, the integration automatically detects current, voltage, power and energy during charging.

**Automatic start on plug-in**

`StartChargingAfterConnect` defaults to `"false"`. With this setting, the charger stays in `Preparing` until it receives a `RemoteStartTransaction`.

To start charging automatically when the vehicle is plugged in, run the following action once in **Developer Tools → Actions**.

```yaml
action: ocpp.configure
data:
  ocpp_key: StartChargingAfterConnect
  value: "true"
```

The setting survives charger restarts. If you have multiple chargers, specify `devid` under `data`.

## [V2C Trydan](https://v2charge.com/trydan)

## [Vestel EVC04-AC22SW](https://www.vestel-echarger.com/EVC04_HomeSmart22kW.html)

## Wallbox Commander 2

On 14 Nov 2026, an owner [reported that only the energy register updated](https://github.com/lbbrhzn/ocpp/issues/2258) on a Commander 2 (CMX2-0-2-4) with firmware 6.7.43 and integration version [0.12.3](https://github.com/lbbrhzn/ocpp/releases/tag/v0.12.3).

If only energy appears, try turning off automatic detection in the charger options and [selecting measurands manually](installation.md#measurands). The owner selected `Energy.Active.Import.Register`, `Current.Import`, `Current.Offered`, `Power.Active.Import` and `Voltage`. All five sensors then updated.

## [Wallbox Pulsar & Copper SB](https://wallbox.com/en_uk/wallbox-pulsar)
The Wallbox Pulsar and Copper SB have been verified.
In the OCPP-config, leave the password field empty.

## Webasto NEXT

On 28 Dec 2026, an owner [reported successful starts, stops and current adjustments from 6 to 16 A](https://github.com/lbbrhzn/ocpp/pull/2279#issuecomment-8147452943) from Home Assistant on firmware 3.1.16.

- The charger reported whole amps per phase. For example, a separate Modbus reading of 7.8 A appeared as 7 A over OCPP.
- The charger sent per-phase power in watts without a unit. On the owner's installation, Home Assistant displayed those values as kilowatts, making the reading 1,000 times too high. See [PR #2279](https://github.com/lbbrhzn/ocpp/pull/2279) for the proposed fix.

## [ZJ Beny BCP-A2N-P](https://ultipower.com.au/products/zj-beny-home-charging-station-ac-7kw-32a-type-2-ocpp)
Note that there are different models with similar model names, some of which support OCPP and some with other features.

## Should work

These reports come from another OCPP system. Its charging profiles differ from those used by **Maximum Current** in Home Assistant. If you have tried one of these models with this integration, please [share your results](https://github.com/lbbrhzn/ocpp/discussions) with the model, firmware, settings and functions you tested.

### go-e Charger PRO

On firmware 60.5, an owner [reported charging, meter readings and current control](https://github.com/evcc-io/evcc/discussions/34513). The charger accepted a request to switch from one to three phases, but charging continued on one phase.

### NEcharge Pro

An owner [reported current steps of 6, 8, 10, 13 and 16 A](https://github.com/evcc-io/evcc/pull/31631). The charger rounded intermediate values down to the next lower step.

### Rheidon PC200 Pro (11 kW)

With **External control** enabled in the app, the [11 kW Pro test](https://github.com/evcc-io/evcc/pull/35511) required a remote start and showed current control from 6 to 16 A. A 0 A limit paused charging on firmware 2.1.7.2.1.9. Older firmware ignored it. The charger reported identical current on all three phases.

## Others
When a charger is not listed as a supported charger it simply means that it has not been reported to work. Whether it will work or not in practice really depends on whether it is compliant with the OCPP standard. Some vendors claim their device is compliant without bothering to do a compliance test, because that takes time and costs money!

When it is fully compliant, then it should work out of the box, since the ocpp integration is designed to work for fully compliant chargers. Any issues should be reported, and we will do out best to analyze them. In some cases modifications or workarounds may be needed. As long as these workarounds do not break compliance to the OCPP standard they can be added to this repository.
Otherwise, we urge you to request your vendor to update their firmware to make their device OCPP compliant.

You can always make your own fork of this repository to solve issues for a specific device that are not OCPP compliant. However, we will not integrate these type of changes into this repository, because that may prevent other chargers to work.
