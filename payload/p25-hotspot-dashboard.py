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
import http.client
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
import urllib.request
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
# Where sign-in may return to (/config?next=...). Browsers do not send the #part of a link.
RETURN_TO = {'/': '/', 'updates': '/config#updates', 'weather': '/config#weather'}
MAX_FORM = 64 * 1024
SERVICES = ('mmdvmhost', 'p25gateway', 'ysfgateway', 'mosquitto', 'p25-oled')
YSF_TOPIC = 'ysf-gateway/json'
P25_TOPIC = 'p25-gateway/json'
# Remote commands for the link manager (YSFGateway/P25Gateway [Remote Commands]).
COMMAND_TOPICS = {'p25': 'p25-gateway/command', 'ysf': 'ysf-gateway/command'}
HOSTS_DIR = Path(os.environ.get('P25_HOTSPOT_HOSTS', '/var/lib/p25-hotspot-hosts'))
YSF_HOSTS = (HOSTS_DIR / 'YSFHosts.json', hotspotconf.CONFIG / 'YSFHosts.json')
P25_NAMES = HOSTS_DIR / 'P25Names.json'
PAGE_LINKS = HOSTS_DIR / 'DashboardLinks.json'
HISTORY = 50
NODES_SECONDS = 15
NODES_STALE = 90
NODES_SHOWN = 100
# Dot-matrix display font (Doto, SIL OFL), served locally so the page needs no internet.
FONT_FILE = Path(__file__).resolve().parent / 'Doto-subset.woff'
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


def clean_nodes(feed):
    """A reflector's nodes feed reduced to the known fields; raises ValueError if it is not one."""
    if not isinstance(feed, dict) or not isinstance(feed.get('reflectors'), list):
        raise ValueError('not a nodes feed')

    def text(value, size):
        return ''.join(c for c in str(value or '') if c.isprintable()).strip()[:size]

    groups = []
    for item in feed['reflectors'][:8]:
        if not isinstance(item, dict) or not isinstance(item.get('nodes'), list):
            raise ValueError('not a nodes feed')
        nodes = [{'callsign': text(n.get('callsign'), 16) or '?',
                  'where': n.get('where') if n.get('where') in ('you', 'local', 'internet') else ''}
                 for n in item['nodes'] if isinstance(n, dict)]
        nodes.sort(key=lambda n: (n['where'] != 'you', n['callsign']))
        groups.append({'mode': text(item.get('mode'), 8), 'name': text(item.get('name'), 32),
                       'running': item.get('running') is not False,
                       'count': len(nodes), 'nodes': nodes[:NODES_SHOWN]})
    updated = feed.get('updated')
    # A time that is missing, not finite or in the future counts as unknown.
    known = isinstance(updated, (int, float)) and 0 < updated < time.time() + 86400
    return {'updated': updated if known else 0, 'reflectors': groups}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class ConnectedNodes:
    """Polls the reflector's connected-nodes feed in the background."""
    lock = threading.Lock()
    url, feed, fetched = '', None, 0.0

    @classmethod
    def poll(cls, url):
        feed = None
        try:
            with urllib.request.build_opener(NoRedirect).open(url, timeout=5) as response:
                feed = clean_nodes(json.loads(response.read(256 * 1024)))
        except (OSError, ValueError, RecursionError, http.client.HTTPException) as error:
            logging.debug('Connected nodes feed: %s', error)
        with cls.lock:
            if url != cls.url:
                cls.url, cls.feed, cls.fetched = url, None, 0.0
            if feed:
                cls.feed, cls.fetched = feed, time.time()

    @classmethod
    def run(cls):
        while True:
            try:
                url = hotspotconf.load().get('nodes_url')
                if url:
                    cls.poll(url)
            except Exception:  # This thread is never restarted, so nothing may end it.
                logging.exception('Connected nodes poll failed')
            time.sleep(NODES_SECONDS)

    @classmethod
    def status(cls, url):
        """None when no feed is set; otherwise the last feed, or no reflectors if it is too old."""
        if not url:
            return None
        with cls.lock:
            fresh = cls.feed and url == cls.url and time.time() - cls.fetched < NODES_STALE
            return cls.feed if fresh else {'updated': 0, 'reflectors': None}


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
                     'enabled': bool(settings.get('enabled')),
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
                     'nodes': ConnectedNodes.status(settings.get('nodes_url')),
                     'weather': weather_status()})
        data['pages'] = {'p25': reflector_page('P25', data['p25_tg'], settings),
                         'ysf': reflector_page('YSF', data['ysf_room'], settings),
                         'active': reflector_page(active.get('mode', 'P25'), active.get('tg'), settings)
                         if active and (active.get('group') or active.get('mode') == 'YSF') else ''}
        return data


def esc(value):
    return html.escape(str(value))


def percent(value):
    return f'{value:.1f}%' if isinstance(value, (int, float)) else '—'


def mhz(value):
    """Frequency in MHz with at least three decimals, e.g. 438.800 or 444.45625."""
    try:
        whole, _, part = f'{int(value) / 1e6:.6f}'.partition('.')
        return f'{whole}.{part.rstrip("0").ljust(3, "0")}' if int(value) else '—'
    except (ValueError, TypeError):
        return '—'


def call_time(value):
    try:
        return dt.datetime.fromisoformat(value.replace('Z', '+00:00')).astimezone().strftime('%H:%M:%S|%b %d')
    except (ValueError, TypeError, AttributeError):
        return '—|'


def call_seconds(call):
    """Seconds since an active call started, or None."""
    try:
        started = dt.datetime.fromisoformat(call['started'].replace('Z', '+00:00')).astimezone()
        return max(0, int(time.time() - started.timestamp()))
    except (ValueError, TypeError, AttributeError, KeyError):
        return None


def uptime(seconds):
    days, rest = divmod(int(seconds), 86400)
    return (f'{days}d ' if days else '') + f'{rest // 3600}h {rest % 3600 // 60}m'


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
                    '. No counties are set: add them in <a href="/config?next=weather#weather">Settings</a>.') + '</p>')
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
    return (f'<section class="panel weather"><h2>Weather Alerts</h2>{state}{"".join(rows)}'
            f'<small class="foot">{esc(checked)} · NWS via SkywarnDV · <a href="/config?next=weather#weather">Alert settings</a></small></section>')


def status(value):
    return f'<span class="status {"good" if value == "active" else "failed" if value == "failed" else "muted"}">{esc(value or "unknown")}</span>'


def gauge(label, value, detail, ratio=None):
    width = max(0, min(100, ratio or 0))
    return (f'<div class="gauge"><div><span>{esc(label)}</span><strong>{esc(value)}</strong></div>'
            f'<div class="meter"><i style="width:{width:.1f}%"></i></div><small>{esc(detail)}</small></div>')


def service_row(name, value):
    return f'<div class="service"><span>{esc(name)}</span>{value}</div>'


def step(label, value, detail='', page=''):
    link = (f'<a href="{esc(page)}" target="_blank" rel="noopener noreferrer">Reflector dashboard'
            '<span aria-hidden="true"> ↗</span><span class="hidden"> (opens in a new tab)</span></a>') if page else ''
    detail = '' if link and not detail else f'<small>{esc(detail)}</small>'
    return f'<div class="step"><small>{esc(label)}</small><strong>{esc(value)}</strong>{detail}{link}</div>'


def destination(call):
    if call.get('mode', 'P25') == 'YSF':
        return call.get('tg') or 'Not linked'
    return f"{'TG' if call.get('group') else 'ID'} {call.get('tg', '—')}"


def mode_label(data):
    return ' + '.join(m for m, on in (('P25', data.get('p25', True)), ('YSF', data.get('ysf'))) if on)


def render(data):
    """The live regions, as /status returns them for the 3 s refresh."""
    return ''.join(f'<div id="{name}">{part}</div>' for name, part in render_parts(data).items())


def lcd(data, active):
    """The amber radio display: callsign, frequency and system load."""
    rx, tx = mhz(data['rx']), mhz(data['tx'])
    sending = bool(active) and active['direction'] != 'RF'
    receiving = bool(active) and active['direction'] == 'RF'

    def digits(value):
        # The font's own full stop looks like a plus sign, so it is drawn as a square dot.
        return esc(value).replace('.', '<i class="dot">.</i>')

    if rx == tx:
        size = ' long' if len(rx) > 7 else ''
        freq = f'<div class="freq{size}"><b>{digits(rx)}</b><span>MHz simplex</span></div>'
    else:
        freq = (f'<div class="freq pair"><div><span>TX</span><b>{digits(tx)}</b></div>'
                f'<div><span>RX</span><b>{digits(rx)}</b></div></div>')
    cpu, temp, total, disk = data['cpu_percent'], data['temperature_c'], data['memory_total'], data['disk_total']
    ram_pct = 100 * data['memory_used'] / total if total else 0
    disk_pct = 100 * data['disk_used'] / disk if disk else 0
    info = ([] if data.get('enabled', True) else ['RF OFF']) + [mode_label(data)] + ([f"NAC {data['nac']}"] if data.get('p25', True) else []) + [f"ID {data['id']}"]
    return (f'<section class="lcd" aria-label="Radio and system"><div class="lcdtop"><strong class="call">{esc(data["callsign"])}</strong>'
            f'<span class="info">{esc(" · ".join(info))}</span>'
            f'<span class="lamps"><span class="lamp{" on" if sending else ""}">TX</span>'
            f'<span class="lamp{" on" if receiving else ""}">RX</span></span></div>{freq}'
            '<div class="gauges">' + gauge('CPU', percent(cpu), 'load ' + ' '.join(data['load']), cpu)
            + gauge('RAM', f'{ram_pct:.0f}%', f"{data['memory_used']/2**20:.0f} / {total/2**20:.0f} MiB", ram_pct)
            + gauge('DISK', f'{disk_pct:.0f}%', f"{data['disk_used']/2**30:.1f} / {disk/2**30:.1f} GiB", disk_pct)
            + f'<div class="gauge temp"><strong>{f"{temp:.1f} °C" if temp is not None else "No temperature"}</strong>'
            f'<span>up {esc(uptime(data["uptime"]))}</span></div></div></section>')


def on_air(data, active):
    """The current call as a route from caller to destination, or what the hotspot is linked to."""
    pages = data.get('pages') or {}
    if not active:
        steps = ''
        if data.get('p25', True):
            tg = data.get('p25_tg')
            steps += step('P25 linked', f'TG {tg}' if tg else 'Not linked', data.get('p25_tg_name') or '', pages.get('p25'))
        if data.get('ysf'):
            steps += step('YSF room', data.get('ysf_room') or 'Not linked', page=pages.get('ysf'))
        state = 'Idle, listening' if data.get('enabled', True) else 'RF is off'
        return (f'<section class="panel air"><div class="head"><h2>On Air</h2><span>{state}</span></div>'
                f'<div class="steps">{steps}</div></section>')
    mode = active.get('mode', 'P25')
    ident = active.get('id')
    caller = step('Caller', active['station'], (f'ID {ident}' if mode == 'P25' else str(ident)) if ident else '')
    group = 'YSF room' if mode == 'YSF' else ('Talkgroup' if active.get('group') else 'Private call')
    target = step(group, destination(active), page=pages.get('active'))
    hotspot = step('This hotspot', mode, data['hostname'])
    if active['direction'] == 'RF':
        state = 'Receiving RF'
        route = caller + step('Received on', mhz(data['rx']) + ' MHz') + hotspot + target
    else:
        state = 'Transmitting RF'
        route = caller + target + hotspot + step('Transmitted on', mhz(data['tx']) + ' MHz')
    seconds = call_seconds(active)
    state += '' if seconds is None else f' · {seconds} s'
    return (f'<section class="panel air live"><div class="head"><h2>On Air</h2><span>{esc(state)}</span></div>'
            f'<div class="steps">{route}</div></section>')


def history_panel(calls):
    rows = []
    for call in calls:
        duration, mode = call.get('duration'), call.get('mode', 'P25')
        clock, _, day = call_time(call.get('started')).partition('|')
        lost = '<small>signal lost</small>' if call.get('result') == 'lost' else ''
        ident = call.get('id') or '—'
        rows.append(f'<tr><th scope="row">{esc(call.get("station", "—"))}<small>{esc(f"ID {ident}" if mode == "P25" else ident)}</small></th>'
                    f'<td><b class="mode {"ysf" if mode == "YSF" else "p25"}">{esc(mode)}</b></td><td>{esc(destination(call))}</td>'
                    f'<td>{esc("Net" if call.get("direction") == "Network" else call.get("direction", "—"))}</td>'
                    f'<td>{esc(f"{duration:.1f}s" if isinstance(duration, (int, float)) else "—")}{lost}</td>'
                    f'<td>{esc(percent(call.get("loss")))}</td><td>{esc(percent(call.get("ber")))}</td>'
                    f'<td>{esc(clock)}<small>{esc(day)}</small></td></tr>')
    body = ''.join(rows) or '<tr><td colspan="8" class="empty">No calls recorded yet.</td></tr>'
    heads = ''.join(f'<th scope="col">{h}</th>' for h in ('Callsign', 'Mode', 'Target', 'Source', 'Duration', 'Loss', 'BER', 'Time'))
    return ('<section class="panel"><h2>Recent Activity</h2><div class="table" tabindex="0" role="region" aria-label="Recent activity">'
            f'<table><thead><tr>{heads}</tr></thead><tbody>{body}</tbody></table></div></section>')


def nodes_panel(nodes):
    """Who is linked to the reflector; empty unless a feed address is set."""
    if nodes is None:
        return ''
    if nodes['reflectors'] is None:
        body = '<p class="hint">The reflector’s list is unavailable. Trying again every few seconds.</p>'
    else:
        body = ''
        for group in nodes['reflectors']:
            kind = 'ysf' if group['mode'] == 'YSF' else 'p25'
            count = f"{group['count']} connected" if group['running'] else 'Reflector not running'
            rows = ''.join(service_row(n['callsign'], f'<small>{WHERE.get(n["where"], "")}</small>') for n in group['nodes'])
            if group['count'] > len(group['nodes']):
                rows += f'<p class="hint">and {group["count"] - len(group["nodes"])} more</p>'
            body += (f'<div class="nodes"><div class="head"><h3><b class="mode {kind}">{esc(group["mode"])}</b> {esc(group["name"])}</h3>'
                     f'<span>{count}</span></div>{rows}</div>')
        body = body or '<p class="hint">The reflector lists no nodes.</p>'
        if nodes['updated'] and time.time() - nodes['updated'] > 300:
            body += f'<small class="foot">List last updated {esc(time.strftime("%b %d %H:%M", time.localtime(nodes["updated"])))}</small>'
    return f'<section class="panel nodespanel"><h2>Connected Nodes</h2>{body}</section>'


WHERE = {'you': 'This hotspot', 'local': 'Local network', 'internet': 'Internet'}


def side_panels(data):
    services = data['services']
    p25, ysf = data.get('p25', True), data.get('ysf')
    units = ([('mmdvmhost', 'MMDVM Host')] + ([('p25gateway', 'P25 Gateway')] if p25 else [])
             + ([('ysfgateway', 'YSF Gateway')] if ysf else []) + [('mosquitto', 'MQTT broker'), ('p25-oled', 'OLED display')])
    rows = ''.join(service_row(name, status(services.get(unit))) for unit, name in units)
    acked = data['oled_ack'] and time.time() - data['oled_ack'] < 30
    rows += service_row('OLED bridge', f'<span class="status {"good" if acked else "muted"}">{"responding" if acked else "waiting"}</span>')
    details = []
    if p25:
        details += [('P25 startup talkgroup', f"TG {data['tg']}" + (f" · {data['tg_name']}" if data['tg_name'] else '')),
                    ('P25 reflector', data['reflector'])]
    if ysf:
        details.append(('YSF startup room', data.get('ysf_startup') or '—'))
    details += [('Modem', data['port']), ('OLED acknowledgements', data['oled_messages']), ('Address', f"{data['ip']}:8080")]
    return (nodes_panel(data.get('nodes')) + weather_panel(data.get('weather')) + f'<section class="panel"><h2>Services</h2>{rows}</section>'
            '<section class="panel"><h2>Details</h2>' + ''.join(service_row(k, f'<strong>{esc(v)}</strong>') for k, v in details) + '</section>')


def render_parts(data):
    active = data['active']
    live = data['mqtt']
    return {'live-status': f'<span class="led{" on" if live else ""}"></span>{"Live telemetry" if live else "MQTT disconnected"}',
            'live-top': lcd(data, active) + on_air(data, active),
            'live-bottom': history_panel(data['calls']),
            'live-side': side_panels(data)}


CSS = '''@font-face{font-family:Doto;src:url(/doto.woff) format("woff");font-weight:900;font-display:swap}
:root{color-scheme:dark;--bg:#0f1013;--panel:#1b1d21;--line:#32363d;--edge:#59606b;--text:#eceef1;--sub:#a4abb5;--amber:#ffb347;--amber2:#d9933a;--blue:#7db8ff;--good:#6fdca2;--bad:#ff9d8f;--lcd:Doto,ui-monospace,Consolas,monospace;--mono:ui-monospace,Consolas,monospace}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:15px/1.45 system-ui,sans-serif}h1,h2,p{margin:0}a{color:var(--amber)}a:hover{color:#ffd28d}small{font-size:12px;color:var(--sub)}
:focus-visible{outline:2px solid var(--amber);outline-offset:2px}
.nav{background:#17191d;border-bottom:1px solid var(--line)}.nav>div{max-width:1240px;margin:auto;padding:8px 20px;display:flex;flex-wrap:wrap;align-items:center;gap:4px 14px}.brand{font:900 25px/1 var(--lcd);color:var(--amber);white-space:nowrap}
.nav nav{display:flex;gap:4px}.nav nav a{color:var(--text);text-decoration:none;padding:11px 14px;border-radius:6px}.nav nav a:hover{background:#24272d}.nav nav a[aria-current]{background:#31353c}.nav .right{margin-left:auto;display:flex;align-items:center;gap:16px;font-size:13px}.nav .right a,.nav .right button{color:var(--text)}
#live-status{display:flex;align-items:center;gap:7px}.led{width:8px;height:8px;border-radius:50%;background:var(--bad)}.led.on{background:#4fd08a}
main{max-width:1240px;margin:auto;padding:18px 20px 28px}.dash{display:grid;grid-template-columns:minmax(0,1fr) 340px;gap:16px;align-items:start}.col,#live-top,#live-side{display:flex;flex-direction:column;gap:16px;min-width:0}#live-bottom{min-width:0}
.hidden{position:absolute;width:1px;height:1px;overflow:hidden;clip-path:inset(50%)}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:18px;min-width:0}.panel h2{font-size:17px;margin-bottom:12px}
.lcd{background:#1c1204;border:7px solid #2b2e34;border-radius:12px;box-shadow:inset 0 0 40px rgba(255,150,30,.14);color:var(--amber);padding:20px 24px;display:flex;flex-direction:column;gap:16px}.lcdtop{display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px 20px}.call{font:900 30px/1 var(--lcd)}.info{font:14px var(--mono);color:var(--amber2)}
.lamps{display:flex;gap:8px}.lamp{font:700 14px/1 var(--mono);padding:5px 10px;border:1px solid #9b6a29;border-radius:3px;color:var(--amber2)}.lamp.on{background:var(--amber);border-color:var(--amber);color:#1c1204}
.freq{display:flex;flex-wrap:wrap;align-items:baseline;gap:4px 18px}.freq b{font:900 clamp(56px,18vw,92px)/1 var(--lcd);letter-spacing:-.02em;white-space:nowrap}.freq span{font:900 26px/1 var(--lcd)}.freq.long b{font-size:clamp(42px,13vw,84px)}.freq.pair{gap:14px 36px}.freq.pair>div{display:flex;align-items:baseline;gap:12px}.freq.pair b{font-size:clamp(38px,11.5vw,58px)}
.dot{display:inline-block;width:.15em;height:.15em;margin:0 .13em 0 .11em;background:currentColor;overflow:hidden;font-style:normal;text-indent:1em}
.gauges{display:flex;flex-wrap:wrap;gap:14px 26px;border-top:1px solid #5c3f14;padding-top:14px;font:14px var(--mono)}.gauge{flex:1 1 130px;min-width:0}.gauge>div:first-child{display:flex;justify-content:space-between}.gauge span,.gauge small{color:var(--amber2)}.gauge strong{font-weight:400}.gauge.temp strong,.gauge.temp span{display:block;line-height:1.5}.meter{height:5px;background:#46300f;margin:6px 0 4px}.meter i{display:block;height:5px;background:var(--amber)}
.head{display:flex;justify-content:space-between;align-items:baseline;gap:12px}.head span{font-size:14px;color:var(--sub)}.live .head span{color:var(--amber);font-weight:700}.steps{display:flex;flex-wrap:wrap;gap:14px}.step{flex:1 1 150px;min-width:0;border-top:3px solid var(--edge);padding-top:12px;overflow-wrap:anywhere}.live .step{border-color:var(--amber)}.step small{display:block;min-height:1.45em}.step a{display:inline-block;font-size:13px;padding:4px 0}.step strong{display:block;font-size:20px;line-height:1.3}
.table{overflow:auto;max-height:520px}table{width:100%;min-width:640px;border-collapse:separate;border-spacing:0;text-align:left;font-size:14px;font-variant-numeric:tabular-nums;white-space:nowrap}thead th{position:sticky;top:0;background:var(--panel);color:var(--sub);font-size:13px;font-weight:600;padding:8px 10px;border-bottom:1px solid var(--edge)}tbody th,tbody td{padding:9px 10px;border-bottom:1px solid #2b2f35}tbody tr:last-child>*{border-bottom:0}td small,th small{display:block;font-weight:400}.empty{color:var(--sub)}
.mode{font-weight:700}.mode.p25{color:var(--blue)}.mode.ysf{color:var(--amber)}
.service{display:flex;justify-content:space-between;gap:12px;padding:9px 0;border-bottom:1px solid #2b2f35;font-size:14px}.service:last-child{border:0;padding-bottom:0}.service strong{text-align:right;overflow-wrap:anywhere;min-width:0}.service>span:first-child{flex:none;max-width:60%}.status{font-weight:700;text-transform:capitalize}.good{color:var(--good)}.muted{color:var(--sub)}.failed{color:var(--bad)}
.weather .alert{display:flex;justify-content:space-between;align-items:center;gap:12px;padding:12px 14px;margin:0 0 8px;background:#2a2d33;border-radius:6px}.alert small{display:block;color:inherit}.alert span{font-size:13px;white-space:nowrap}.alert.sev2{background:#3a2908;color:#ffd28d}.alert.sev3{background:#4c2706;color:#ffcfa0}.alert.sev4{background:#5a1a13;color:#ffd0c8}.alert.quiet{background:#24262b;color:var(--sub)}.weather .onair{color:var(--amber);font-weight:700;margin-bottom:8px}.weather .waiting{margin-bottom:8px}.weather .foot{display:block;margin-top:10px;font-size:13px}
.linkrow{display:flex;flex-wrap:wrap;gap:10px}.linkrow+.linkrow{margin-top:18px}.linkrow label{flex:1 0 100%;margin:0 0 -5px}.linkrow input[name=target]{flex:1 1 150px;width:auto;min-width:0;margin:0}.linkrow small{flex:1 0 100%}
.nodes+.nodes{margin-top:16px}.nodes h3{margin:0;font-size:14px;font-weight:600;overflow-wrap:anywhere}.nodes .head span{font-size:13px;white-space:nowrap}
footer{color:var(--sub);text-align:center;font-size:13px;padding:0 20px 24px}
label{display:block;margin:0 0 14px;color:var(--sub);font-size:13px}label small{display:block;margin-top:4px}input,select,textarea{display:block;width:100%;min-height:44px;margin-top:5px;padding:9px 12px;background:#111316;color:var(--text);border:1px solid var(--edge);border-radius:6px;font:inherit;font-size:15px}textarea{font:13px var(--mono)}input::placeholder{color:#8f97a2;opacity:1}
.check{display:flex;gap:10px;align-items:flex-start}.check input{flex:none;width:18px;min-height:0;height:18px;margin:2px 0 0;accent-color:var(--amber)}.check span{color:var(--text);font-size:14px}.bad input,.bad select,.bad textarea{border-color:var(--bad)}.error,label small.error{color:var(--bad)}
.banner{background:#12301f;border:1px solid #2f6b4a;border-radius:8px;padding:12px 16px;margin:0 0 16px}.banner.error{background:#3a1b16;border-color:#7b3d33;color:#ffd0c8}
button{min-height:44px;background:var(--amber);color:#231500;border:1px solid transparent;border-radius:6px;padding:0 18px;font:700 15px system-ui,sans-serif;cursor:pointer}button:hover{background:#ffc573}button.secondary{background:transparent;color:var(--text);border-color:var(--edge);font-weight:400}button.secondary:hover{background:#2a2d33}button.link{background:none;border:0;padding:0;font-weight:400;font-size:13px;text-decoration:underline}
.settings{display:flex;flex-direction:column;gap:16px}.settings h1{font-size:26px}.settings .banner{margin:0}.sub{font-weight:400;font-size:16px;color:var(--sub)}.grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:16px}.ids,.actions{margin-top:16px}.actions{display:flex;align-items:center;gap:16px;flex-wrap:wrap}.actions .hint{flex:1 1 260px}.hint{color:var(--sub);font-size:13px}.panel>.hint{margin-bottom:10px}.panel>.banner{margin-bottom:12px}p.error{margin-bottom:10px}.narrow{max-width:460px;width:100%}.weatherform .grid .panel{background:#15171a}.cols{display:grid;grid-template-columns:1fr 1fr;gap:0 14px}details{margin-top:6px}summary{cursor:pointer;color:var(--amber);margin-bottom:12px}
pre,code{background:#0b0c0e;border-radius:4px;padding:2px 6px}pre{padding:10px 12px}.updates{list-style:none;padding:0;margin:0 0 12px}.updates li{margin:0 0 8px}.updates .part{display:inline-block;min-width:90px;color:var(--sub)}.notes{white-space:pre-wrap;font-size:12px;max-height:240px;overflow:auto}
@media(max-width:900px){.dash{display:flex;flex-direction:column;align-items:stretch}.col{display:contents}#live-side{display:contents}#live-top{order:1}.links{order:2}.nodespanel,.weather{order:3}#live-bottom{order:4}#live-side>.panel:not(.weather,.nodespanel){order:5}}
@media(max-width:700px){.nav>div,main{padding-left:12px;padding-right:12px}.nav nav a{padding:11px 10px}.lcd{padding:16px}.grid,.cols{grid-template-columns:minmax(0,1fr)}}'''


def head(title):
    return ('<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{esc(title)}</title><style>{CSS}</style></head><body>')


def nav(current, csrf='', live=''):
    """Top bar. csrf is set only when signed in; live is the refreshed telemetry state."""
    # Signed in, a plain #updates link jumps without reloading, which keeps unsaved settings.
    updates = '/config#updates' if csrf else '/config?next=updates#updates'
    links = ''.join(f'<a href="{url}"{" aria-current=page" if key == current else ""}>{text}</a>' for key, url, text in
                    (('dashboard', '/', 'Dashboard'), ('settings', '/config', 'Settings'), ('updates', updates, 'Updates')))
    sign = (f'<form method="post" action="/logout"><input type="hidden" name="csrf" value="{esc(csrf)}">'
            '<button class="link">Sign out</button></form>' if csrf else
            '<a href="/config?next=/">Sign in</a>' if current == 'dashboard' else '')
    live = f'<div id="live-status">{live}</div>' if live else ''
    return (f'<header class="nav"><div><div class="brand">WYSE HOTSPOT</div><nav aria-label="Main">{links}</nav>'
            f'<div class="right">{live}{sign}</div></div></header>')


# Only the live regions are replaced on refresh, and only when they changed, so a search typed
# into the link manager and the activity list's scroll position survive.
REFRESH = '''<script>const regions=["live-status","live-top","live-bottom","live-side"];
async function refresh(){try{const r=await fetch("/status",{cache:"no-store"});if(!r.ok)throw 0;
const t=document.createElement("div");t.innerHTML=await r.text();
for(const id of regions){const n=t.querySelector("#"+id),o=document.getElementById(id);
if(!n||n.innerHTML===o.innerHTML)continue;const s=o.querySelector(".table"),x=s?s.scrollLeft:0,y=s?s.scrollTop:0;
o.innerHTML=n.innerHTML;const m=o.querySelector(".table");if(m){m.scrollLeft=x;m.scrollTop=y}}}
catch(e){document.getElementById("live-status").innerHTML='<span class="led"></span>No answer from hotspot'}
setTimeout(refresh,3000)}setTimeout(refresh,3000);
setTimeout(()=>document.querySelectorAll(".links .banner").forEach(b=>b.remove()),10000)</script>'''


def page(data, links='', csrf=''):
    parts = render_parts(data)
    return (head('Wyse hotspot') + nav('dashboard', csrf, parts['live-status']) +
            '<main class="dash" id="dashboard"><h1 class="hidden">Hotspot dashboard</h1>'
            f'<div class="col"><div id="live-top">{parts["live-top"]}</div><div id="live-bottom">{parts["live-bottom"]}</div></div>'
            f'<div class="col">{links}<div id="live-side">{parts["live-side"]}</div></div></main>'
            f'<footer>{esc(data["hostname"])} · {esc(data["ip"])}:8080 · Refreshes every 3 seconds</footer>{REFRESH}</body></html>')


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
               'p25_enabled', 'tg', 'tg_name', 'reflector_host', 'reflector_port', 'nodes_url', 'radio_ids',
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


def reflector_page(mode, target, settings):
    """The public dashboard page registered for a talkgroup or YSF room name, or ''."""
    data = cached_json(PAGE_LINKS)
    links = data.get(mode.lower()) if isinstance(data, dict) else None
    if not target or not isinstance(links, dict):
        return ''
    if mode == 'YSF':
        name = str(target).strip().upper()
        found = {links.get(ident) for ident, room, _ in ysf_catalog() if room.upper()[:16].strip() == name[:16].strip()}
        url = found.pop() if len(found) == 1 else ''  # Rooms sharing a name cannot be told apart.
    else:
        if settings.get('parrot', True) and str(target) == str(hotspotconf.PARROT_TG):
            return ''
        if settings.get('reflector_host') and str(target) == str(settings.get('tg')):
            # A private reflector may reuse a listed talkgroup number, so its name must match too.
            listed = cached_json(P25_NAMES)
            names = {str(r.get('designator')): str(r.get('name') or '') for r in
                     (listed.get('reflectors', []) if isinstance(listed, dict) else []) if isinstance(r, dict)}
            if names.get(str(target), '').casefold() != str(settings.get('tg_name') or '').casefold() or not settings.get('tg_name'):
                return ''
        url = links.get(str(target))
    return url if isinstance(url, str) and url.lower().startswith(('http://', 'https://')) else ''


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
        return ('<section class="panel links" id="links"><h2>Link Manager</h2><p class="hint">'
                '<a href="/config?next=/">Sign in</a> to change the P25 talkgroup or YSF room.</p></section>')
    note = f'<p class="banner{" error" if message.startswith("!") else ""}">{esc(message.lstrip("!"))}</p>' if message else ''
    rows = ''
    csrf = f'<input type="hidden" name="csrf" value="{esc(session["csrf"])}">'
    if data.get('p25', True):
        options = ''.join(f'<option value="{tg}">{esc(name or "TG " + str(tg))}</option>'
                          for tg, name in sorted(p25_names(settings).items()))
        rows += (f'<form method="post" action="/link" class="linkrow">{csrf}<input type="hidden" name="mode" value="p25">'
                 '<label for="p25-target"><b class="mode p25">P25</b> talkgroup</label>'
                 '<input id="p25-target" name="target" list="p25-list" placeholder="Name or number" autocomplete="off" required>'
                 f'<datalist id="p25-list">{options}</datalist>'
                 '<button name="action" value="link">Link</button>'
                 f'<button name="action" value="unlink" class="secondary" formnovalidate>Back to TG {esc(settings["tg"])}</button>'
                 f'<small>TG {esc(settings["tg"])} stays linked. Another talkgroup drops after 2 minutes without traffic.</small></form>')
    if data.get('ysf'):
        options = ''.join(f'<option value="{esc(ident)}">{esc(name)} · {esc(desc)}</option>'
                          for ident, name, desc in link_rooms(settings))
        rows += (f'<form method="post" action="/link" class="linkrow">{csrf}<input type="hidden" name="mode" value="ysf">'
                 '<label for="ysf-target"><b class="mode ysf">YSF</b> room</label>'
                 '<input id="ysf-target" name="target" list="ysf-list" placeholder="Name or number" autocomplete="off" required>'
                 f'<datalist id="ysf-list">{options}</datalist>'
                 '<button name="action" value="link">Link</button>'
                 '<button name="action" value="unlink" class="secondary" formnovalidate>Unlink</button>'
                 f'<small>Restarting the gateway returns to the startup room, {esc(settings.get("ysf_startup") or "none")}.</small></form>')
    return f'<section class="panel links" id="links"><h2>Link Manager</h2>{note}{rows}</section>'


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
    return head(title) + f'{body}</main>{script}</body></html>'


def config_header(signed_in=False, csrf=''):
    return (nav('settings', csrf if signed_in else '') +
            f'<main class="settings"><h1>Settings <span class="sub">{esc(socket.gethostname())}</span></h1>')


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
            + text('nodes_url', 'Connected nodes feed',
                   'Optional web address of a reflector’s node list, for the Connected Nodes panel; blank hides it', inputmode='url')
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
              'd.innerHTML="Sign in again to see how the update went: <a href=\'/config?next=updates#updates\'>Settings</a>.";return}'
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

    threading.Thread(target=ConnectedNodes.run, daemon=True).start()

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

        def font(self):
            try:
                raw = FONT_FILE.read_bytes()
            except OSError:
                self.send_error(404)  # The page falls back to a monospace font.
                return
            self.send_response(200)
            self.send_header('Content-Type', 'font/woff')
            self.send_header('Content-Length', str(len(raw)))
            self.send_header('Cache-Control', 'public, max-age=604800')
            self.send_header('X-Content-Type-Options', 'nosniff')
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
                    self.reply(page(data, link_manager(data, session, hotspotconf.load(), message),
                                    session['csrf'] if session else ''))
            elif path == '/doto.woff':
                self.font()
            elif path == '/config':
                session = self.session()
                if not session or not Sessions.password_hash():
                    self.reply(login_page(next_url=RETURN_TO.get(parse_qs(query).get('next', [''])[0], '/config')))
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
                next_url = form.get('next') if form.get('next') in RETURN_TO.values() else '/config'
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
