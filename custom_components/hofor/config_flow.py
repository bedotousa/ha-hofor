"""Config flow for HOFOR Tastselv Service."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.helpers.aiohttp_client import async_create_clientsession

from .api import HoforAuthError, HoforClient, HoforConnectionError, OtpChallenge
from .const import (
    CONF_BS_NUMBER,
    CONF_COOKIES,
    CONF_CUSTOMER_NUMBER,
    CONF_EK_CUSTOMER,
    CONF_EK_METER,
    CONF_EK_URL,
    CONF_KIND,
    DOMAIN,
    KIND_ECONOMY,
    KIND_ENERGYKEY,
)
from .ek_api import (
    DEFAULT_EK_URL,
    EnergyKeyAuthError,
    EnergyKeyClient,
    EnergyKeyConnectionError,
)

USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_CUSTOMER_NUMBER): str,
        vol.Required(CONF_BS_NUMBER): str,
    }
)
CODE_SCHEMA = vol.Schema({vol.Required("code"): str})
EK_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_EK_CUSTOMER): str,
        vol.Required(CONF_EK_METER): str,
        vol.Required(CONF_EK_URL, default=DEFAULT_EK_URL): str,
    }
)


class HoforConfigFlow(ConfigFlow, domain=DOMAIN):
    """Customer number + BS number, then the code HOFOR mails."""

    VERSION = 1

    def __init__(self) -> None:
        self._session = None
        self._client: HoforClient | None = None
        self._challenge: OtpChallenge | None = None
        self._data: dict[str, str] = {}

    async def _start(self, customer: str, bs: str) -> dict[str, str]:
        errors: dict[str, str] = {}
        self._session = async_create_clientsession(self.hass)
        self._client = HoforClient(self._session, customer, bs)
        try:
            self._challenge = await self._client.login_start()
        except HoforAuthError:
            errors["base"] = "invalid_auth"
        except HoforConnectionError:
            errors["base"] = "cannot_connect"
        return errors

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self.async_show_menu(step_id="user", menu_options=["hofor", "energykey", "economy"])

    async def async_step_economy(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        await self.async_set_unique_id("economy")
        self._abort_if_unique_id_configured()
        if user_input is not None:
            return self.async_create_entry(
                title="Økonomi", data={CONF_KIND: KIND_ECONOMY}
            )
        return self.async_show_form(step_id="economy", data_schema=vol.Schema({}))

    async def _ek_check(self, data: dict[str, str]) -> dict[str, str]:
        client = EnergyKeyClient(
            async_create_clientsession(self.hass),
            data[CONF_EK_URL], data[CONF_EK_CUSTOMER], data[CONF_EK_METER],
        )
        try:
            await client.login()
        except EnergyKeyAuthError:
            return {"base": "invalid_auth_ek"}
        except EnergyKeyConnectionError:
            return {"base": "cannot_connect"}
        return {}

    async def async_step_energykey(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            data = {
                CONF_KIND: KIND_ENERGYKEY,
                CONF_EK_CUSTOMER: user_input[CONF_EK_CUSTOMER].strip(),
                CONF_EK_METER: user_input[CONF_EK_METER].strip(),
                CONF_EK_URL: user_input[CONF_EK_URL].strip().rstrip("/"),
            }
            await self.async_set_unique_id(f"ek_{data[CONF_EK_CUSTOMER]}")
            self._abort_if_unique_id_configured()
            errors = await self._ek_check(data)
            if not errors:
                return self.async_create_entry(title="Fjernvarme (EnergyKey)", data=data)
        return self.async_show_form(
            step_id="energykey", data_schema=EK_SCHEMA, errors=errors
        )

    async def async_step_ek_reauth(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        entry = self._get_reauth_entry()
        if user_input is not None:
            data = {**entry.data, CONF_EK_METER: user_input[CONF_EK_METER].strip()}
            errors = await self._ek_check(data)
            if not errors:
                return self.async_update_reload_and_abort(entry, data=data)
        return self.async_show_form(
            step_id="ek_reauth",
            data_schema=vol.Schema({vol.Required(CONF_EK_METER): str}),
            errors=errors,
        )

    async def async_step_hofor(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            customer = user_input[CONF_CUSTOMER_NUMBER].strip()
            await self.async_set_unique_id(customer)
            self._abort_if_unique_id_configured()
            self._data = {
                CONF_CUSTOMER_NUMBER: customer,
                CONF_BS_NUMBER: user_input[CONF_BS_NUMBER].strip(),
            }
            errors = await self._start(customer, self._data[CONF_BS_NUMBER])
            if not errors:
                if self._challenge:
                    return await self.async_step_code()
                return await self._finish()
        return self.async_show_form(
            step_id="hofor", data_schema=USER_SCHEMA, errors=errors
        )

    async def async_step_code(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None and self._client and self._challenge:
            try:
                await self._client.submit_code(self._challenge, user_input["code"])
            except HoforAuthError:
                errors["base"] = "invalid_code"
            except HoforConnectionError:
                errors["base"] = "cannot_connect"
            else:
                return await self._finish()
        return self.async_show_form(
            step_id="code", data_schema=CODE_SCHEMA, errors=errors
        )

    async def _finish(self) -> ConfigFlowResult:
        assert self._client is not None
        data = {**self._data, CONF_COOKIES: self._client.export_cookies()}
        if self.source == "reauth":
            return self.async_update_reload_and_abort(
                self._get_reauth_entry(), data=data
            )
        return self.async_create_entry(
            title=f"HOFOR {self._data[CONF_CUSTOMER_NUMBER]}", data=data
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        if entry_data.get(CONF_KIND) == KIND_ENERGYKEY:
            return await self.async_step_ek_reauth()
        self._data = {
            CONF_CUSTOMER_NUMBER: entry_data[CONF_CUSTOMER_NUMBER],
            CONF_BS_NUMBER: entry_data[CONF_BS_NUMBER],
        }
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            errors = await self._start(
                self._data[CONF_CUSTOMER_NUMBER], self._data[CONF_BS_NUMBER]
            )
            if not errors:
                if self._challenge:
                    return await self.async_step_code()
                return await self._finish()
        return self.async_show_form(
            step_id="reauth_confirm", data_schema=vol.Schema({}), errors=errors
        )
