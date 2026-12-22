#!/usr/bin/env python3
"""Build the Wyse 3040 hotspot installer ISO.

Takes the official Debian 13 (trixie) amd64 netinst image and adds:
  /hotspot/          the payload (install.sh runs from the preseed's late_command)
  /hotspot/debs/     MMDVM-Host, P25Clients, YSFClients and any of their
                     dependencies that the netinst image does not carry
  a default "Install Debian + Wyse 3040 P25/YSF Hotspot" entry in the BIOS
  (isolinux) and UEFI (GRUB) boot menus.

Every download is checked against the SHA256 published in its index. Needs
Python 3.10+ and xorriso (Debian/Ubuntu: apt install xorriso python3). On
Windows, run it in Docker; see the README.
"""
import argparse
import gzip
import hashlib
import lzma
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PAYLOAD = ROOT / 'payload'

DEBIAN_CD = 'https://cdimage.debian.org/debian-cd/current/amd64/iso-cd/'
# Debian indexes searched for dependencies; the newest version of a package wins.
DEBIAN_REPOS = (
    ('https://deb.debian.org/debian/', 'dists/trixie/main/binary-amd64/Packages.xz'),
    ('https://deb.debian.org/debian/', 'dists/trixie-updates/main/binary-amd64/Packages.xz'),
    ('https://security.debian.org/debian-security/', 'dists/trixie-security/main/binary-amd64/Packages.xz'),
)
# MW0MWZ's Debian builds of the G4KLX software, pinned to a tested commit.
MMDVM_DEB = 'https://raw.githubusercontent.com/MW0MWZ/MMDVM_DEB/1b10b5b8c30ef3a41f09fdf59cd6a2331fdfcb6a/'
MMDVM_INDEX = 'dists/trixie/main/binary-amd64/Packages.gz'
# The installer always puts these on the target (the preseed's pkgsel/include);
# with every required, important and standard package and their dependencies
# they make up the base system, which needs nothing shipped.
PRESEED_PACKAGES = re.search(r'^d-i pkgsel/include string (.*)$',
                             (PAYLOAD / 'preseed.cfg').read_text(), re.M).group(1).split()
# What install.sh installs; everything else comes in as a dependency.
ROOTS = ('mmdvmhost', 'p25clients', 'ysfclients', 'mosquitto', 'python3-paho-mqtt', 'python3-pil',
         'fonts-dejavu-mono')

MENU_LABEL = 'Install Debian + Wyse 3040 P25/YSF Hotspot'
BOOT_ARGS = 'vga=788 preseed/file=/cdrom/hotspot/preseed.cfg --- quiet'


def log(*parts):
    print(*parts, flush=True)


def fetch(url, timeout=60):
    with urllib.request.urlopen(url, timeout=timeout) as response:
        return response.read()


def download(url, path, sha256=None):
    """Stream url to path; verify sha256 when given. Reuses a file that already matches."""
    if path.exists() and sha256 and file_sha256(path) == sha256:
        return path
    pending = path.with_name(path.name + '.part')
    with urllib.request.urlopen(url, timeout=60) as response, pending.open('wb') as out:
        shutil.copyfileobj(response, out, 1 << 20)
    if sha256 and file_sha256(pending) != sha256:
        pending.unlink()
        raise SystemExit(f'Checksum mismatch for {url}')
    pending.replace(path)
    return path


def file_sha256(path):
    digest = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b''):
            digest.update(chunk)
    return digest.hexdigest()


# --- Debian package indexes -------------------------------------------------

def parse_index(text, base=''):
    """{package: fields} from a Packages file, keeping the newest version of each."""
    packages = {}
    for block in text.split('\n\n'):
        fields = {}
        for line in block.splitlines():
            if line and not line[0].isspace() and ': ' in line:
                key, value = line.split(': ', 1)
                fields[key] = value
        if 'Package' in fields and 'Version' in fields:
            fields['_base'] = base
            name = fields['Package']
            if name not in packages or version_compare(fields['Version'], packages[name]['Version']) > 0:
                packages[name] = fields
    return packages


def merge(*indexes):
    merged = {}
    for index in indexes:
        for name, fields in index.items():
            if name not in merged or version_compare(fields['Version'], merged[name]['Version']) > 0:
                merged[name] = fields
    return merged


def _order(char):
    if char == '~':
        return -1
    if char.isalpha():
        return ord(char)
    return ord(char) + 256 if char else 0


def _compare_part(a, b):
    """dpkg's comparison of an upstream version or revision string."""
    while a or b:
        text_a, text_b = re.match(r'[^0-9]*', a).group(), re.match(r'[^0-9]*', b).group()
        for i in range(max(len(text_a), len(text_b))):
            ca = text_a[i] if i < len(text_a) else ''
            cb = text_b[i] if i < len(text_b) else ''
            if _order(ca) != _order(cb):
                return -1 if _order(ca) < _order(cb) else 1
        a, b = a[len(text_a):], b[len(text_b):]
        num_a, num_b = re.match(r'[0-9]*', a).group(), re.match(r'[0-9]*', b).group()
        if int(num_a or 0) != int(num_b or 0):
            return -1 if int(num_a or 0) < int(num_b or 0) else 1
        a, b = a[len(num_a):], b[len(num_b):]
    return 0


def version_compare(a, b):
    def split(v):
        epoch, _, rest = v.rpartition(':') if ':' in v else ('0', '', v)
        upstream, _, revision = rest.rpartition('-') if '-' in rest else (rest, '', '0')
        return int(epoch or 0), upstream, revision
    ea, ua, ra = split(a)
    eb, ub, rb = split(b)
    if ea != eb:
        return -1 if ea < eb else 1
    return _compare_part(ua, ub) or _compare_part(ra, rb)


def provides(index):
    """{virtual name: [real packages]}"""
    virtual = {}
    for name, fields in index.items():
        for item in fields.get('Provides', '').split(','):
            item = item.strip().split(' ')[0]
            if item:
                virtual.setdefault(item, []).append(name)
    return virtual


def resolve(roots, available, on_media):
    """The roots plus every dependency not in on_media (packages known to be installed).

    Version constraints are not checked: the newest version of each package is used,
    which is what apt would pick from the same indexes."""
    media_virtual = provides(on_media)
    virtual = provides(available)
    chosen = {}

    def satisfied(name):
        return name in on_media or name in media_virtual or name in chosen

    def add(name, root=False):
        if satisfied(name) and not root:
            return
        if name not in available:
            if name in virtual:
                name = sorted(virtual[name])[0]
                if satisfied(name):
                    return
            else:
                raise SystemExit(f'No package provides {name}')
        fields = available[name]
        chosen[name] = fields
        for field in ('Pre-Depends', 'Depends'):
            for clause in fields.get(field, '').split(','):
                options = [re.split(r'[\s:(]', alt.strip(), maxsplit=1)[0] for alt in clause.split('|') if alt.strip()]
                if not options or any(satisfied(o) for o in options):
                    continue
                add(next((o for o in options if o in available or o in virtual), options[0]))

    for root in roots:
        # Ship every root, even one already installed, so install.sh can name it.
        add(root, root=True)
    return chosen


# --- ISO handling -------------------------------------------------------------

XORRISO = 'xorriso'


def _native(path):
    """A path xorriso understands. On Windows, xorriso is an MSYS2/Cygwin build,
    which only takes absolute paths in /cygdrive/c/... form."""
    path = Path(path).resolve()
    if os.name == 'nt' and path.drive:
        return '/cygdrive/' + path.drive[0].lower() + path.as_posix()[2:]
    return str(path)


def xorriso(*args):
    args = [_native(a) if isinstance(a, Path) else a for a in args]
    result = subprocess.run([XORRISO, *args], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
    if result.returncode:
        raise SystemExit('xorriso failed:\n' + result.stderr[-3000:])


def extract(iso, inside, outside):
    xorriso('-osirrox', 'on', '-indev', iso, '-extract', inside, outside)
    outside.chmod(0o644)
    return outside


def patch_grub(text):
    entry = (f"menuentry '{MENU_LABEL}' {{\n"
             "    set background_color=black\n"
             f"    linux /install.amd/vmlinuz {BOOT_ARGS}\n"
             "    initrd /install.amd/initrd.gz\n"
             "}\n")
    match = re.search(r'^menuentry ', text, re.M)
    if not match:
        raise SystemExit('No menuentry found in /boot/grub/grub.cfg')
    return text[:match.start()] + entry + text[match.start():]


def patch_isolinux(text):
    entry = ('label hotspot\n'
             f'    menu label {MENU_LABEL}\n'
             '    menu default\n'
             '    kernel /install.amd/vmlinuz\n'
             f'    append initrd=/install.amd/initrd.gz {BOOT_ARGS}\n\n')
    return entry + text


def patch_speech(text):
    """Stop the BIOS menu from starting the speech installer after 30 s untouched,
    so the hotspot entry stays selected until Enter (as in the UEFI menu). The
    speech entry itself stays in the menu."""
    return ''.join(line for line in text.splitlines(keepends=True)
                   if not re.match(r'\s*(timeout|ontimeout|menu autoboot|# timeout)', line))


def debian_iso(work, given):
    if given:
        return Path(given)
    sums = fetch(DEBIAN_CD + 'SHA256SUMS').decode('utf-8', 'replace')
    match = re.search(r'^([0-9a-f]{64})\s+(debian-1[3-9][.0-9]*-amd64-netinst\.iso)$', sums, re.M)
    if not match:
        raise SystemExit('No amd64 netinst image listed in ' + DEBIAN_CD + 'SHA256SUMS')
    sha, name = match.groups()
    log('Debian image:', name)
    return download(DEBIAN_CD + name, work / name, sha)


def release_tag():
    """vX.Y.Z when the source is exactly a tagged release, else ''; the installed hotspot
    records it so Settings > Software updates knows what it runs."""
    try:
        tag = subprocess.run(['git', '-c', f'safe.directory={ROOT.as_posix()}', '-C', str(ROOT), 'describe',
                              '--tags', '--exact-match'], capture_output=True, text=True, check=True).stdout.strip()
        dirty = subprocess.run(['git', '-c', f'safe.directory={ROOT.as_posix()}', '-C', str(ROOT), 'status',
                                '--porcelain', '--', 'payload'], capture_output=True, text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return ''
    return tag if re.fullmatch(r'v\d+\.\d+\.\d+', tag) and not dirty else ''


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--iso', help='use this Debian 13 amd64 netinst image instead of downloading one')
    parser.add_argument('--work', type=Path, default=ROOT / 'build' / 'work', help='download cache (default build/work)')
    parser.add_argument('--output', type=Path, default=ROOT / 'build' / 'Wyse3040-Hotspot-amd64.iso')
    parser.add_argument('--xorriso', default='xorriso', help='path to the xorriso program')
    args = parser.parse_args()
    global XORRISO
    XORRISO = args.xorriso
    if not shutil.which(XORRISO):
        raise SystemExit('xorriso not found. Install it (apt install xorriso) or build in Docker; see the README.')
    args.work.mkdir(parents=True, exist_ok=True)

    iso = debian_iso(args.work, args.iso)
    with tempfile.TemporaryDirectory() as temp:
        temp = Path(temp)
        debian = merge(*(parse_index(lzma.decompress(fetch(base + path)).decode('utf-8', 'replace'), base)
                         for base, path in DEBIAN_REPOS))
        mmdvm = parse_index(gzip.decompress(fetch(MMDVM_DEB + MMDVM_INDEX)).decode('utf-8', 'replace'), MMDVM_DEB)
        seeds = [n for n, f in debian.items() if f.get('Priority') in ('required', 'important', 'standard')]
        base_system = resolve(seeds + PRESEED_PACKAGES, debian, {})
        chosen = resolve(ROOTS, merge(debian, mmdvm), base_system)
        log(f'{len(chosen)} packages to ship:')

        stage = temp / 'hotspot'
        shutil.copytree(PAYLOAD, stage, ignore=shutil.ignore_patterns('debs', '__pycache__', '*.pyc', 'debs.sha256', 'VERSION'))
        version = release_tag()
        if version:
            (stage / 'VERSION').write_text(version + '\n', encoding='ascii', newline='\n')
        log(f'Release: {version or "untagged build (the hotspot shows its version as unknown)"}')
        debs = stage / 'debs'
        debs.mkdir()
        cache = args.work / 'debs'
        cache.mkdir(exist_ok=True)
        for name in sorted(chosen):
            fields = chosen[name]
            filename = Path(fields['Filename']).name
            log(f"  {name} {fields['Version']}")
            download(fields['_base'] + fields['Filename'].removeprefix('./'), cache / filename, fields['SHA256'])
            shutil.copy(cache / filename, debs / filename)
        (stage / 'debs.sha256').write_text(''.join(f'{file_sha256(p)}  {p.name}\n' for p in sorted(debs.iterdir())), newline='\n')

        grub = temp / 'grub.cfg'
        grub.write_text(patch_grub(extract(iso, '/boot/grub/grub.cfg', temp / 'grub-original.cfg').read_text()), newline='\n')
        txt = temp / 'txt.cfg'
        txt.write_text(patch_isolinux(extract(iso, '/isolinux/txt.cfg', temp / 'txt-original.cfg').read_text()), newline='\n')
        speech = temp / 'spkgtk.cfg'
        speech.write_text(patch_speech(extract(iso, '/isolinux/spkgtk.cfg', temp / 'spkgtk-original.cfg').read_text()), newline='\n')

        # Keep /md5sum.txt valid so the installer's media check still passes.
        sums = {}
        for line in extract(iso, '/md5sum.txt', temp / 'md5-original.txt').read_text().splitlines():
            if '  ' in line:
                digest, name = line.split('  ', 1)
                sums[name] = digest
        changed = {'./boot/grub/grub.cfg': grub, './isolinux/txt.cfg': txt, './isolinux/spkgtk.cfg': speech}
        changed.update({'./hotspot/' + p.relative_to(stage).as_posix(): p for p in stage.rglob('*') if p.is_file()})
        for name, path in changed.items():
            sums[name] = hashlib.md5(path.read_bytes()).hexdigest()
        md5 = temp / 'md5sum.txt'
        md5.write_text(''.join(f'{sums[name]}  {name}\n' for name in sorted(sums)), newline='\n')

        args.output.unlink(missing_ok=True)
        log('Writing', args.output)
        xorriso('-indev', iso, '-outdev', args.output, '-boot_image', 'any', 'replay',
                '-map', stage, '/hotspot',
                '-map', grub, '/boot/grub/grub.cfg',
                '-map', txt, '/isolinux/txt.cfg',
                '-map', speech, '/isolinux/spkgtk.cfg',
                '-map', md5, '/md5sum.txt')
    log(f'Done: {args.output} ({args.output.stat().st_size / 2**20:.0f} MiB)')
    log('Write it to a USB stick (for example with Rufus in DD mode, or dd) and boot the Wyse from it.')


if __name__ == '__main__':
    sys.exit(main())
