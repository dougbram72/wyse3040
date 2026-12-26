#!/bin/bash
# Links a DM-32UV (YSF hotspot firmware) to a YSF reflector, normally one on this machine.
# Installs MMDVM-Host and YSFGateway beside the reflector. It does not change
# the reflector, and it does NOT start the radio link: nothing transmits until
# you start mmdvmhost.service yourself.
#
# Not for a machine set up as the P25/YSF hotspot from this repository: both use
# the service names mmdvmhost and ysfgateway, so the script refuses to run there.
#
# Usage: ./setup-ysf-link.sh [OPTIONS] CALLSIGN RX_HZ TX_HZ [SERIAL_PORT]
#   RX_HZ  what the radio listens to  (repeater OUTPUT; same as TX for a simplex test)
#   TX_HZ  what the radio transmits on (repeater INPUT)
# Options:
#   --name NAME        reflector name, CC-Name, 16 characters at most (default "US-Local YSF")
#   --id ID            reflector's 5-digit ID (default 00100)
#   --reflector ADDR   its IPv4 address or host name (default 127.0.0.1)
#   --port PORT        its UDP port (default 42000)
# Run it again to change anything. Give every option again: they are not remembered.
set -euo pipefail

HOST_COMMIT=c0fde1d4252dfd75b849b92e86dd7d6a7e265b13
YSF_COMMIT=2aaaa24188781aa687d10332ba63bcdd918c06e2
SRC=/usr/local/src/ysflink
ETC=/etc/ysflink
VAR=/var/lib/ysflink

die() { echo "ERROR: $*" >&2; exit 1; }

[ "$(id -u)" = 0 ] || die "run this as root"
usage="usage: $0 [--name NAME] [--id ID] [--reflector ADDR] [--port PORT] CALLSIGN RX_HZ TX_HZ [SERIAL_PORT]"
NAME="US-Local YSF"; REF_ID=00100; REF_ADDR=127.0.0.1; REF_PORT=42000
while [[ ${1:-} == --* ]]; do
  [ $# -ge 2 ] || die "$usage"
  case $1 in
    --name) NAME=$2 ;;
    --id) REF_ID=$2 ;;
    --reflector) REF_ADDR=$2 ;;
    --port) REF_PORT=$2 ;;
    *) die "$usage" ;;
  esac
  shift 2
done
[ $# -ge 3 ] && [ $# -le 4 ] || die "$usage"
CALL=${1^^}; RX=$2; TX=$3; PORT=${4:-/dev/ttyUSB0}

[[ $CALL =~ ^[A-Z0-9]{3,7}$ ]] || die "callsign '$CALL' doesn't look right"
[ "$CALL" != N0CALL ] || die "use your own callsign"
# YSFGateway builds the name as COUNTRY-NAME and compares 16 characters of it
[[ $NAME =~ ^[A-Z]{2}-[A-Za-z0-9][A-Za-z0-9\ _-]*$ && ${#NAME} -le 16 ]] ||
  die "reflector name '$NAME' must look like 'US-My Room', 16 characters at most"
[[ $REF_ID =~ ^[0-9]{5}$ ]] || die "reflector ID '$REF_ID' must be 5 digits"
[[ $REF_ADDR =~ ^[A-Za-z0-9.-]+$ ]] || die "reflector address '$REF_ADDR' doesn't look right"
[[ $REF_PORT =~ ^[1-9][0-9]{0,4}$ && $REF_PORT -le 65535 ]] || die "reflector port '$REF_PORT' doesn't look right"
[[ $PORT =~ ^/dev/[A-Za-z0-9/_.:-]+$ ]] || die "serial port '$PORT' doesn't look right"
for f in "$RX" "$TX"; do
  [[ $f =~ ^[0-9]{9}$ ]] || die "'$f' must be 9 digits in Hz, for example 444500000"
  if ! { [ "$f" -ge 144000000 ] && [ "$f" -le 148000000 ]; } &&
     ! { [ "$f" -ge 420000000 ] && [ "$f" -le 450000000 ]; }; then
    die "$f Hz is outside the US 2 m and 70 cm amateur bands"
  fi
done

# Never take over somebody else's mmdvmhost or ysfgateway service
[ ! -e /etc/p25-hotspot ] || die "this machine is a P25/YSF hotspot; run the link on another one"
for unit in mmdvmhost.service ysfgateway.service; do
  if systemctl cat "$unit" >/dev/null 2>&1 && ! grep -qs /etc/ysflink/ "/etc/systemd/system/$unit"; then
    die "$unit already exists and isn't from this script"
  fi
done

echo "== Packages"
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q git build-essential libmosquitto-dev mosquitto nlohmann-json3-dev

fetch() { # url dir commit
  [ -d "$2/.git" ] || git clone -q "$1" "$2"
  git -C "$2" cat-file -e "$3^{commit}" 2>/dev/null || git -C "$2" fetch -q origin
  git -C "$2" checkout -q "$3"
}
echo "== Source and build (this takes a while on a Wyse)"
mkdir -p "$SRC"
fetch https://github.com/g4klx/MMDVMHost.git "$SRC/MMDVMHost" "$HOST_COMMIT"
fetch https://github.com/g4klx/YSFClients.git "$SRC/YSFClients" "$YSF_COMMIT"
make -s -C "$SRC/MMDVMHost" -j2
make -s -C "$SRC/YSFClients/YSFGateway" -j2

echo "== Install"
systemctl stop mmdvmhost.service ysfgateway.service 2>/dev/null || true
install -m 755 "$SRC/MMDVMHost/MMDVM-Host" /usr/local/bin/MMDVM-Host
install -m 755 "$SRC/YSFClients/YSFGateway/YSFGateway" /usr/local/bin/YSFGateway
id ysflink >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin ysflink
usermod -aG dialout ysflink
mkdir -p "$ETC"

cat > "$ETC/MMDVM-Host.ini" <<INI
[General]
Callsign=$CALL
Id=0
Timeout=170
Duplex=0
RFModeHang=5
NetModeHang=3
Daemon=0

[Log]
MQTTLevel=0
DisplayLevel=2

[MQTT]
Host=127.0.0.1
Port=1883
Auth=0
Keepalive=60
Name=ysflink-host

[CW Id]
Enable=0

[Modem]
Protocol=uart
UARTPort=$PORT
UARTSpeed=115200
RXFrequency=$RX
TXFrequency=$TX
RXOffset=0
TXOffset=0
RFLevel=100
Trace=0
Debug=0

[D-Star]
Enable=0

[DMR]
Enable=0

[System Fusion]
Enable=1
LowDeviation=0
SelfOnly=0
TXHang=0
RemoteGateway=1

[P25]
Enable=0

[NXDN]
Enable=0

[POCSAG]
Enable=0

[FM]
Enable=0

[DMR Network]
Enable=0

[System Fusion Network]
Enable=1
LocalAddress=127.0.0.1
LocalPort=3200
GatewayAddress=127.0.0.1
GatewayPort=4200
Debug=0
INI

cat > "$ETC/YSFGateway.ini" <<INI
[General]
Callsign=$CALL
Suffix=ND
Id=0
RptAddress=127.0.0.1
RptPort=3200
LocalAddress=127.0.0.1
LocalPort=4200
WiresXCommandPassthrough=0
Debug=0
Daemon=0

[Info]
RXFrequency=$RX
TXFrequency=$TX
Power=1
Latitude=0.0
Longitude=0.0
Height=0
Name=RF link
Description=Repeater link

[Log]
DisplayLevel=2
MQTTLevel=0

[APRS]
Enable=0

[MQTT]
Address=127.0.0.1
Port=1883
Keepalive=60
Auth=0
Name=ysflink-gateway

[Network]
Startup=$NAME
InactivityTimeout=10
Revert=1
Debug=0

[YSF Network]
Enable=1
Port=42100
Hosts=$VAR/YSFHosts.json
ReloadTime=0

[FCS Network]
Enable=0

[GPSD]
Enable=0

[Remote Commands]
Enable=0
INI

# Only this one reflector is listed, so nobody on the repeater can move the link elsewhere
# (YSFGateway opens this file read-write, so its own user must own it)
install -d -o ysflink -g ysflink -m 755 "$VAR"
cat > "$VAR/YSFHosts.json" <<JSON
{"reflectors": [
  {"designator": "$REF_ID", "country": "${NAME%%-*}", "name": "${NAME#*-}", "use_xx_prefix": false,
   "user_count": "000", "description": "${NAME#*-}", "port": $REF_PORT,
   "ipv4": "$REF_ADDR", "ipv6": null}
]}
JSON
chown ysflink:ysflink "$VAR/YSFHosts.json"

cat > /etc/systemd/system/ysfgateway.service <<'UNIT'
[Unit]
Description=YSF gateway for the RF link
After=network.target mosquitto.service ysfreflector.service
Wants=mosquitto.service

[Service]
User=ysflink
ExecStart=/usr/local/bin/YSFGateway /etc/ysflink/YSFGateway.ini
WorkingDirectory=/etc/ysflink
StateDirectory=ysflink
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
Restart=always
RestartSec=5s

[Install]
WantedBy=multi-user.target
UNIT

cat > /etc/systemd/system/mmdvmhost.service <<'UNIT'
[Unit]
Description=DM-32UV RF link (MMDVM-Host) - TRANSMITS
After=network.target mosquitto.service ysfgateway.service
Wants=mosquitto.service ysfgateway.service

[Service]
User=ysflink
SupplementaryGroups=dialout
ExecStart=/usr/local/bin/MMDVM-Host /etc/ysflink/MMDVM-Host.ini
WorkingDirectory=/etc/ysflink
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
Restart=always
RestartSec=10s

[Install]
WantedBy=multi-user.target
UNIT

systemctl daemon-reload
systemctl enable --now mosquitto.service

echo
echo "Installed. Callsign $CALL, RX $RX Hz, TX $TX Hz, port $PORT."
echo "Reflector $NAME ($REF_ID) at $REF_ADDR:$REF_PORT."
[ -e "$PORT" ] || echo "NOTE: $PORT isn't there now. Turn the radio on, then plug in the cable."
echo "Nothing is transmitting. To start the link:  systemctl start mmdvmhost"
echo "To stop it:                                  systemctl stop mmdvmhost"
