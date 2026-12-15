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


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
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
        return {"dato": info.get("latest_day"), "statistik_id": info.get("statistic_id")}
