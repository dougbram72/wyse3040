#!/usr/bin/env python3
"""Local dashboard and settings page for the Wyse P25/YSF hotspot.

Status pages are open on the LAN. /config needs the password set with
p25-hotspot-webpass. This process never writes hotspot files itself: it drops
a request for the root helper p25-hotspot-apply, which re-validates it.
"""
import argparse
import base64
import hashlib
import hmac
import configparser
import datetime as dt
import html
import json
import logging
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import paho.mqtt.client as mqtt

sys.path[:0] = ['/usr/local/lib/p25-hotspot', str(Path(__file__).resolve().parent)]
import hotspotconf  # noqa: E402
import hotspotupdate  # noqa: E402

CONFIG = hotspotconf.CONFIG / 'MMDVM-Host.ini'
PASSWORD_FILE = Path(os.environ.get('P25_HOTSPOT_WEBPASS', hotspotconf.CONFIG / 'web-password'))
REQUESTS = Path(os.environ.get('P25_HOTSPOT_REQUESTS', '/run/p25-hotspot-config'))
STATUS = Path(os.environ.get('P25_HOTSPOT_STATUS', '/run/p25-hotspot-status'))
SESSION_SECONDS = 8 * 3600
MAX_FORM = 64 * 1024
SERVICES = ('mmdvmhost', 'p25gateway', 'ysfgateway', 'mosquitto', 'p25-oled')
YSF_TOPIC = 'ysf-gateway/json'
P25_TOPIC = 'p25-gateway/json'
# Remote commands for the link manager (YSFGateway/P25Gateway [Remote Commands]).
COMMAND_TOPICS = {'p25': 'p25-gateway/command', 'ysf': 'ysf-gateway/command'}
HOSTS_DIR = Path(os.environ.get('P25_HOTSPOT_HOSTS', '/var/lib/p25-hotspot-hosts'))
YSF_HOSTS = (HOSTS_DIR / 'YSFHosts.json', hotspotconf.CONFIG / 'YSFHosts.json')
P25_NAMES = HOSTS_DIR / 'P25Names.json'
HISTORY = 50
SYSTEM_CGROUP = Path('/sys/fs/cgroup/system.slice')
# SkywarnDV (NWS weather alerts on the air) is an optional add-on. When it is
# installed, the dashboard shows its active alerts and the settings page its settings.
SKYWARNDV_LIB = Path(os.environ.get('SKYWARNDV_LIB', '/usr/local/lib/skywarndv'))
SKYWARNDV_RUN = Path(os.environ.get('SKYWARNDV_RUN', '/run/skywarndv'))
try:
    if not (SKYWARNDV_LIB / 'skywarndv' / 'settings.py').is_file():
        raise ImportError
    sys.path.append(str(SKYWARNDV_LIB))
    from skywarndv import settings as skywarn  # noqa: E402
except Exception:  # not installed, or a version without web settings
    skywarn = None


def local_ip(target=''):
    # Connecting a UDP socket picks the outgoing address without sending anything.
    # Only use the reflector when it is an IPv4 literal, to avoid a DNS lookup per refresh.
    try:
        socket.inet_aton(target)
    except OSError:
        target = '192.0.2.1'
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect((target, 41000))
            return sock.getsockname()[0]
    except OSError:
        return 'Unavailable'


def read_text(path):
    try:
        return Path(path).read_text(encoding='utf-8').strip()
    except OSError:
        return ''


def cpu_temperature():
    readings = []
    for device in Path('/sys/class/hwmon').glob('hwmon*'):
        if read_text(device / 'name') in ('coretemp', 'k10temp', 'cpu_thermal'):
            readings.extend(device.glob('temp*_input'))
    if not readings:
        for zone in Path('/sys/class/thermal').glob('thermal_zone*'):
            kind = read_text(zone / 'type').lower()
            if any(word in kind for word in ('cpu', 'pkg', 'soc', 'acpitz')):
                readings.append(zone / 'temp')
    values = []
    for path in readings:
        try:
            value = float(read_text(path)) / 1000
            if -20 < value < 130:
                values.append(value)
        except ValueError:
            continue
    return round(max(values), 1) if values else None


def weather_status():
    """SkywarnDV's alert status and what its mux is doing, or None without SkywarnDV."""
    try:
        status = json.loads((SKYWARNDV_RUN / 'status.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    try:
        status['mux'] = json.loads((SKYWARNDV_RUN / 'mux.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        status['mux'] = {}
    return status if isinstance(status, dict) else None


def service_statuses():
    # The dashboard runs under a transient, unprivileged service account.
    # Systemd may refuse its D-Bus queries even though the daemons are running.
    try:
        result = subprocess.run(['systemctl', 'is-active', *SERVICES], timeout=3,
                                capture_output=True, text=True, check=False)
        statuses = dict(zip(SERVICES, result.stdout.splitlines()))
    except (OSError, subprocess.TimeoutExpired):
        statuses = {}
    # For these long-running daemons the cgroup's populated flag is an
    # independent, read-only check of whether a process is present.
    for service in SERVICES:
        if statuses.get(service):
            continue
        group = SYSTEM_CGROUP / (service + '.service')
        events = read_text(group / 'cgroup.events').splitlines()
        if 'populated 1' in events:
            statuses[service] = 'active'
        elif 'populated 0' in events or (SYSTEM_CGROUP.is_dir() and not group.exists()):
            statuses[service] = 'inactive'
    return statuses


class Dashboard:
    def __init__(self, state_path):
        self.lock = threading.Lock()
        self.path = state_path
        self.connected = False
        self.active = None
        self.ack = None
        self.messages = 0
        self.previous_cpu = None
        self.ysf_room = None
        self.p25_tg = None
        self.client = None
        try:
            rows = json.loads(self.path.read_text())
            self.calls = rows[:HISTORY] if isinstance(rows, list) else []
        except (OSError, ValueError):
            self.calls = []

    def save(self):
        try:
            pending = self.path.with_suffix('.new')
            pending.write_text(json.dumps(self.calls), encoding='utf-8')
            pending.replace(self.path)
        except OSError as error:
            logging.warning('Cannot persist call history: %s', error)

    def event(self, topic, payload):
        with self.lock:
            if topic.endswith('/display-out'):
                if len(payload) == 5 and payload[:3] == b'OL1' and payload[4] == 0:
                    self.ack = time.time()
                    self.messages += 1
                return
            try:
                message = json.loads(payload)
                if topic == YSF_TOPIC:
                    self.ysf_link_event(message.get('link'))
                    return
                if topic == P25_TOPIC:
                    self.p25_link_event(message.get('link'))
                    return
                mode = 'YSF' if 'YSF' in message else 'P25'
                event = message.get(mode, {})
                action = event.get('action')
                if action in ('start', 'late_entry'):
                    self.active = {
                        'mode': mode,
                        'direction': 'RF' if event.get('source') == 'rf' else 'Network',
                        'started': event.get('timestamp') or dt.datetime.now(dt.timezone.utc).isoformat(),
                        'seen': time.time()}
                    if mode == 'YSF':
                        room = str(event.get('reflector') or '').strip() or self.ysf_room or ''
                        self.active.update({'station': str(event.get('src_callsign') or '?'),
                                            'id': f"DG-ID {event.get('dg-id', 0)}", 'tg': room, 'group': None})
                    else:
                        self.active.update({'station': str(event.get('src_info') or event.get('src_id') or '?'),
                                            'id': event.get('src_id'), 'tg': event.get('dst_id'),
                                            'group': event.get('group') == 'yes'})
                elif action in ('end', 'lost') and self.active and self.active.get('mode', 'P25') == mode:
                    row = {**self.active, 'duration': event.get('duration'), 'ber': event.get('ber'),
                           'loss': event.get('loss'), 'result': action}
                    self.calls.insert(0, row)
                    self.calls = self.calls[:HISTORY]
                    self.active = None
                    self.save()
            except (ValueError, TypeError, AttributeError):
                logging.debug('Ignoring invalid host event')

    def p25_link_event(self, link):
        """Track P25Gateway's current talkgroup from its retained link messages."""
        if not isinstance(link, dict):
            return
        if link.get('action') in ('linking', 'relinking') and isinstance(link.get('talkgroup'), int):
            self.p25_tg = link['talkgroup']
        elif link.get('action') in ('unlinked', 'failed'):
            self.p25_tg = None

    def command(self, mode, text):
        """Send a remote command to a gateway over MQTT. Returns an error message or ''."""
        with self.lock:
            client, connected = self.client, self.connected
        if client is None or not connected:
            return 'The MQTT broker is not connected, so the gateway could not be told.'
        if client.publish(COMMAND_TOPICS[mode], text, qos=0, retain=False).rc != mqtt.MQTT_ERR_SUCCESS:
            return 'The command could not be sent to the gateway.'
        return ''

    def ysf_link_event(self, link):
        """Track YSFGateway's linked room from its retained link messages."""
        if not isinstance(link, dict):
            return
        action = link.get('action')
        if action in ('linking', 'relinking'):
            self.ysf_room = str(link.get('reflector') or '').strip() or None
        elif action in ('unlinked', 'failed'):
            self.ysf_room = None

    def cpu_usage(self):
        try:
            fields = list(map(int, read_text('/proc/stat').splitlines()[0].split()[1:9]))
            idle, total = fields[3] + fields[4], sum(fields)
        except (ValueError, IndexError):
            return None
        with self.lock:
            previous = self.previous_cpu
            self.previous_cpu = (idle, total)
        if previous and total > previous[1]:
            return round(100 * (1 - (idle - previous[0]) / (total - previous[1])), 1)
        return None

    def snapshot(self):
        conf = configparser.ConfigParser(interpolation=None)
        conf.read(CONFIG)
        statuses = service_statuses()
        memory = {}
        for line in read_text('/proc/meminfo').splitlines():
            fields = line.split()
            if len(fields) >= 2 and fields[0] in ('MemTotal:', 'MemAvailable:'):
                memory[fields[0][:-1]] = int(fields[1]) * 1024
        total = memory.get('MemTotal', 0)
        used = total - memory.get('MemAvailable', total)
        disk = shutil.disk_usage('/')
        try:
            uptime = float(read_text('/proc/uptime').split()[0])
        except (ValueError, IndexError):
            uptime = 0
        with self.lock:
            active = self.active if self.active and time.time() - self.active['seen'] < 180 else None
            data = {'active': active, 'calls': list(self.calls), 'mqtt': self.connected,
                    'oled_ack': self.ack, 'oled_messages': self.messages, 'ysf_room': self.ysf_room,
                    'p25_tg': self.p25_tg}
        settings = hotspotconf.load()
        data.update({'services': statuses, 'ip': local_ip(settings['reflector_host']), 'hostname': socket.gethostname(),
                     'tg': settings['tg'],
                     'tg_name': settings.get('tg_name') or p25_names(settings).get(int(settings['tg']), ''),
                     'p25': bool(settings.get('p25_enabled', True)), 'ysf': bool(settings.get('ysf_enabled')),
                     'p25_tg_name': p25_names(settings).get(data['p25_tg'], '') if data['p25_tg'] else '',
                     'ysf_startup': settings.get('ysf_startup', ''),
                     'reflector': (f"{settings['reflector_host']}:{settings['reflector_port']}"
                                   if settings.get('reflector_host') else 'from reflector list'),
                     'callsign': conf.get('General', 'Callsign', fallback='Unconfigured'),
                     'id': conf.get('General', 'Id', fallback='—'),
                     'rx': conf.get('Modem', 'RXFrequency', fallback='0'),
                     'tx': conf.get('Modem', 'TXFrequency', fallback='0'),
                     'nac': conf.get('P25', 'NAC', fallback='—'),
                     'port': conf.get('Modem', 'UARTPort', fallback='—'),
                     'cpu_percent': self.cpu_usage(), 'temperature_c': cpu_temperature(),
                     'load': read_text('/proc/loadavg').split()[:3],
                     'memory_used': used, 'memory_total': total,
                     'disk_used': disk.used, 'disk_total': disk.total, 'uptime': uptime,
                     'weather': weather_status()})
        return data


def esc(value):
    return html.escape(str(value))


def percent(value):
    return f'{value:.1f}%' if isinstance(value, (int, float)) else '—'


def mhz(value):
    try:
        return f'{int(value) / 1e6:.6f}'.rstrip('0').rstrip('.') + ' MHz' if int(value) else '—'
    except (ValueError, TypeError):
        return '—'


def call_time(value):
    try:
        return dt.datetime.fromisoformat(value.replace('Z', '+00:00')).astimezone().strftime('%b %d · %H:%M:%S')
    except (ValueError, TypeError, AttributeError):
        return '—'


def alert_time(value):
    try:
        return dt.datetime.fromisoformat(value.replace('Z', '+00:00')).astimezone().strftime('%a %H:%M')
    except (ValueError, TypeError, AttributeError):
        return '—'


def weather_panel(weather):
    """Active NWS alerts from SkywarnDV; empty when it is not installed."""
    if not weather:
        return ''
    now = time.time()
    counties = weather.get('counties') or {}
    rows = []
    for alert in weather.get('alerts') or []:
        try:
            level = max(0, min(4, int(alert.get('severity') or 0)))
        except (TypeError, ValueError):
            level = 0
        quiet = alert.get('announced') is False
        note = ' · not announced' if quiet else ''
        rows.append(f'<div class="alert sev{level}{" quiet" if quiet else ""}"><div><strong>{esc(alert.get("event", "Alert"))}</strong>'
                    f'<small>{esc(", ".join(alert.get("counties") or []))}{note}</small></div>'
                    f'<span>until {esc(alert_time(alert.get("ends")))}</span></div>')
    if not rows:
        rows.append('<p class="hint">No active alerts' + (f' for {esc(", ".join(counties.values()))}.' if counties else
                    '. No counties are set: add them in <a href="/config#weather">Settings</a>.') + '</p>')
    mux = weather.get('mux') or {}
    state = ''
    if mux.get('state') == 'transmitting':
        state = f'<p class="onair">On the air ({esc(str(mux.get("mode") or "").upper())}): {esc(mux.get("job") or "")}</p>'
    elif mux.get('state') == 'waiting':
        state = f'<p class="waiting">Waiting for a quiet channel: {esc(mux.get("job") or "")}</p>'
    updated, api_ok = weather.get('updated') or 0, weather.get('api_ok') or 0
    if now - updated > 300:
        checked = 'SkywarnDV has not checked for alerts since ' + (time.strftime('%b %d %H:%M', time.localtime(updated)) if updated else 'it started')
    elif now - api_ok > 300:
        checked = 'The NWS could not be reached since ' + (time.strftime('%H:%M', time.localtime(api_ok)) if api_ok else 'SkywarnDV started')
    else:
        checked = 'Checked ' + time.strftime('%H:%M:%S', time.localtime(updated))
    return (f'<section class="panel weather"><h2>Weather alerts</h2>{state}{"".join(rows)}'
            f'<small class="foot">{esc(checked)} · NWS via SkywarnDV · <a href="/config#weather">Alert settings</a></small></section>')


def status(value):
    return f'<span class="status {"good" if value == "active" else "muted"}">{esc(value or "unknown")}</span>'


def metric(label, value, detail='', ratio=None):
    meter = '' if ratio is None else f'<div class="meter"><i style="width:{max(0,min(100,ratio)):.1f}%"></i></div>'
    return f'<section class="metric"><span>{esc(label)}</span><strong>{esc(value)}</strong>{meter}<small>{esc(detail)}</small></section>'


def destination(call):
    if call.get('mode', 'P25') == 'YSF':
        return call.get('tg') or 'Not linked'
    return f"{'TG' if call.get('group') else 'ID'} {call.get('tg', '—')}"


def mode_label(data):
    return ' + '.join(m for m, on in (('P25', data.get('p25', True)), ('YSF', data.get('ysf'))) if on) or 'RF off'


def render(data):
    """Both live regions, as /status returns them for the 3 s refresh."""
    top, bottom = render_parts(data)
    return f'<div id="live-top">{top}</div><div id="live-bottom">{bottom}</div>'


def render_parts(data):
    active = data['active']
    services = data['services']
    oled_recent = data['oled_ack'] and time.time() - data['oled_ack'] < 30
    activity = ('Idle' if not active else ('Receiving RF' if active['direction'] == 'RF' else 'Transmitting RF'))
    listening = []
    if data.get('p25', True):
        listening.append(f"P25 TG {data['tg']}")
    if data.get('ysf'):
        listening.append(f"YSF {data.get('ysf_room') or 'not linked'}")
    call_info = ('Listening on ' + ' · '.join(listening) if not active else
                 f"{active.get('mode', 'P25')} · {active['station']} → {destination(active)}")
    units = [('mmdvmhost', 'MMDVM Host')]
    if data.get('p25', True):
        units.append(('p25gateway', 'P25 Gateway'))
    if data.get('ysf'):
        units.append(('ysfgateway', 'YSF Gateway'))
    units += [('mosquitto', 'MQTT broker'), ('p25-oled', 'OLED display')]
    service_rows = ''.join(f'<div class="service"><span>{name}</span>{status(services.get(unit))}</div>' for unit, name in units)
    service_rows += f'<div class="service"><span>OLED bridge</span><span class="status {"good" if oled_recent else "muted"}">{"Responding" if oled_recent else "Waiting"}</span></div>'
    rows = []
    for call in data['calls']:
        duration = call.get('duration')
        rows.append(f'<tr><td>{esc(call_time(call.get("started")))}</td><td>{esc(call.get("mode", "P25"))}</td><td><strong>{esc(call.get("station", "—"))}</strong><small>{esc(call.get("id", "—"))}</small></td>'
                    f'<td>{esc(call.get("direction", "—"))}</td><td>{esc(destination(call))}</td>'
                    f'<td>{esc(f"{duration:.1f}s" if isinstance(duration, (int, float)) else "—")}</td><td>{esc(percent(call.get("ber")))}</td><td>{esc(percent(call.get("loss")))}</td><td>{esc(call.get("result", "—"))}</td></tr>')
    history = ''.join(rows) or '<tr><td colspan="9" class="empty">No calls recorded since the dashboard started.</td></tr>'
    cpu, temp, total, disk = data['cpu_percent'], data['temperature_c'], data['memory_total'], data['disk_total']
    ram_pct = 100 * data['memory_used'] / total if total else 0
    disk_pct = 100 * data['disk_used'] / disk if disk else 0
    metrics = ''.join((metric('CPU load', percent(cpu), ' · '.join(data['load']) + ' load average', cpu),
                       metric('CPU temperature', f'{temp:.1f} °C' if temp is not None else 'Unavailable', 'Onboard sensor'),
                       metric('Memory', f'{ram_pct:.0f}%', f"{data['memory_used']/2**20:.0f} / {total/2**20:.0f} MiB", ram_pct),
                       metric('Disk', f'{disk_pct:.0f}%', f"{data['disk_used']/2**30:.1f} / {disk/2**30:.1f} GiB", disk_pct),
                       metric('Uptime', str(dt.timedelta(seconds=int(data['uptime']))), esc(data['hostname']))))
    connection = ''
    if data.get('p25', True):
        linked = data.get('p25_tg')
        linked = f"TG {linked}" + (f" · {data.get('p25_tg_name')}" if data.get('p25_tg_name') else '') if linked else 'Not linked'
        connection += (f'<div class="service"><span>P25 linked</span><strong>{esc(linked)}</strong></div>'
                       f'<div class="service"><span>P25 static talkgroup</span><strong>{esc(data["tg"])}{" · " + esc(data["tg_name"]) if data["tg_name"] else ""} ({esc(data["reflector"])})</strong></div>')
    if data.get('ysf'):
        room = data.get('ysf_room')
        connection += (f'<div class="service"><span>YSF room</span><strong>{esc(room) if room else "Not linked"}</strong></div>'
                       f'<div class="service"><span>YSF startup room</span><strong>{esc(data.get("ysf_startup") or "—")}</strong></div>')
    top = render_top(data, active, activity, call_info, service_rows, connection) + weather_panel(data.get('weather'))
    return top, render_bottom(metrics, history)


def render_top(data, active, activity, call_info, service_rows, connection):
    return f'''<header><div><p class="eyebrow">{esc(mode_label(data))} hotspot</p><h1>{esc(data['callsign'])} <span class="sub">{esc(data['hostname'])}</span></h1></div>
<div class="right"><span class="status {"good" if data['mqtt'] else "muted"}">● {"Live telemetry" if data['mqtt'] else "MQTT disconnected"}</span><small>{esc(data['ip'])}:8080 · <a href="/config">Settings</a></small></div></header>
<section class="hero"><span class="eyebrow">Current activity</span><h2 class="{'onair' if active else ''}">{esc(activity)}</h2><p>{esc(call_info)}</p><div class="freq"><span>RX <strong>{esc(mhz(data['rx']))}</strong></span><span>TX <strong>{esc(mhz(data['tx']))}</strong></span><span>NAC <strong>{esc(data['nac'])}</strong></span></div></section>
<div class="grid"><section class="panel"><h2>Hotspot services</h2>{service_rows}</section><section class="panel"><h2>Connection details</h2>{connection}<div class="service"><span>Radio ID</span><strong>{esc(data['id'])}</strong></div><div class="service"><span>Modem</span><strong class="break">{esc(data['port'])}</strong></div><div class="service"><span>OLED acknowledgements</span><strong>{data['oled_messages']}</strong></div></section></div>'''


def render_bottom(metrics, history):
    return f'''<h2 class="section">Wyse system</h2><div class="metrics">{metrics}</div>
<section class="panel history"><h2>Recent calls</h2><div class="table"><table><thead><tr><th>Time</th><th>Mode</th><th>Station / ID</th><th>Source</th><th>Destination</th><th>Length</th><th>BER</th><th>Loss</th><th>Result</th></tr></thead><tbody>{history}</tbody></table></div></section>
<footer>Local hotspot dashboard · Updated {esc(dt.datetime.now().strftime('%H:%M:%S'))} · Refreshes every 3 seconds</footer>'''


CSS = '''*{box-sizing:border-box}body{margin:0;background:#10171b;color:#e9f1f1;font:15px system-ui,sans-serif;line-height:1.5}main{max-width:1160px;margin:auto;padding:34px 24px}header{display:flex;justify-content:space-between;align-items:center;margin-bottom:24px}h1,h2,p{margin:0}h1{font-size:32px;letter-spacing:-.04em}.sub{font-weight:400;font-size:18px;color:#91a7ad}.right{text-align:right}.right small,.metric small,td small{display:block;color:#93a6ad;font-size:12px}.eyebrow{font-weight:650;color:#82cbbb;font-size:12px;text-transform:uppercase;letter-spacing:.1em}.hero,.panel,.metric{background:#172328;border:1px solid #2b3c42;border-radius:12px;padding:20px}.hero{border-left:4px solid #5fc8b1;margin-bottom:16px}.hero h2{font-size:30px;margin:5px 0}.hero .onair{color:#efc66d}.hero p{color:#c2d2d4}.freq{display:flex;flex-wrap:wrap;gap:12px 26px;margin-top:17px;color:#92a7ad;font-size:13px}.freq strong{color:#e9f1f1}.grid{display:grid;grid-template-columns:1fr 1fr;gap:16px}.panel h2,.section{font-size:18px;margin-bottom:12px}.service{display:flex;justify-content:space-between;gap:12px;padding:10px 0;border-top:1px solid #2b3c42}.service span:first-child{color:#aebfc2}.status{display:inline-flex;white-space:nowrap;border-radius:100px;padding:2px 10px;background:#28353b;font-size:12px;font-weight:700}.good{color:#99e8c1;background:#214637}.muted{color:#b4c1c7}.break{overflow-wrap:anywhere;text-align:right}.section{margin:22px 0 10px}.metrics{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:12px}.metric{padding:15px;min-width:0}.metric span{font-size:12px;color:#a8babf}.metric strong{font-size:22px;display:block;line-height:1.2;margin:8px 0}.meter{height:5px;border-radius:5px;background:#2c3b41;margin:8px 0}.meter i{display:block;background:#64c8ae;border-radius:5px;height:5px}.history{margin-top:22px;padding-bottom:0}.table{overflow:auto}table{width:100%;border-collapse:collapse;text-align:left;font-variant-numeric:tabular-nums;white-space:nowrap}th,td{padding:10px 12px;border-top:1px solid #2b3c42}th{color:#a6b8bf;font-size:12px}td{font-size:14px}.empty,footer{color:#93a6ad}footer{font-size:12px;margin:16px 0}.weather{margin-top:16px}.weather .alert{display:flex;justify-content:space-between;align-items:center;gap:12px;padding:10px 14px;margin:8px 0;background:#1d2b31;border-left:4px solid #6f8389;border-radius:8px}.weather .alert small{display:block;color:#aebfc2;font-size:13px}.weather .alert span{color:#c2d2d4;white-space:nowrap;font-size:13px}.alert.sev4{border-color:#ef6f5e}.alert.sev4 strong{color:#ffb4a8}.alert.sev3{border-color:#efa04f}.alert.sev2{border-color:#efc66d}.alert.quiet{opacity:.6}.weather .onair{color:#efc66d;font-weight:700;margin-bottom:6px}.weather .waiting{color:#c2d2d4;margin-bottom:6px}.weather .foot{display:block;color:#93a6ad;font-size:12px;margin-top:10px}@media(max-width:800px){.grid{grid-template-columns:1fr}.metrics{grid-template-columns:repeat(2,1fr)}main{padding:22px 12px}.sub{display:block}.metric strong{font-size:19px}}'''


def page(data, links=''):
    # Only the live regions are replaced on refresh, so a search typed into the
    # link manager is not wiped every 3 seconds.
    top, bottom = render_parts(data)
    return ('<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>Wyse hotspot</title><style>' + CSS + FORM_CSS + LINK_CSS + '</style></head><body><main id="dashboard">'
            f'<div id="live-top">{top}</div>{links}<div id="live-bottom">{bottom}</div>'
            '</main><script>async function refresh(){try{const r=await fetch("/status",{cache:"no-store"});'
            'if(r.ok){const t=document.createElement("div");t.innerHTML=await r.text();'
            'for(const id of ["live-top","live-bottom"]){const n=t.querySelector("#"+id);if(n)document.getElementById(id).innerHTML=n.innerHTML}}}'
            'catch(e){}setTimeout(refresh,3000)}setTimeout(refresh,3000);'
            # The link manager's result is a one-off notice; clear it once it has been seen.
            'setTimeout(()=>document.querySelectorAll(".links .banner").forEach(b=>b.remove()),10000)</script></body></html>')


LINK_CSS = ('.links{margin-top:16px}.linkrow{display:grid;grid-template-columns:52px 1fr auto auto;gap:10px;align-items:center;'
            'padding:12px 0;border-top:1px solid #2b3c42}.linkrow input[name=target]{margin:0}.linkrow small{grid-column:2/-1;color:#93a6ad;font-size:12px}'
            '.mode{font-weight:700;color:#82cbbb}button.secondary{background:#28353b;color:#e9f1f1}.links .banner{margin:4px 0 12px}'
            '@media(max-width:800px){.linkrow{grid-template-columns:1fr 1fr}.linkrow .mode,.linkrow input[name=target],.linkrow small{grid-column:1/-1}}')


class Sessions:
    """In-memory sign-ins for the settings page; a dashboard restart signs everyone out."""

    def __init__(self):
        self.lock = threading.Lock()
        self.tokens = {}
        self.failures = {}

    @staticmethod
    def password_hash():
        try:
            return PASSWORD_FILE.read_text(encoding='ascii').strip()
        except OSError:
            return ''

    def check_password(self, client, password):
        with self.lock:
            failures, last = self.failures.get(client, (0, 0))
            if failures >= 5 and time.time() - last < 60:
                return 'locked'
        try:
            scheme, rounds, salt, digest = self.password_hash().split('$')
            candidate = hashlib.pbkdf2_hmac('sha256', password.encode('utf-8'), base64.b64decode(salt), int(rounds))
            ok = scheme == 'pbkdf2_sha256' and hmac.compare_digest(candidate, base64.b64decode(digest))
        except (ValueError, TypeError):
            ok = False
        with self.lock:
            if ok:
                self.failures.pop(client, None)
            else:
                self.failures[client] = (failures + 1, time.time())
        if not ok:
            time.sleep(1)
        return 'ok' if ok else 'wrong'

    def create(self):
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
        with self.lock:
            now = time.time()
            self.tokens = {k: v for k, v in self.tokens.items() if v['expires'] > now}
            self.tokens[token] = {'csrf': csrf, 'expires': now + SESSION_SECONDS}
        return token

    def get(self, token):
        with self.lock:
            session = self.tokens.get(token or '')
            if session and session['expires'] > time.time():
                return session
            self.tokens.pop(token or '', None)
            return None

    def end(self, token):
        with self.lock:
            self.tokens.pop(token or '', None)


FORM_FIELDS = ('callsign', 'radio_id', 'duplex', 'rx', 'tx', 'nac', 'modem', 'baud', 'oled', 'enabled',
               'p25_enabled', 'tg', 'tg_name', 'reflector_host', 'reflector_port', 'radio_ids',
               'ysf_enabled', 'ysf_startup', 'ysf_revert', 'ysf_tx_level', 'p25_any_id', 'ysf_self_only',
               'parrot', *hotspotconf.MODEM_FIELDS)

_catalogs = {}


def cached_json(path):
    """Parsed JSON file, re-read only when it changes; None if unreadable."""
    try:
        key = path.stat().st_mtime_ns
    except OSError:
        return None
    cached = _catalogs.get(path)
    if not cached or cached[0] != key:
        try:
            cached = (key, json.loads(path.read_text(encoding='utf-8')))
        except (OSError, ValueError):
            return None
        _catalogs[path] = cached
    return cached[1]


def ysf_catalog():
    """[(designator, 'CC-NAME', description)] from YSFGateway's room list."""
    for path in YSF_HOSTS:
        data = cached_json(path)
        if not isinstance(data, dict):
            continue
        rooms = {}
        for room in data.get('reflectors', []):
            try:
                rooms[str(room['designator'])] = (f"{room['country']}-{room['name']}", str(room.get('description') or ''))
            except (KeyError, TypeError):
                continue
        return sorted(((k, n, d) for k, (n, d) in rooms.items()), key=lambda r: r[1])
    return []


def link_rooms(settings):
    """Rooms the link manager offers: the YSF list, with the local parrot room on top."""
    rooms = ysf_catalog()
    if settings.get('parrot', True):
        rooms = [(hotspotconf.YSF_PARROT_ID, 'ZZ Parrot', 'Local echo test')] + [
            room for room in rooms if room[0] != hotspotconf.YSF_PARROT_ID]
    return rooms


def ysf_rooms():
    """(name, label) pairs for the settings page's startup room list."""
    return [(name, f'{ident} · {desc}') for ident, name, desc in ysf_catalog()]


def p25_names(settings):
    """{talkgroup: name} from the downloaded list, with this hotspot's own startup TG on top."""
    names = {}
    data = cached_json(P25_NAMES)
    for item in data.get('reflectors', []) if isinstance(data, dict) else []:
        if isinstance(item, dict) and isinstance(item.get('designator'), int):
            country = f" ({item['country']})" if item.get('country') else ''
            names[item['designator']] = (str(item.get('name') or '') + country).strip()
    try:
        if settings.get('tg_name'):
            names[int(settings['tg'])] = settings['tg_name']
    except (KeyError, ValueError):
        pass
    if settings.get('parrot', True):
        names[hotspotconf.PARROT_TG] = 'Parrot (local echo test)'
    return names


def resolve_target(mode, text, settings):
    """Turn what was typed or picked into a gateway designator, or None."""
    text = text.strip()
    if mode == 'p25':
        names = p25_names(settings)
        if text.isdigit() and int(text) in names:
            return str(int(text))
        matches = [tg for tg, name in names.items() if name.lower().split(' (')[0] == text.lower()]
        return str(matches[0]) if len(matches) == 1 else None
    for ident, name, _ in link_rooms(settings):
        if text == ident or text.upper() == name.upper():
            return ident
    return None


def link_manager(data, session, settings, message=''):
    """Pi-Star style link manager. Rendered once per page load, outside the 3 s refresh."""
    if not (data.get('p25', True) or data.get('ysf')):
        return ''
    if not session:
        return ('<section class="panel links" id="links"><h2>Link manager</h2><p class="hint">'
                '<a href="/config?next=/">Sign in</a> to change the P25 talkgroup or YSF room.</p></section>')
    note = f'<p class="banner{" error" if message.startswith("!") else ""}">{esc(message.lstrip("!"))}</p>' if message else ''
    rows = ''
    csrf = f'<input type="hidden" name="csrf" value="{esc(session["csrf"])}">'
    if data.get('p25', True):
        options = ''.join(f'<option value="{tg}">{esc(name or "TG " + str(tg))}</option>'
                          for tg, name in sorted(p25_names(settings).items()))
        rows += (f'<form method="post" action="/link" class="linkrow">{csrf}<input type="hidden" name="mode" value="p25">'
                 '<span class="mode">P25</span>'
                 '<input name="target" list="p25-list" placeholder="Search talkgroup name or number" autocomplete="off" required>'
                 f'<datalist id="p25-list">{options}</datalist>'
                 '<button name="action" value="link">Link</button>'
                 f'<button name="action" value="unlink" class="secondary" formnovalidate>Back to TG {esc(settings["tg"])}</button>'
                 f'<small>TG {esc(settings["tg"])} stays linked. Another talkgroup drops after 2 minutes without traffic.</small></form>')
    if data.get('ysf'):
        options = ''.join(f'<option value="{esc(ident)}">{esc(name)} · {esc(desc)}</option>'
                          for ident, name, desc in link_rooms(settings))
        rows += (f'<form method="post" action="/link" class="linkrow">{csrf}<input type="hidden" name="mode" value="ysf">'
                 '<span class="mode">YSF</span>'
                 '<input name="target" list="ysf-list" placeholder="Search room name or number" autocomplete="off" required>'
                 f'<datalist id="ysf-list">{options}</datalist>'
                 '<button name="action" value="link">Link</button>'
                 '<button name="action" value="unlink" class="secondary" formnovalidate>Unlink</button>'
                 f'<small>Restarting the gateway returns to the startup room, {esc(settings.get("ysf_startup") or "none")}.</small></form>')
    return f'<section class="panel links" id="links"><h2>Link manager</h2>{note}{rows}</section>'


def submit_request(form, kind='hotspot', action=''):
    """Hand validated-looking settings to the root helper. Returns the request id.

    kind 'hotspot' is this page's own settings; 'skywarndv' goes to SkywarnDV; 'update'
    installs software updates and carries no settings."""
    request_id = secrets.token_hex(8)
    fields = FORM_FIELDS if kind == 'hotspot' else tuple(skywarn.FIELDS) if skywarn and kind == 'skywarndv' else ()
    fd, name = tempfile.mkstemp(dir=REQUESTS, prefix='.request-')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as handle:
            json.dump({'id': request_id, 'kind': kind, 'action': action,
                       'form': {k: form.get(k, '') for k in fields}}, handle)
        os.replace(name, REQUESTS / 'request.json')
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise
    return request_id


def apply_result(request_id):
    try:
        result = json.loads((STATUS / 'result.json').read_text(encoding='utf-8'))
        if result.get('id') == request_id:
            return result
    except (OSError, ValueError, AttributeError):
        pass
    return None


def shell(title, body, script=''):
    return ('<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{esc(title)}</title><style>{CSS}{FORM_CSS}</style></head><body><main>{body}</main>{script}</body></html>')


def config_header(signed_in=False, csrf=''):
    logout = (f'<form method="post" action="/logout" class="inline"><input type="hidden" name="csrf" value="{esc(csrf)}">'
              '<button class="link">Sign out</button></form>') if signed_in else ''
    return (f'<header><div><p class="eyebrow">Wyse hotspot</p><h1>Settings <span class="sub">{esc(socket.gethostname())}</span></h1></div>'
            f'<div class="right"><small><a href="/">← Dashboard</a> {logout}</small></div></header>')


def login_page(message='', next_url='/config'):
    if not Sessions.password_hash():
        body = (config_header() + '<section class="panel"><h2>Settings page is turned off</h2>'
                '<p>Set a password on the hotspot to turn it on. As root, run:</p><pre>p25-hotspot-webpass</pre></section>')
        return shell('Hotspot settings', body)
    note = f'<p class="error">{esc(message)}</p>' if message else ''
    body = (config_header() + '<section class="panel narrow"><h2>Sign in</h2>' + note +
            f'<form method="post" action="/login"><input type="hidden" name="next" value="{esc(next_url)}"><label>Password<input type="password" name="password" autofocus required '
            'autocomplete="current-password"></label><button>Sign in</button></form></section>')
    return shell('Hotspot settings', body)


def settings_page(form, csrf, errors=None, ports=(), message='', weather=None):
    errors = errors or {}

    def err(name):
        return f'<small class="error">{esc(errors[name])}</small>' if name in errors else ''

    def text(name, label, hint='', **attrs):
        extra = ''.join(f' {k}="{esc(v)}"' for k, v in attrs.items())
        hint = f'<small>{esc(hint)}</small>' if hint else ''
        return (f'<label class="{"bad" if name in errors else ""}">{esc(label)}'
                f'<input name="{name}" value="{esc(form.get(name, ""))}"{extra}>{hint}{err(name)}</label>')

    def check(name, label, hint=''):
        mark = ' checked' if form.get(name) in ('on', '1', 'true', 'yes') else ''
        hint = f'<small>{esc(hint)}</small>' if hint else ''
        return f'<label class="check"><input type="checkbox" name="{name}"{mark}><span>{esc(label)}{hint}{err(name)}</span></label>'

    def select(name, label, options, hint=''):
        current = form.get(name, '')
        choices = list(options)
        if current and current not in choices:
            choices.append(current)
        items = ''.join(f'<option value="{esc(o)}"{" selected" if o == current else ""}>'
                        f'{esc(o)}{"" if o in options else " (not detected)"}</option>' for o in choices)
        if not choices:
            items = '<option value="">No USB serial modem found</option>'
        hint = f'<small>{esc(hint)}</small>' if hint else ''
        return f'<label class="{"bad" if name in errors else ""}">{esc(label)}<select name="{name}">{items}</select>{hint}{err(name)}</label>'

    duplex = form.get('duplex') in ('on', '1', 'true', 'yes')
    banner = ''
    if errors:
        banner = '<p class="banner error">Nothing was changed. Correct the highlighted fields and apply again.</p>'
    elif message:
        banner = f'<p class="banner">{esc(message)}</p>'
    advanced = ''.join(text(name, key) for name, (key, _) in hotspotconf.MODEM_FIELDS.items()) + text('ysf_tx_level', 'YSFTXLevel')
    rooms = ''.join(f'<option value="{esc(name)}">{esc(label)}</option>' for name, label in ysf_rooms())
    body = (config_header(True, csrf) + banner +
            f'<form method="post" action="/config" id="settings"><input type="hidden" name="csrf" value="{esc(csrf)}">'
            '<div class="grid">'
            '<section class="panel"><h2>Station</h2>'
            + text('callsign', 'Callsign', maxlength=8, autocapitalize='characters')
            + text('radio_id', 'P25 unit ID', 'Decimal ID programmed in your radio', inputmode='numeric')
            + check('enabled', 'Hotspot enabled (RF on)', 'Off saves the settings but keeps the modem idle')
            + check('oled', 'OLED display', 'Needs the V2 OLED modem firmware')
            + '</section>'
            '<section class="panel"><h2>Radio</h2>'
            + check('duplex', 'Duplex', 'Separate receive and transmit frequencies')
            + text('rx', 'Hotspot RX (MHz)', 'Your radio transmits here', inputmode='decimal')
            + f'<div id="txrow"{"" if duplex else " hidden"}>' + text('tx', 'Hotspot TX (MHz)', 'Your radio receives here', inputmode='decimal') + '</div>'
            + text('nac', 'NAC (hex)', 'Must match the radio’s TX and RX NAC', maxlength=3)
            + '</section>'
            '<section class="panel"><h2>P25</h2>'
            + check('p25_enabled', 'P25 mode')
            + check('p25_any_id', 'Allow any unit ID', 'Open to every P25 radio on your frequency and NAC; '
                    'the ID list below then only supplies names')
            + text('tg', 'Startup talkgroup', inputmode='numeric')
            + text('tg_name', 'Talkgroup name', 'Optional; blank uses the name from the reflector list', maxlength=16)
            + text('reflector_host', 'Reflector address',
                   'Optional; blank uses the reflector list. Fill in for a private or unlisted reflector')
            + text('reflector_port', 'Reflector UDP port', 'Needed only with an address, usually 41000', inputmode='numeric')
            + '</section>'
            '<section class="panel"><h2>YSF (System Fusion)</h2>'
            + check('ysf_enabled', 'YSF mode', 'Shares the frequency with P25; the modem follows whichever mode it hears')
            + check('ysf_self_only', 'Only my callsign', 'Off lets any Fusion radio on your frequency use the hotspot')
            + text('ysf_startup', 'Startup room', 'Room name from the YSF list, e.g. US-JSS-Parrot. Type to search; blank stays unlinked.',
                   list='ysf-rooms', maxlength=16, autocomplete='off', spellcheck='false')
            + f'<datalist id="ysf-rooms">{rooms}</datalist>'
            + text('ysf_revert', 'Return to startup room after (minutes)',
                   'After you pick another room with Wires-X; 0 stays in the chosen room', inputmode='numeric')
            + '</section>'
            '<section class="panel"><h2>Parrot</h2>'
            + check('parrot', 'Local parrot (echo test)',
                    f'Talk on P25 TG {hotspotconf.PARROT_TG} or link YSF to room ZZ Parrot ({hotspotconf.YSF_PARROT_ID}); '
                    'the hotspot plays your transmission back to you')
            + '</section>'
            '<section class="panel"><h2>Modem</h2>'
            + select('modem', 'USB serial port', list(ports))
            + select('baud', 'Baud rate', list(hotspotconf.BAUDS), 'Must match the modem firmware')
            + '<details><summary>Advanced: polarity, timing, offsets and levels</summary><div class="cols">' + advanced + '</div></details>'
            + '</section></div>'
            '<section class="panel ids"><h2>Allowed P25 unit IDs</h2>'
            '<p class="hint">MMDVM-Host drops RF voice from unit IDs that are missing from this list, unless '
            '“Allow any unit ID” is on. It also gives the names shown for calls. One radio per line: '
            '<code>ID,CALLSIGN,Name</code>. Your own unit ID is added automatically.</p>'
            f'<textarea name="radio_ids" rows="5" spellcheck="false">{esc(form.get("radio_ids", ""))}</textarea>{err("radio_ids")}</section>'
            '<div class="actions"><button>Apply settings</button><span class="hint">Applying stops RF for a few seconds and restarts '
            'the hotspot services.</span></div></form>' + weather_settings(csrf, *(weather or (None, None, None)))
            + update_panel(csrf))
    script = ('<script>const d=document.querySelector("[name=duplex]"),r=document.getElementById("txrow");'
              'd.addEventListener("change",()=>{r.hidden=!d.checked})</script>')
    return shell('Hotspot settings', body, script)


def weather_settings(csrf, snap=None, form=None, errors=None):
    """SkywarnDV's settings as a second form on the settings page; '' without SkywarnDV."""
    if not skywarn:
        return ''
    head = '<section class="panel weatherform" id="weather"><h2>Weather alerts (SkywarnDV)</h2>'
    if snap is None:
        snap = skywarn.read_snapshot(SKYWARNDV_RUN)
    if not snap:
        return (head + '<p class="hint">SkywarnDV is installed but not running, so its settings cannot be shown. '
                'As root, check: <code>systemctl status skywarndv</code></p></section>')
    form = form if form is not None else snap['form']
    errors = errors or {}
    choices = snap.get('options') or {}
    secrets_set = snap.get('secrets_set') or {}

    def field(name):
        kind, label, hint, _ = skywarn.FIELDS[name]
        value = form.get(name, '')
        bad = f'<small class="error">{esc(errors[name])}</small>' if name in errors else ''
        if kind == 'secret' and secrets_set.get(name):
            hint = 'Saved. Leave blank to keep it.'
        hint = f'<small>{esc(hint)}</small>' if hint else ''
        if kind == 'check':
            mark = ' checked' if value in ('on', '1', 'true', 'yes') else ''
            return f'<label class="check"><input type="checkbox" name="{name}"{mark}><span>{esc(label)}{hint}{bad}</span></label>'
        if kind in ('counties', 'list'):
            rows = 7 if kind == 'counties' else 3
            control = f'<textarea name="{name}" rows="{rows}" spellcheck="false">{esc(value)}</textarea>'
        elif kind == 'select':
            control = f'<select name="{name}">' + ''.join(
                f'<option value="{esc(v)}"{" selected" if v == value else ""}>{esc(text)}</option>'
                for v, text in choices.get(name, [])) + '</select>'
        elif kind == 'secret':
            control = f'<input type="password" name="{name}" autocomplete="off" placeholder="{"••••••••" if secrets_set.get(name) else "Not set"}">'
        else:
            control = f'<input name="{name}" value="{esc(value)}" inputmode="decimal">'
        return f'<label class="{"bad" if bad else ""}">{esc(label)}{control}{hint}{bad}</label>'

    panels = ''.join(f'<section class="panel"><h2>{esc(title)}</h2>{"".join(field(n) for n in names)}</section>'
                     for title, names in skywarn.SECTIONS)
    banner = ('<p class="banner error">Nothing was changed. Correct the highlighted fields and save again.</p>'
              if errors else '')
    return (head + banner + '<p class="hint">National Weather Service alerts for your counties, announced on the air '
            'by this hotspot. Saving restarts SkywarnDV only; changes under “On the air” also restart its mux, '
            'a one-second gap in reflector audio.</p>'
            f'<form method="post" action="/config/weather"><input type="hidden" name="csrf" value="{esc(csrf)}">'
            f'<div class="grid">{panels}</div><div class="actions"><button name="action" value="save">Save weather alert settings</button>'
            '<button name="action" value="test" class="secondary" formnovalidate>Send a test alert</button>'
            '<span class="hint">The test is a made-up Tornado Warning, sent with the saved settings.</span></div></form></section>')


class UpdateCheck:
    """The last 'Check for updates' result, kept until the dashboard restarts."""
    lock = threading.Lock()
    checked = 0.0
    results = None

    @classmethod
    def run(cls):
        results = hotspotupdate.check()
        with cls.lock:
            cls.checked, cls.results = time.time(), results
        return results

    @classmethod
    def last(cls):
        with cls.lock:
            return cls.checked, cls.results


def update_panel(csrf):
    """Settings > Software updates: installed versions, the last check, the last update."""
    parts = [f'{esc(p["label"])} {esc(hotspotupdate.installed_version(n) or "(version unknown)")}'
             for n, p in hotspotupdate.PARTS.items() if hotspotupdate.installed(n)]
    rows, pending = '', False
    checked, results = UpdateCheck.last()
    if results is not None:
        for r in results:
            if r['error']:
                state = f'<span class="error">{esc(r["error"])}</span>'
            elif r['update']:
                pending = True
                link = f' · <a href="{esc(r["url"])}" target="_blank" rel="noopener">release notes</a>' if r['url'].startswith('https://') else ''
                notes = (f'<details><summary>What’s new</summary><pre class="notes">{esc(r["notes"])}</pre></details>'
                         if r['notes'].strip() else '')
                state = f'<strong>{esc(r["latest"])} available</strong>{link}{notes}'
            else:
                state = f'Up to date ({esc(r["latest"])})'
            rows += f'<li><span class="part">{esc(r["label"])}</span> {state}</li>'
        rows = (f'<p class="hint">Checked {esc(time.strftime("%H:%M", time.localtime(checked)))}:</p>'
                f'<ul class="updates">{rows}</ul>')
    last = ''
    try:
        done = json.loads((STATUS / 'update.json').read_text(encoding='utf-8'))
        when = dt.datetime.fromisoformat(done['time']).astimezone().strftime('%Y-%m-%d %H:%M')
        last = (f'<p class="banner{"" if done.get("ok") else " error"}">Last update ({esc(when)}): '
                f'{esc(done.get("message", ""))}</p>')
    except (OSError, ValueError, KeyError, TypeError):
        pass
    install = ('<button name="action" value="install">Install updates</button>'
               '<span class="hint">Downloads from GitHub and installs. The dashboard restarts (sign in again '
               'afterwards); RF stops for a few seconds only if the radio configuration changed.</span>') if pending else ''
    return ('<section class="panel updatesform" id="updates"><h2>Software updates</h2>'
            f'<p>Installed: {" · ".join(parts)}</p>{last}{rows}'
            f'<form method="post" action="/config/update"><input type="hidden" name="csrf" value="{esc(csrf)}">'
            '<div class="actions"><button name="action" value="check" class="secondary">Check for updates</button>'
            f'{install}</div></form></section>')


def updating_page(request_id, csrf):
    body = (config_header(True, csrf) + '<section class="panel narrow"><h2 id="state">Updating…</h2>'
            '<p id="detail">Starting the update.</p>'
            '<p class="hint">Keep this page open. The dashboard restarts during the update, so the page may '
            'pause for a moment.</p><p><a href="/config#updates">Back to settings</a></p></section>')
    script = ('<script>const id=' + json.dumps(request_id) + ',t0=Date.now(),'
              's=document.getElementById("state"),d=document.getElementById("detail");'
              'async function poll(){try{const r=await fetch("/config/result?id="+id,{cache:"no-store"});'
              'if(r.status===403){s.textContent="The dashboard restarted";'
              'd.innerHTML="Sign in again to see how the update went: <a href=\"/config#updates\">Settings</a>.";return}'
              'if(r.status===200){const j=await r.json();d.textContent=j.message;'
              'if(!j.running){s.textContent=j.ok?"Update installed":"Update failed";return}}}catch(e){}'
              'if(Date.now()-t0>2700000){s.textContent="No answer from the hotspot";'
              'd.textContent="As root, check: journalctl -u p25-hotspot-apply";return}'
              'setTimeout(poll,2000)}poll()</script>')
    return shell('Updating', body, script)


def applying_page(request_id, csrf, heading='Applying settings…',
                  detail='The hotspot is stopping RF, writing its configuration and restarting services.'):
    body = (config_header(True, csrf) + f'<section class="panel narrow"><h2 id="state">{esc(heading)}</h2>'
            f'<p id="detail">{esc(detail)}</p>'
            '<p><a href="/config">Back to settings</a> · <a href="/">Dashboard</a></p></section>')
    script = ('<script>const id=' + json.dumps(request_id) + ',t0=Date.now();'
              'async function poll(){try{const r=await fetch("/config/result?id="+id,{cache:"no-store"});'
              'if(r.status===200){const j=await r.json();document.getElementById("state").textContent=j.ok?"Settings applied":"Settings not applied";'
              'document.getElementById("detail").textContent=j.message;return}}catch(e){}'
              'if(Date.now()-t0>60000){document.getElementById("state").textContent="No answer from the hotspot";'
              'document.getElementById("detail").textContent="p25-hotspot-apply did not report back within a minute. As root, check: journalctl -u p25-hotspot-apply";return}'
              'setTimeout(poll,1000)}poll()</script>')
    return shell('Applying settings', body, script)


FORM_CSS = '''.updatesform{margin-top:16px}.updates{list-style:none;padding:0;margin:0 0 12px}.updates li{margin:0 0 8px}.updates .part{display:inline-block;min-width:90px;color:#aebfc2}.notes{white-space:pre-wrap;font-size:12px;max-height:240px;overflow:auto}.weatherform{margin-top:16px}.weatherform>.grid{margin-top:8px}.weatherform .grid .panel{background:#142025}button.secondary{background:#28353b;color:#e9f1f1}a{color:#82cbbb}pre,code{background:#0d1316;border-radius:6px;padding:2px 6px}pre{padding:10px 12px}label{display:block;margin:0 0 14px;color:#aebfc2;font-size:13px}label small{display:block;color:#93a6ad;font-size:12px;margin-top:3px}input,select,textarea{display:block;width:100%;margin-top:5px;padding:9px 10px;background:#0f171b;color:#e9f1f1;border:1px solid #33464d;border-radius:8px;font:inherit}textarea{font:13px ui-monospace,monospace}input:focus,select:focus,textarea:focus{outline:2px solid #5fc8b1;border-color:transparent}.check{display:flex;gap:10px;align-items:flex-start}.check input{width:auto;margin:3px 0 0}.check span{color:#e9f1f1}.bad input,.bad select{border-color:#e48a7c}.error{color:#f0a597}.banner{background:#1d3a31;border:1px solid #2f6b58;border-radius:10px;padding:12px 16px;margin:0 0 16px}.banner.error{background:#3a221f;border-color:#7b3d33;color:#f6c4ba}button{background:#5fc8b1;color:#0d1a17;border:0;border-radius:8px;padding:10px 18px;font:inherit;font-weight:700;cursor:pointer}button.link{background:none;color:#82cbbb;padding:0;font-weight:400;font-size:12px}.inline{display:inline}.narrow{max-width:460px}.ids,.actions{margin-top:16px}.actions{display:flex;align-items:center;gap:16px;flex-wrap:wrap}.hint{color:#93a6ad;font-size:13px;margin-bottom:10px}details{margin-top:6px}summary{cursor:pointer;color:#82cbbb;margin-bottom:12px}.cols{display:grid;grid-template-columns:1fr 1fr;gap:0 14px}.grid .panel h2{margin-bottom:16px}.grid{row-gap:16px}'''


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--port', type=int, default=8080)
    parser.add_argument('--bind', default='0.0.0.0')
    parser.add_argument('--state', type=Path, default=Path('/var/lib/p25-hotspot-dashboard/history.json'))
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    dashboard = Dashboard(args.state)
    config = configparser.ConfigParser(interpolation=None)
    config.read(CONFIG)
    prefix = config.get('MQTT', 'Name', fallback='host')
    broker = config.get('MQTT', 'Host', fallback='127.0.0.1')
    client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id='p25-hotspot-dashboard')

    def connect(c, userdata, flags, reason, properties):
        if reason == 0:
            c.subscribe([(prefix + '/json', 0), (prefix + '/display-out', 0), (YSF_TOPIC, 0), (P25_TOPIC, 0)])
            with dashboard.lock:
                dashboard.connected = True

    def disconnect(c, userdata, flags, reason, properties):
        with dashboard.lock:
            dashboard.connected = False

    def receive(c, userdata, message):
        # The gateways retain their link state, so the current links are known after a restart.
        if not message.retain or message.topic in (YSF_TOPIC, P25_TOPIC):
            dashboard.event(message.topic, message.payload)

    client.on_connect, client.on_disconnect, client.on_message = connect, disconnect, receive
    dashboard.client = client
    client.connect_async(broker, 1883, 30)
    client.loop_start()

    sessions = Sessions()

    class Handler(BaseHTTPRequestHandler):
        def reply(self, body, mime='text/html; charset=utf-8', code=200, headers=()):
            raw = body.encode('utf-8')
            self.send_response(code)
            self.send_header('Content-Type', mime)
            self.send_header('Content-Length', str(len(raw)))
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('X-Frame-Options', 'DENY')
            for name, value in headers:
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(raw)

        def redirect(self, location, headers=()):
            self.send_response(303)
            self.send_header('Location', location)
            self.send_header('Content-Length', '0')
            for name, value in headers:
                self.send_header(name, value)
            self.end_headers()

        def token(self):
            for part in self.headers.get('Cookie', '').split(';'):
                name, _, value = part.strip().partition('=')
                if name == 'p25session':
                    return value
            return ''

        def session(self):
            return sessions.get(self.token())

        def read_form(self):
            try:
                length = int(self.headers.get('Content-Length', '0'))
            except ValueError:
                length = -1
            if not 0 <= length <= MAX_FORM:
                return None
            raw = self.rfile.read(length).decode('utf-8', 'replace')
            return {k: v[-1] for k, v in parse_qs(raw, keep_blank_values=True).items()}

        def same_origin(self):
            # Reject cross-site form posts; browsers send Origin on POST.
            origin = self.headers.get('Origin') or self.headers.get('Referer')
            if not origin:
                return True
            return urlsplit(origin).netloc == self.headers.get('Host', '')

        def do_GET(self):
            path, _, query = self.path.partition('?')
            if path in ('/', '/status', '/api/status'):
                data = dashboard.snapshot()
                if path == '/api/status':
                    self.reply(json.dumps(data), 'application/json')
                elif path == '/status':
                    self.reply(render(data))
                else:
                    session = self.session() if Sessions.password_hash() else None
                    message = session.pop('flash', '') if session else ''
                    self.reply(page(data, link_manager(data, session, hotspotconf.load(), message)))
            elif path == '/config':
                session = self.session()
                if not session or not Sessions.password_hash():
                    self.reply(login_page(next_url='/' if parse_qs(query).get('next') == ['/'] else '/config'))
                    return
                current = hotspotconf.load()
                self.reply(settings_page(hotspotconf.form_values(current), session['csrf'], ports=hotspotconf.modem_ports()))
            elif path == '/config/result':
                if not self.session():
                    self.send_error(403)
                    return
                result = apply_result(parse_qs(query).get('id', [''])[0])
                self.reply(json.dumps(result), 'application/json', 200 if result else 202)
            else:
                self.send_error(404)

        def do_POST(self):
            path = self.path.partition('?')[0]
            form = self.read_form()
            if form is None or not self.same_origin():
                self.send_error(400)
                return
            if path == '/login':
                if not Sessions.password_hash():
                    self.reply(login_page(), code=403)
                    return
                next_url = '/' if form.get('next') == '/' else '/config'
                outcome = sessions.check_password(self.client_address[0], form.get('password', ''))
                if outcome != 'ok':
                    message = 'Too many attempts. Wait a minute and try again.' if outcome == 'locked' else 'Incorrect password.'
                    self.reply(login_page(message, next_url), code=403)
                    return
                token = sessions.create()
                self.redirect(next_url, [('Set-Cookie', f'p25session={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age={SESSION_SECONDS}')])
                return
            session = self.session()
            if not session or not hmac.compare_digest(form.get('csrf', ''), session['csrf']):
                self.redirect('/' if path == '/link' else '/config')
                return
            if path == '/link':
                session['flash'] = self.link(form)
                self.redirect('/#links')
                return
            if path == '/logout':
                sessions.end(self.token())
                self.redirect('/config', [('Set-Cookie', 'p25session=; Path=/; HttpOnly; SameSite=Strict; Max-Age=0')])
            elif path == '/config':
                form = {k: form.get(k, '') for k in FORM_FIELDS}
                ports = hotspotconf.modem_ports()
                current = hotspotconf.load()
                _, errors = hotspotconf.validate(form, ports, current.get('modem', ''))
                if errors:
                    self.reply(settings_page(form, session['csrf'], errors, ports), code=400)
                    return
                try:
                    request_id = submit_request(form)
                except OSError as error:
                    logging.error('Cannot queue settings: %s', error)
                    self.reply(settings_page(form, session['csrf'], ports=ports,
                               message=f'Could not hand the settings to p25-hotspot-apply ({error.strerror}). Nothing was changed.'), code=500)
                    return
                self.reply(applying_page(request_id, session['csrf']))
            elif path == '/config/weather' and skywarn:
                self.weather(form, session)
            elif path == '/config/update':
                self.update(form, session)
            else:
                self.send_error(404)

        def update(self, form, session):
            """Check GitHub for releases (here), or hand an install to the root helper."""
            if form.get('action') == 'install':
                try:
                    request_id = submit_request({}, kind='update', action='install')
                except OSError as error:
                    logging.error('Cannot queue the update: %s', error)
                    self.redirect('/config#updates')
                    return
                self.reply(updating_page(request_id, session['csrf']))
                return
            UpdateCheck.run()
            self.redirect('/config#updates')

        def weather(self, form, session):
            """Save SkywarnDV settings, or send a test alert, through the root helper."""
            action = 'test' if form.get('action') == 'test' else 'save'
            snap = skywarn.read_snapshot(SKYWARNDV_RUN)
            wform = {k: form.get(k, '') for k in skywarn.FIELDS}
            if action == 'save':
                if not snap:
                    self.redirect('/config#weather')
                    return
                names = skywarn.nws.load_county_names(skywarn.config.DEFAULTS['paths']['counties'])
                _, errors = skywarn.validate(wform, names, snap['form'].get('voice', ''))
                if errors:
                    for name, (kind, *_rest) in skywarn.FIELDS.items():
                        if kind == 'secret':
                            wform[name] = ''
                    self.reply(settings_page(hotspotconf.form_values(hotspotconf.load()), session['csrf'],
                                             ports=hotspotconf.modem_ports(), weather=(snap, wform, errors)), code=400)
                    return
            try:
                request_id = submit_request(wform if action == 'save' else {}, 'skywarndv', action)
            except OSError as error:
                logging.error('Cannot queue weather settings: %s', error)
                self.send_error(500)
                return
            if action == 'test':
                self.reply(applying_page(request_id, session['csrf'], 'Sending a test alert…',
                                         'SkywarnDV is building a made-up Tornado Warning; it goes out as soon as the channel is quiet.'))
            else:
                self.reply(applying_page(request_id, session['csrf'], 'Saving weather alert settings…',
                                         'Writing SkywarnDV’s settings and restarting it. RF and reflector links keep running.'))

        def link(self, form):
            """Handle a link manager request; returns the message to show ('!' marks an error)."""
            settings = hotspotconf.load()
            mode = form.get('mode')
            if mode not in COMMAND_TOPICS or not settings.get('p25_enabled' if mode == 'p25' else 'ysf_enabled'):
                return '!That mode is turned off in the settings.'
            label = mode.upper()
            if form.get('action') == 'unlink':
                text = f"TalkGroup {settings['tg']}" if mode == 'p25' else 'UnLink'
                done = f"P25 back to TG {settings['tg']} only." if mode == 'p25' else 'YSF unlinked.'
            else:
                target = resolve_target(mode, form.get('target', ''), settings)
                if target is None:
                    return f"!{label}: pick a {'talkgroup' if mode == 'p25' else 'room'} from the list."
                text = f'TalkGroup {target}' if mode == 'p25' else f'LinkYSF {target}'
                name = (p25_names(settings).get(int(target), '') if mode == 'p25'
                        else next((n for i, n, _ in link_rooms(settings) if i == target), ''))
                what = f'TG {target}' if mode == 'p25' else target
                done = (f"{label}: link request sent for {what}{' · ' + name if name else ''}. "
                        f"Connection details above shows the link once the gateway confirms.")
            error = dashboard.command(mode, text)
            logging.info('Link manager %s: %s%s', mode, text, f' ({error})' if error else '')
            return '!' + error if error else done

        def log_message(self, format, *args):
            logging.debug(format, *args)

    logging.info('P25 hotspot dashboard listening on %s:%d', args.bind, args.port)
    try:
        with ThreadingHTTPServer((args.bind, args.port), Handler) as server:
            server.serve_forever()
    finally:
        client.disconnect()
        client.loop_stop()


if __name__ == '__main__':
    main()
