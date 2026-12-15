"""Yearly money overview for the meters in the Energy dashboard.

Reads the consumption statistics the Energy dashboard uses (electricity, water,
district heating), prices them, and keeps:
- one cost statistic per utility (hofor:cost_<key>) the Energy dashboard can show,
- year-to-date figures, a year-end forecast, aconto paid and the expected settlement.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    statistics_during_period,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)
COST_FROM = date(2026, 1, 1)
FORECAST_DAYS = 28

# Albertslund Forsyning, MWh-takst incl. moms, kr/MWh per month (takstblad 2026)
HEAT_MWH_PRICES: dict[int, list[float]] = {
    2026: [1014.26, 982.45, 949.82, 878.68, 752.14, 720.01,
           716.05, 756.73, 772.39, 817.48, 945.73, 974.39],
}
HEAT_KW_PRICE = {2026: 2469.60}  # kr per kW per year
HEAT_METER_FEE = {2026: 328.93}  # kr per meter per year


def _for_year(table: dict, year: int):
    """The year's value, else the newest earlier year's (else the oldest known)."""
    earlier = [k for k in table if k <= year]
    return table[max(earlier)] if earlier else table[min(table)]


@dataclass(frozen=True)
class Utility:
    key: str
    name: str
    source_type: str  # Energy dashboard source type
    unit: str
    unit_conv: dict
    defaults: dict


UTILITIES = (
    Utility("el", "El", "grid", "kWh", {"energy": "kWh"},
            {"price": 2.50, "fixed": 0.0, "aconto": 0.0, "rates": 12}),
    Utility("vand", "Vand", "water", "m³", {"volume": "m³"},
            {"price": 78.53, "fixed": 0.0, "aconto": 0.0, "rates": 4}),
    Utility("varme", "Varme", "gas", "MWh", {"energy": "MWh"},
            {"kw": 0.0, "aconto": 0.0, "rates": 12}),
)
UTILITY_BY_KEY = {u.key: u for u in UTILITIES}


def setting(entry: ConfigEntry, util: Utility, name: str) -> float:
    return float(entry.options.get(f"{util.key}_{name}", util.defaults[name]))


def _source_stat(sources: list[dict], stype: str) -> str | None:
    for src in sources:
        if src.get("type") != stype:
            continue
        if src.get("stat_energy_from"):
            return src["stat_energy_from"]
        for flow in src.get("flow_from") or []:  # older grid format
            if flow.get("stat_energy_from"):
                return flow["stat_energy_from"]
    return None


def _rates_due(today: date, rates: int) -> int:
    rates = max(1, min(12, int(rates)))
    due = 0
    for i in range(rates):
        month = 1 + (i * 12) // rates
        if date(today.year, month, 2) <= today:
            due += 1
    return due


class EconomyCoordinator(DataUpdateCoordinator[dict]):
    """Recomputes costs every hour and when a setting changes."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(
            hass, _LOGGER, config_entry=entry, name=f"{DOMAIN}_economy",
            update_interval=timedelta(hours=1),
        )
        self._written: dict[str, tuple] = {}

    def unit_price(self, util: Utility, when: date) -> float:
        if util.key == "varme":
            return _for_year(HEAT_MWH_PRICES, when.year)[when.month - 1]
        return setting(self.config_entry, util, "price")

    def fixed_per_year(self, util: Utility, year: int) -> float:
        if util.key == "varme":
            kw = setting(self.config_entry, util, "kw")
            return kw * _for_year(HEAT_KW_PRICE, year) + _for_year(HEAT_METER_FEE, year)
        return setting(self.config_entry, util, "fixed")

    async def _energy_sources(self) -> list[dict]:
        try:
            from homeassistant.components.energy.data import async_get_manager
        except ImportError:
            return []
        manager = await async_get_manager(self.hass)
        return (manager.data or {}).get("energy_sources") or []

    async def _hourly_changes(self, stat_id: str, start: datetime, end: datetime, units: dict):
        rows = await get_instance(self.hass).async_add_executor_job(
            statistics_during_period, self.hass, start, end, {stat_id}, "hour", units, {"change"}
        )
        return [
            (dt_util.as_local(dt_util.utc_from_timestamp(r["start"])), r.get("change") or 0.0)
            for r in rows.get(stat_id, [])
        ]

    async def _async_update_data(self) -> dict:
        sources = await self._energy_sources()
        now = dt_util.now()
        today = now.date()
        year_start = dt_util.start_of_local_day(date(today.year, 1, 1))
        days_in_year = (date(today.year + 1, 1, 1) - date(today.year, 1, 1)).days
        currency = self.hass.config.currency or "DKK"
        result: dict = {}

        for util in UTILITIES:
            stat_id = _source_stat(sources, util.source_type)
            if not stat_id:
                result[util.key] = None
                continue
            rows = await self._hourly_changes(
                stat_id, dt_util.start_of_local_day(COST_FROM), now, util.unit_conv
            )

            # cost statistic for the Energy dashboard
            stats: list[StatisticData] = []
            total = 0.0
            for start, change in rows:
                cost = change * self.unit_price(util, start.date())
                total += cost
                stats.append(StatisticData(start=start, state=cost, sum=total))
            # rewrite the whole year only when prices changed, else the last weeks
            signature = tuple(sorted(self.config_entry.options.items()))
            if self._written.get(util.key) == signature:
                recent = now - timedelta(days=45)
                stats = [st for st in stats if st["start"] >= recent]
            self._written[util.key] = signature
            if stats:
                async_add_external_statistics(
                    self.hass,
                    StatisticMetaData(
                        has_mean=False,
                        mean_type=StatisticMeanType.NONE,
                        has_sum=True,
                        name=f"{util.name} udgift",
                        source=DOMAIN,
                        statistic_id=f"{DOMAIN}:cost_{util.key}",
                        unit_class=None,
                        unit_of_measurement=currency,
                    ),
                    stats,
                )

            # this year
            year_rows = [(s, c) for s, c in rows if s >= year_start]
            used = sum(c for _, c in year_rows)
            variable = sum(c * self.unit_price(util, s.date()) for s, c in year_rows)
            months: dict[str, dict] = {}
            for s, c in year_rows:
                m = months.setdefault(s.strftime("%Y-%m"), {"forbrug": 0.0, "kr": 0.0})
                m["forbrug"] += c
                m["kr"] += c * self.unit_price(util, s.date())
            with_data = [s for s, c in year_rows if c]
            last_day = max(with_data).date() if with_data else None

            # forecast: average of the last weeks with data, priced per remaining day
            forecast_variable = variable
            daily_avg = 0.0
            if last_day:
                window_start = last_day - timedelta(days=FORECAST_DAYS - 1)
                window = sum(c for s, c in year_rows if window_start <= s.date() <= last_day)
                daily_avg = window / FORECAST_DAYS
                day = last_day + timedelta(days=1)
                while day.year == today.year:
                    forecast_variable += daily_avg * self.unit_price(util, day)
                    day += timedelta(days=1)

            fixed_year = self.fixed_per_year(util, today.year)
            elapsed = (today - date(today.year, 1, 1)).days + 1
            fixed_so_far = fixed_year * elapsed / days_in_year
            aconto_year = setting(self.config_entry, util, "aconto")
            rates = int(setting(self.config_entry, util, "rates"))
            paid = aconto_year / max(1, rates) * _rates_due(today, rates) if aconto_year else 0.0
            expected = forecast_variable + fixed_year

            result[util.key] = {
                "statistic_id": stat_id,
                "used": used,
                "cost": variable + fixed_so_far,
                "variable": variable,
                "fixed_year": fixed_year,
                "expected": expected,
                "aconto_year": aconto_year,
                "paid": paid,
                "settlement": expected - aconto_year if aconto_year else None,
                "last_day": last_day.isoformat() if last_day else None,
                "daily_avg": daily_avg,
                "months": {
                    k: {"forbrug": round(v["forbrug"], 3), "kr": round(v["kr"], 2)}
                    for k, v in months.items()
                },
            }

        parts = [v for v in result.values() if v]
        result["total"] = {
            "cost": sum(v["cost"] for v in parts),
            "expected": sum(v["expected"] for v in parts),
            "aconto_year": sum(v["aconto_year"] for v in parts),
            "paid": sum(v["paid"] for v in parts),
            "settlement": sum(v["settlement"] for v in parts if v["settlement"] is not None)
            if any(v["settlement"] is not None for v in parts) else None,
        }
        return result
