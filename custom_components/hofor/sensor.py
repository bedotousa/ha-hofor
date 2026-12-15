"""Sensors for HOFOR."""

from __future__ import annotations

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import HoforCoordinator
from .ek_coordinator import EnergyKeyCoordinator
from .economy import UTILITIES, EconomyCoordinator

ECONOMY_SENSORS = (
    # (value key, name, icon)
    ("cost", "udgift i år", "mdi:cash-multiple"),
    ("expected", "forventet udgift hele året", "mdi:crystal-ball"),
    ("paid", "betalt i år", "mdi:cash-check"),
    ("settlement", "forventet efterregning", "mdi:scale-balance"),
)


def economy_device() -> DeviceInfo:
    return DeviceInfo(
        identifiers={(DOMAIN, "economy")},
        name="Økonomi",
        manufacturer="ha-hofor",
        model="Årsoverblik",
    )


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    if isinstance(coordinator, EconomyCoordinator):
        entities: list[SensorEntity] = []
        for util in UTILITIES:
            entities.append(UsedThisYearSensor(coordinator, util))
            entities.extend(
                MoneySensor(coordinator, util.key, util.name, *spec) for spec in ECONOMY_SENSORS
            )
        entities.extend(
            MoneySensor(coordinator, "total", "I alt", *spec) for spec in ECONOMY_SENSORS
        )
        async_add_entities(entities)
        return
    if isinstance(coordinator, EnergyKeyCoordinator):
        async_add_entities(
            HeatLatestDaySensor(coordinator, key) for key in (coordinator.data or {})
        )
        return
    async_add_entities(
        HoforLatestDaySensor(coordinator, meter) for meter in (coordinator.data or {})
    )


class HoforLatestDaySensor(CoordinatorEntity[HoforCoordinator], SensorEntity):
    """Consumption of the newest day HOFOR has published."""

    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.WATER
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 3

    def __init__(self, coordinator: HoforCoordinator, meter: str) -> None:
        super().__init__(coordinator)
        self._meter = meter
        info = coordinator.data[meter]
        kind = info["contract"]["type"]
        self._attr_unique_id = f"{meter}_latest_day"
        self._attr_name = "Seneste døgns forbrug"
        self._attr_native_unit_of_measurement = info["unit"]
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, meter)},
            name="HOFOR vandmåler" if kind == "water" else f"HOFOR {kind}",
            manufacturer="HOFOR",
            model=kind,
            serial_number=meter,
        )

    @property
    def native_value(self):
        return (self.coordinator.data or {}).get(self._meter, {}).get("latest_value")

    @property
    def extra_state_attributes(self):
        info = (self.coordinator.data or {}).get(self._meter, {})
        return {
            "dato": info.get("latest_day"),
            "statistik_id": info.get("statistic_id"),
        }


class HeatLatestDaySensor(CoordinatorEntity[EnergyKeyCoordinator], SensorEntity):
    """District heating used on the newest day the portal has published."""

    _attr_has_entity_name = True
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 2

    def __init__(self, coordinator: EnergyKeyCoordinator, key: str) -> None:
        super().__init__(coordinator)
        self._key = key
        info = coordinator.data[key]
        self._attr_unique_id = f"ek_{key}_latest_day"
        self._attr_name = "Seneste døgns forbrug"
        self._attr_native_unit_of_measurement = info["unit"]
        self._attr_device_class = (
            SensorDeviceClass.ENERGY if info["unit_class"] == "energy" else SensorDeviceClass.WATER
        )
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"ek_{key}")},
            name="Fjernvarmemåler",
            manufacturer="EnergyKey",
            model="Fjernvarme",
        )

    @property
    def native_value(self):
        return (self.coordinator.data or {}).get(self._key, {}).get("latest_value")

    @property
    def extra_state_attributes(self):
        info = (self.coordinator.data or {}).get(self._key, {})
        months = info.get("months") or {}
        return {
            "dato": info.get("latest_day"),
            "statistik_id": info.get("statistic_id"),
            "portal_måneder": months,
            "portal_i_år": round(sum(months.values()), 3) if months else None,
        }


class UsedThisYearSensor(CoordinatorEntity[EconomyCoordinator], SensorEntity):
    """Consumption since 1 January, from the Energy dashboard's statistic."""

    _attr_has_entity_name = True
    _attr_state_class = SensorStateClass.TOTAL

    def __init__(self, coordinator: EconomyCoordinator, util) -> None:
        super().__init__(coordinator)
        self._key = util.key
        self._attr_unique_id = f"economy_{util.key}_used"
        self._attr_name = f"{util.name} forbrug i år"
        self._attr_native_unit_of_measurement = util.unit
        self._attr_device_class = (
            SensorDeviceClass.WATER if util.unit == "m³" else SensorDeviceClass.ENERGY
        )
        self._attr_suggested_display_precision = 1 if util.unit != "MWh" else 2
        self._attr_device_info = economy_device()

    @property
    def _info(self):
        return (self.coordinator.data or {}).get(self._key)

    @property
    def available(self) -> bool:
        return super().available and self._info is not None

    @property
    def native_value(self):
        return self._info["used"] if self._info else None

    @property
    def extra_state_attributes(self):
        info = self._info or {}
        return {
            "data_til": info.get("last_day"),
            "statistik_id": info.get("statistic_id"),
            "gns_pr_dag": round(info.get("daily_avg") or 0, 4),
            "måneder": info.get("months"),
        }


class MoneySensor(CoordinatorEntity[EconomyCoordinator], SensorEntity):
    """Kroner: so far, expected for the year, aconto paid, expected settlement."""

    _attr_has_entity_name = True
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_suggested_display_precision = 0

    def __init__(self, coordinator: EconomyCoordinator, key, label, value, name, icon) -> None:
        super().__init__(coordinator)
        self._key = key
        self._value = value
        self._attr_unique_id = f"economy_{key}_{value}"
        self._attr_name = f"{label} {name}"
        self._attr_icon = icon
        self._attr_native_unit_of_measurement = coordinator.hass.config.currency or "DKK"
        self._attr_device_info = economy_device()

    @property
    def _info(self):
        return (self.coordinator.data or {}).get(self._key)

    @property
    def available(self) -> bool:
        return super().available and self._info is not None

    @property
    def native_value(self):
        info = self._info
        if not info or info.get(self._value) is None:
            return None
        return round(info[self._value], 2)

    @property
    def extra_state_attributes(self):
        info = self._info or {}
        attrs = {"aconto_hele_året": info.get("aconto_year")}
        if info.get("billing"):
            attrs["afregning"] = info["billing"]
        if self._value == "settlement":
            attrs["forklaring"] = "Plus = du skal betale ekstra, minus = du får penge tilbage"
        if self._key != "total":
            attrs["data_til"] = info.get("last_day")
            attrs["faste_udgifter_pr_år"] = round(info.get("fixed_year") or 0, 2)
            if info.get("other"):
                attrs["heraf_ikke_energi_pr_år"] = info["other"]
            attrs["forbrugsafhængig_udgift_i_år"] = round(info.get("variable") or 0, 2)
            if self._value == "cost":
                attrs["måneder"] = info.get("months")
                if info.get("tariff_periods") is not None:
                    attrs["nettarif_perioder"] = info["tariff_periods"]
            if self._value == "paid" and info.get("bills"):
                attrs["regninger_i_år"] = info["bills"].get("documents")
                attrs["aconto_dele"] = info["bills"].get("aconto_parts")
        return attrs
