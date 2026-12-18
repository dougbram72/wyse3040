#!/bin/sh
# Bring an installed Wyse hotspot up to this payload: settings page, P25 and
# YSF modes, link manager. Copy this payload folder (with debs/) to the hotspot, then run
# as root from inside it:
#   sh upgrade-hotspot.sh
# RF services are not restarted. Existing settings are kept; YSF stays off
# until it is turned on from the settings page (or p25-hotspot-setup), which
# also regenerates the ini files.
set -eu
cd "$(dirname "$0")"
[ "$(id -u)" -eq 0 ] || { echo "Run as root (su -)."; exit 1; }

if ! dpkg-query -W -f='${Status}' ysfclients 2>/dev/null | grep -q 'ok installed'; then
    set -- debs/ysfclients_*_amd64.deb
    [ -f "$1" ] || { echo "debs/ysfclients_*_amd64.deb is missing."; exit 1; }
    dpkg -i "$1"
    # Fresh package: keep its stock units off until YSF is turned on in the settings.
    systemctl disable --now ysfgateway.service dgidgateway.service 2>/dev/null || true
fi

config=/etc/p25-hotspot
stamp=$(date +%s)
for file in Hotspot.ini.in Gateway.ini.in YSFGateway.ini.in; do
    [ -f "$config/$file" ] && cp -a "$config/$file" "$config/$file.bak-$stamp"
    install -m 0644 "$file" "$config/$file"
done
[ -f "$config/YSFHosts.json" ] || install -m 0644 YSFHosts.json "$config/YSFHosts.json"
# P25Gateway now reads the startup talkgroup from P25Hosts.json; build it from
# the saved settings (or the payload default) without waiting for an Apply.
python3 - "$config" <<'PY'
import json, sys
from pathlib import Path
sys.path.insert(0, '.')
import hotspotconf
v = hotspotconf.load()
path = Path(sys.argv[1]) / 'P25Hosts.json'
path.write_text(json.dumps({'reflectors': [{'designator': int(v['tg']), 'name': v['tg_name'],
    'port': int(v['reflector_port']), 'ipv4': v['reflector_host'], 'ipv6': None}]}, indent=1) + '\n')
PY
# Retire the YSF-only list updater from the first YSF build.
systemctl disable --now p25-ysf-hosts-update.timer 2>/dev/null || true
rm -f /etc/systemd/system/p25-ysf-hosts-update.service /etc/systemd/system/p25-ysf-hosts-update.timer \
    /usr/local/sbin/p25-ysf-hosts-update
install -D -m 0644 hotspotconf.py /usr/local/lib/p25-hotspot/hotspotconf.py
for tool in p25-hotspot-setup p25-hotspot-apply p25-hotspot-webpass p25-hotspot-hosts-update; do
    install -m 0755 "$tool" "/usr/local/sbin/$tool"
done
install -m 0755 p25-hotspot-dashboard.py /usr/local/lib/p25-hotspot-dashboard/dashboard.py
install -m 0755 p25-oled.py /usr/local/lib/p25-oled/p25-oled.py
install -m 0644 p25-hotspot-dashboard.service p25-hotspot-apply.path p25-hotspot-apply.service \
    p25-hotspot-hosts-update.service p25-hotspot-hosts-update.timer /etc/systemd/system/
install -D -m 0644 mmdvmhost-override.conf /etc/systemd/system/mmdvmhost.service.d/10-hotspot.conf
install -D -m 0644 p25gateway-override.conf /etc/systemd/system/p25gateway.service.d/10-hotspot.conf
install -D -m 0644 ysfgateway-override.conf /etc/systemd/system/ysfgateway.service.d/10-hotspot.conf
install -D -m 0644 p25-hotspot.sysusers /etc/sysusers.d/p25-hotspot.conf
install -D -m 0644 p25-hotspot.tmpfiles /etc/tmpfiles.d/p25-hotspot.conf
systemd-sysusers /etc/sysusers.d/p25-hotspot.conf
systemd-tmpfiles --create /etc/tmpfiles.d/p25-hotspot.conf
systemctl daemon-reload
systemctl enable --now p25-hotspot-apply.path p25-hotspot-hosts-update.timer
systemctl start p25-hotspot-hosts-update.service || echo "Host list download failed; the timer retries daily."
if id p25ysf >/dev/null 2>&1 && ! pgrep -u p25ysf >/dev/null; then
    rm -rf /var/lib/p25-hotspot-ysf
    userdel p25ysf
fi
systemctl restart p25-hotspot-dashboard.service
echo "Hotspot software updated. Settings: http://$(hostname -I | cut -d' ' -f1):8080/config"
[ -f "$config/web-password" ] || echo "Set the settings page password with: p25-hotspot-webpass"
