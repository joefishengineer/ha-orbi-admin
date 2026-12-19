"""Constants for Orbi Admin."""

from datetime import timedelta

DOMAIN = "orbi_admin"

DEFAULT_HOST = "192.168.1.1"
DEFAULT_USERNAME = "admin"

SERVICE_LIST_RESERVATIONS = "list_reservations"
SERVICE_LIST_UNRESERVED = "list_unreserved_devices"
SERVICE_ADD_RESERVATIONS = "add_reservations"
SERVICE_RENAME_RESERVATIONS = "rename_reservations"

PAGE_LAN = "LAN_lan.htm"
PAGE_RESERV_ADD = "LAN_reserv_add.htm"
PAGE_RESERV_EDIT = "LAN_reserv_edit.htm"

MAX_NAME_LEN = 31

PAGE_WIRELESS = "WLG_wireless2.htm"
PAGE_WIRELESS_ADV = "WLG_adv_qca.htm"

# How long a 5G pairing switch stays off before it turns itself back on.
RESTORE_AFTER = timedelta(minutes=10)

# Sent after reservations change, so the Reserved Addresses sensor re-reads the table.
SIGNAL_RESERVATIONS_CHANGED = "orbi_admin_reservations_changed"
SERVICE_ADD_PAGE_STATE = "add_page_state"
SERVICE_BACKUP_CONFIG = "backup_config"
PAGE_BACKUP = "BAK_backup.htm"
SERVICE_ACCESS_CONTROL_STATE = "access_control_state"
SERVICE_SET_ACCESS_CONTROL = "set_access_control"
PAGE_ACCESS_CONTROL = "DEV_control.htm"
SERVICE_GUEST_DEVICES = "guest_devices"
PAGE_ATTACHED = "DEV_device.htm"
# Read-only pages guest_devices may fetch (the Attached Devices page and its known variants).
ATTACHED_PAGES = ("DEV_device.htm", "DEV_device_dev.htm", "DEV_device2.htm")
