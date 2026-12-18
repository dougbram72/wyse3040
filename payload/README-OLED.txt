WYSE 3040 P25/YSF HOTSPOT - OLED OPTION

After installation, log in as root and run p25-hotspot-setup.
Select the USB serial modem and enter your radio settings. Choose y at the OLED
prompt if the attached modem supports the OL1 firmware bridge. Select enable to
start the selected modes and the OLED service (if selected).

The local read-only web dashboard starts automatically on every installed Wyse.
Open http://<Wyse-IP-address>:8080/ from your LAN. It displays hotspot status,
recent P25 calls, live BER and packet-loss results, OLED acknowledgements and
CPU, temperature, memory, disk and uptime statistics. Call history begins when
the dashboard runs and is retained across its restarts.

SETTINGS PAGE

http://<Wyse-IP-address>:8080/config edits the same settings as
p25-hotspot-setup, plus the startup talkgroup and its name, the reflector
address and port, and the list of allowed P25 unit IDs. It is off until you set
a password as root:
   p25-hotspot-webpass             (set or change the password)
   p25-hotspot-webpass --disable   (turn the settings page off)
The password is sent unencrypted over plain HTTP, like Pi-Star's, so use the
settings page only on your own LAN.

The dashboard itself runs unprivileged. Apply settings hands the request to
the root helper p25-hotspot-apply (started by p25-hotspot-apply.path). The
helper checks every value again, then writes MMDVM-Host.ini, P25Gateway.ini,
YSFGateway.ini, P25Hosts.json and local-radio-ids.csv and restarts the services. Saved
settings are kept in /etc/p25-hotspot/settings.json.
Helper log: journalctl -u p25-hotspot-apply

Allowed unit IDs: MMDVM-Host drops RF voice from unit IDs missing from
/etc/p25-hotspot/local-radio-ids.csv. Add every radio that will key up
through this hotspot, one "ID,CALLSIGN,Name" per line.

YSF (SYSTEM FUSION) MODE

Turn on YSF mode on the settings page, or answer y at the YSF prompt in
p25-hotspot-setup. P25 and YSF can run together on the same frequency:
MMDVM-Host listens for both and stays in the mode it last heard for about 10
seconds (RFModeHang) or 3 seconds after network audio (NetModeHang). Either
mode can also be turned off.

YSFGateway (from the ysfclients package) links to the startup room at start;
with no startup room it stays unlinked until you pick one. Set your Fusion radio to DN or VW mode with
DG-ID 00. Its Wires-X button lists rooms and links to another one; "Return to
startup room after" brings the gateway back to the startup room once it has
been idle that many minutes (0 keeps the chosen room). YSF identifies stations
by callsign, so the allowed unit ID list does not apply to it.

YSF logs:      journalctl -fu ysfgateway

LINK MANAGER

When you are signed in to the settings page, the dashboard
(http://<Wyse-IP-address>:8080/) shows a link manager like Pi-Star's. Each
mode that is turned on has a search box listing every known reflector:
type part of a name or number, pick one and press Link.

The change is sent to the running gateway (MQTT topic p25-gateway/command or
ysf-gateway/command, enabled by [Remote Commands] in the gateway ini) and
nothing restarts. It is not saved: restarting the gateways or applying
settings returns to the startup talkgroup and room. To change those for good,
use the settings page.

P25: the startup talkgroup is static and stays linked. A talkgroup linked from
the link manager (or keyed from the radio) is added on top and dropped after
2 minutes without traffic. "Back to TG ..." drops it at once.
YSF: Link moves the gateway to that room; Unlink leaves it unlinked.

REFLECTOR LISTS

p25-hotspot-hosts-update.timer refreshes both lists daily from Pi-Star into
/var/lib/p25-hotspot-hosts/:
  YSFHosts.json   YSF rooms (also always includes /etc/p25-hotspot/YSFHosts.json)
  P25Hosts.txt    P25 reflectors, read by P25Gateway (reloaded hourly)
  P25Names.json   P25 names for the link manager
The startup talkgroup's own address in /etc/p25-hotspot/P25Hosts.json is
searched first, so a LAN reflector is used even when the public list has
another address for the same talkgroup.
Refresh now:   systemctl start p25-hotspot-hosts-update.service

 OLED idle display uses the configured callsign and TX frequency, the Wyse's
 current IPv4 address, the configured talkgroup and name, and the linked YSF
 room when YSF is on. Active calls display the mode, station, talkgroup or YSF
 room, and RX/TX state. The service tests for a compatible serial bridge
 before attempting OLED I2C writes. It never opens the modem serial port itself.

 The custom OLED firmware is separate from this operating system installer.
 It must already be installed on the MMDVM HAT. V2 was tested on the Geehy
 APM32F103 rev1.7 board; it was built against a verified original flash backup
 and is not a general-purpose image for every HAT. Do not write that image to
 a different modem without confirming compatibility. This installer makes no
 changes to the modem's firmware.

 For logs, run journalctl -fu mmdvmhost -u p25gateway -u ysfgateway -u p25-oled as root.
 To turn off the display while P25 remains enabled, run:
   systemctl disable --now p25-oled.service
 Run p25-hotspot-setup again to change display selection alongside radio settings.
