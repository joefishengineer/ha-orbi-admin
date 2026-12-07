"""Setup screen for Orbi Admin."""

from __future__ import annotations

import aiohttp

from typing import Any

import voluptuous as vol

from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME
from homeassistant.helpers.aiohttp_client import async_create_clientsession

from .api import OrbiAdmin, OrbiAuthError, OrbiBusyError, OrbiError
from .const import DEFAULT_HOST, DEFAULT_USERNAME, DOMAIN


class OrbiAdminConfigFlow(ConfigFlow, domain=DOMAIN):
    """Ask for router address, username and password, and check they work."""

    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            await self.async_set_unique_id(user_input[CONF_HOST])
            self._abort_if_unique_id_configured()
            client = OrbiAdmin(
                async_create_clientsession(self.hass, cookie_jar=aiohttp.CookieJar(unsafe=True)),
                user_input[CONF_HOST],
                user_input[CONF_USERNAME],
                user_input[CONF_PASSWORD],
            )
            try:
                await client.async_test()
            except OrbiAuthError:
                errors["base"] = "invalid_auth"
            except OrbiBusyError:
                errors["base"] = "busy"
            except OrbiError:
                errors["base"] = "cannot_connect"
            else:
                return self.async_create_entry(title=f"Orbi {user_input[CONF_HOST]}", data=user_input)

        schema = vol.Schema(
            {
                vol.Required(CONF_HOST, default=DEFAULT_HOST): str,
                vol.Required(CONF_USERNAME, default=DEFAULT_USERNAME): str,
                vol.Required(CONF_PASSWORD): str,
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)
