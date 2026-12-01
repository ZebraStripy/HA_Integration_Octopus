"""Config flow: account number + API key, with re-auth."""
from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import OctopusApi, OctopusApiError, OctopusAuthError, OctopusNotFoundError
from .const import CONF_ACCOUNT, CONF_API_KEY, DOMAIN

_KEY_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))


class OctopusKrakenConfigFlow(ConfigFlow, domain=DOMAIN):
    VERSION = 1

    async def _validate(self, account: str, key: str) -> str | None:
        """Return an error key, or None if the credentials work."""
        api = OctopusApi(async_get_clientsession(self.hass), account, key)
        try:
            await api.async_validate()
        except OctopusAuthError:
            return "invalid_auth"
        except OctopusNotFoundError:
            return "account_not_found"
        except OctopusApiError as err:
            # "No active import agreement" is a data problem, not a network one.
            return "no_meter" if "agreement" in str(err) else "cannot_connect"
        return None

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            account = user_input[CONF_ACCOUNT].strip().upper()
            key = user_input[CONF_API_KEY].strip()
            await self.async_set_unique_id(account)
            self._abort_if_unique_id_configured()
            error = await self._validate(account, key)
            if error is None:
                return self.async_create_entry(
                    title=account, data={CONF_ACCOUNT: account, CONF_API_KEY: key}
                )
            errors["base"] = error

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_ACCOUNT, default=(user_input or {}).get(CONF_ACCOUNT, "")): str,
                    vol.Required(CONF_API_KEY): _KEY_SELECTOR,
                }
            ),
            errors=errors,
        )

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        entry = self._get_reauth_entry()
        if user_input is not None:
            key = user_input[CONF_API_KEY].strip()
            error = await self._validate(entry.data[CONF_ACCOUNT], key)
            if error is None:
                return self.async_update_reload_and_abort(entry, data_updates={CONF_API_KEY: key})
            errors["base"] = error

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_API_KEY): _KEY_SELECTOR}),
            description_placeholders={"account": entry.data[CONF_ACCOUNT]},
            errors=errors,
        )
