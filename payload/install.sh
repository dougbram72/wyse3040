#!/bin/sh
set -eu

media=/cdrom/hotspot
target=/target
stage=/tmp/p25-hotspot-debs
config=/etc/p25-hotspot

mkdir -p "$target$stage" "$target$config" "$target/usr/local/sbin" \
    "$target/usr/local/lib/p25-oled" "$target/usr/local/lib/p25-hotspot-dashboard" \
    "$target/usr/local/lib/p25-hotspot" "$target/etc/sysusers.d" "$target/etc/tmpfiles.d" \
    "$target/usr/share/doc/p25-hotspot" \
    "$target/etc/mosquitto/conf.d" \
    "$target/etc/systemd/system/mmdvmhost.service.d" \
    "$target/etc/systemd/system/p25gateway.service.d" \
    "$target/etc/systemd/system/ysfgateway.service.d"

# Keep the package defaults from opening a modem during installation.
for service in displaydriver mmdvminfo p25parrot dgidgateway; do
    ln -sfn /dev/null "$target/etc/systemd/system/$service.service"
done
cp "$media/mmdvmhost-override.conf" "$target/etc/systemd/system/mmdvmhost.service.d/10-hotspot.conf"
cp "$media/p25gateway-override.conf" "$target/etc/systemd/system/p25gateway.service.d/10-hotspot.conf"
cp "$media/ysfgateway-override.conf" "$target/etc/systemd/system/ysfgateway.service.d/10-hotspot.conf"
cp "$media/mosquitto.conf" "$target/etc/mosquitto/conf.d/p25-hotspot.conf"
cp "$media/Hotspot.ini.in" "$media/Gateway.ini.in" "$media/YSFGateway.ini.in" \
    "$media/P25Hosts.json" "$media/YSFHosts.json" "$target$config/"
cp "$media/hotspotconf.py" "$media/hotspotupdate.py" "$target/usr/local/lib/p25-hotspot/"
[ -f "$media/VERSION" ] && cp "$media/VERSION" "$target/usr/local/lib/p25-hotspot/VERSION"
for tool in p25-hotspot-setup p25-hotspot-apply p25-hotspot-webpass p25-hotspot-hosts-update p25-hotspot-update; do
    cp "$media/$tool" "$target/usr/local/sbin/$tool"
    chmod 0755 "$target/usr/local/sbin/$tool"
done
cp "$media/p25-hotspot-apply.path" "$media/p25-hotspot-apply.service" \
    "$media/p25-hotspot-hosts-update.service" "$media/p25-hotspot-hosts-update.timer" \
    "$media/p25-hotspot-p25parrot.service" "$media/p25-hotspot-ysfparrot.service" "$target/etc/systemd/system/"
cp "$media/p25-hotspot.sysusers" "$target/etc/sysusers.d/p25-hotspot.conf"
cp "$media/p25-hotspot.tmpfiles" "$target/etc/tmpfiles.d/p25-hotspot.conf"
cp "$media/p25-oled.py" "$target/usr/local/lib/p25-oled/p25-oled.py"
cp "$media/p25-oled.service" "$target/etc/systemd/system/p25-oled.service"
cp "$media/p25-hotspot-dashboard.py" "$target/usr/local/lib/p25-hotspot-dashboard/dashboard.py"
cp "$media/Doto-subset.woff" "$media/Doto-OFL.txt" "$target/usr/local/lib/p25-hotspot-dashboard/"
cp "$media/p25-hotspot-dashboard.service" "$target/etc/systemd/system/p25-hotspot-dashboard.service"
cp "$media/README-OLED.txt" "$target/usr/share/doc/p25-hotspot/README-OLED.txt"
chmod 0755 "$target/usr/local/lib/p25-oled/p25-oled.py"
chmod 0755 "$target/usr/local/lib/p25-hotspot-dashboard/dashboard.py"
cp "$media"/debs/*.deb "$target$stage/"
set --
for package in "$target$stage"/*.deb; do
    set -- "$@" "${package#"$target"}"
done
in-target env DEBIAN_FRONTEND=noninteractive apt-get -y --no-install-recommends install "$@"
in-target systemctl --root=/ disable mmdvmhost.service p25gateway.service ysfgateway.service p25-oled.service
in-target systemd-sysusers /etc/sysusers.d/p25-hotspot.conf
in-target systemctl --root=/ enable p25-hotspot-dashboard.service p25-hotspot-apply.path p25-hotspot-hosts-update.timer
rm -f "$target$stage"/*.deb
rmdir "$target$stage"
