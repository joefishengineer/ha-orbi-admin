# Orbi Admin

Home Assistant custom integration that manages NETGEAR Orbi address reservations (static IPs) through the router's own admin pages. Built for an RBR750.

## Actions
- `orbi_admin.list_reservations` – returns the reservation table.
- `orbi_admin.list_unreserved_devices` – devices on the main network with no reservation.
- `orbi_admin.add_reservations` – add a batch: `devices: [{mac, ip, name}]`. Skips devices already reserved, refuses addresses already taken or outside the main network, then re-reads the table to confirm each one.

## Notes
- The Orbi allows one admin sign-in at a time and times out idle sessions. If the router says it is busy, close the Orbi admin page in your browser.
- Applying a reservation can drop the household internet briefly. Batch changes and run them at a quiet time.
- Guest-network devices (192.168.2.x) cannot use the reservation table.
