"""Local end-to-end test of the settings page, root helper and shared config module."""
import base64, configparser, hashlib, http.cookiejar, importlib.machinery, importlib.util, json, os, re
import shutil, socket, subprocess, sys, tempfile, time, types, urllib.error, urllib.parse, urllib.request
from pathlib import Path

PAYLOAD = Path(sys.argv[1])
root = Path(tempfile.mkdtemp(prefix='p25test-'))
conf, req, stat = root / 'etc', root / 'req', root / 'status'
for d in (conf, req, stat):
    d.mkdir()
for name in ('Hotspot.ini.in', 'Gateway.ini.in', 'YSFGateway.ini.in', 'P25Hosts.json', 'YSFHosts.json'):
    shutil.copy(PAYLOAD / name, conf / name)
hosts = root / 'hosts'; hosts.mkdir()
os.environ.update(P25_HOTSPOT_HOSTS=str(hosts), P25_HOTSPOT_CONFIG=str(conf), P25_HOTSPOT_REQUESTS=str(req), P25_HOTSPOT_STATUS=str(stat),
                  P25_HOTSPOT_WEBPASS=str(conf / 'web-password'))
sys.path.insert(0, str(PAYLOAD))
import hotspotconf as hc

calls = []
fake_run = lambda args, check: calls.append(args)
PORT_ID = '/dev/serial/by-id/usb-1a86_USB_Serial-if00-port0'
failures = 0


def check(cond, label):
    global failures
    print(('PASS ' if cond else 'FAIL ') + label)
    failures += not cond


# 1. Upgrade path: existing hand-edited MMDVM-Host.ini from .119, no settings.json yet.
(conf / 'MMDVM-Host.ini').write_text('[General]\nCallsign=N0CALL\nId=1234567\nDuplex=0\n[Modem]\nUARTPort=%s\nUARTSpeed=115200\n'
                                     'RXFrequency=438800000\nTXFrequency=438800000\nTXInvert=1\nRXLevel=50\n[P25]\nNAC=293\n' % PORT_ID)
(conf / 'local-radio-ids.csv').write_text('1234567,N0CALL,Alex\n')
cur = hc.load()
check(cur['rx'] == 438800000 and cur['modem'] == PORT_ID and cur['tg'] == '10100', 'load() reads existing ini + defaults')
check(cur['radio_ids'] == [['1234567', 'N0CALL', 'Alex']], 'load() keeps existing unit ID list with name')
form = hc.form_values(cur)
check(form['rx'] == '438.8' and form['radio_ids'] == '1234567,N0CALL,Alex', 'form_values() round trip')

# 2. Validation
vals, errs = hc.validate(form, [PORT_ID], cur['modem'])
check(not errs, f'current settings validate cleanly {errs}')
bad = dict(form, callsign='KF0 KBP', rx='438.8005555', nac='29G', tg='70000', reflector_host='evil\nhost',
           tx_level='101', radio_ids='1234567,N0CALL\nnot-an-id\n', modem='/etc/shadow', baud='9600', duplex='on', tx='438.800')
_, errs = hc.validate(bad, [PORT_ID], cur['modem'])
check(set(errs) >= {'callsign', 'rx', 'nac', 'tg', 'reflector_host', 'tx_level', 'radio_ids', 'modem', 'baud'}, f'bad input rejected: {sorted(errs)}')
dup = dict(form, duplex='on', rx='438.800', tx='438.800')
check('tx' in hc.validate(dup, [PORT_ID])[1], 'duplex with equal RX/TX rejected')
newline = dict(form, tg_name='TG\n[General]')
check('tg_name' in hc.validate(newline, [PORT_ID])[1], 'newline injection in name rejected')

# 3. apply() writes consistent files
new = dict(form, duplex='on', rx='438.800', tx='433.800', tg='40047', tg_name='My Reflector', reflector_host='198.51.100.20', reflector_port='41000',
           radio_ids='1234567,N0CALL,Alex\n3100001,KF0XYZ,Pat', enabled='on', oled='on')
vals, errs = hc.validate(new, [PORT_ID], cur['modem'])
check(not errs, 'new settings valid')
calls.clear()
hc.apply(vals, run=fake_run)
ini = configparser.ConfigParser(interpolation=None); ini.read(conf / 'MMDVM-Host.ini')
gw = configparser.ConfigParser(interpolation=None); gw.read(conf / 'P25Gateway.ini')
check(ini['Modem']['RXFrequency'] == '438800000' and ini['Modem']['TXFrequency'] == '433800000' and ini['General']['Duplex'] == '1', 'MMDVM-Host.ini frequencies/duplex')
check(ini['DMR Id Lookup']['File'] == str(conf / 'local-radio-ids.csv'), 'ID lookup section present')
check(gw['Network']['Static'] == '40047', 'gateway static TG')
check(json.loads((conf / 'P25Hosts.json').read_text())['reflectors'] == [{'designator': 40047, 'name': 'My Reflector', 'port': 41000,
      'ipv4': '198.51.100.20', 'ipv6': None}], 'P25Hosts.json holds the startup TG')
check(gw['Network']['HostsFile2'] == '/var/lib/p25-hotspot-hosts/P25Hosts.txt' and gw['Remote Commands']['Enable'] == '1',
      'P25Gateway reads downloaded list and takes remote commands')
# A blank reflector address leaves the talkgroup to the downloaded list.
blank = dict(new, tg='10100', tg_name='', reflector_host='', reflector_port='')
vals_blank, errs = hc.validate(blank, [PORT_ID], cur['modem'])
check(not errs and vals_blank['reflector_port'] == '', f'blank reflector address accepted for a seed TG {errs}')
check(json.loads(hc.p25_hosts(vals_blank))['reflectors'] == [{'designator': 10100, 'name': 'World Wide', 'port': 41000,
      'ipv4': 'dvgateway.m1geo.com', 'ipv6': None}], 'seed TG used before the list downloads')
check('reflector_host' in hc.validate(dict(blank, tg='40047'), [PORT_ID])[1], 'unlisted TG without address rejected')
(hosts / 'P25Hosts.txt').write_text('# test\n40047\t203.0.113.5\t41000\n10100\tdvgateway.m1geo.com\t41000\n')
check(not hc.validate(dict(blank, tg='40047'), [PORT_ID])[1], 'listed TG without address accepted')
check(json.loads(hc.p25_hosts(vals_blank))['reflectors'] == [], 'listed TG left to the downloaded list')
check((conf / 'local-radio-ids.csv').read_text() == '1234567,N0CALL,Alex\n3100001,KF0XYZ,Pat\n', 'radio id csv')
check((conf / 'enabled').exists() and (conf / 'oled-enabled').exists(), 'enabled + oled flags')
check([c[1] for c in calls] == ['disable', 'enable', 'enable'], f'systemctl sequence {calls}')
check(calls[1][3:] == ('p25-hotspot-p25parrot.service', 'p25gateway.service', 'mmdvmhost.service') and 'ysfgateway.service' in calls[0]
      and 'p25-hotspot-ysfparrot.service' in calls[0], 'P25 only: no YSF gateway or YSF parrot started')
check(gw['Network']['ParrotAddress'] == '127.0.0.1' and gw['Network']['ParrotPort'] == '42011', 'P25 parrot on by default')
check(ini['System Fusion']['Enable'] == '0' and ini['P25']['Enable'] == '1' and ini['P25 Network']['Enable'] == '1', 'P25-only mode sections')
check(ini['P25']['OverrideUIDCheck'] == '0' and ini['System Fusion']['SelfOnly'] == '0', 'access defaults: ID list enforced, YSF open')
vals_open, errs = hc.validate(dict(new, p25_any_id='on', ysf_self_only='on'), [PORT_ID], cur['modem'])
hc.write_files(vals_open)
ini_open = configparser.ConfigParser(interpolation=None); ini_open.read(conf / 'MMDVM-Host.ini')
check(not errs and ini_open['P25']['OverrideUIDCheck'] == '1' and ini_open['System Fusion']['SelfOnly'] == '1', 'access checkboxes written')
check(hc.load()['p25_any_id'] and hc.form_values(hc.load())['ysf_self_only'] == 'on', 'access checkboxes saved and shown')
hc.write_files(vals)
check(hc.load()['tg'] == '40047', 'settings.json read back')
own = dict(new, radio_ids='3100001,KF0XYZ')
check(hc.validate(own, [PORT_ID])[0]['radio_ids'][0][0] == '1234567', 'own unit ID auto-added')

# 3b. YSF mode
ysf = dict(new, ysf_enabled='on', ysf_startup='US-JSS-Parrot', ysf_revert='30')
vals, errs = hc.validate(ysf, [PORT_ID], cur['modem'])
check(not errs, f'P25+YSF settings valid {errs}')
calls.clear()
hc.apply(vals, run=fake_run)
ini = configparser.ConfigParser(interpolation=None); ini.read(conf / 'MMDVM-Host.ini')
yg = configparser.ConfigParser(interpolation=None); yg.read(conf / 'YSFGateway.ini')
check(ini['System Fusion']['Enable'] == '1' and ini['System Fusion Network']['Enable'] == '1'
      and ini['P25']['Enable'] == '1' and ini['Modem']['YSFTXLevel'] == '50', 'multimode MMDVM-Host.ini')
check(yg['Network']['Startup'] == 'US-JSS-Parrot' and yg['Network']['InactivityTimeout'] == '30' and yg['Network']['Revert'] == '1'
      and yg['General']['Suffix'] == 'RPT' and yg['General']['Callsign'] == 'N0CALL' and yg['Info']['RXFrequency'] == '438800000',
      'YSFGateway.ini rendered')
check( yg['General']['RptPort'] == ini['System Fusion Network']['LocalPort']
      and yg['General']['LocalPort'] == ini['System Fusion Network']['GatewayPort'], 'YSF ports line up with MMDVM-Host')
check(calls[1][3:] == ('p25-hotspot-p25parrot.service', 'p25-hotspot-ysfparrot.service', 'p25gateway.service', 'ysfgateway.service',
      'mmdvmhost.service'), f'P25+YSF services {calls}')
check(yg['YSF Network']['ParrotAddress'] == '127.0.0.1' and yg['YSF Network']['ParrotPort'] == '42012', 'YSF parrot room on by default')
vals_np, errs = hc.validate(dict(ysf, parrot=''), [PORT_ID], cur['modem'])
calls.clear(); hc.apply(vals_np, run=fake_run)
gw_np = configparser.ConfigParser(interpolation=None); gw_np.read(conf / 'P25Gateway.ini')
yg_np = configparser.ConfigParser(interpolation=None); yg_np.read(conf / 'YSFGateway.ini')
check(not errs and gw_np['Network']['ParrotPort'] == '0' and yg_np['YSF Network']['ParrotPort'] == '0'
      and calls[1][3:] == ('p25gateway.service', 'ysfgateway.service', 'mmdvmhost.service')
      and not hc.load()['parrot'] and hc.form_values(hc.load())['parrot'] == '', 'parrot off: ports 0, no parrot services, saved')
hc.apply(vals, run=fake_run)
check(yg['Remote Commands']['Enable'] == '1' and yg['YSF Network']['Hosts'] == '/var/lib/p25-hotspot-hosts/YSFHosts.json', 'YSFGateway takes remote commands')
only = dict(ysf, p25_enabled='', duplex='', ysf_revert='0')
vals, errs = hc.validate(only, [PORT_ID], cur['modem'])
calls.clear(); hc.apply(vals, run=fake_run)
ini = configparser.ConfigParser(interpolation=None); ini.read(conf / 'MMDVM-Host.ini')
yg = configparser.ConfigParser(interpolation=None); yg.read(conf / 'YSFGateway.ini')
check(ini['P25']['Enable'] == '0' and ini['P25 Network']['Enable'] == '0' and ini['System Fusion']['Enable'] == '1'
      and calls[1][3:] == ('p25-hotspot-ysfparrot.service', 'ysfgateway.service', 'mmdvmhost.service'), 'YSF-only mode')
check(yg['General']['Suffix'] == 'ND' and yg['Network']['Revert'] == '0', 'simplex suffix and no revert')
check(hc.load()['ysf_enabled'] and not hc.load()['p25_enabled'], 'mode flags saved')
check('p25_enabled' in hc.validate(dict(ysf, p25_enabled='', ysf_enabled=''), [PORT_ID])[1], 'no mode at all rejected')
check('ysf_startup' in hc.validate(dict(ysf, ysf_startup='US;evil\nX'), [PORT_ID])[1], 'bad YSF room rejected')
check(not hc.validate(dict(ysf, ysf_startup=''), [PORT_ID])[1], 'YSF on with no startup room stays unlinked')
check('ysf_revert' in hc.validate(dict(ysf, ysf_revert='5000'), [PORT_ID])[1], 'revert minutes bounded')
vals, errs = hc.validate(new, [PORT_ID], cur['modem'])
hc.apply(vals, run=fake_run)

# 4. Root helper processing a request
os.O_NOFOLLOW = getattr(os, 'O_NOFOLLOW', 0); os.O_NONBLOCK = getattr(os, 'O_NONBLOCK', 0)
loader = importlib.machinery.SourceFileLoader('applyhelper', str(PAYLOAD / 'p25-hotspot-apply'))
helper = importlib.util.module_from_spec(importlib.util.spec_from_loader('applyhelper', loader)); loader.exec_module(helper)
helper.hotspotconf.modem_ports = lambda: [PORT_ID]
orig_apply = hc.apply
hc.apply = lambda v: orig_apply(v, run=fake_run)
(req / 'request.json').write_text(json.dumps({'id': 'abc', 'form': dict(new, tg='40046', enabled='')}))
check(helper.main() == 0, 'helper applies valid request')
res = json.loads((stat / 'result.json').read_text())
check(res['ok'] and res['id'] == 'abc' and not (req / 'request.json').exists() and not (conf / 'enabled').exists(), f'helper result {res}')
(req / 'request.json').write_text(json.dumps({'id': 'def', 'form': dict(new, nac='XYZ')}))
helper.main()
res = json.loads((stat / 'result.json').read_text())
check(not res['ok'] and 'nac' in res['errors'], 'helper re-validates and rejects')
(req / 'request.json').write_text('x' * 70000)
helper.main()
check('failed' in json.loads((stat / 'result.json').read_text())['message'], 'oversized request rejected')

# 5. Dashboard HTTP
stub = root / 'stub' / 'paho' / 'mqtt'; stub.mkdir(parents=True)
(root / 'stub' / 'paho' / '__init__.py').write_text('')
(stub / '__init__.py').write_text('')
(stub / 'client.py').write_text('''import os, types
MQTT_ERR_SUCCESS = 0
class CallbackAPIVersion:
    VERSION2 = 2
class Client:
    def __init__(s, *a, **k): pass
    def connect_async(s, *a):
        if os.environ.get('STUB_PUBLISH_LOG'): s.on_connect(s, None, None, 0, None)
    def subscribe(s, *a): pass
    def publish(s, topic, payload, **k):
        with open(os.environ['STUB_PUBLISH_LOG'], 'a') as f: f.write(topic + ' ' + payload + chr(10))
        return types.SimpleNamespace(rc=0)
    def loop_start(s): pass
    def loop_stop(s): pass
    def disconnect(s): pass
''')
shutil.copy(PAYLOAD / 'YSFHosts.json', hosts / 'YSFHosts.json')
(hosts / 'P25Names.json').write_text(json.dumps({'reflectors': [{'designator': 10100, 'name': 'World Wide', 'country': 'GB'},
                                                                {'designator': 40046, 'name': 'Local Test', 'country': 'US'}]}))
publog = root / 'published.txt'
salt = os.urandom(16)
(conf / 'web-password').write_text('pbkdf2_sha256$1000$%s$%s\n' % (base64.b64encode(salt).decode(),
                                   base64.b64encode(hashlib.pbkdf2_hmac('sha256', b'correct horse', salt, 1000)).decode()))
with socket.socket() as s:
    s.bind(('127.0.0.1', 0)); port = s.getsockname()[1]
env = dict(os.environ, PYTHONPATH=str(root / 'stub'), PYTHONUTF8='1', STUB_PUBLISH_LOG=str(publog), P25_HOTSPOT_HOSTS=str(hosts))
server = subprocess.Popen([sys.executable, str(PAYLOAD / 'p25-hotspot-dashboard.py'), '--port', str(port), '--bind', '127.0.0.1',
                           '--state', str(root / 'history.json')], env=env, stderr=subprocess.PIPE)
base = f'http://127.0.0.1:{port}'
jar = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))


def fetch(path, data=None, headers=None):
    body = urllib.parse.urlencode(data).encode() if data is not None else None
    r = urllib.request.Request(base + path, body, headers or {})
    try:
        with opener.open(r, timeout=10) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


try:
    for _ in range(50):
        try:
            code, html = fetch('/'); break
        except OSError:
            time.sleep(0.2)
    check(code == 200 and '40046' in html and 'href="/config"' in html, 'dashboard shows settings TG and link')
    check('href="/config?next=/">Sign in</a>' in html and 'action="/link"' not in html, 'link manager needs sign-in')
    code, html = fetch('/link', {'csrf': 'x', 'mode': 'p25', 'target': '10100', 'action': 'link'})
    check(not publog.exists(), 'link post without session sends nothing')
    code, html = fetch('/config')
    check(code == 200 and 'type="password"' in html, 'config requires sign-in')
    code, html = fetch('/login', {'password': 'wrong'})
    check(code == 403 and 'Incorrect' in html, 'wrong password refused')
    code, html = fetch('/config?next=/')
    check('name="next" value="/"' in html, 'sign-in remembers dashboard')
    code, html = fetch('/config?next=updates')
    check('name="next" value="/config#updates"' in html, 'sign-in remembers the updates panel')
    code, html = fetch('/config?next=https://example.com/')
    check('name="next" value="/config"' in html, 'sign-in ignores unknown return targets')
    code, html = fetch('/login', {'password': 'correct horse'})
    check(code == 200 and 'name="callsign"' in html and 'value="N0CALL"' in html, 'sign-in shows settings form')
    check('name="ysf_enabled"' in html and '<option value="US-JSS-PARROT">27772 · Audio Testing</option>' in html
          and 'name="p25_enabled" checked' in html, 'settings form has P25/YSF panels and room list')
    check('name="p25_any_id"' in html and 'name="ysf_self_only"' in html, 'settings form has access checkboxes')
    check('name="parrot" checked' in html, 'settings form has parrot checkbox, on by default')
    csrf = re.search(r'name="csrf" value="([^"]+)"', html).group(1)
    current = hc.form_values(hc.load())
    good = dict(current, csrf=csrf, rx='438.800', duplex='', tg='40046', enabled='on')
    code, html = fetch('/config', dict(good, csrf='nope'))
    check(not (req / 'request.json').exists(), 'bad CSRF token does nothing')
    code, html = fetch('/config', good, {'Origin': 'http://evil.example'})
    check(code == 400 and not (req / 'request.json').exists(), 'cross-origin post refused')
    code, html = fetch('/config', dict(good, nac='29'))
    check(code == 400 and 'Enter three hexadecimal' in html and not (req / 'request.json').exists(), 'form errors shown, nothing queued')
    # Modem unplugged on this Windows test box, but current saved port is still accepted.
    code, html = fetch('/config', good)
    rid = re.search(r'const id="([0-9a-f]+)"', html)
    check(code == 200 and rid and (req / 'request.json').exists(), 'valid post queues request')
    code, _ = fetch('/config/result?id=' + rid.group(1))
    check(code == 202, 'result pending before helper runs')
    helper.main()
    code, body = fetch('/config/result?id=' + rid.group(1))
    check(code == 200 and json.loads(body)['ok'], f'result reported to page {body}')
    check((conf / 'enabled').exists() and hc.load()['tg'] == '40046', 'settings applied through web flow')
    code, html = fetch('/config', dict(good, ysf_enabled='on', ysf_startup='US-JSS-Parrot', ysf_revert='0'))
    rid = re.search(r'const id="([0-9a-f]+)"', html)
    helper.main()
    code, body = fetch('/config/result?id=' + rid.group(1))
    check(json.loads(body)['ok'] and hc.load()['ysf_enabled'], 'YSF turned on through web flow')
    code, html = fetch('/')
    check('P25 + YSF' in html and 'YSF Gateway' in html and 'YSF startup room' in html, 'dashboard shows both modes')
    code, html = fetch('/')
    check('action="/link"' in html and '<option value="10100">World Wide (GB)</option>' in html
          and '<option value="40046">My Reflector</option>' in html and '<option value="27772">US-JSS-PARROT · Audio Testing</option>' in html,
          'signed-in dashboard shows link manager with both lists (local TG name wins)')
    with opener.open(base + '/doto.woff', timeout=10) as resp:
        check(resp.headers['Content-Type'] == 'font/woff' and resp.read(4) == b'wOFF', 'display font served locally')
    check('id="live-side"' in html and 'action="/logout"' in html and 'https://' not in html, 'dashboard has sign-out and needs no outside files')
    check('id="live-top"' in html and 'id="live-bottom"' in html and html.index('id="links"') > html.index('id="live-top"'),
          'link manager sits outside the refreshed regions')
    code, html = fetch('/link', {'csrf': csrf, 'mode': 'p25', 'target': '10100', 'action': 'link'})
    code, html = fetch('/link', {'csrf': csrf, 'mode': 'p25', 'target': 'world wide', 'action': 'link'})
    code, html = fetch('/link', {'csrf': csrf, 'mode': 'ysf', 'target': '27772', 'action': 'link'})
    check('link request sent for 27772 · US-JSS-PARROT' in html, 'YSF link notice names the room')
    code, html = fetch('/link', {'csrf': csrf, 'mode': 'ysf', 'target': 'us-jss-parrot', 'action': 'link'})
    code, html = fetch('/link', {'csrf': csrf, 'mode': 'ysf', 'action': 'unlink'})
    code, html = fetch('/link', {'csrf': csrf, 'mode': 'p25', 'action': 'unlink'})
    check(code == 200 and 'P25 back to TG 40046 only.' in html and 'b.remove()' in html, 'link result shown after redirect, then cleared')
    sent = publog.read_text().splitlines()
    check(sent == ['p25-gateway/command TalkGroup 10100', 'p25-gateway/command TalkGroup 10100', 'ysf-gateway/command LinkYSF 27772',
                   'ysf-gateway/command LinkYSF 27772', 'ysf-gateway/command UnLink', 'p25-gateway/command TalkGroup 40046'], f'commands sent {sent}')
    code, html = fetch('/link', {'csrf': csrf, 'mode': 'ysf', 'target': 'LinkYSF 1;UnLink', 'action': 'link'})
    code2, _ = fetch('/link', {'csrf': csrf, 'mode': 'dmr', 'target': '1', 'action': 'link'})
    check('pick a room from the list' in html and len(publog.read_text().splitlines()) == 6, 'unknown target and mode refused')
    code, html = fetch('/link', {'csrf': csrf, 'mode': 'p25', 'target': '10100', 'action': 'link'}, {'Origin': 'http://evil.example'})
    check(code == 400 and len(publog.read_text().splitlines()) == 6, 'cross-origin link refused')
    code, html = fetch('/')
    check('<option value="10">Parrot (local echo test)</option>' in html and '<option value="00001">ZZ Parrot · Local echo test</option>' in html,
          'link manager offers both parrots')
    code, html = fetch('/link', {'csrf': csrf, 'mode': 'p25', 'target': 'parrot', 'action': 'link'})
    code, html = fetch('/link', {'csrf': csrf, 'mode': 'ysf', 'target': 'zz parrot', 'action': 'link'})
    check(publog.read_text().splitlines()[6:] == ['p25-gateway/command TalkGroup 10', 'ysf-gateway/command LinkYSF 00001'],
          'parrot links sent by name')
    code, html = fetch('/logout', {'csrf': csrf})
    code, html = fetch('/config')
    check('type="password"' in html, 'sign out ends session')
    (conf / 'web-password').unlink()
    code, html = fetch('/config')
    check('p25-hotspot-webpass' in html, 'no password file: settings page off')
finally:
    server.terminate()
    err = server.communicate(timeout=5)[1].decode(errors='replace')
    if 'Traceback' in err:
        print(err); failures += 1

# 5b. Optional SkywarnDV add-on: alerts panel, weather settings form, helper hand-off.
# Needs a SkywarnDV source tree: SKYWARNDV_SRC, or a SkywarnDV folder next to this project.
sky_src = Path(os.environ.get('SKYWARNDV_SRC', PAYLOAD.resolve().parent.parent / 'SkywarnDV'))
if (sky_src / 'skywarndv' / 'settings.py').is_file():
    sys.path.insert(0, str(sky_src))
    from skywarndv import config as sky_config, settings as sky_settings
    skyrun = root / 'skyrun'; skyrun.mkdir()
    sky_cfg = sky_config.load(root / 'none.toml')
    sky_cfg['alerts']['counties'] = ['VTC027']
    (skyrun / 'settings.json').write_text(json.dumps(sky_settings.snapshot(sky_cfg)))
    (skyrun / 'status.json').write_text(json.dumps({'updated': time.time(), 'api_ok': time.time(), 'counties': {'VTC027': 'Windsor'},
        'alerts': [{'event': 'Tornado Warning', 'counties': ['Windsor'], 'severity': 4, 'headline': '', 'ends': '2026-12-19T03:00:00.000Z', 'announced': True},
                   {'event': 'Hydrologic Outlook', 'counties': ['Windsor'], 'severity': 1, 'headline': '', 'ends': '2026-12-19T09:00:00.000Z', 'announced': False}]}))
    (skyrun / 'mux.json').write_text(json.dumps({'state': 'transmitting', 'mode': 'p25', 'job': 'Alerts', 'time': time.time()}))
    salt = os.urandom(16)
    (conf / 'web-password').write_text('pbkdf2_sha256$1000$%s$%s\n' % (base64.b64encode(salt).decode(),
                                       base64.b64encode(hashlib.pbkdf2_hmac('sha256', b'correct horse', salt, 1000)).decode()))
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0)); port = s.getsockname()[1]
    server = subprocess.Popen([sys.executable, str(PAYLOAD / 'p25-hotspot-dashboard.py'), '--port', str(port), '--bind', '127.0.0.1',
                               '--state', str(root / 'history3.json')], stderr=subprocess.PIPE,
                              env=dict(env, SKYWARNDV_LIB=str(sky_src), SKYWARNDV_RUN=str(skyrun)))
    base = f'http://127.0.0.1:{port}'
    jar.clear()
    try:
        for _ in range(50):
            try:
                code, html = fetch('/'); break
            except OSError:
                time.sleep(0.2)
        check('Weather Alerts' in html and 'Tornado Warning' in html and 'alert sev4' in html
              and 'not announced' in html and 'On the air (P25): Alerts' in html, 'dashboard shows SkywarnDV alerts')
        code, html = fetch('/status')
        check('Tornado Warning' in html, 'alerts are in the refreshed region')
        fetch('/login', {'password': 'correct horse'})
        code, html = fetch('/config')
        check('id="weather"' in html and 'name="counties"' in html and 'VTC027' in html and 'name="pushover_api_token"' in html
              and 'action="/config/weather"' in html, 'settings page has the SkywarnDV form')
        csrf = re.search(r'name="csrf" value="([^"]+)"', html).group(1)
        wform = dict(json.loads((skyrun / 'settings.json').read_text())['form'], csrf=csrf, action='save')
        code, html = fetch('/config/weather', dict(wform, reminder_minutes='-1', counties='Atlantis, ZZ'))
        check(code == 400 and 'Enter a whole number' in html and 'Not found: Atlantis' in html
              and not (req / 'request.json').exists(), 'weather form errors shown, nothing queued')
        code, html = fetch('/config/weather', dict(wform, counties='VTC027\nNYC031', reminder_minutes='30'))
        rid = re.search(r'const id="([0-9a-f]+)"', html)
        queued = json.loads((req / 'request.json').read_text())
        check(code == 200 and rid and queued['kind'] == 'skywarndv' and queued['action'] == 'save'
              and queued['form']['counties'] == 'VTC027\nNYC031' and 'callsign' not in queued['form'], f'weather settings queued {queued}')
        ran = []

        def fake_sky(args, input, **k):
            ran.append((args, json.loads(input)))
            return types.SimpleNamespace(returncode=0, stdout='INFO x\n{"ok": true, "message": "Weather alert settings saved"}\n', stderr='')
        helper.SKYWARNDV = str(sky_src / 'install.sh')        # any existing file
        hotspot_calls = len(calls)
        real_run, helper.subprocess.run = helper.subprocess.run, fake_sky
        try:
            helper.main()
        finally:
            helper.subprocess.run = real_run
        code, body = fetch('/config/result?id=' + rid.group(1))
        check(json.loads(body)['ok'] and ran and ran[0][0][1:] == ['settings-apply'] and ran[0][1]['form']['reminder_minutes'] == '30'
              and len(calls) == hotspot_calls, 'helper hands weather settings to skywarndv, RF untouched')
        code, html = fetch('/config/weather', {'csrf': csrf, 'action': 'test'})
        check('Sending a test alert' in html and json.loads((req / 'request.json').read_text())['action'] == 'test', 'test alert queued')
        (req / 'request.json').unlink()
    finally:
        server.terminate()
        err = server.communicate(timeout=5)[1].decode(errors='replace')
        if 'Traceback' in err:
            print(err); failures += 1
else:
    print('SKIP SkywarnDV add-on tests (no SkywarnDV source; set SKYWARNDV_SRC)')

# 6. Dashboard and OLED event handling (in process, with the paho stub)
sys.path.insert(0, str(root / 'stub'))
loader = importlib.machinery.SourceFileLoader('dash', str(PAYLOAD / 'p25-hotspot-dashboard.py'))
dash = importlib.util.module_from_spec(importlib.util.spec_from_loader('dash', loader)); loader.exec_module(dash)
d = dash.Dashboard(root / 'h2.json')
d.event('ysf-gateway/json', json.dumps({'link': {'action': 'linking', 'reflector': 'US-JSS-PARROT      ', 'protocol': 'ysf'}}).encode())
check(d.ysf_room == 'US-JSS-PARROT', 'dashboard tracks YSF link')
d.event('host/json', json.dumps({'YSF': {'action': 'start', 'source': 'rf', 'src_callsign': 'N0CALL', 'dg-id': 0, 'reflector': ''}}).encode())
d.event('host/json', json.dumps({'P25': {'action': 'end', 'duration': 1.0}}).encode())
check(d.active and d.active['mode'] == 'YSF', 'P25 end does not close a YSF call')
d.event('host/json', json.dumps({'YSF': {'action': 'end', 'duration': 3.5, 'ber': 0.4}}).encode())
row = d.calls[0]
check(row['mode'] == 'YSF' and row['station'] == 'N0CALL' and row['tg'] == 'US-JSS-PARROT' and row['duration'] == 3.5, f'YSF call recorded {row}')
d.event('host/json', json.dumps({'YSF': {'action': 'late_entry', 'source': 'rf', 'src_callsign': 'N0CALL', 'dg-id': 0, 'reflector': ''}}).encode())
d.event('host/json', json.dumps({'YSF': {'action': 'end', 'duration': 1.1, 'ber': 0.2}}).encode())
check(d.calls[0]['duration'] == 1.1 and d.calls[0]['mode'] == 'YSF', 'YSF late entry recorded')
d.event('host/json', json.dumps({'P25': {'action': 'start', 'source': 'network', 'src_id': 3100001, 'dst_id': 40046, 'group': 'yes'}}).encode())
d.event('host/json', json.dumps({'P25': {'action': 'end', 'duration': 2.0, 'loss': 0}}).encode())
data = d.snapshot()
page = dash.render(data)
check('Idle, listening' in dash.render(dict(data, enabled=True)) and 'RF is off' not in dash.render(dict(data, enabled=True)),
      'idle hotspot shown as listening')
check('RF is off' in dash.render(dict(data, enabled=False)) and 'Idle, listening' not in dash.render(dict(data, enabled=False)),
      'RF off is not shown as listening')
check('<b class="mode ysf">YSF</b>' in page and 'US-JSS-PARROT' in page and 'TG 40046' in page, 'history renders both modes')
# Connected nodes feed
import http.server, threading
feed = {'updated': time.time(), 'reflectors': [
    {'mode': 'P25', 'name': 'Test <b>', 'running': True, 'nodes': [{'callsign': 'N0CALL', 'where': 'you', 'address': '203.0.113.9'},
                                                                 {'callsign': '<script>', 'where': 'evil'}, 'junk']},
    {'mode': 'YSF', 'name': 'Room', 'running': False, 'nodes': []}]}
answer = {'code': 200, 'body': json.dumps(feed).encode()}


class Feed(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(answer['code'])
        self.send_header('Location', '/elsewhere')
        self.send_header('Content-Length', str(len(answer['body'])))
        self.end_headers()
        self.wfile.write(answer['body'])

    def log_message(self, *args):
        pass


feeder = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Feed)
threading.Thread(target=feeder.serve_forever, daemon=True).start()
url, nodes = f'http://127.0.0.1:{feeder.server_port}/nodes.json', dash.ConnectedNodes
check(nodes.status('') is None and 'Connected Nodes' not in dash.render(dict(data, nodes=None)), 'no feed set: no nodes panel')
nodes.poll(url)
shown = dash.render(dict(data, nodes=nodes.status(url)))
check('2 connected' in shown and 'This hotspot' in shown and 'Reflector not running' in shown, 'nodes panel lists both reflectors')
check('&lt;script&gt;' in shown and '<script>' not in shown and 'Test &lt;b&gt;' in shown and '203.0.113.9' not in json.dumps(nodes.status(url)),
      'feed text escaped, unknown fields dropped')
for label, code, body in (('not JSON', 200, b'<html>'), ('wrong shape', 200, b'{"reflectors": [1]}'), ('redirect', 302, b''), ('error', 500, b'')):
    answer.update(code=code, body=body)
    nodes.poll(url)
    check(nodes.status(url)['reflectors'], f'last list kept briefly after a bad answer: {label}')
nested = b'{"reflectors": ' + b'[' * 100000 + b']' * 100000 + b'}'
answer.update(code=200, body=nested)
try:
    nodes.poll(url)
    survived = True
except RecursionError:
    survived = False
check(survived, 'deeply nested feed does not stop the poller')
for label, stamp in (('huge negative', -1e30), ('huge', 1e300), ('infinite', float('inf')), ('not a number', float('nan'))):
    try:
        old = dash.clean_nodes(dict(feed, updated=stamp))
        ok = 'Connected Nodes' in dash.render(dict(data, nodes=old))
    except (OverflowError, ValueError, OSError):
        ok = False
    check(ok, f'bad feed time does not break the page: {label}')
many = [{'callsign': f'T{i}EST', 'where': 'internet'} for i in range(450)] + [{'callsign': 'N0CALL', 'where': 'you'}]
big = dash.clean_nodes({'updated': time.time(), 'reflectors': [{'mode': 'P25', 'name': 'Big', 'nodes': many}]})
shown = dash.render(dict(data, nodes=big))
check('451 connected' in shown and 'This hotspot' in shown and '351 more' in shown, 'long node list: true count, own hotspot kept, rest summarised')
nodes.fetched -= 1000
check(nodes.status(url)['reflectors'] is None and 'unavailable' in dash.render(dict(data, nodes=nodes.status(url))), 'old list shown as unavailable')
check(nodes.status('http://other.example/')['reflectors'] is None, 'changing the address drops the old list')
feeder.shutdown()
good_url = dict(new, nodes_url='http://192.0.2.20:8080/nodes.json')
check(hc.validate(good_url, [PORT_ID])[0].get('nodes_url') == good_url['nodes_url'] and hc.validate(new, [PORT_ID])[0]['nodes_url'] == '',
      'nodes feed address accepted, blank by default')
check(all('nodes_url' in hc.validate(dict(new, nodes_url=u), [PORT_ID])[1] for u in ('file:///etc/passwd', 'http://a:b@c/', 'x\ny', 'ftp://a/')),
      'unsafe nodes feed addresses refused')
d.event('ysf-gateway/json', json.dumps({'link': {'action': 'unlinked', 'reason': 'x'}}).encode())
check(d.ysf_room is None, 'unlink clears room')
d.event('p25-gateway/json', json.dumps({'link': {'action': 'linking', 'reason': 'remote', 'talkgroup': 10100}}).encode())
check(d.p25_tg == 10100, 'dashboard tracks P25 link')
d.event('p25-gateway/json', json.dumps({'link': {'action': 'unlinked', 'reason': 'timer'}}).encode())
d.event('p25-gateway/json', json.dumps({'link': {'action': 'linking', 'reason': 'static', 'talkgroup': 40046}}).encode())
check(d.p25_tg == 40046, 'P25 falls back to static TG')
loader = importlib.machinery.SourceFileLoader('hostsupd', str(PAYLOAD / 'p25-hotspot-hosts-update'))
upd = importlib.util.module_from_spec(importlib.util.spec_from_loader('hostsupd', loader)); loader.exec_module(upd)
entries = upd.p25_entries({'reflectors': [
    {'designator': 10100, 'name': 'World Wide', 'ipv4': '85.119.83.102', 'dns': 'x.example', 'port': 41000, 'country': 'GB'},
    {'designator': 14, 'name': None, 'ipv4': None, 'dns': 'p25.xreflector.es', 'port': 41004, 'country': 'ES'},
    {'designator': 70000, 'ipv4': '1.2.3.4', 'port': 41000}, {'designator': 5, 'ipv4': 'bad host;rm', 'port': 41000},
    {'designator': 6, 'ipv4': '1.2.3.4', 'port': 'x'}, 'junk']})
check(entries == [(14, 'p25.xreflector.es', 41004, '', 'ES'), (10100, '85.119.83.102', 41000, 'World Wide', 'GB')], f'P25 list parsing {entries}')
# Reflector dashboard pages
bad_pages = ('javascript:alert(1)', 'http://192.168.1.5/', 'http://127.0.0.1:8080', 'https://a:b@x.example/', 'http://x.example/"><b>', 'http://localhost/', 'http://box.lan/', '', None, 5)
check(not any(upd.public_page(u) for u in bad_pages) and all(upd.public_page(u) == u for u in (
    'https://x.example', 'http://8.8.8.8:8080', 'https://x.example/dash/index.php?a=1#top')), 'only plausible public pages kept')
check(not any(upd.public_page(u) for u in ('http://127.1/', 'http://2130706433/', 'http://0x7f.1/', 'http://10.1/', 'http://127.0.0.1./',
                                           'http://0177.0.0.1/', 'http://x.0x7f/')), 'short, hex and octal forms of private addresses refused')
src = root / 'src'; src.mkdir()
state = root / 'liststate'; state.mkdir()
(src / 'p25.json').write_text(json.dumps({'reflectors': [
    {'designator': 200 + i, 'name': f'TG{i}', 'ipv4': '8.8.8.8', 'port': 41000, 'country': 'US', 'url': 'https://p25.example/' if i == 0 else None} for i in range(60)]
    + [{'designator': 200, 'name': 'Other', 'ipv4': '9.9.9.9', 'port': 41000, 'url': 'https://other.example/'},
       {'designator': 201, 'name': 'Later', 'ipv4': '9.9.9.9', 'port': 41000, 'url': 'https://later.example/'},
       {'designator': 999, 'name': 'Bad', 'ipv4': 'bad host', 'port': 41000, 'url': 'https://bad.example/'}]}))
(src / 'ysf.txt').write_text(''.join(f'{30000 + i};US-Room{i};Test;8.8.8.8;42000;000;\n' for i in range(120)))
(src / 'ysf.json').write_text(json.dumps({'reflectors': [
    {'designator': str(30000 + i), 'name': f'Room{i}', 'port': 42000, 'url': 'http://ysf.example/' if i == 7 else 'javascript:x'} for i in range(120)]
    + [{'designator': '30008', 'name': 'A', 'port': 42000, 'url': 'http://a.example/'}, {'designator': '30008', 'name': 'B', 'port': 42000, 'url': 'http://b.example/'}]}))
(src / 'nulls.json').write_text(json.dumps({'reflectors': [None] * 200}))
(src / 'number.json').write_text('{"reflectors": 5}')
(src / 'shapeless.json').write_text(json.dumps({'reflectors': [{'id': i} for i in range(200)]}))


def run_update(links='ysf.json'):
    args = ['--source', (src / 'ysf.txt').as_uri(), '--p25-source', (src / 'p25.json').as_uri(), '--ysf-links-source', (src / links).as_uri(),
            '--seed', str(root / 'none'), '--state', str(state)]
    return subprocess.run([sys.executable, str(PAYLOAD / 'p25-hotspot-hosts-update'), *args], capture_output=True, text=True).returncode


want = {'p25': {'200': 'https://p25.example/'}, 'ysf': {'30007': 'http://ysf.example/'}}
check(run_update() == 0 and json.loads((state / 'DashboardLinks.json').read_text()) == want, 'list update saves the pages of the reflectors actually used')
check(run_update('missing.json') == 0 and json.loads((state / 'DashboardLinks.json').read_text()) == want, 'failed page download keeps the lists and old pages')
check(all(run_update(n) == 0 and json.loads((state / 'DashboardLinks.json').read_text()) == want for n in ('nulls.json', 'number.json', 'shapeless.json')),
      'malformed page list does not wipe the saved pages')
dash.PAGE_LINKS, dash.P25_NAMES, dash.YSF_HOSTS = state / 'DashboardLinks.json', state / 'P25Names.json', (state / 'YSFHosts.json',)
rp, plain = dash.reflector_page, {'tg': '1', 'parrot': True}
check(rp('YSF', 'US-ROOM7      ', plain) == 'http://ysf.example/' and rp('YSF', 'US-ROOM8', plain) == '' and rp('YSF', None, plain) == ''
      and rp('P25', 200, plain) == 'https://p25.example/' and rp('P25', 201, plain) == '', 'page found by room name and talkgroup')
own = {'tg': '200', 'reflector_host': '192.0.2.9', 'tg_name': 'Mine'}
check(rp('P25', 200, own) == '' and rp('P25', 200, dict(own, tg_name='tg0')) == 'https://p25.example/',
      'private reflector reusing a listed number gets no link unless the name matches')
idle = dash.on_air(dict(data, p25_tg=200, pages={'p25': 'https://p25.example/?a=1&b="', 'ysf': ''}), None)
check(idle.count('Reflector dashboard') == 1 and 'target="_blank" rel="noopener noreferrer"' in idle and '?a=1&amp;b=&quot;"' in idle, 'dashboard link opens in a new tab, escaped')
call = {'mode': 'YSF', 'direction': 'Network', 'station': 'N0CALL', 'id': 'DG-ID 0', 'tg': 'US-ROOM7', 'seen': 0, 'started': ''}
check('href="http://ysf.example/"' in dash.on_air(dict(data, pages={'active': 'http://ysf.example/'}), call), 'link shown during a call')
try:
    import PIL  # noqa: F401
    loader = importlib.machinery.SourceFileLoader('oled', str(PAYLOAD / 'p25-oled.py'))
    oled = importlib.util.module_from_spec(importlib.util.spec_from_loader('oled', loader)); loader.exec_module(oled)
    st = oled.State()
    st.event(json.dumps({'link': {'action': 'linking', 'reflector': 'US-JSS-PARROT      '}}).encode(), 'ysf-gateway/json')
    st.event(json.dumps({'YSF': {'action': 'start', 'source': 'network', 'src_callsign': 'KF0XYZ', 'dg-id': 0, 'reflector': 'US-JSS-PARROT'}}).encode(), 'host/json')
    st.event(json.dumps({'link': {'action': 'linking', 'talkgroup': 10100}}).encode(), 'p25-gateway/json')
    call, links = st.snapshot()
    room = links[0]
    check(call == ('YSF', 'TX', 'KF0XYZ', 'US-JSS-PARROT', 'DG-ID 0') and links == ('US-JSS-PARROT', '10100'), f'OLED YSF state {call} {links}')
    font = oled.ImageFont.truetype(sys.argv[2], 11), oled.ImageFont.truetype(sys.argv[2], 13)
    args = types.SimpleNamespace(p25=True, ysf=True, callsign='N0CALL', frequency='438.800', talkgroup='40046', room='Local Test', ip='192.0.2.50')
    out = Path(sys.argv[3])
    oled.render(args, None, font, links).resize((512, 256)).save(out / 'oled-idle.png')
    oled.render(args, call, font, links).resize((512, 256)).save(out / 'oled-ysf.png')
    check(True, 'OLED screens rendered')
except ImportError:
    print('SKIP OLED render (no Pillow)')
# 7. Software updates: release check, install with backup and restore, config refresh, settings page.
import io, tarfile, threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hotspotupdate as hu
fakeroot = root / 'fakeroot'
(fakeroot / 'usr/local/lib/p25-hotspot').mkdir(parents=True)
(fakeroot / 'usr/local/lib/p25-hotspot/hotspotconf.py').write_text('old')
(fakeroot / 'usr/local/lib/p25-hotspot/VERSION').write_text('v0.2.0\n')
hu.ROOT, hu.BACKUPS, hu.WORK = fakeroot, root / 'backups', root / 'work'
hu.LOG, hu.LOCK = root / 'update.log', root / 'update.lock'
RELEASES = {'dougbram72/wyse3040': [
    {'tag_name': 'v0.2.0', 'draft': False, 'prerelease': True, 'html_url': 'https://github.com/x/releases/v0.2.0', 'body': 'old'},
    {'tag_name': 'v0.10.0', 'draft': False, 'prerelease': True, 'html_url': 'https://github.com/x/releases/v0.10.0', 'body': 'Update button <b>'},
    {'tag_name': 'v9.9.9', 'draft': True, 'html_url': '', 'body': ''},
    {'tag_name': 'nightly', 'draft': False, 'html_url': '', 'body': ''}],
    'dougbram72/SkywarnDV': []}


def release_tarball(top, files):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:gz') as archive:
        for name, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(f'{top}/{name}'); info.size = len(data); info.mode = 0o755
            archive.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class FakeGitHub(BaseHTTPRequestHandler):
    def do_GET(self):
        repo = '/'.join(self.path.split('/')[2:4])
        if self.path.startswith('/repos/') and repo in RELEASES:
            body = json.dumps(RELEASES[repo]).encode()
        elif self.path == '/dougbram72/wyse3040/tar.gz/refs/tags/v0.10.0':
            body = release_tarball('wyse3040-0.10.0', {'payload/upgrade-hotspot.sh': 'echo hi\n'})
        else:
            self.send_error(404); return
        self.send_response(200); self.send_header('Content-Length', str(len(body))); self.end_headers(); self.wfile.write(body)

    def log_message(self, *a): pass


gh = ThreadingHTTPServer(('127.0.0.1', 0), FakeGitHub)
threading.Thread(target=gh.serve_forever, daemon=True).start()
hu.API = hu.DOWNLOADS = f'http://127.0.0.1:{gh.server_port}'
try:
    check([hu.parse_version(v) for v in ('v1.2.3', '0.10.0', 'v1.2', 'nightly')] == [(1, 2, 3), (0, 10, 0), None, None], 'version parsing')
    check(hu.latest_release('dougbram72/wyse3040')['tag'] == 'v0.10.0', 'newest release: semver order, drafts and odd tags skipped')
    results = hu.check()
    check([(r['name'], r['installed'], r['latest'], r['update']) for r in results] == [('hotspot', 'v0.2.0', 'v0.10.0', True)],
          f'check: only installed parts {results}')
    (fakeroot / 'usr/local/bin').mkdir(parents=True); (fakeroot / 'usr/local/bin/skywarndv').write_text('')
    sky = [r for r in hu.check() if r['name'] == 'skywarndv']
    check(sky and sky[0]['error'] == 'No releases published yet.' and not sky[0]['update'], 'SkywarnDV without releases is reported, not updated')
    (fakeroot / 'usr/local/lib/p25-hotspot/VERSION').unlink()
    check(hu.check()[0]['installed'] == '' and hu.check()[0]['update'], 'unknown installed version is offered the newest release')

    ran, steps = [], []

    def good_run(cmd, cwd=None, **k):
        if cwd is None:
            ran.append(cmd); return subprocess.CompletedProcess(cmd, 0, '', '')
        ran.append((cmd, (Path(cwd) / 'VERSION').read_text().strip(), Path(cwd).name))
        return subprocess.CompletedProcess(cmd, 0, 'Radio configuration changed: RF services restarted.\n', '')
    summary = hu.install(progress=steps.append, run=good_run)
    check(ran == [(['sh', 'upgrade-hotspot.sh'], 'v0.10.0', 'payload')], f'installer run from the release payload with VERSION {ran}')
    check(summary == 'Installed Hotspot v0.10.0 (radio settings changed: RF services restarted).', f'install summary {summary!r}')
    check(any('Downloading' in s for s in steps) and len(list(hu.BACKUPS.glob('hotspot-*.tgz'))) == 1, 'progress reported and backup kept')
    check(not list(hu.WORK.iterdir()), 'download folder cleaned up')

    (fakeroot / 'usr/local/lib/p25-hotspot/VERSION').write_text('v0.2.0\n')
    ran.clear()

    def bad_run(cmd, cwd=None, **k):
        if cwd is None:
            ran.append(cmd); return subprocess.CompletedProcess(cmd, 0, '', '')
        (fakeroot / 'usr/local/lib/p25-hotspot/hotspotconf.py').write_text('half-installed')
        return subprocess.CompletedProcess(cmd, 3, 'step 1\nstep 2 broke\n', '')
    time.sleep(1.1)    # a new backup name
    try:
        hu.install(progress=steps.append, run=bad_run); message = ''
    except hu.UpdateError as error:
        message = str(error)
    check('exit 3' in message and 'restored' in message and 'step 2 broke' in message, f'failed install reported {message!r}')
    check((fakeroot / 'usr/local/lib/p25-hotspot/hotspotconf.py').read_text() == 'old', 'failed install: files restored')
    check(['systemctl', 'daemon-reload'] in ran and ['systemctl', 'try-restart', 'p25-hotspot-dashboard.service'] in ran,
          f'failed install: services reloaded {ran}')
    RELEASES['dougbram72/wyse3040'] = RELEASES['dougbram72/wyse3040'][:1]
    check(hu.install(progress=steps.append, run=good_run) == 'Everything is up to date.', 'nothing newer: nothing installed')

    # Config refresh after an update.
    hc.apply = orig_apply
    calls.clear()
    hc.write_files(hc.load())
    check(hc.refresh(run=fake_run) == 'unchanged' and calls == [], 'refresh: same files, no restart')
    (conf / 'enabled').touch()
    (conf / 'Hotspot.ini.in').write_text((conf / 'Hotspot.ini.in').read_text() + '\n; new option\n')
    check(hc.refresh(run=fake_run) == 'restarted' and calls and 'new option' in (conf / 'MMDVM-Host.ini').read_text(),
          f'refresh: changed template restarts RF {calls}')
    (conf / 'enabled').unlink()
    (conf / 'Hotspot.ini.in').write_text((conf / 'Hotspot.ini.in').read_text() + 'X={not_a_setting}\n')
    check(hc.refresh(run=fake_run) == 'needs-apply', 'refresh: template needing a new setting asks for Apply')
    shutil.copy(PAYLOAD / 'Hotspot.ini.in', conf / 'Hotspot.ini.in')
    calls.clear()
    check(hc.refresh(run=fake_run) == 'written' and calls == [], 'refresh: RF off, files written without starting RF')

    # Root helper: an update request.
    helper.hotspotupdate.install = lambda progress: (progress('Installing Hotspot v9.0.0…'),
        json.loads((stat / 'result.json').read_text()))[1]['message'] + ' then done'
    (req / 'request.json').write_text(json.dumps({'id': 'upd1', 'kind': 'update', 'action': 'install', 'form': {}}))
    check(helper.main() == 0, 'helper runs an update request')
    res, last = json.loads((stat / 'result.json').read_text()), json.loads((stat / 'update.json').read_text())
    check(res['ok'] and res['id'] == 'upd1' and not res.get('running') and res['message'] == 'Installing Hotspot v9.0.0… then done'
          and last == res, f'helper reports progress, then the result {res}')

    # Settings page.
    salt = os.urandom(16)
    (conf / 'web-password').write_text('pbkdf2_sha256$1000$%s$%s\n' % (base64.b64encode(salt).decode(),
                                       base64.b64encode(hashlib.pbkdf2_hmac('sha256', b'correct horse', salt, 1000)).decode()))
    RELEASES['dougbram72/wyse3040'].append({'tag_name': 'v0.3.0', 'draft': False, 'html_url': 'https://github.com/x/releases/v0.3.0',
                                            'body': 'Adds <script>updates</script>'})
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0)); port = s.getsockname()[1]
    env7 = dict(env, P25_HOTSPOT_ROOT=str(fakeroot), P25_HOTSPOT_GITHUB_API=hu.API, SKYWARNDV_LIB=str(root / 'no-skywarndv'))
    server = subprocess.Popen([sys.executable, str(PAYLOAD / 'p25-hotspot-dashboard.py'), '--port', str(port), '--bind', '127.0.0.1',
                               '--state', str(root / 'history7.json')], env=env7, stderr=subprocess.PIPE)
    base = f'http://127.0.0.1:{port}'
    jar.clear()
    try:
        for _ in range(50):
            try:
                fetch('/config'); break
            except OSError:
                time.sleep(0.2)
        fetch('/login', {'password': 'correct horse', 'next': '/config'})
        code, html = fetch('/config')
        csrf = re.search(r'name="csrf" value="([^"]+)"', html).group(1)
        check('Software updates' in html and 'Installed: Hotspot v0.2.0' in html and 'Last update' in html
              and 'Install updates' not in html, 'settings page: versions and last update, no install before a check')
        code, html = fetch('/config/update', {'csrf': csrf, 'action': 'check'})
        check(code == 200 and 'v0.3.0 available' in html and 'Install updates' in html and '&lt;script&gt;' in html
              and '<script>updates' not in html, 'check shows the release, notes escaped')
        code, html = fetch('/config/update', {'csrf': csrf, 'action': 'install'})
        queued = json.loads((req / 'request.json').read_text())
        check("<a href='/config?next=updates#updates'>Settings</a>.\";" in html, 'update progress script quotes its link safely')
        check('Updating' in html and queued['kind'] == 'update' and queued['form'] == {}, f'install queued for the root helper {queued}')
        (req / 'request.json').unlink()
        fetch('/config/update', {'csrf': 'wrong', 'action': 'install'})
        check(not (req / 'request.json').exists(), 'install needs the CSRF token')
    finally:
        server.terminate()
        err = server.communicate(timeout=5)[1].decode(errors='replace')
        if 'Traceback' in err:
            print(err); failures += 1
finally:
    gh.shutdown()

shutil.rmtree(root, ignore_errors=True)
print('FAILURES:', failures)
sys.exit(1 if failures else 0)
