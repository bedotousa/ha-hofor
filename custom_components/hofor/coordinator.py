"""Fetch daily consumption from hofor-forbrug.dk and import it as statistics."""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfVolume
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import HoforAuthError, HoforClient, HoforConnectionError
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)
# History is imported from this day onward (owner wants 2026 and later only).
BACKFILL_FROM = date(2026, 1, 1)
CHUNK_DAYS = 360

UNIT_MAP = {"m3": UnitOfVolume.CUBIC_METERS, "m³": UnitOfVolume.CUBIC_METERS}


def statistic_id(contract: dict) -> str:
    return f"{DOMAIN}:{contract['type'] or 'meter'}_{contract['meter']}".lower()


class HoforCoordinator(DataUpdateCoordinator[dict]):
    """Every few hours: sign on, read daily rows, add new days to statistics."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: HoforClient) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(hours=4),
        )
        self.client = client
        self.billing: dict | None = None
        self._billing_day: date | None = None

    def _refresh_economy(self) -> None:
        """Let the economy entry pick up freshly read bills at once."""
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            other = getattr(entry, "runtime_data", None)
            if other is not self and hasattr(other, "_hofor_bills"):
                self.hass.async_create_task(other.async_request_refresh())

    async def _async_update_data(self) -> dict:
        try:
            if not await self.client.is_logged_in():
                raise ConfigEntryAuthFailed("HOFOR session ended")
            today = dt_util.now().date()
            if self._billing_day != today:
                try:
                    self.billing = await self.client.bills(today.year)
                    self._billing_day = today
                    _LOGGER.info("HOFOR bills %s: %s", today.year, self.billing)
                    self._refresh_economy()
                except (HoforAuthError, HoforConnectionError):
                    raise
                except Exception as err:  # noqa: BLE001
                    _LOGGER.warning("HOFOR bills could not be read: %s", err)
            key, contracts = await self.client.forbrug_contracts()
            result: dict = {}
            for contract in contracts:
                result[str(contract["meter"])] = await self._update_contract(key, contract)
            return result
        except HoforAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except HoforConnectionError as err:
            raise UpdateFailed(str(err)) from err

    async def _update_contract(self, key: str, contract: dict) -> dict:
        stat_id = statistic_id(contract)
        last = await get_instance(self.hass).async_add_executor_job(
            get_last_statistics, self.hass, 1, stat_id, True, {"sum"}
        )
        today = dt_util.now().date()
        if last.get(stat_id):
            row = last[stat_id][0]
            last_start = dt_util.as_local(dt_util.utc_from_timestamp(row["start"])).date()
            total = row["sum"] or 0.0
            # re-read the last week so the sensor has a value after a restart
            start = max(BACKFILL_FROM, last_start - timedelta(days=7))
        else:
            last_start = None
            total = 0.0
            start = BACKFILL_FROM

        rows: list[tuple[date, float, str]] = []
        cur = start
        while cur <= today:
            end = min(cur + timedelta(days=CHUNK_DAYS), today)
            rows.extend(await self.client.forbrug_daily(key, contract, cur, end))
            cur = end + timedelta(days=1)

        unit = UNIT_MAP.get(rows[-1][2] if rows else "m3", UnitOfVolume.CUBIC_METERS)
        stats: list[StatisticData] = []
        seen: set[date] = set()
        for day, val, _ in rows:
            if day in seen or (last_start and day <= last_start):
                continue
            seen.add(day)
            total += val
            stats.append(
                StatisticData(
                    start=dt_util.start_of_local_day(day),
                    state=val,
                    sum=total,
                )
            )
        if stats:
            name = "HOFOR vandforbrug" if contract["type"] == "water" else f"HOFOR {contract['type']}"
            metadata = StatisticMetaData(
                has_mean=False,
                mean_type=StatisticMeanType.NONE,
                has_sum=True,
                name=name,
                source=DOMAIN,
                statistic_id=stat_id,
                unit_class="volume",
                unit_of_measurement=unit,
            )
            async_add_external_statistics(self.hass, metadata, stats)
            _LOGGER.info("HOFOR: added %s days to %s", len(stats), stat_id)

        latest = rows[-1] if rows else None
        prev = (self.data or {}).get(str(contract["meter"]), {})
        return {
            "contract": contract,
            "statistic_id": stat_id,
            "latest_day": latest[0].isoformat() if latest else prev.get("latest_day"),
            "latest_value": latest[1] if latest else prev.get("latest_value"),
            "unit": unit,
            "total": total,
        }
