# Wyse 3040 P25 + YSF hotspot

Turns a Dell Wyse 3040 thin client and a USB MMDVM modem (an MMDVM_HS hat on a
USB adapter, or similar) into a P25 and System Fusion (YSF) hotspot running
Debian 13, MMDVM-Host, P25Gateway and YSFGateway.

- Web dashboard on port 8080: live status, call history, and a Pi-Star-style
  **link manager** with searchable P25 talkgroup and YSF room lists.
- Password-protected settings page: callsign, ID, frequency, NAC, modes,
  startup talkgroup and room, modem levels.
- Optional SSD1306 OLED status display (needs OLED-capable modem firmware).
- Daily download of the Pi-Star P25 and YSF reflector lists.
- Services run as unprivileged users; a small root helper applies settings.
- Optional NWS weather alerts on the air with SkywarnDV, installed separately
  (see *Weather alerts* below).

## Install

1. Build the installer ISO (below), write it to a USB stick (Rufus in DD mode,
   balenaEtcher or `dd`) and boot the Wyse from it.
2. Choose **Install Debian + Wyse 3040 P25/YSF Hotspot**. The Debian installer
   asks the usual questions (network, root password, user, disk), then adds the
   hotspot software.
3. After the first boot, log in as root and run:

   ```
   p25-hotspot-webpass     # password for the dashboard's settings page
   p25-hotspot-setup       # callsign, ID, modem, frequency, modes
   ```

   or set everything on the settings page at `http://<wyse-address>:8080/config`.

Nothing transmits until you enable the hotspot in setup or on the settings page.

## Defaults

Nobody's station details are built in. The defaults are placeholders that you
replace in setup: callsign `N0CALL`, ID `1234567`, 438.800 MHz simplex, NAC 293.

- **P25:** startup talkgroup 10100 (World Wide). Leave the reflector address blank
  to use the downloaded list; enter one only for a private or unlisted reflector.
- **YSF:** off by default, with no startup room (stays unlinked until you pick one
  in the link manager or with Wires-X). US-JSS-Parrot (27772) and US-PA Parrot
  (22022) are good first tests.

Pick a frequency allowed for hotspots in your local band plan.

## Weather alerts (optional, US only)

[SkywarnDV](https://github.com/dougbram72/SkywarnDV) is a port of
[SkywarnPlus](https://github.com/Mason10198/SkywarnPlus). It speaks National
Weather Service alerts for your counties on the hotspot's own RF, in P25 and YSF,
and is never sent to reflectors. It is not part of the image. To add it, set up
the hotspot first, then as root:

```
cd /root
wget -qO- https://github.com/dougbram72/SkywarnDV/archive/refs/heads/main.tar.gz | tar xz
sh SkywarnDV-main/install.sh
```

The installer builds an IMBE encoder and downloads the Piper text-to-speech voice
(about 85 MB). It briefly restarts the RF services and the dashboard. Afterwards
the dashboard shows the active alerts, and the settings page has a **Weather
alerts** section (counties, alert types, voice, Pushover, and a test button).
Nothing is announced until you enter your counties there. The hotspot's own
settings are unchanged. `sh SkywarnDV-main/uninstall.sh` removes it again.

## Build the ISO

Needs Python 3.10+ and xorriso, on Linux or in Docker:

```
sudo apt install python3 xorriso
python3 build/build-iso.py                 # writes build/Wyse3040-Hotspot-amd64.iso
```

On Windows, from the repository folder:

```
docker run --rm -v "%cd%:/w" -w /w debian:trixie sh -c "apt-get update && apt-get install -y python3 xorriso && python3 build/build-iso.py"
```

The script:
- downloads the current Debian 13 amd64 netinst image and checks it against Debian's SHA256SUMS;
- resolves MMDVM-Host, P25Clients, YSFClients, Mosquitto and the Python
  libraries, with their dependencies, from Debian and from
  [MW0MWZ/MMDVM_DEB](https://github.com/MW0MWZ/MMDVM_DEB) (pinned to a tested commit);
- checks each package against its index;
- adds the payload and a default boot entry for BIOS and UEFI.

Downloads are cached in `build/work/`. Use `--iso <file>` to start from a
netinst image you already have.

## Layout

| Path | What it is |
|---|---|
| `payload/` | Everything installed on the hotspot: scripts, systemd units, templates |
| `payload/preseed.cfg`, `payload/install.sh` | Run by the Debian installer |
| `payload/upgrade-hotspot.sh` | Upgrades an installed hotspot in place: copy `payload/` over and run it as root |
| `payload/README-OLED.txt` | On-device notes: OLED, YSF, link manager, logs |
| `build/build-iso.py` | Builds the installer ISO |
| `test_config.py` | Offline tests: `python test_config.py payload <font.ttf> <scratch dir>` |

The `.deb` packages are not kept in the repository; the build script fetches them.
