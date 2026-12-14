"""Config flow for HOFOR Tastselv Service."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.helpers.aiohttp_client import async_create_clientsession

from .api import HoforAuthError, HoforClient, HoforConnectionError, OtpChallenge
from .const import CONF_BS_NUMBER, CONF_COOKIES, CONF_CUSTOMER_NUMBER, DOMAIN

USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_CUSTOMER_NUMBER): str,
        vol.Required(CONF_BS_NUMBER): str,
    }
)
CODE_SCHEMA = vol.Schema({vol.Required("code"): str})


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
        if self._session is not None:
            await self._session.close()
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
            step_id="user", data_schema=USER_SCHEMA, errors=errors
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
        if self._session is not None:
            await self._session.close()
            self._session = None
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
