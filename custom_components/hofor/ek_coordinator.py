"""Daily district heating from an EnergyKey Webtools 3 portal, imported as statistics."""

from __future__ import annotations

import logging
import re
from datetime import date, datetime, timedelta

from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfEnergy, UnitOfVolume
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .ek_api import EnergyKeyAuthError, EnergyKeyClient, EnergyKeyConnectionError, parse_time

_LOGGER = logging.getLogger(__name__)
BACKFILL_FROM = date(2026, 1, 1)
SKIP_TYPES = ("temp", "forward", "return", "cooling", "expected", "budget", "corrected", "secondary")

ENERGY_UNITS = {
    "kwh": UnitOfEnergy.KILO_WATT_HOUR,
    "mwh": UnitOfEnergy.MEGA_WATT_HOUR,
    "gj": UnitOfEnergy.GIGA_JOULE,
}
VOLUME_UNITS = {"m3": UnitOfVolume.CUBIC_METERS, "m³": UnitOfVolume.CUBIC_METERS}


def _unit_of(unit: dict) -> tuple[str | None, str | None]:
    """(HA unit, unit class) for a prescale unit, judged by its id/name."""
    uid = str(unit.get("id", "")).lower()
    # Webtools ids look like "mega@energy_watt", "kilo@energy_watt", "none@cubic_meter"
    if "@" in uid:
        prefix, quantity = uid.split("@", 1)
        if quantity == "energy_watt":
            if prefix == "kilo":
                return UnitOfEnergy.KILO_WATT_HOUR, "energy"
            if prefix == "mega":
                return UnitOfEnergy.MEGA_WATT_HOUR, "energy"
        if quantity == "cubic_meter" and prefix == "none":
            return UnitOfVolume.CUBIC_METERS, "volume"
    text = " ".join(str(unit.get(k, "")) for k in ("id", "name", "unit", "label")).lower()
    for key, ha in ENERGY_UNITS.items():
        if key in text:
            return ha, "energy"
    for key, ha in VOLUME_UNITS.items():
        if key in text:
            return ha, "volume"
    return None, None


def pick_series(series: list[dict]) -> tuple[dict, dict, str, str, str] | None:
    """Choose the consumption series, an energy unit and a by-day zoom level."""
    best = None
    for serie in series or []:
        stype = str(serie.get("seriesType", "")).lower()
        if serie.get("visible") is False or any(s in stype for s in SKIP_TYPES):
            continue
        zooms = [z.get("id") for z in serie.get("zoomLevels") or [] if z.get("id")]
        zoom = "month_by_days" if "month_by_days" in zooms or not zooms else next(
            (z for z in zooms if "days" in z), None
        )
        if not zoom:
            continue
        for unit in serie.get("prescaleUnits") or []:
            if unit.get("visible") is False:
                continue
            ha_unit, uclass = _unit_of(unit)
            if not ha_unit:
                continue
            rank = (
                0 if uclass == "energy" else 1,
                0 if ha_unit == UnitOfEnergy.KILO_WATT_HOUR else 1,
                0 if stype == "usageconsumption" else 1,
            )
            if best is None or rank < best[0]:
                best = (rank, (serie, unit, zoom, ha_unit, uclass))
    return best[1] if best else None


def _month_starts(first: date, last: date):
    cur = date(first.year, first.month, 1)
    while cur <= last:
        nxt = date(cur.year + (cur.month == 12), cur.month % 12 + 1, 1)
        yield cur, nxt
        cur = nxt


class EnergyKeyCoordinator(DataUpdateCoordinator[dict]):
    """Every few hours: log in, read daily heat values, add new days to statistics."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: EnergyKeyClient) -> None:
        super().__init__(
            hass, _LOGGER, config_entry=entry, name=f"{DOMAIN}_energykey",
            update_interval=timedelta(hours=4),
        )
        self.client = client
        self._described = False

    async def _async_update_data(self) -> dict:
        try:
            groups = await self.client.item_groups()
            items = [i for g in groups or [] for i in (g.get("items") or [])]
            result: dict = {}
            for item in items:
                info = await self._update_item(item)
                if info:
                    result[info["key"]] = info
            if not result:
                raise UpdateFailed("EnergyKey: no meter with daily consumption found")
            return result
        except EnergyKeyAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except EnergyKeyConnectionError as err:
            raise UpdateFailed(str(err)) from err

    async def _update_item(self, item: dict) -> dict | None:
        item_id, category = item.get("id"), item.get("itemCategory")
        detail = await self.client.item(item_id, category)
        series = detail.get("series") or item.get("series") or []
        if not self._described:
            _LOGGER.warning(
                "EnergyKey structure: item type=%s category=%s series=%s",
                item.get("itemType"), category,
                [
                    (s.get("id"), s.get("seriesType"), s.get("visible"),
                     [u.get("id") for u in s.get("prescaleUnits") or []],
                     [z.get("id") for z in s.get("zoomLevels") or []])
                    for s in series
                ],
            )
        choice = pick_series(series)
        if not choice:
            return None
        serie, unit, zoom, ha_unit, uclass = choice
        key = re.sub(r"[^a-z0-9_]", "_", f"{item.get('itemType') or 'heat'}_{item_id}".lower())
        stat_id = f"{DOMAIN}:ek_{key}"

        today = dt_util.now().date()
        # read everything from BACKFILL_FROM each time and rewrite the statistic, so a day
        # the portal fills in or corrects later is picked up too (about 12 small requests)
        last_day, total, first = None, 0.0, BACKFILL_FROM

        req = [{"seriesId": serie.get("id"), "prescaleUnitId": unit.get("id"), "zoomLevelId": zoom}]
        days: dict[date, float] = {}
        for m_start, m_next in _month_starts(first, today):
            start = dt_util.start_of_local_day(m_start)
            # the portal leaves out a day that ends after `end`, so ask up to the next month
            end = dt_util.start_of_local_day(m_next)
            data = await self.client.series_data(item_id, category, start, end, req)
            block = data[0] if isinstance(data, list) and data else data
            points = (block or {}).get("datapoints") or []
            if not self._described and points:
                _LOGGER.warning("EnergyKey datapoint fields: %s", sorted(points[0].keys()))
                self._described = True
            for p in points:
                if p.get("complete") is False or p.get("value") is None:
                    continue
                t = parse_time(p.get("start"))
                if not t:
                    continue
                day = dt_util.as_local(t).date() if t.tzinfo else t.date()
                if day < first or day > today or day >= m_next:
                    continue
                days[day] = float(p["value"])
        self._described = True

        stats: list[StatisticData] = []
        for day in sorted(days):
            if last_day and day <= last_day:
                continue
            total += days[day]
            stats.append(StatisticData(start=dt_util.start_of_local_day(day), state=days[day], sum=total))
        if stats:
            async_add_external_statistics(
                self.hass,
                StatisticMetaData(
                    has_mean=False,
                    mean_type=StatisticMeanType.NONE,
                    has_sum=True,
                    name="Fjernvarme" if uclass == "energy" else "Fjernvarme (vand)",
                    source=DOMAIN,
                    statistic_id=stat_id,
                    unit_class=uclass,
                    unit_of_measurement=ha_unit,
                ),
                stats,
            )
            _LOGGER.info("EnergyKey: added %s days to %s", len(stats), stat_id)

        months = await self._months(item_id, category, serie, unit, today)
        if months:
            daily_year = sum(v for d, v in days.items() if d.year == today.year)
            _LOGGER.info(
                "EnergyKey %s: portal months %s (sum %.3f), daily values this run %.3f",
                key, months, sum(months.values()), daily_year,
            )

        prev = (self.data or {}).get(key, {})
        newest = max(days) if days else None
        return {
            "key": key,
            "statistic_id": stat_id,
            "unit": ha_unit,
            "unit_class": uclass,
            "latest_day": newest.isoformat() if newest else prev.get("latest_day"),
            "latest_value": days[newest] if newest else prev.get("latest_value"),
            "total": total,
            "months": months or prev.get("months"),
        }

    async def _months(self, item_id, category, serie, unit, today: date) -> dict[str, float]:
        """The portal's own month totals for this year (what its year view shows)."""
        zooms = [z.get("id") for z in serie.get("zoomLevels") or []]
        if "year_by_months" not in zooms:
            return {}
        req = [{"seriesId": serie.get("id"), "prescaleUnitId": unit.get("id"),
                "zoomLevelId": "year_by_months"}]
        start = dt_util.start_of_local_day(date(today.year, 1, 1))
        end = dt_util.start_of_local_day(date(today.year + 1, 1, 1))
        try:
            data = await self.client.series_data(item_id, category, start, end, req)
        except EnergyKeyConnectionError as err:
            _LOGGER.debug("EnergyKey months: %s", err)
            return {}
        block = data[0] if isinstance(data, list) and data else data
        months: dict[str, float] = {}
        for p in (block or {}).get("datapoints") or []:
            t = parse_time(p.get("start"))
            if not t or p.get("value") is None:
                continue
            local = dt_util.as_local(t) if t.tzinfo else t
            # a month that starts at local midnight can come back as the evening before in UTC
            local = local + timedelta(hours=12)
            if local.year == today.year:
                months[local.strftime("%Y-%m")] = float(p["value"])
        return months
