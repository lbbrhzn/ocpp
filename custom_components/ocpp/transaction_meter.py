"""Keep one transaction's latest time groups without mixing measurements."""

from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime
from math import isfinite
import secrets


def _sample(raw: dict) -> dict | None:
    """Expose numeric measurements, without signatures or vendor extensions."""
    if not isinstance(raw, dict):
        return None
    if raw.get("format", "Raw") != "Raw" or raw.get("context") == "Transaction.End":
        return None
    unit = raw.get("unit_of_measure") or {}
    if not isinstance(unit, dict) or isinstance(raw.get("value"), bool):
        return None
    try:
        value = float(raw["value"]) * 10.0 ** int(unit.get("multiplier", 0))
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    if not isfinite(value):
        return None
    result = {
        "measurand": raw.get("measurand", "Energy.Active.Import.Register"),
        "value": value,
        "unit": unit.get("unit", raw.get("unit", "Wh")),
    }
    for key in ("phase", "location", "context", "format"):
        if key in raw:
            result[key] = raw[key]
    return result


@dataclass
class TransactionMeterValues:
    """Keep the latest message and a stable key even before the first sample."""

    transaction_id: str
    session_key: str = field(default_factory=lambda: secrets.token_hex(16))
    latest: float | None = None
    received_at: float | None = None
    meter_values: list[dict] = field(default_factory=list)

    def clear_samples(self) -> None:
        """Drop readings on suspension without allowing an older replay."""
        self.received_at = None
        self.meter_values = []

    def record(
        self, meter_values: list[dict], received_at: float, started_at: float | None
    ) -> None:
        """Keep newer groups from a single message, in source time order."""
        groups = []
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
            samples = [
                sample
                for raw in group.get("sampled_value", [])
                if (sample := _sample(raw)) is not None
            ]
            if samples:
                groups.append(
                    (ts, {"timestamp": group["timestamp"], "sampled_value": samples})
                )
        if groups:
            groups.sort(key=lambda pair: pair[0])
            self.latest = groups[-1][0]
            self.received_at = received_at
            self.meter_values = [group for _, group in groups]

    def response(self, connector_id: int, started_at: float | None) -> dict:
        """Return an independent JSON response for each caller."""
        return {
            "status": "available" if self.meter_values else "no_matching_sample",
            "connector_id": connector_id,
            "transaction_id": self.transaction_id,
            "session_key": self.session_key,
            "transaction_started_at": datetime.fromtimestamp(
                started_at, UTC
            ).isoformat()
            if started_at is not None
            else None,
            "received_at": datetime.fromtimestamp(self.received_at, UTC).isoformat()
            if self.received_at is not None
            else None,
            "meter_values": deepcopy(self.meter_values),
        }
