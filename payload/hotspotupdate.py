"""Software updates for the Wyse hotspot and the optional SkywarnDV add-on, from GitHub releases.

check()    what is installed and the newest release of each part (no root needed; the
           settings page calls it directly)
install()  download each newer release, back up the files it replaces, and run the
           release's own installer (payload/upgrade-hotspot.sh, SkywarnDV's install.sh).
           If an installer fails, the backup is put back. Runs as root, from
           p25-hotspot-apply (the settings page) or p25-hotspot-update (a shell).

Only tagged releases are offered (vX.Y.Z, pre-releases included, drafts not), so a push to
the main branch never reaches a hotspot until it is released. Each part records the
release it runs in a VERSION file; parts installed before updates existed have none, show
as "unknown" and are offered the newest release.
"""
import io
import json
import os
import re
import subprocess
import tarfile
import tempfile
import time
import urllib.request
from pathlib import Path

try:
    import fcntl
except ImportError:      # Windows, where the tests run: no lock
    fcntl = None

ROOT = Path(os.environ.get('P25_HOTSPOT_ROOT', '/'))
BACKUPS = Path(os.environ.get('P25_HOTSPOT_BACKUPS', '/var/backups/p25-hotspot-update'))
WORK = Path(os.environ.get('P25_HOTSPOT_WORK', '/var/tmp'))
LOG = Path(os.environ.get('P25_HOTSPOT_UPDATE_LOG', '/var/log/p25-hotspot-update.log'))
LOCK = Path(os.environ.get('P25_HOTSPOT_UPDATE_LOCK', '/run/p25-hotspot-update.lock'))
API = os.environ.get('P25_HOTSPOT_GITHUB_API', 'https://api.github.com')
DOWNLOADS = os.environ.get('P25_HOTSPOT_GITHUB_DOWNLOADS', 'https://codeload.github.com')
USER_AGENT = 'wyse-hotspot-updater'
MAX_DOWNLOAD = 100 * 1024 * 1024
KEEP_BACKUPS = 3
INSTALL_TIMEOUT = 1800

# name: label, GitHub repo, VERSION file, marker that it is installed, folder of the
# installer inside the release, installer, files the installer replaces (for the backup).
PARTS = {
    'hotspot': {
        'label': 'Hotspot',
        'repo': os.environ.get('P25_HOTSPOT_REPO', 'dougbram72/wyse3040'),
        'version': 'usr/local/lib/p25-hotspot/VERSION',
        'marker': 'usr/local/lib/p25-hotspot/hotspotconf.py',
        'folder': 'payload',
        'command': ['sh', 'upgrade-hotspot.sh'],
        'files': ['usr/local/lib/p25-hotspot', 'usr/local/lib/p25-hotspot-dashboard', 'usr/local/lib/p25-oled',
                  'usr/local/sbin/p25-hotspot-*', 'etc/p25-hotspot', 'etc/systemd/system/p25-hotspot-*',
                  'etc/systemd/system/*.service.d/10-hotspot.conf', 'etc/sysusers.d/p25-hotspot.conf',
                  'etc/tmpfiles.d/p25-hotspot.conf'],
        'services': ['p25-hotspot-dashboard.service'],
    },
    'skywarndv': {
        'label': 'SkywarnDV',
        'repo': os.environ.get('SKYWARNDV_REPO', 'dougbram72/SkywarnDV'),
        'version': 'usr/local/lib/skywarndv/VERSION',
        'marker': 'usr/local/bin/skywarndv',
        'folder': '',
        'command': ['sh', 'install.sh'],
        'files': ['usr/local/lib/skywarndv', 'usr/local/bin/skywarndv', 'usr/local/bin/skywarndv-imbe',
                  'usr/share/skywarndv', 'etc/systemd/system/skywarndv*.service',
                  'etc/systemd/system/*.service.d/20-skywarndv.conf', 'etc/sysusers.d/skywarndv.conf',
                  'etc/tmpfiles.d/skywarndv.conf'],
        'services': ['skywarndv-mux.service', 'skywarndv.service', 'p25-hotspot-dashboard.service'],
    },
}


class UpdateError(Exception):
    pass


def parse_version(text):
    m = re.fullmatch(r'v?(\d+)\.(\d+)\.(\d+)', str(text or '').strip())
    return tuple(int(n) for n in m.groups()) if m else None


def fetch(url, limit=MAX_DOWNLOAD, timeout=20):
    """Bytes at url (HTTPS, certificate checked), at most limit bytes."""
    request = urllib.request.Request(url, headers={'User-Agent': USER_AGENT, 'Accept': 'application/vnd.github+json'})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        data = response.read(limit + 1)
    if len(data) > limit:
        raise UpdateError(f'download from {url} is larger than {limit // 1048576} MB')
    return data


def installed(name):
    return (ROOT / PARTS[name]['marker']).exists()


def installed_version(name):
    try:
        text = (ROOT / PARTS[name]['version']).read_text(encoding='ascii').strip()
    except (OSError, UnicodeDecodeError):
        return ''
    return text if parse_version(text) else ''


def latest_release(repo):
    """The newest vX.Y.Z release of a GitHub repo (pre-releases count, drafts do not), or None."""
    releases = json.loads(fetch(f'{API}/repos/{repo}/releases?per_page=30', limit=2 * 1024 * 1024))
    best = None
    for r in releases if isinstance(releases, list) else []:
        version = parse_version(r.get('tag_name'))
        if r.get('draft') or not version:
            continue
        if best is None or version > best[0]:
            best = (version, r)
    if not best:
        return None
    r = best[1]
    return {'tag': r['tag_name'], 'url': str(r.get('html_url', '')), 'notes': str(r.get('body') or '')[:2000],
            'published': str(r.get('published_at') or '')}


def check():
    """One entry per installed part: installed and latest release, whether to update, any error."""
    results = []
    for name, part in PARTS.items():
        if not installed(name):
            continue
        entry = {'name': name, 'label': part['label'], 'installed': installed_version(name),
                 'latest': '', 'url': '', 'notes': '', 'update': False, 'error': ''}
        try:
            release = latest_release(part['repo'])
        except Exception as error:  # network, GitHub, bad JSON: report it for this part only
            entry['error'] = f'Could not reach GitHub: {error}'
        else:
            if release is None:
                entry['error'] = 'No releases published yet.'
            else:
                entry.update(latest=release['tag'], url=release['url'], notes=release['notes'])
                current = parse_version(entry['installed'])
                entry['update'] = current is None or parse_version(release['tag']) > current
        results.append(entry)
    return results


# -- installing --------------------------------------------------------------------------

def download(repo, tag, dest):
    """Unpack the release's source into dest; returns its top folder."""
    data = fetch(f'{DOWNLOADS}/{repo}/tar.gz/refs/tags/{tag}')
    with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as archive:
        archive.extractall(dest, filter='data')
    tops = [p for p in Path(dest).iterdir() if p.is_dir()]
    if len(tops) != 1:
        raise UpdateError(f'unexpected layout in the {repo} {tag} download')
    return tops[0]


def _existing(patterns):
    found = []
    for pattern in patterns:
        found += sorted(p for p in ROOT.glob(pattern) if p.exists())
    return found


def backup(name, stamp):
    """Tar of the files an update of this part replaces, kept in BACKUPS (newest KEEP_BACKUPS)."""
    BACKUPS.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = BACKUPS / f'{name}-{stamp}.tgz'
    with tarfile.open(path, 'w:gz') as archive:
        for item in _existing(PARTS[name]['files']):
            archive.add(item, arcname=str(item.relative_to(ROOT)))
    path.chmod(0o600)
    for old in sorted(BACKUPS.glob(f'{name}-*.tgz'))[:-KEEP_BACKUPS]:
        old.unlink()
    return path


def restore(name, path, run=subprocess.run):
    """Put a backup back (our own archive: owners and modes kept) and restart the part's services."""
    with tarfile.open(path, 'r:gz') as archive:
        archive.extractall(ROOT, filter='tar')
    run(['systemctl', 'daemon-reload'], check=False)
    for unit in PARTS[name]['services']:
        run(['systemctl', 'try-restart', unit], check=False)


def _log(text):
    try:
        with open(LOG, 'a', encoding='utf-8') as handle:
            handle.write(text)
    except OSError:
        pass


def _tail(text, lines=12):
    return '\n'.join(text.strip().splitlines()[-lines:])


def install(progress=print, run=subprocess.run):
    """Install every newer release. Returns a summary; raises UpdateError when a part fails
    (that part is restored; parts installed before it stay updated)."""
    LOCK.parent.mkdir(parents=True, exist_ok=True)
    with open(LOCK, 'w') as lock:
        try:
            if fcntl:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise UpdateError('Another update is already running.') from None
        progress('Checking for updates…')
        results = check()
        errors = [f"{r['label']}: {r['error']}" for r in results if r['error'] and r['error'] != 'No releases published yet.']
        todo = [r for r in results if r['update']]
        if not todo:
            if errors:
                raise UpdateError('; '.join(errors))
            return 'Everything is up to date.'
        done = []
        stamp = time.strftime('%Y%m%d-%H%M%S')
        WORK.mkdir(parents=True, exist_ok=True)
        for r in todo:
            part = PARTS[r['name']]
            what = f"{r['label']} {r['latest']}"
            with tempfile.TemporaryDirectory(dir=WORK, prefix='p25-hotspot-update-') as temp:
                progress(f'Downloading {what}…')
                try:
                    top = download(part['repo'], r['latest'], temp)
                except UpdateError:
                    raise
                except Exception as error:
                    raise UpdateError(f'Downloading {what} failed: {error}' + _done(done)) from None
                folder = top / part['folder'] if part['folder'] else top
                (folder / 'VERSION').write_text(r['latest'] + '\n', encoding='ascii')
                progress(f"Backing up {r['label']}…")
                saved = backup(r['name'], stamp)
                progress(f'Installing {what}… (this can take a few minutes)')
                _log(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} {what} (was {r['installed'] or 'unknown'})\n")
                try:
                    proc = run(part['command'], cwd=folder, capture_output=True, text=True,
                               timeout=INSTALL_TIMEOUT, check=False)
                    output, code = (proc.stdout or '') + (proc.stderr or ''), proc.returncode
                except subprocess.TimeoutExpired:
                    output, code = 'timed out', -1
                _log(output)
                if code != 0:
                    progress(f"{what} did not install; restoring the previous {r['label']}…")
                    restore(r['name'], saved, run)
                    raise UpdateError(f"Installing {what} failed (exit {code}); the previous version was restored. "
                                      f'Details in {LOG}:\n{_tail(output)}' + _done(done))
                done.append(what + _rf_note(output))
        summary = 'Installed ' + ', '.join(done) + '.'
        if errors:
            summary += ' Not checked: ' + '; '.join(errors)
        return summary


def _done(done):
    return f" (already installed: {', '.join(done)})" if done else ''


def _rf_note(output):
    """upgrade-hotspot.sh says what became of the RF services; pass it on."""
    if 'RF services restarted' in output:
        return ' (radio settings changed: RF services restarted)'
    if 'Apply your settings' in output:
        return ' (open Settings and press Apply settings to use the new radio options)'
    return ''
