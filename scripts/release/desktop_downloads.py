"""Create a Linux Desktop download index from the qualified Debian package."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import tarfile
import zipfile
from urllib.parse import quote

from artifacts import digest_file, require
from connect_payload import INSTALLERS, LIMIT, MANAGED, MAX_ARCHIVE, bundle_inventory


INDEX = 'DESKTOP-DOWNLOADS.json'
CONNECT_PATH = 'usr/lib/Aixand/runtime/connect/'
PLATFORMS = {'Linux': 'Linux x86-64', 'Darwin': 'macOS Apple silicon', 'Windows': 'Windows x86-64'}


def extract_companions(package, output):
    paths = {CONNECT_PATH + name: name for name in (*MANAGED, INSTALLERS)}
    seen = set()
    marker = None
    with subprocess.Popen(['dpkg-deb', '--fsys-tarfile', str(package.resolve())], stdout=subprocess.PIPE) as process:
        try:
            with tarfile.open(fileobj=process.stdout, mode='r|') as archive:
                for member in archive:
                    name = paths.get(member.name.removeprefix('./'))
                    if name is None:
                        continue
                    maximum = LIMIT if name == INSTALLERS else MAX_ARCHIVE
                    require(name not in seen and member.isfile() and 0 < member.size <= maximum,
                            'Invalid managed Connect member in Desktop package: ' + name)
                    seen.add(name)
                    with archive.extractfile(member) as stream:
                        if name == INSTALLERS:
                            marker = json.load(stream)
                        else:
                            with (output / name).open('xb') as destination:
                                shutil.copyfileobj(stream, destination)
        except tarfile.TarError as error:
            raise ValueError('Could not read the Desktop Debian package') from error
        # Read through the end of the data tar to let dpkg-deb finish normally.
        while process.stdout.read(1024 * 1024):
            pass
        require(process.wait() == 0, 'Could not read the Desktop Debian package')
    require(seen == set(paths.values()), 'Desktop package must include all three managed Connect installers')
    require(isinstance(marker, list) and len(marker) == len(MANAGED)
            and all(isinstance(name, str) for name in marker) and set(marker) == set(MANAGED),
            'Desktop package must advertise all three managed Connect installers')


def asset_url(tag, filename):
    return f'https://github.com/Aixand/aixand-suite/releases/download/{quote(tag, safe="/")}/{quote(filename)}'


def write_downloads(output, tag, descriptor, connect_version):
    package = descriptor['package']
    extract_companions(output / package['filename'], output)
    companions = []
    for name, (system, arch) in MANAGED.items():
        path = output / name
        try:
            data = bundle_inventory(path)
        except (tarfile.TarError, zipfile.BadZipFile, KeyError) as error:
            raise ValueError('Invalid managed Connect archive: ' + name) from error
        require(data.get('connect') == connect_version and data.get('platform') == system
                and str(data.get('arch')).lower() == arch.lower() and data.get('installer') == 1,
                'Managed Connect installer version or target differs: ' + name)
        companions.append({'platform': PLATFORMS[system], 'version': connect_version, 'filename': name,
                           'sha256': digest_file(path), 'size': path.stat().st_size, 'url': asset_url(tag, name)})
    index = {
        'schema': 1, 'kind': 'suite-desktop-linux', 'tag': tag,
        'desktop': {**package, 'version': descriptor['version'], 'target': descriptor['target'],
                    'sourceRevision': descriptor['build'], 'releaseSequence': descriptor['sequence'],
                    'url': asset_url(tag, package['filename'])},
        'companions': companions,
    }
    (output / INDEX).write_text(json.dumps(index, indent=2) + '\n')
    (output / 'RELEASE-NOTES.md').write_text(download_notes(index))


def download_notes(index):
    desktop = index['desktop']
    lines = ['## Aixand Suite Desktop for Linux', '',
             f"Install the full Suite on your Linux computer. [Download the x86-64 Debian package]({desktop['url']}).",
             '', '## Aixand Connect companions', '',
             'Install one companion on each receiving computer, then pair it under **Settings → Devices** in Suite.', '']
    for companion in index['companions']:
        lines.append(f"- [{companion['platform']} companion]({companion['url']})")
    lines += ['', f"[SHA-256 download checksums]({asset_url(index['tag'], 'SHA256SUMS')})", '']
    return '\n'.join(lines)
