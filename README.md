# Wyse 3040 P25 + YSF hotspot

Turns a Dell Wyse 3040 thin client with an MMDVM HAT/modem into a P25 and
System Fusion (YSF) hotspot running Debian 13, MMDVM-Host, P25Gateway and YSFGateway.

Features:

- Web dashboard on port 8080: live status, call history, and a Pi-Star-style
  **link manager** with searchable P25 talkgroup and YSF room lists.
- Password-protected settings page (callsign, ID, frequency, NAC, modes, modem levels).
- Optional SSD1306 OLED status display.
- Daily refresh of the Pi-Star P25 and YSF host lists.
- Services run as unprivileged users; a small root helper applies settings.

## Layout

| Path | What it is |
|---|---|
| `payload/` | Everything installed on the hotspot: scripts, systemd units, templates |
| `payload/install.sh` | Run by the Debian installer (`preseed.cfg` late command) |
| `payload/upgrade-hotspot.sh` | Upgrades an existing hotspot in place |
| `payload/debs.sha256` | Debian packages the installer expects in `payload/debs/` (not in the repo) |
| `test_config.py` | Offline tests: `python test_config.py payload <font.ttf> <scratch dir>` |

## Defaults

The defaults are placeholders: callsign `N0CALL`, ID `1234567`, and reflector
addresses from the documentation ranges (192.0.2.x, 198.51.100.x, 203.0.113.x).
Set your own on the settings page or with `p25-hotspot-setup`; the host lists
replace the seed reflector addresses once they download.

Set the dashboard password on the hotspot with `sudo p25-hotspot-webpass`.
