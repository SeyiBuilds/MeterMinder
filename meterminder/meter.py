"""Virtual prepaid meter and forecast.

Nigerian prepaid meters have no public API, so MeterMinder keeps a model of the meter:
units drain only while there is supply, at a household load per supply hour. Readings
and supply reports from the household correct the model. Tariffs and supply hours per
band follow NERC's tariff order and band definitions.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import Any

VAT = 0.075
BAND_TARIFF_NGN = {"A": 209.50, "B": 68.96, "C": 56.38, "D": 56.38, "E": 56.38}
BAND_SUPPLY_HOURS = {"A": 22.0, "B": 18.0, "C": 14.0, "D": 10.0, "E": 6.0}


def units_for(amount_ngn: float, band: str) -> float:
    """kWh a token of this amount buys: VAT comes off first, then the band tariff."""
    return amount_ngn / (1 + VAT) / BAND_TARIFF_NGN[band]


def amount_for(units_kwh: float, band: str) -> int:
    return int(math.ceil(units_kwh * (1 + VAT) * BAND_TARIFF_NGN[band]))


@dataclass
class MeterState:
    units_kwh: float
    updated_at: str
    band: str = "B"
    load_kw: float = 0.4                 # kWh used per hour of supply
    supply_hours_per_day: float = 18.0   # current estimate, corrected by household reports
    readings: list[dict[str, Any]] = field(default_factory=list)

    @classmethod
    def new(cls, units_kwh: float, band: str, load_kw: float, now: datetime) -> "MeterState":
        if band not in BAND_TARIFF_NGN:
            raise ValueError(f"unknown band {band!r}")
        return cls(units_kwh, _iso(now), band, load_kw, BAND_SUPPLY_HOURS[band])

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "MeterState":
        return cls(**data)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @property
    def daily_kwh(self) -> float:
        return self.load_kw * self.supply_hours_per_day

    def advance(self, now: datetime) -> float:
        """Drain units for the time since the last update. Returns kWh drained."""
        last = _parse(self.updated_at)
        hours = max((now - last).total_seconds() / 3600, 0)
        drained = min(self.units_kwh, self.load_kw * hours * self.supply_hours_per_day / 24)
        self.units_kwh = round(self.units_kwh - drained, 3)
        self.updated_at = _iso(now)
        return drained

    def days_left(self) -> float:
        return self.units_kwh / self.daily_kwh if self.daily_kwh > 0 else float("inf")

    def credit(self, units_kwh: float, now: datetime, source: str) -> None:
        self.advance(now)
        self.units_kwh = round(self.units_kwh + units_kwh, 3)
        self._log(now, "credit", units_kwh, source)

    def apply_reading(self, units_kwh: Any, now: datetime, source: str) -> tuple[bool, str]:
        """Accept a reported reading only if it is physically possible."""
        if isinstance(units_kwh, bool) or not isinstance(units_kwh, (int, float)) or math.isnan(units_kwh):
            return False, "reading is not a number"
        if units_kwh < 0:
            return False, "reading is negative"
        if units_kwh > 5000:
            return False, "reading is implausibly large"
        self.advance(now)
        if units_kwh > self.units_kwh + 1.0:
            return False, f"reading {units_kwh:g} kWh is above the {self.units_kwh:g} kWh expected with no purchase recorded"
        self.units_kwh = round(float(units_kwh), 3)
        self._log(now, "reading", units_kwh, source)
        return True, "reading accepted"

    def report_supply(self, hours_per_day: float, now: datetime, source: str) -> None:
        """Blend a household supply report into the estimate so one message cannot swing it."""
        hours_per_day = min(max(hours_per_day, 0.0), 24.0)
        self.advance(now)
        self.supply_hours_per_day = round(0.6 * self.supply_hours_per_day + 0.4 * hours_per_day, 2)
        self._log(now, "supply", hours_per_day, source)

    def _log(self, now: datetime, kind: str, value: float, source: str) -> None:
        self.readings.append({"ts": _iso(now), "kind": kind, "value": value, "source": source})
        del self.readings[:-50]


def _iso(ts: datetime) -> str:
    return ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
