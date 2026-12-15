"""Settings for the money overview: prices, fixed fees and aconto."""

from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .economy import UTILITY_BY_KEY, EconomyCoordinator, setting
from .sensor import economy_device

# (utility, setting, name, unit, min, max, step, icon)
NUMBERS = (
    ("el", "markup", "El tillæg pr. kWh (elselskab, ekskl. moms)", "kr/kWh", 0, 5, 0.001, "mdi:cash-plus"),
    ("el", "fixed", "El faste udgifter pr. år", "kr", 0, 50000, 1, "mdi:cash-lock"),
    ("el", "aconto", "El aconto pr. år", "kr", 0, 100000, 1, "mdi:calendar-cash"),
    ("el", "rates", "El rater pr. år", None, 1, 12, 1, "mdi:counter"),
    ("vand", "price", "Vand pris pr. m³", "kr/m³", 0, 500, 0.01, "mdi:cash"),
    ("vand", "fixed", "Vand faste udgifter pr. år", "kr", 0, 50000, 1, "mdi:cash-lock"),
    ("vand", "aconto", "Vand aconto pr. år", "kr", 0, 100000, 1, "mdi:calendar-cash"),
    ("vand", "rates", "Vand rater pr. år", None, 1, 12, 1, "mdi:counter"),
    ("varme", "kw", "Varme effekt til kW-takst", "kW", 0, 50, 0.01, "mdi:flash"),
    ("varme", "aconto", "Varme aconto pr. år", "kr", 0, 100000, 1, "mdi:calendar-cash"),
    ("varme", "rates", "Varme rater pr. år", None, 1, 12, 1, "mdi:counter"),
)


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    if not isinstance(coordinator, EconomyCoordinator):
        return
    async_add_entities(EconomySetting(coordinator, *spec) for spec in NUMBERS)


class EconomySetting(NumberEntity):
    """A value the overview needs that no portal gives us."""

    _attr_has_entity_name = True
    _attr_mode = NumberMode.BOX
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: EconomyCoordinator, util_key, name, label, unit,
                 lo, hi, step, icon) -> None:
        self.coordinator = coordinator
        self._util = UTILITY_BY_KEY[util_key]
        self._key = name
        self._attr_unique_id = f"economy_{util_key}_{name}"
        self._attr_name = label
        self._attr_native_unit_of_measurement = unit
        self._attr_native_min_value = lo
        self._attr_native_max_value = hi
        self._attr_native_step = step
        self._attr_icon = icon
        self._attr_device_info = economy_device()

    @property
    def native_value(self) -> float:
        return setting(self.coordinator.config_entry, self._util, self._key)

    async def async_set_native_value(self, value: float) -> None:
        entry = self.coordinator.config_entry
        self.hass.config_entries.async_update_entry(
            entry, options={**entry.options, f"{self._util.key}_{self._key}": value}
        )
        self.async_write_ha_state()
        await self.coordinator.async_request_refresh()
