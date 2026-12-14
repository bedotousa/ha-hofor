"""HOFOR Tastselv Service integration."""

from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_create_clientsession

from .api import HoforClient
from .const import CONF_BS_NUMBER, CONF_CUSTOMER_NUMBER

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up from a config entry."""

    async def _discover() -> None:
        session = async_create_clientsession(hass)
        client = HoforClient(
            session, entry.data[CONF_CUSTOMER_NUMBER], entry.data[CONF_BS_NUMBER]
        )
        try:
            await client.login()
            _LOGGER.warning("HOFOR discovery: login ok")
            await client.discover()
            _LOGGER.warning("HOFOR discovery: done")
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("HOFOR discovery failed: %r", err)
        finally:
            await session.close()

    entry.async_create_background_task(hass, _discover(), "hofor_discovery")
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload."""
    return True
