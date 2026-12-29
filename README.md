# Wyse 3040 P25 + YSF hotspot

Turns a Dell Wyse 3040 thin client and a USB MMDVM modem (an MMDVM_HS hat on a
USB adapter, or similar) into a P25 and System Fusion (YSF) hotspot running
Debian 13, MMDVM-Host, P25Gateway and YSFGateway.

- Web dashboard on port 8080: live status, call history, and a Pi-Star-style
  **link manager** with searchable P25 talkgroup and YSF room lists.
- Password-protected settings page: callsign, ID, frequency, NAC, modes,
  startup talkgroup and room, modem levels.
- Optional SSD1306 OLED status display (needs OLED-capable modem firmware).
- Daily download of the Pi-Star P25 and YSF reflector lists. While you are linked to a
  reflector whose owner registered a public dashboard page, the dashboard links to it.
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
- **Parrot:** on by default, a local echo test that needs no internet. Key up on
  P25 talkgroup 10, or link YSF to room ZZ Parrot (00001) from the link manager or
  Wires-X, and the hotspot plays your transmission back. The Parrot checkbox on the
  settings page turns it off.

Pick a frequency allowed for hotspots in your local band plan.

## Connected nodes

If your reflector offers a node list, put its web address in **Connected nodes feed**
on the settings page and the dashboard shows who is linked, refreshed every 15
seconds. Leave it blank to hide the panel. MMDVM reflectors do not publish such a
list themselves; the feed is a small JSON document for the reflector's own web
server to produce:

```json
{"updated": 1798560000, "reflectors": [
  {"mode": "P25", "name": "My Reflector", "running": true,
   "nodes": [{"callsign": "N0CALL", "where": "you"}]}]}
```

`updated` is Unix time. `where` is `you` (the node at the requester's own address),
`local`, `internet` or blank. The dashboard is open to the whole LAN, so leave
IP addresses out of the feed.

## Updates

You don't need a new ISO to update. On the settings page, **Software updates**
shows the installed version. **Check for updates** asks GitHub for the newest
release, and **Install updates** downloads and installs it. If SkywarnDV is
installed, it is updated the same way from its own releases. Over SSH, as root:

```
p25-hotspot-update            # what is installed and what is available
p25-hotspot-update install
```

Only tagged releases (`vX.Y.Z` on the Releases page) are offered, never
unreleased changes on `main`. An update keeps your settings and backs up the files it
replaces to `/var/backups/p25-hotspot-update/`. If the installer fails, the
backup is put back. The radio configuration is rebuilt from your saved
settings, and the RF services restart only if that changed it. The log is
`/var/log/p25-hotspot-update.log`.

A hotspot installed before updates existed shows its version as unknown and
is offered the newest release.

To publish an update, tag the commit and create a GitHub release for the tag
(for example `v0.3.0`). Hotspots see it at their next check.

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

## YSF RF link with a DM-32UV (optional, experimental)

`ysf-link/setup-ysf-link.sh` is separate from the hotspot and is not in the image.
It turns a Debian 13 machine, such as one already running a YSF reflector, into an RF
link: MMDVM-Host drives a Baofeng DM-32UV over its programming cable, and YSFGateway
connects it to the reflector. The radio needs firmware with a YSF hotspot mode, such as
[BourneAgainRadioFoundry](https://github.com/zyphost/BourneAgainRadioFoundry).
Don't run it on a hotspot built from this repository; it refuses to.

As root, with the frequencies in Hz:

```
bash setup-ysf-link.sh --name "US-My Room" --id 12345 CALLSIGN RX_HZ TX_HZ
systemctl start mmdvmhost      # starts the link; it can now transmit
systemctl stop mmdvmhost       # stops it
```

RX is what the radio listens to (a repeater's output) and TX is what it sends on (the
repeater's input). Use the same frequency for both to test on simplex first, at the
radio's lowest power. The reflector is expected at 127.0.0.1:42000; `--reflector` and
`--port` change that. Nothing starts at boot until you run `systemctl enable mmdvmhost`.
Automatic CW ID is off, so arrange identification, and get the repeater owner's
permission before linking.

If the reflector is unreachable for more than two minutes, or someone sends a Wires-X
disconnect, the link stays down until you run `systemctl restart ysfgateway`. The pinned
YSFGateway never reads its own `Reconnect` setting.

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
- adds the payload and a default boot entry for BIOS and UEFI;
- records the release (from an exact `vX.Y.Z` tag with no local changes to `payload/`)
  so the installed hotspot knows its version.

Downloads are cached in `build/work/`. Use `--iso <file>` to start from a
netinst image you already have.

## Layout

| Path | What it is |
|---|---|
| `payload/` | Everything installed on the hotspot: scripts, systemd units, templates |
| `payload/preseed.cfg`, `payload/install.sh` | Run by the Debian installer |
| `payload/upgrade-hotspot.sh` | Upgrades an installed hotspot in place; the updater runs it from a downloaded release (or copy `payload/` over and run it as root) |
| `payload/Doto-subset.woff`, `payload/Doto-OFL.txt` | Dot-matrix font for the dashboard display ([Doto](https://github.com/oliverlalan/Doto), SIL Open Font License 1.1), cut down to basic Latin |
| `payload/hotspotupdate.py`, `payload/p25-hotspot-update` | Software updates from GitHub releases (settings page and shell) |
| `payload/README-OLED.txt` | On-device notes: OLED, YSF, link manager, logs |
| `ysf-link/setup-ysf-link.sh` | Standalone DM-32UV YSF RF link; not part of the hotspot image |
| `build/build-iso.py` | Builds the installer ISO |
| `test_config.py` | Offline tests: `python test_config.py payload <font.ttf> <scratch dir>` |

The `.deb` packages are not kept in the repository; the build script fetches them.
