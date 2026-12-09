"""Two pairing-mode switches for the Orbi's 5 GHz Wi-Fi.

- "5G Wi-Fi 6 Mode" ticks/unticks Basic -> Wireless -> Enable AX -> Enable 5 GHz (the box Joe
  used on 2026-12-05). Per the page's own script this switches 5 GHz between Wi-Fi 6 and
  Wi-Fi 5; it does not turn the 5 GHz radio off. Kept so it can be tested side by side.
- "5G Name Broadcast" ticks/unticks Advanced -> Wireless -> 5 GHz Enable SSID Broadcast.

Turning either one off starts a 10-minute timer that turns it back on, unless it is
turned back on first. If HA starts up and finds one off, the same timer starts, so
5 GHz never stays off by accident. The router is only read at startup and after a
change (no polling), so it does not fight a browser that is signed in to the router.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import logging

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from .api import OrbiAdmin, OrbiError
from .const import DOMAIN, RESTORE_AFTER

_LOGGER = logging.getLogger(__name__)

KIND_RADIO = "5g_wifi6_mode"
KIND_BROADCAST = "5g_broadcast"

NAMES = {KIND_RADIO: "5G Wi-Fi 6 Mode", KIND_BROADCAST: "5G Name Broadcast"}
ICONS = {KIND_RADIO: "mdi:wifi", KIND_BROADCAST: "mdi:wifi-strength-4-lock-open"}


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities: AddEntitiesCallback) -> None:
    client: OrbiAdmin = entry.runtime_data
    async_add_entities(
        [OrbiFiveGSwitch(client, entry.entry_id, KIND_RADIO), OrbiFiveGSwitch(client, entry.entry_id, KIND_BROADCAST)],
        update_before_add=False,
    )


class OrbiFiveGSwitch(SwitchEntity):
    """On = normal. Off = pairing mode for 2.4 GHz-only devices."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, client: OrbiAdmin, entry_id: str, kind: str) -> None:
        self._client = client
        self._kind = kind
        self._attr_name = NAMES[kind]
        self._attr_icon = ICONS[kind]
        self._attr_unique_id = f"{entry_id}_{kind}"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry_id)},
            "name": "Orbi Admin",
            "manufacturer": "NETGEAR",
            "model": "Orbi router admin pages",
        }
        self._attr_is_on: bool | None = None
        self._cancel_restore: CALLBACK_TYPE | None = None
        self._restore_at: datetime | None = None

    @property
    def extra_state_attributes(self) -> dict:
        return {"turns_back_on_at": self._restore_at.isoformat() if self._restore_at else None}

    async def _read(self) -> bool:
        if self._kind == KIND_RADIO:
            return await self._client.async_get_5g_axmode()
        return await self._client.async_get_5g_broadcast()

    async def _write(self, on: bool) -> None:
        if self._kind == KIND_RADIO:
            await self._client.async_set_5g_axmode(on)
        else:
            await self._client.async_set_5g_broadcast(on)

    async def async_added_to_hass(self) -> None:
        # Read the router in the background so a slow router does not hold up HA startup.
        self.hass.async_create_background_task(self._async_initial_read(), f"orbi_admin_{self._kind}_read")

    async def _async_initial_read(self) -> None:
        try:
            self._attr_is_on = await self._read()
            self._attr_available = True
        except OrbiError as err:
            _LOGGER.warning("Orbi Admin: could not read %s at startup: %s", self._attr_name, err)
            self._attr_available = False
        if self._attr_is_on is False:
            _LOGGER.warning("Orbi Admin: %s found off at startup; it will turn back on in %s", self._attr_name, RESTORE_AFTER)
            self._start_restore_timer()
        self.async_write_ha_state()

    async def async_will_remove_from_hass(self) -> None:
        self._cancel_timer()

    @callback
    def _cancel_timer(self) -> None:
        if self._cancel_restore:
            self._cancel_restore()
        self._cancel_restore = None
        self._restore_at = None

    @callback
    def _start_restore_timer(self) -> None:
        self._cancel_timer()
        self._restore_at = dt_util.utcnow() + RESTORE_AFTER
        self._cancel_restore = async_call_later(self.hass, RESTORE_AFTER, self._restore_cb)

    async def _restore_cb(self, _now) -> None:
        self._cancel_restore = None
        self._restore_at = None
        _LOGGER.info("Orbi Admin: turning %s back on after %s", self._attr_name, RESTORE_AFTER)
        try:
            await self._set_and_confirm(True)
        except HomeAssistantError as err:
            _LOGGER.error("Orbi Admin: could not turn %s back on: %s; retrying in 2 minutes", self._attr_name, err)
            self._restore_at = dt_util.utcnow() + timedelta(minutes=2)
            self._cancel_restore = async_call_later(self.hass, timedelta(minutes=2), self._restore_cb)
        self.async_write_ha_state()

    async def _set_and_confirm(self, on: bool) -> None:
        try:
            await self._write(on)
            # The router restarts its Wi-Fi after a save; give it time before reading back.
            await asyncio.sleep(20)
            now_on = await self._read()
        except OrbiError as err:
            raise HomeAssistantError(f"Orbi {self._attr_name}: {err}") from err
        self._attr_is_on = now_on
        self._attr_available = True
        if now_on != on:
            raise HomeAssistantError(
                f"Orbi {self._attr_name}: the router accepted the change but still reads {'on' if now_on else 'off'}"
            )

    async def async_turn_on(self, **kwargs) -> None:
        self._cancel_timer()
        await self._set_and_confirm(True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs) -> None:
        try:
            await self._set_and_confirm(False)
        finally:
            # Even if the read-back failed, make sure 5 GHz comes back.
            if self._attr_is_on is not True:
                self._start_restore_timer()
            self.async_write_ha_state()
