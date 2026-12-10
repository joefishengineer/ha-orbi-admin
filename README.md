# Orbi Admin

Home Assistant custom integration that manages NETGEAR Orbi address reservations (static IPs) through the router's own admin pages. Built for an RBR750.

## Actions
- `orbi_admin.list_reservations` – returns the reservation table.
- `orbi_admin.list_unreserved_devices` – devices on the main network with no reservation.
- `orbi_admin.add_reservations` – add a batch: `devices: [{mac, ip, name}]`. Skips devices already reserved, refuses addresses already taken or outside the main network, then re-reads the table to confirm each one.
- `orbi_admin.rename_reservations` – change the name on existing reservations: `devices: [{mac, name}]`. Address and MAC stay the same. Stops at the first problem, then re-reads the table to confirm. `dry_run: true` opens the edit page for the first device only and saves nothing.

## Notes
- The Orbi allows one admin sign-in at a time and times out idle sessions. If the router says it is busy, close the Orbi admin page in your browser.
- Applying a reservation can drop the household internet briefly. Batch changes and run them at a quiet time.
- Guest-network devices (192.168.2.x) cannot use the reservation table.

## 5G pairing switches (v0.1.6)

Two switches for adding 2.4 GHz-only smart devices:

- **5G Name Broadcast**: hides the 5 GHz network name (Advanced → Wireless → 5 GHz "Enable SSID Broadcast"). Devices already on 5 GHz stay connected; a phone that has forgotten the network joins on 2.4 GHz.
- **5G Wi-Fi 6 Mode**: the "Enable AX → Enable 5 GHz" box on Basic → Wireless. The router's own page script shows this switches 5 GHz between Wi-Fi 6 and Wi-Fi 5; it does not turn the radio off.

Turning either one off turns it back on after 10 minutes, unless you turn it back on first (also after an HA restart). Every change briefly drops the internet. The router is read only at startup and after a change.
