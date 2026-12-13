"""Reserved Addresses sensor: the Orbi's Address Reservation table, for dashboards.

State = number of reservations. Attributes: macs (lower-case, for matching), reservations
(ip/name/mac). Read once at startup (in the background), after each add/rename through
this integration, and on demand with homeassistant.update_entity. No polling, so it does
not fight a browser signed in to the router.
"""

from __future__ import annotations

import logging

from homeassistant.components.sensor import SensorEntity
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .api import OrbiAdmin, OrbiError
from .const import DOMAIN, SIGNAL_RESERVATIONS_CHANGED

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass: HomeAssistant, entry, async_add_entities: AddEntitiesCallback) -> None:
    async_add_entities([OrbiReservationsSensor(entry.runtime_data, entry.entry_id)], update_before_add=False)


class OrbiReservationsSensor(SensorEntity):
    """Count of address reservations, with the table in attributes."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_name = "Reserved Addresses"
    _attr_icon = "mdi:ip-network"
    _attr_native_unit_of_measurement = "addresses"

    def __init__(self, client: OrbiAdmin, entry_id: str) -> None:
        self._client = client
        self._attr_unique_id = f"{entry_id}_reservations"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry_id)},
            "name": "Orbi Admin",
            "manufacturer": "NETGEAR",
            "model": "Orbi router admin pages",
        }
        self._attr_native_value: int | None = None
        self._attr_extra_state_attributes = {"macs": [], "reservations": []}

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(
            async_dispatcher_connect(self.hass, SIGNAL_RESERVATIONS_CHANGED, self._changed)
        )
        self.hass.async_create_background_task(self._refresh(), "orbi_admin_reservations_read")

    @callback
    def _changed(self) -> None:
        self.hass.async_create_background_task(self._refresh(), "orbi_admin_reservations_read")

    async def _refresh(self) -> None:
        await self.async_update()
        self.async_write_ha_state()

    async def async_update(self) -> None:
        try:
            rows = await self._client.async_get_reservations()
        except OrbiError as err:
            _LOGGER.warning("Could not read the reservation table: %s", err)
            return
        rows = sorted(rows, key=lambda r: tuple(int(p) for p in r.ip.split(".")) if r.ip.count(".") == 3 else (999,))
        self._attr_native_value = len(rows)
        self._attr_extra_state_attributes = {
            "macs": [r.mac.lower() for r in rows],
            "reservations": [{"ip": r.ip, "name": r.name, "mac": r.mac.lower()} for r in rows],
        }
