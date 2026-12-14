"""Config flow for HOFOR Tastselv Service."""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.helpers.aiohttp_client import async_create_clientsession

from .api import HoforAuthError, HoforClient, HoforConnectionError
from .const import CONF_BS_NUMBER, CONF_CUSTOMER_NUMBER, DOMAIN

SCHEMA = vol.Schema(
    {
        vol.Required(CONF_CUSTOMER_NUMBER): str,
        vol.Required(CONF_BS_NUMBER): str,
    }
)


class HoforConfigFlow(ConfigFlow, domain=DOMAIN):
    """Ask for customer number and BS number."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            customer = user_input[CONF_CUSTOMER_NUMBER].strip()
            await self.async_set_unique_id(customer)
            self._abort_if_unique_id_configured()
            session = async_create_clientsession(self.hass)
            client = HoforClient(session, customer, user_input[CONF_BS_NUMBER])
            try:
                await client.login()
            except HoforAuthError:
                errors["base"] = "invalid_auth"
            except HoforConnectionError:
                errors["base"] = "cannot_connect"
            finally:
                await session.close()
            if not errors:
                return self.async_create_entry(
                    title=f"HOFOR {customer}",
                    data={
                        CONF_CUSTOMER_NUMBER: customer,
                        CONF_BS_NUMBER: user_input[CONF_BS_NUMBER].strip(),
                    },
                )
        return self.async_show_form(step_id="user", data_schema=SCHEMA, errors=errors)
