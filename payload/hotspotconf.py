"""Shared settings model for the Wyse P25/YSF hotspot.

Used by p25-hotspot-setup (interactive), the web dashboard (form checks only)
and p25-hotspot-apply (root helper that writes files and restarts services).
Every value that reaches an ini template passes through validate() first.
"""
import configparser
import json
import os
import re
import stat
import subprocess
from decimal import Decimal, InvalidOperation
from pathlib import Path

CONFIG = Path(os.environ.get('P25_HOTSPOT_CONFIG', '/etc/p25-hotspot'))
SETTINGS = CONFIG / 'settings.json'
RADIO_IDS = CONFIG / 'local-radio-ids.csv'
# Reflector lists downloaded by p25-hotspot-hosts-update.
HOSTS = Path(os.environ.get('P25_HOTSPOT_HOSTS', '/var/lib/p25-hotspot-hosts'))
# Used for a talkgroup with no address of its own until the downloaded list exists
# (the first minutes after a fresh install).
P25_SEED = {10100: ('World Wide', 'dvgateway.m1geo.com', 41000)}
P25_SERVICE = 'p25gateway.service'
YSF_SERVICE = 'ysfgateway.service'
# Local echo test: P25Gateway sends PARROT_TG to P25Parrot and YSFGateway offers the
# "ZZ Parrot" room (YSF_PARROT_ID) from YSFParrot, each on its own loopback port.
P25_PARROT_SERVICE = 'p25-hotspot-p25parrot.service'
YSF_PARROT_SERVICE = 'p25-hotspot-ysfparrot.service'
P25_PARROT_PORT = 42011
YSF_PARROT_PORT = 42012
PARROT_TG = 10
YSF_PARROT_ID = '00001'
SERVICES = ('mmdvmhost.service', P25_SERVICE, YSF_SERVICE, P25_PARROT_SERVICE, YSF_PARROT_SERVICE)
OLED_SERVICE = 'p25-oled.service'
FLAGS = ('duplex', 'oled', 'enabled', 'p25_enabled', 'ysf_enabled', 'p25_any_id', 'ysf_self_only', 'parrot')
BAUDS = ('115200', '460800', '500000')
MAX_RADIO_IDS = 500

DEFAULTS = {
    'callsign': 'N0CALL', 'radio_id': '1234567', 'duplex': False,
    'rx': 438800000, 'tx': 438800000, 'nac': '293',
    'modem': '', 'baud': '115200',
    'tx_invert': '1', 'rx_invert': '0', 'ptt_invert': '0', 'tx_delay': '100',
    'rx_offset': '0', 'tx_offset': '0', 'rx_level': '50', 'tx_level': '50',
    'oled': False, 'enabled': False,
    # A blank reflector address means "look the talkgroup up in the downloaded list".
    'tg': '10100', 'tg_name': '',
    'reflector_host': '', 'reflector_port': '',
    # Address of a reflector's connected-nodes feed (see README); blank hides the dashboard panel.
    'nodes_url': '',
    'radio_ids': [],
    'p25_enabled': True, 'ysf_enabled': False,
    # Open access: any P25 unit ID (MMDVM-Host OverrideUIDCheck), and YSF from own callsign only (SelfOnly).
    'p25_any_id': False, 'ysf_self_only': False,
    # Local parrot (echo test) on P25 TG 10 and the YSF "ZZ Parrot" room.
    'parrot': True,
    'ysf_startup': '', 'ysf_revert': '0', 'ysf_tx_level': '50',
}

# YSF room names as YSFGateway matches them: "CC-Name", at most 16 characters.
YSF_ROOM = r'[A-Za-z0-9][A-Za-z0-9 #()./:_+-]{0,15}'


NODES_URL = r'https?://[A-Za-z0-9.-]{1,253}(:[0-9]{1,5})?(/[A-Za-z0-9._~/-]{0,200})?'

# Modem keys in MMDVM-Host.ini: field -> (ini key, pattern).
MODEM_FIELDS = {
    'tx_invert': ('TXInvert', r'[01]'),
    'rx_invert': ('RXInvert', r'[01]'),
    'ptt_invert': ('PTTInvert', r'[01]'),
    'tx_delay': ('TXDelay', r'[0-9]{1,3}'),
    'rx_offset': ('RXOffset', r'-?[0-9]{1,5}'),
    'tx_offset': ('TXOffset', r'-?[0-9]{1,5}'),
    'rx_level': ('RXLevel', r'[0-9]{1,2}|100'),
    'tx_level': ('P25TXLevel', r'[0-9]{1,2}|100'),
}

HOSTNAME = re.compile(r'(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?'
                      r'(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*', re.ASCII)


def modem_ports():
    dev = Path('/dev')
    ports = {}
    for pattern in ('serial/by-id/*', 'serial/by-path/*', 'ttyUSB*', 'ttyACM*'):
        for candidate in sorted(dev.glob(pattern)):
            try:
                resolved = candidate.resolve()
                if (re.fullmatch(r'/dev/tty(?:USB|ACM)[0-9]+', str(resolved))
                        and stat.S_ISCHR(resolved.stat().st_mode)):
                    ports.setdefault(resolved, str(candidate))
            except OSError:
                continue
    return list(ports.values())


def mhz(hz):
    return format(Decimal(int(hz)) / 1_000_000, 'f').rstrip('0').rstrip('.') if hz else ''


def _from_ini():
    """Values from an existing MMDVM-Host.ini, for systems set up before settings.json."""
    ini = configparser.ConfigParser(interpolation=None)
    ini.read(CONFIG / 'MMDVM-Host.ini')
    found = {}

    def take(field, section, key, convert=str):
        if ini.has_option(section, key):
            try:
                found[field] = convert(ini.get(section, key))
            except ValueError:
                pass

    take('callsign', 'General', 'Callsign')
    take('radio_id', 'General', 'Id')
    take('duplex', 'General', 'Duplex', lambda v: v.strip() == '1')
    take('rx', 'Modem', 'RXFrequency', int)
    take('tx', 'Modem', 'TXFrequency', int)
    take('nac', 'P25', 'NAC')
    take('p25_any_id', 'P25', 'OverrideUIDCheck', lambda v: v.strip() == '1')
    take('ysf_self_only', 'System Fusion', 'SelfOnly', lambda v: v.strip() == '1')
    take('modem', 'Modem', 'UARTPort')
    take('baud', 'Modem', 'UARTSpeed')
    for field, (key, _) in MODEM_FIELDS.items():
        take(field, 'Modem', key)
    gw = configparser.ConfigParser(interpolation=None)
    gw.read(CONFIG / 'P25Gateway.ini')
    if gw.has_option('Network', 'Static'):
        static = gw.get('Network', 'Static').split(',')[0].strip()
        if static.isdigit():
            found['tg'] = static
    return found


def _radio_ids_from_csv():
    rows = []
    try:
        for line in RADIO_IDS.read_text(encoding='utf-8').splitlines():
            parts = [p.strip() for p in line.split(',')]
            if parts and parts[0].isdigit():
                rows.append([parts[0], parts[1] if len(parts) > 1 else '', parts[2] if len(parts) > 2 else ''])
    except OSError:
        pass
    return rows


def load():
    values = json.loads(json.dumps(DEFAULTS))
    values.update(_from_ini())
    csv_rows = _radio_ids_from_csv()
    if csv_rows:
        values['radio_ids'] = csv_rows
    values['oled'] = (CONFIG / 'oled-enabled').exists()
    values['enabled'] = (CONFIG / 'enabled').exists()
    try:
        saved = json.loads(SETTINGS.read_text(encoding='utf-8'))
        if isinstance(saved, dict):
            values.update({k: v for k, v in saved.items() if k in DEFAULTS and k not in ('oled', 'enabled')})
    except (OSError, ValueError):
        pass
    return values


def form_values(values):
    """Settings as the strings a form (or the setup prompts) would supply."""
    form = {k: v for k, v in values.items() if isinstance(v, str)}
    form['rx'] = mhz(values['rx'])
    form['tx'] = mhz(values['tx'])
    for flag in FLAGS:
        form[flag] = 'on' if values.get(flag) else ''
    form['radio_ids'] = '\n'.join(','.join(row).rstrip(',') for row in values.get('radio_ids', []))
    return form


def _frequency(text):
    try:
        value = Decimal(text)
    except InvalidOperation:
        return None
    if not re.fullmatch(r'[0-9]{1,4}(\.[0-9]{1,6})?', text, re.ASCII):
        return None
    hz = int(value * 1_000_000)
    return hz if 0 < hz <= 0xffffffff else None


def validate(form, ports, current_modem=''):
    """Check submitted strings. Returns (values, errors); errors maps field -> message."""
    def get(name):
        value = form.get(name, '')
        return value.strip() if isinstance(value, str) else ''

    errors = {}
    values = {}

    def field(name, pattern, message, transform=lambda v: v):
        value = get(name)
        if re.fullmatch(pattern, value, re.ASCII):
            values[name] = transform(value)
        else:
            errors[name] = message

    field('callsign', r'[A-Za-z0-9]{3,8}', 'Use 3–8 letters and digits.', str.upper)
    field('radio_id', r'[1-9][0-9]{0,7}', 'Enter a P25 unit ID from 1 to 16777215.')
    if 'radio_id' in values and int(values['radio_id']) > 16777215:
        errors['radio_id'] = 'Enter a P25 unit ID from 1 to 16777215.'
    field('nac', r'[0-9A-Fa-f]{3}', 'Enter three hexadecimal digits, e.g. 293.', str.upper)
    values['duplex'] = get('duplex') in ('on', '1', 'true', 'yes')
    values['oled'] = get('oled') in ('on', '1', 'true', 'yes')
    values['enabled'] = get('enabled') in ('on', '1', 'true', 'yes')
    values['p25_enabled'] = get('p25_enabled') in ('on', '1', 'true', 'yes')
    values['ysf_enabled'] = get('ysf_enabled') in ('on', '1', 'true', 'yes')
    values['p25_any_id'] = get('p25_any_id') in ('on', '1', 'true', 'yes')
    values['ysf_self_only'] = get('ysf_self_only') in ('on', '1', 'true', 'yes')
    values['parrot'] = get('parrot') in ('on', '1', 'true', 'yes')
    if not (values['p25_enabled'] or values['ysf_enabled']):
        errors['p25_enabled'] = 'Turn on P25, YSF or both.'

    rx = _frequency(get('rx'))
    if rx is None:
        errors['rx'] = 'Enter a frequency in MHz, e.g. 438.800.'
    else:
        values['rx'] = rx
    if values['duplex']:
        tx = _frequency(get('tx'))
        if tx is None:
            errors['tx'] = 'Enter a frequency in MHz, e.g. 449.455.'
        elif rx is not None and tx == rx:
            errors['tx'] = 'Duplex needs different RX and TX frequencies.'
        else:
            values['tx'] = tx
    elif rx is not None:
        values['tx'] = rx

    modem = get('modem')
    if modem in ports or (modem and modem == current_modem):
        values['modem'] = modem
    else:
        errors['modem'] = 'Select a detected USB serial modem.'
    if get('baud') in BAUDS:
        values['baud'] = get('baud')
    else:
        errors['baud'] = 'Select a supported baud rate.'
    for name, (key, pattern) in MODEM_FIELDS.items():
        field(name, pattern, f'Invalid {key} value.')

    field('tg', r'[1-9][0-9]{0,4}', 'Enter a talkgroup from 1 to 65535.')
    if 'tg' in values and int(values['tg']) > 65535:
        errors['tg'] = 'Enter a talkgroup from 1 to 65535.'
    field('tg_name', r'(?:[A-Za-z0-9][A-Za-z0-9 ._-]{0,15})?', 'Use up to 16 letters, digits, spaces, dots, dashes or underscores.')
    host = get('reflector_host')
    if host == '' or HOSTNAME.fullmatch(host):
        values['reflector_host'] = host
    else:
        errors['reflector_host'] = 'Enter an IPv4 address or hostname, or leave it blank to use the reflector list.'
    if host:
        field('reflector_port', r'[1-9][0-9]{0,4}', 'Enter a UDP port from 1 to 65535.')
        if 'reflector_port' in values and int(values['reflector_port']) > 65535:
            errors['reflector_port'] = 'Enter a UDP port from 1 to 65535.'
    else:
        values['reflector_port'] = ''
        if ('tg' in values and values['p25_enabled'] and int(values['tg']) not in listed_talkgroups()
                and 'reflector_host' not in errors):
            errors['reflector_host'] = (f"TG {values['tg']} is not in the downloaded reflector list. "
                                        'Enter its address, or pick a listed talkgroup.')

    url = get('nodes_url')
    if url == '' or re.fullmatch(NODES_URL, url, re.ASCII):
        values['nodes_url'] = url
    else:
        errors['nodes_url'] = 'Enter a web address such as http://192.0.2.20:8080/nodes.json, or leave it blank.'

    room = get('ysf_startup')
    if room == '' or re.fullmatch(YSF_ROOM, room, re.ASCII):
        values['ysf_startup'] = room
    else:
        errors['ysf_startup'] = 'Use the room name from the YSF list, e.g. US-JSS-Parrot (16 characters at most).'
    field('ysf_revert', r'[0-9]{1,4}', 'Enter minutes from 0 to 1440.')
    if 'ysf_revert' in values and int(values['ysf_revert']) > 1440:
        errors['ysf_revert'] = 'Enter minutes from 0 to 1440.'
    field('ysf_tx_level', r'[0-9]{1,2}|100', 'Invalid YSFTXLevel value.')

    rows, seen, bad = [], set(), []
    raw_ids = form.get('radio_ids', '')
    for number, line in enumerate((raw_ids if isinstance(raw_ids, str) else '').splitlines(), 1):
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        parts = [p.strip() for p in line.split(',')]
        if (len(parts) > 3 or not re.fullmatch(r'[1-9][0-9]{0,7}', parts[0], re.ASCII)
                or int(parts[0]) > 16777215
                or (len(parts) > 1 and not re.fullmatch(r'[A-Za-z0-9]{0,8}', parts[1], re.ASCII))
                or (len(parts) > 2 and not re.fullmatch(r"[A-Za-z0-9 .'-]{0,32}", parts[2], re.ASCII))):
            bad.append(str(number))
            continue
        if parts[0] not in seen:
            seen.add(parts[0])
            rows.append([parts[0], parts[1].upper() if len(parts) > 1 else '', parts[2] if len(parts) > 2 else ''])
    if bad:
        errors['radio_ids'] = 'Use one “ID,CALLSIGN,Name” per line. Check line ' + ', '.join(bad[:5]) + '.'
    elif len(rows) > MAX_RADIO_IDS:
        errors['radio_ids'] = f'Keep the list to {MAX_RADIO_IDS} IDs or fewer.'
    elif 'radio_id' in values and values['radio_id'] not in seen:
        rows.insert(0, [values['radio_id'], values.get('callsign', ''), ''])
    values['radio_ids'] = rows
    return values, errors


def listed_talkgroups():
    """Talkgroups in the downloaded P25 list (tab-separated "tg host port"), plus the seed."""
    found = set(P25_SEED)
    try:
        for line in (HOSTS / 'P25Hosts.txt').read_text(encoding='utf-8').splitlines():
            first = line.split('\t', 1)[0]
            if first.isdigit():
                found.add(int(first))
    except OSError:
        pass
    return found


def p25_hosts(values):
    """Contents of P25Gateway's HostsFile1, which it searches before the downloaded list.

    A startup talkgroup with its own address is listed so that address wins. One with
    no address is left to the downloaded list, except a seed talkgroup before that
    list exists."""
    tg = int(values['tg'])
    if values.get('reflector_host'):
        entries = [{'designator': tg, 'name': values.get('tg_name') or f'TG {tg}',
                    'port': int(values['reflector_port']), 'ipv4': values['reflector_host'], 'ipv6': None}]
    elif tg in P25_SEED and not (HOSTS / 'P25Hosts.txt').exists():
        name, host, port = P25_SEED[tg]
        entries = [{'designator': tg, 'name': name, 'port': port, 'ipv4': host, 'ipv6': None}]
    else:
        entries = []
    return json.dumps({'reflectors': entries}, indent=1) + '\n'


def _write(path, contents, mode=0o644):
    pending = path.with_name(path.name + '.new')
    pending.write_text(contents, encoding='ascii')
    pending.chmod(mode)
    pending.replace(path)


def render_files(values):
    """{file name in CONFIG: contents} for the generated files the RF services read."""
    template_values = {k: v for k, v in values.items() if k != 'radio_ids'}
    for flag in FLAGS:
        template_values[flag] = int(bool(values.get(flag)))
    template_values['radio_ids_file'] = str(RADIO_IDS)
    # YSFGateway announces RPT for a duplex repeater and ND for a simplex hotspot.
    template_values['ysf_suffix'] = 'RPT' if values['duplex'] else 'ND'
    template_values['ysf_revert_enable'] = int(int(values['ysf_revert']) > 0)
    # Port 0 tells the gateways there is no parrot.
    parrot = values.get('parrot', True)
    template_values['p25_parrot_port'] = P25_PARROT_PORT if parrot else 0
    template_values['ysf_parrot_port'] = YSF_PARROT_PORT if parrot else 0
    files = {target: (CONFIG / template).read_text(encoding='ascii').format(**template_values)
             for template, target in (('Hotspot.ini.in', 'MMDVM-Host.ini'), ('Gateway.ini.in', 'P25Gateway.ini'),
                                      ('YSFGateway.ini.in', 'YSFGateway.ini'))}
    # P25Gateway searches HostsFile1 (this JSON, copied into its state directory
    # at start) before the downloaded list, so the configured reflector wins.
    files['P25Hosts.json'] = p25_hosts(values)
    return files


def write_files(values):
    """Write every generated file from already validated values."""
    for name, contents in render_files(values).items():
        _write(CONFIG / name, contents)
    _write(RADIO_IDS, ''.join(','.join(row) + '\n' for row in values['radio_ids']))
    saved = {k: v for k, v in values.items() if k not in ('oled', 'enabled')}
    _write(SETTINGS, json.dumps(saved, indent=2) + '\n')


def wanted_services(values):
    """RF units the settings ask for, in start order (parrots, then gateways, then MMDVM-Host)."""
    parrots, gateways = [], []
    if values.get('p25_enabled', True):
        gateways.append(P25_SERVICE)
        if values.get('parrot', True):
            parrots.append(P25_PARROT_SERVICE)
    if values.get('ysf_enabled'):
        gateways.append(YSF_SERVICE)
        if values.get('parrot', True):
            parrots.append(YSF_PARROT_SERVICE)
    return parrots + gateways + ['mmdvmhost.service']


def apply(values, run=None):
    """Stop RF, write configuration, then start what the settings ask for."""
    run = run or subprocess.run
    run(('systemctl', 'disable', '--now', OLED_SERVICE, *SERVICES), check=True)
    (CONFIG / 'enabled').unlink(missing_ok=True)
    if values['oled']:
        (CONFIG / 'oled-enabled').touch()
    else:
        (CONFIG / 'oled-enabled').unlink(missing_ok=True)
    write_files(values)
    if values['enabled']:
        (CONFIG / 'enabled').touch()
        run(('systemctl', 'enable', '--now', *wanted_services(values)), check=True)
        if values['oled']:
            run(('systemctl', 'enable', '--now', OLED_SERVICE), check=True)


def refresh(run=None):
    """After a software update: rebuild the generated files from the saved settings and the
    new templates, restarting the RF services only if a file the services read changed.

    Returns 'unchanged', 'written' (changed, RF off so nothing to restart), 'restarted', or
    'needs-apply' (the saved settings do not fit the new templates; Apply on the settings page).
    """
    values = load()
    try:
        files = render_files(values)
    except (KeyError, IndexError, ValueError):
        return 'needs-apply'
    changed = False
    for name, contents in files.items():
        try:
            changed |= (CONFIG / name).read_text(encoding='ascii') != contents
        except (OSError, UnicodeDecodeError):
            changed = True
    if not changed:
        return 'unchanged'
    if values['enabled']:
        apply(values, run)
        return 'restarted'
    write_files(values)
    return 'written'
