"""Yearly money overview for the meters in the Energy dashboard.

Reads the consumption statistics the Energy dashboard uses (electricity, water,
district heating), prices them, and keeps:
- one cost statistic per utility (hofor:cost_<key>) the Energy dashboard can show,
- year-to-date figures, a year-end forecast, aconto paid and the expected settlement.
"""

from __future__ import annotations

import json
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
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)
COST_FROM = date(2026, 1, 1)
FORECAST_DAYS = 28
SPOT_URL = "https://api.energidataservice.dk/dataset/DayAheadPrices"
SPOT_AREA = "DK2"
TARIFF_ENTITY = "sensor.eloverblik_tariff_sum"  # kr/kWh excl. moms, attribute "hourly"
PRICELIST_URL = "https://api.energidataservice.dk/dataset/DatahubPricelist"
# the grid company's hourly tariff (Radius Elnet, "Nettarif C"); its history lets past
# hours use the tariff that applied then. The rest of the tariff sum (Energinet, elafgift)
# is taken from Eloverblik as today's difference.
GRID_TARIFF = {"ChargeTypeCode": ["DT_C_01"], "GLN_Number": ["5790000705689"]}
MOMS = 1.25

# Albertslund Forsyning, MWh-takst incl. moms, kr/MWh per month (takstblad 2026)
HEAT_MWH_PRICES: dict[int, list[float]] = {
    2026: [1014.26, 982.45, 949.82, 878.68, 752.14, 720.01,
           716.05, 756.73, 772.39, 817.48, 945.73, 974.39],
}
HEAT_KW_PRICE = {2026: 2469.60, 2027: 2521.50}  # kr per kW per year
HEAT_METER_FEE = {2026: 328.93}  # kr per meter per year
# Tilslutningsanlæg (the building's connection), from the 2025 statement and 2026 aconto
HEAT_CONNECTION_FEE = {2025: 2123.03, 2026: 2377.32}  # "bidrag", kr per year
HEAT_SERVICE_PER_MWH = {2025: 59.87, 2026: 61.29}  # "service", kr per MWh
# Billed on the same Albertslund bill and aconto as heat (not energy, but part of
# what is paid): renovation and street lighting, kr per year incl. moms (2026 aconto)
ALBERTSLUND_OTHER = {2026: {"renovation": 192.50 * 12, "vejbelysning": 23.96 * 12}}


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
            {"markup": 0.0, "fixed": 0.0, "aconto": 0.0, "rates": 12}),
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
        self._spot: dict[datetime, float] = {}  # UTC hour -> kr/kWh excl. moms
        self._spot_store: Store = Store(hass, 1, f"{DOMAIN}_spot_prices")
        self._spot_loaded = False
        self._retry_unsub = None
        # last known Eloverblik tariff profile, kept in the entry so a restart (when the
        # Eloverblik sensor is not ready yet) never prices electricity without tariffs
        self._tariffs: list[float] = list(entry.data.get("el_tariffs") or [])
        self._grid_periods: list[tuple[datetime, datetime | None, list[float]]] = [
            (datetime.fromisoformat(a), datetime.fromisoformat(b) if b else None, list(p))
            for a, b, p in entry.data.get("grid_periods") or []
        ]
        self._grid_fetched: date | None = None

    async def _update_grid_tariffs(self, today: date) -> None:
        if self._grid_fetched == today:
            return
        params = {
            "filter": json.dumps(GRID_TARIFF),
            "start": (COST_FROM - timedelta(days=400)).isoformat(),
            "limit": "0",
        }
        try:
            resp = await async_get_clientsession(self.hass).get(PRICELIST_URL, params=params, timeout=60)
            resp.raise_for_status()
            records = (await resp.json()).get("records") or []
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Energi Data Service: could not read grid tariffs: %s", err)
            return
        periods = []
        for rec in records:
            try:
                start = datetime.fromisoformat(rec["ValidFrom"]).replace(tzinfo=dt_util.DEFAULT_TIME_ZONE)
                end = (
                    datetime.fromisoformat(rec["ValidTo"]).replace(tzinfo=dt_util.DEFAULT_TIME_ZONE)
                    if rec.get("ValidTo") else None
                )
                first = float(rec["Price1"])
            except (KeyError, TypeError, ValueError):
                continue
            prices = [
                float(rec[f"Price{h}"]) if rec.get(f"Price{h}") is not None else first
                for h in range(1, 25)
            ]
            periods.append((start, end, prices))
        if periods:
            self._grid_periods = sorted(periods, key=lambda p: p[0])
            self._grid_fetched = today
            stored = [[a.isoformat(), b.isoformat() if b else None, p] for a, b, p in self._grid_periods]
            if stored != self.config_entry.data.get("grid_periods"):
                self.hass.config_entries.async_update_entry(
                    self.config_entry, data={**self.config_entry.data, "grid_periods": stored}
                )

    def _grid_at(self, when: datetime) -> float | None:
        local = dt_util.as_local(when)
        found = None
        for start, end, prices in self._grid_periods:
            if start <= local and (end is None or local < end):
                found = prices[local.hour]  # newest matching period wins
        return found

    def _tariff_at(self, when: datetime) -> float:
        """Tariff sum excl. moms for this hour, using the grid tariff that applied then."""
        hour = dt_util.as_local(when).hour
        today_sum = self._tariffs[hour] if len(self._tariffs) == 24 else None
        grid_then = self._grid_at(when)
        grid_now = self._grid_at(dt_util.now().replace(hour=hour, minute=0, second=0, microsecond=0))
        if grid_then is None or grid_now is None or today_sum is None:
            return today_sum or 0.0
        return grid_then + max(0.0, today_sum - grid_now)

    async def _update_spot(self, now: datetime) -> None:
        """Hourly day-ahead prices from Energi Data Service (public, no key), kept on disk."""
        if not self._spot_loaded:
            self._spot_loaded = True
            stored = await self._spot_store.async_load() or {}
            for key, price in stored.items():
                self._spot[datetime.fromisoformat(key)] = float(price)
        newest = max(self._spot) if self._spot else None
        if newest and newest > now + timedelta(hours=10):
            return  # already have tomorrow's prices
        if self._spot:
            first = (max(self._spot) - timedelta(days=2)).date()
        else:
            first = COST_FROM - timedelta(days=1)
        params = {
            "start": first.isoformat(),
            "end": (now.date() + timedelta(days=2)).isoformat(),
            "filter": '{"PriceArea":["%s"]}' % SPOT_AREA,
            "columns": "TimeUTC,DayAheadPriceDKK",
            "limit": "0",
        }
        try:
            resp = await async_get_clientsession(self.hass).get(SPOT_URL, params=params, timeout=60)
            resp.raise_for_status()
            records = (await resp.json()).get("records") or []
        except Exception as err:  # noqa: BLE001 - keep last prices on any failure
            _LOGGER.warning("Energi Data Service: could not read spot prices: %s", err)
            return
        sums: dict[datetime, list[float]] = {}
        for rec in records:
            price = rec.get("DayAheadPriceDKK")
            if price is None or not rec.get("TimeUTC"):
                continue
            t = datetime.fromisoformat(rec["TimeUTC"]).replace(tzinfo=dt_util.UTC)
            sums.setdefault(t.replace(minute=0, second=0), []).append(price)
        for hour, vals in sums.items():
            self._spot[hour] = sum(vals) / len(vals) / 1000  # kr/MWh -> kr/kWh
        if sums:
            self._spot_store.async_delay_save(
                lambda: {k.isoformat(): v for k, v in self._spot.items()}, 10
            )

    def _missing_spot(self, rows) -> int:
        """Hours with consumption but no spot price (newest day excepted)."""
        if not rows:
            return 0
        cutoff = max(s for s, _ in rows) - timedelta(days=1)
        return sum(
            1 for s, c in rows
            if c and s < cutoff
            and dt_util.as_utc(s).replace(minute=0, second=0, microsecond=0) not in self._spot
        )

    def _retry_soon(self) -> None:
        if self._retry_unsub:
            return

        async def _again(_now) -> None:
            self._retry_unsub = None
            await self.async_request_refresh()

        self._retry_unsub = async_call_later(self.hass, 900, _again)

    def _spot_at(self, when: datetime) -> float:
        hour = dt_util.as_utc(when).replace(minute=0, second=0, microsecond=0)
        if hour in self._spot:
            return self._spot[hour]
        return sum(self._spot.values()) / len(self._spot) if self._spot else 0.0

    def unit_price(self, util: Utility, when: datetime) -> float:
        if util.key == "varme":
            return (
                _for_year(HEAT_MWH_PRICES, when.year)[when.month - 1]
                + _for_year(HEAT_SERVICE_PER_MWH, when.year)
            )
        if util.key == "el":
            tariff = self._tariff_at(when)
            markup = setting(self.config_entry, util, "markup")
            return (self._spot_at(when) + markup + tariff) * MOMS
        return setting(self.config_entry, util, "price")

    def _hofor_bills(self) -> dict | None:
        """Bills read from HOFOR Tastselv by the water entry, if any."""
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            bills = getattr(getattr(entry, "runtime_data", None), "billing", None)
            if bills and bills.get("year") == dt_util.now().year:
                return bills
        return None

    def fixed_per_year(self, util: Utility, year: int) -> float:
        if util.key == "vand":
            bills = self._hofor_bills()
            if bills and bills.get("fixed_year") is not None:
                return bills["fixed_year"]
        if util.key == "varme":
            kw = setting(self.config_entry, util, "kw")
            return (
                kw * _for_year(HEAT_KW_PRICE, year)
                + _for_year(HEAT_METER_FEE, year)
                + _for_year(HEAT_CONNECTION_FEE, year)
                + sum(_for_year(ALBERTSLUND_OTHER, year).values())
            )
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
        if _source_stat(sources, "grid"):
            await self._update_spot(now)
            await self._update_grid_tariffs(now.date())
            state = self.hass.states.get(TARIFF_ENTITY)
            hourly = state.attributes.get("hourly") if state else None
            if isinstance(hourly, list) and len(hourly) == 24:
                tariffs = [float(x) for x in hourly]
                if tariffs != self._tariffs:
                    self._tariffs = tariffs
                    self.hass.config_entries.async_update_entry(
                        self.config_entry, data={**self.config_entry.data, "el_tariffs": tariffs}
                    )
            if len(self._tariffs) != 24:
                raise UpdateFailed("venter på nettariffer fra Eloverblik")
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
            if util.key == "el" and (
                (missing := self._missing_spot(rows)) or not self._grid_periods
            ):
                # never price electricity without spot prices and the tariff history
                _LOGGER.warning(
                    "El: %s hours without spot price, %s tariff periods; trying again in 15 min",
                    missing, len(self._grid_periods),
                )
                self._retry_soon()
                self._written.pop(util.key, None)
                result[util.key] = (self.data or {}).get(util.key)
                continue

            # cost statistic for the Energy dashboard
            stats: list[StatisticData] = []
            total = 0.0
            for start, change in rows:
                cost = change * self.unit_price(util, start)
                total += cost
                stats.append(StatisticData(start=start, state=cost, sum=total))
            # rewrite the whole year only when prices changed, else the last weeks
            signature = (
                tuple(sorted(self.config_entry.options.items())),
                tuple(self._tariffs),
                len(self._grid_periods),
            )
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
            variable = sum(c * self.unit_price(util, s) for s, c in year_rows)
            months: dict[str, dict] = {}
            for s, c in year_rows:
                m = months.setdefault(s.strftime("%Y-%m"), {"forbrug": 0.0, "kr": 0.0})
                m["forbrug"] += c
                m["kr"] += c * self.unit_price(util, s)
                if util.key == "el":
                    m["spot"] = m.get("spot", 0.0) + c * self._spot_at(s)
                    m["tarif"] = m.get("tarif", 0.0) + c * self._tariff_at(s)
            with_data = [s for s, c in year_rows if c]
            last_day = max(with_data).date() if with_data else None

            # forecast: average of the last weeks with data, priced per remaining day
            forecast_variable = variable
            daily_avg = 0.0
            if last_day:
                window_start = last_day - timedelta(days=FORECAST_DAYS - 1)
                in_window = [(s, c) for s, c in year_rows if window_start <= s.date() <= last_day]
                window = sum(c for _, c in in_window)
                daily_avg = window / FORECAST_DAYS
                # average price actually paid in the window (el varies by the hour)
                avg_price = (
                    sum(c * self.unit_price(util, s) for s, c in in_window) / window if window else 0.0
                )
                day = last_day + timedelta(days=1)
                while day.year == today.year:
                    price = (
                        avg_price if util.key == "el"
                        else self.unit_price(util, dt_util.start_of_local_day(day))
                    )
                    forecast_variable += daily_avg * price
                    day += timedelta(days=1)

            fixed_year = self.fixed_per_year(util, today.year)
            elapsed = (today - date(today.year, 1, 1)).days + 1
            fixed_so_far = fixed_year * elapsed / days_in_year
            aconto_year = setting(self.config_entry, util, "aconto")
            rates = int(setting(self.config_entry, util, "rates"))
            expected = forecast_variable + fixed_year
            bills = self._hofor_bills() if util.key == "vand" else None
            if bills and bills.get("aconto"):
                # from HOFOR's own bills: aconto for this year and what was paid this year
                aconto_year = bills["aconto"]
                paid = bills["paid"]
                settlement = expected - aconto_year
                billing = "aconto (HOFOR regninger)"
            elif aconto_year:
                paid = aconto_year / max(1, rates) * _rates_due(today, rates)
                settlement = expected - aconto_year
                billing = "aconto"
            else:
                # no aconto: billed after use, month by month (paid up to last month)
                month_start = dt_util.start_of_local_day(date(today.year, today.month, 1))
                paid = sum(c * self.unit_price(util, s) for s, c in year_rows if s < month_start)
                paid += fixed_year * (today.month - 1) / 12
                settlement = 0.0
                billing = "efter forbrug"

            result[util.key] = {
                "statistic_id": stat_id,
                "used": used,
                "cost": variable + fixed_so_far,
                "variable": variable,
                "fixed_year": fixed_year,
                "other": (
                    {k: round(v, 2) for k, v in _for_year(ALBERTSLUND_OTHER, today.year).items()}
                    if util.key == "varme" else None
                ),
                "expected": expected,
                "aconto_year": aconto_year,
                "paid": paid,
                "settlement": settlement,
                "billing": billing,
                "last_day": last_day.isoformat() if last_day else None,
                "daily_avg": daily_avg,
                "months": {
                    k: {
                        "forbrug": round(v["forbrug"], 3),
                        "kr": round(v["kr"], 2),
                        **({
                            "kr_pr_enhed": round(v["kr"] / v["forbrug"], 3),
                            "spot_gns_ekskl_moms": round(v["spot"] / v["forbrug"], 3),
                            "tarif_gns_ekskl_moms": round(v["tarif"] / v["forbrug"], 3),
                        } if "spot" in v and v["forbrug"] else {}),
                    }
                    for k, v in months.items()
                },
                "tariff_periods": len(self._grid_periods) if util.key == "el" else None,
                "bills": bills,
            }

        parts = [v for v in result.values() if v]
        result["total"] = {
            "cost": sum(v["cost"] for v in parts),
            "expected": sum(v["expected"] for v in parts),
            "aconto_year": sum(v["aconto_year"] for v in parts),
            "paid": sum(v["paid"] for v in parts),
            "settlement": sum(v["settlement"] for v in parts),
        }
        return result
