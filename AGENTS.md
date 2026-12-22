# Guidance for coding agents

Read [CONTRIBUTING.md](CONTRIBUTING.md) before making changes.

## Design philosophy

This integration is intended to work with chargers that conform to the OCPP specifications. Clear breaches of the standards should be raised with the manufacturer and fixed in the firmware rather than worked around in the codebase.

But the integration must still protect data integrity when a charger behaves
unexpectedly. For example, `MeterValues` and `StopTransaction` can use a
shared lookup to match messages to stored sessions after a restart. If the
match is ambiguous, leave the reading unassigned.

## Protocol correctness

Consult [OCPP.md](https://github.com/alexeimoisseev/ocpp.md) for the relevant
protocol version. Verify protocol assumptions against the official OCPP
specification and the installed Python OCPP library.

Keep version-specific behavior explicit. Document assumptions where the
specification leaves behavior to the implementation.

## Review checklist

Consider the following where relevant to your change.

### Transactions and recovery

- Delayed, duplicated and out-of-order messages.
- Transaction ownership, ID reuse and multiple connectors.
- Home Assistant restarts and charger reconnects.
- Offline replay and partially processed messages.
- Bounded history and cleanup of expired state.

### Metering and state

- Conflicting readings, meter locations, phases, units and timestamps.
- Cumulative versus session-relative energy.
- Missing, malformed and stale measurements.
- Historical telemetry versus current charging activity.
- Consistency between protocol state and Home Assistant entities.

### Security

- Treat charger-supplied data as untrusted.
- Avoid exposing credentials, RFID identifiers and other sensitive data in
  logs, diagnostics and test fixtures.
- Verify authorization before issuing charger commands.

## Before submitting

- Add regression tests for fixed defects.
- Test relevant failure and recovery paths.
- Verify observable behavior alongside internal state.
- Run the applicable repository checks.
- Review whether the tests would detect a plausible incorrect implementation,
  even when coverage is high.

In the PR description, distinguish between automated tests, recorded charger
responses and physical charger testing. Disclose relevant limitations and
untested protocol versions.
