"""Keep one transaction's latest time groups without mixing measurements."""

from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime
from math import isfinite
import secrets


def _sample(raw: dict, *, legacy: bool = False) -> dict | None:
    """Expose numeric measurements, without signatures or vendor extensions."""
    if not isinstance(raw, dict) or "signed_meter_value" in raw:
        return None
    if raw.get("format", "Raw") != "Raw" or raw.get("context") == "Transaction.End":
        return None
    unit = raw.get("unit_of_measure", {})
    if not isinstance(unit, dict) or isinstance(raw.get("value"), bool):
        return None
    multiplier = unit.get("multiplier", 0)
    if type(multiplier) is not int:
        return None
    try:
        value = float(raw["value"]) * 10.0**multiplier
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    if not isfinite(value):
        return None
    measurand = raw.get("measurand", "Energy.Active.Import.Register")
    if not isinstance(measurand, str):
        return None
    default = "Wh" if legacy or measurand.startswith("Energy.") else None
    result = {
        "measurand": measurand,
        "value": value,
        "unit": unit.get("unit", raw.get("unit", default)),
    }
    for key in ("phase", "location", "context", "format"):
        if key in raw:
            result[key] = raw[key]
    return result


@dataclass
class TransactionMeterValues:
    """Keep the latest message and a stable key even before the first sample."""

    transaction_id: str
    start_observed: bool = False
    suspended: bool = False
    session_key: str = field(default_factory=lambda: secrets.token_hex(16))
    latest: float | None = None
    received_at: float | None = None
    meter_values: list[dict] = field(default_factory=list)

    def clear_samples(self) -> None:
        """Drop readings on suspension without allowing an older replay."""
        self.received_at = None
        self.meter_values = []

    def record(
        self,
        meter_values: list[dict],
        received_at: float,
        started_at: float | None,
        *,
        legacy: bool = False,
    ) -> None:
        """Keep newer groups from a single message, in source time order."""
        groups = []
        invalid = set()
        for group in meter_values:
            try:
                stamp = datetime.fromisoformat(group["timestamp"])
                if stamp.utcoffset() is None:
                    continue
                ts = stamp.timestamp()
            except (KeyError, TypeError, ValueError, OverflowError, OSError):
                continue
            if ts > received_at or (started_at is not None and ts < started_at):
                continue
            if self.latest is not None and ts <= self.latest:
                continue
            # Reject the entire timestamp if any sample is unusable, even
            # when a duplicate timestamp occurs later in the same frame.
            raw_samples = group.get("sampled_value")
            samples = (
                [_sample(raw, legacy=legacy) for raw in raw_samples]
                if isinstance(raw_samples, list)
                else []
            )
            if not samples or None in samples:
                invalid.add(ts)
            else:
                groups.append(
                    (ts, {"timestamp": group["timestamp"], "sampled_value": samples})
                )
        if not groups and not invalid:
            return
        self.latest = max(invalid.union(ts for ts, _ in groups))
        self.clear_samples()
        groups = [pair for pair in groups if pair[0] not in invalid]
        if groups and not self.suspended:
            groups.sort(key=lambda pair: pair[0])
            self.received_at = received_at
            self.meter_values = [group for _, group in groups]

    def response(
        self, connector_id: int, started_at: float | None, connection_open: bool
    ) -> dict:
        """Return an independent JSON response for each caller."""
        # A late store load may supply a lower bound after admission.
        groups = [
            group
            for group in self.meter_values
            if started_at is None
            or datetime.fromisoformat(group["timestamp"]).timestamp() >= started_at
        ]
        return {
            "status": "available" if groups else "no_matching_sample",
            "connector_id": connector_id,
            "transaction_id": self.transaction_id,
            "connection_open": connection_open,
            "start_observed": self.start_observed,
            "session_key": self.session_key,
            "transaction_started_at": datetime.fromtimestamp(
                started_at, UTC
            ).isoformat()
            if started_at is not None
            else None,
            "received_at": datetime.fromtimestamp(self.received_at, UTC).isoformat()
            if groups and self.received_at is not None
            else None,
            "meter_values": deepcopy(groups),
        }
