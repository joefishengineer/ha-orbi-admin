"""Orbi Admin: manage Orbi router address reservations from Home Assistant."""

from __future__ import annotations

import hashlib
import os
from datetime import datetime

import aiohttp

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .api import OrbiAdmin, OrbiError
from .const import (
    DOMAIN,
    SERVICE_ADD_RESERVATIONS,
    SERVICE_LIST_RESERVATIONS,
    SERVICE_LIST_UNRESERVED,
    SERVICE_ADD_PAGE_STATE,
    SERVICE_BACKUP_CONFIG,
    SERVICE_GUEST_DEVICES,
    SERVICE_ACCESS_CONTROL_STATE,
    SERVICE_SET_ACCESS_CONTROL,
    SERVICE_RENAME_RESERVATIONS,
    SIGNAL_RESERVATIONS_CHANGED,
)

ADD_SCHEMA = vol.Schema(
    {
        vol.Required("devices"): vol.All(
            cv.ensure_list,
            [
                vol.Schema(
                    {
                        vol.Required("mac"): cv.string,
                        vol.Required("ip"): cv.string,
                        vol.Optional("name", default="device"): cv.string,
                    }
                )
            ],
        )
    }
)

ACL_SCHEMA = vol.Schema(
    {
        vol.Required("fields"): vol.Schema({cv.string: vol.Any(None, cv.string, int)}),
        vol.Optional("dry_run", default=True): cv.boolean,
        vol.Optional("apply_rules", default=False): cv.boolean,
    }
)

RENAME_SCHEMA = vol.Schema(
    {
        vol.Required("devices"): vol.All(
            cv.ensure_list,
            [vol.Schema({vol.Required("mac"): cv.string, vol.Required("name"): cv.string})],
        ),
        vol.Optional("dry_run", default=False): cv.boolean,
    }
)

PLATFORMS = [Platform.SENSOR, Platform.SWITCH]

type OrbiConfigEntry = ConfigEntry[OrbiAdmin]


def _client(hass: HomeAssistant) -> OrbiAdmin:
    entries = hass.config_entries.async_loaded_entries(DOMAIN)
    if not entries:
        raise HomeAssistantError("Orbi Admin is not set up")
    return entries[0].runtime_data


async def async_setup_entry(hass: HomeAssistant, entry: OrbiConfigEntry) -> bool:
    # Own cookie jar so the router session is not shared with other integrations.
    session = async_create_clientsession(hass, cookie_jar=aiohttp.CookieJar(unsafe=True))
    entry.runtime_data = OrbiAdmin(
        session, entry.data[CONF_HOST], entry.data[CONF_USERNAME], entry.data[CONF_PASSWORD]
    )

    if not hass.services.has_service(DOMAIN, SERVICE_LIST_RESERVATIONS):

        async def list_reservations(call: ServiceCall) -> ServiceResponse:
            try:
                rows = await _client(hass).async_get_reservations()
            except OrbiError as err:
                raise HomeAssistantError(str(err)) from err
            return {"reservations": [r.as_dict() for r in rows]}

        async def list_unreserved(call: ServiceCall) -> ServiceResponse:
            try:
                rows = await _client(hass).async_get_unreserved_devices()
            except OrbiError as err:
                raise HomeAssistantError(str(err)) from err
            return {"devices": rows}

        async def add_reservations(call: ServiceCall) -> ServiceResponse:
            try:
                results = await _client(hass).async_add_reservations(call.data["devices"])
            except OrbiError as err:
                raise HomeAssistantError(str(err)) from err
            finally:
                async_dispatcher_send(hass, SIGNAL_RESERVATIONS_CHANGED)
            return {"results": results}

        async def add_page_state(call: ServiceCall) -> ServiceResponse:
            try:
                state = await _client(hass).async_add_page_state()
            except OrbiError as err:
                raise HomeAssistantError(str(err)) from err
            return {"add_form": state}

        async def rename_reservations(call: ServiceCall) -> ServiceResponse:
            try:
                results = await _client(hass).async_rename_reservations(
                    call.data["devices"], call.data["dry_run"]
                )
            except OrbiError as err:
                raise HomeAssistantError(str(err)) from err
            finally:
                async_dispatcher_send(hass, SIGNAL_RESERVATIONS_CHANGED)
            return {"results": results}

        hass.services.async_register(
            DOMAIN, SERVICE_LIST_RESERVATIONS, list_reservations, supports_response=SupportsResponse.ONLY
        )
        hass.services.async_register(
            DOMAIN, SERVICE_LIST_UNRESERVED, list_unreserved, supports_response=SupportsResponse.ONLY
        )
        async def backup_config(call: ServiceCall) -> ServiceResponse:
            """Read-only: save the router config backup under /config/orbi_backups/."""
            try:
                res = await _client(hass).async_backup_config()
            except OrbiError as err:
                raise HomeAssistantError(str(err)) from err
            if "data" not in res:
                return {"saved": False, "tried": res["tried"], "hints": res["hints"]}
            data = res["data"]
            folder = hass.config.path("orbi_backups")
            name = f"orbi_RBR750_{datetime.now().strftime('%Y%m%d_%H%M%S')}.cfg"
            path = os.path.join(folder, name)

            def _write() -> None:
                os.makedirs(folder, exist_ok=True)
                with open(path, "wb") as f:
                    f.write(data)

            await hass.async_add_executor_job(_write)
            return {
                "saved": True,
                "file": path,
                "bytes": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
                "source": res["source"],
                "tried": res["tried"],
            }

        hass.services.async_register(
            DOMAIN, SERVICE_BACKUP_CONFIG, backup_config, supports_response=SupportsResponse.ONLY
        )
        hass.services.async_register(
            DOMAIN, SERVICE_ADD_PAGE_STATE, add_page_state, supports_response=SupportsResponse.ONLY
        )

        async def guest_devices(call: ServiceCall) -> ServiceResponse:
            """Read-only: devices on the Orbi's Attached Devices page, guest (192.168.2.x) split out."""
            try:
                return await _client(hass).async_guest_devices(call.data.get("page"))
            except OrbiError as err:
                raise HomeAssistantError(str(err)) from err

        hass.services.async_register(
            DOMAIN, SERVICE_GUEST_DEVICES, guest_devices, supports_response=SupportsResponse.ONLY
        )

        async def access_control_state(call: ServiceCall) -> ServiceResponse:
            """Read-only: Access Control settings and the page script."""
            try:
                return await _client(hass).async_access_control_state()
            except OrbiError as err:
                raise HomeAssistantError(str(err)) from err

        async def set_access_control(call: ServiceCall) -> ServiceResponse:
            """Post the Access Control form with the given fields (dry_run by default)."""
            try:
                return await _client(hass).async_set_access_control(
                    dict(call.data["fields"]), call.data["dry_run"], call.data["apply_rules"]
                )
            except OrbiError as err:
                raise HomeAssistantError(str(err)) from err

        hass.services.async_register(
            DOMAIN, SERVICE_ACCESS_CONTROL_STATE, access_control_state, supports_response=SupportsResponse.ONLY
        )
        hass.services.async_register(
            DOMAIN,
            SERVICE_SET_ACCESS_CONTROL,
            set_access_control,
            schema=ACL_SCHEMA,
            supports_response=SupportsResponse.ONLY,
        )
        hass.services.async_register(
            DOMAIN,
            SERVICE_ADD_RESERVATIONS,
            add_reservations,
            schema=ADD_SCHEMA,
            supports_response=SupportsResponse.OPTIONAL,
        )
        hass.services.async_register(
            DOMAIN,
            SERVICE_RENAME_RESERVATIONS,
            rename_reservations,
            schema=RENAME_SCHEMA,
            supports_response=SupportsResponse.OPTIONAL,
        )
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: OrbiConfigEntry) -> bool:
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    if len(hass.config_entries.async_loaded_entries(DOMAIN)) <= 1:
        for svc in (
            SERVICE_LIST_RESERVATIONS,
            SERVICE_LIST_UNRESERVED,
            SERVICE_ADD_RESERVATIONS,
            SERVICE_RENAME_RESERVATIONS,
        ):
            hass.services.async_remove(DOMAIN, svc)
    return True
