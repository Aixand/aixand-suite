"""Verify and stage the reviewed managed Connect archives for a Suite runtime."""
from __future__ import annotations

import json
import shutil
import tarfile
import tempfile
import zipfile
from pathlib import Path

from artifacts import DIGEST, digest_file, require


MANAGED = {
    'aixand-connect-managed-linux-x86_64.tar.gz': ('Linux', 'x86_64'),
    'aixand-connect-managed-macos-arm64.tar.gz': ('Darwin', 'arm64'),
    'aixand-connect-managed-windows-x86_64.zip': ('Windows', 'AMD64'),
}
LIMIT = 64 * 1024
MAX_ARCHIVE = 128 * 1024**2
INSTALLERS = 'managed-installers.json'


def bundle_inventory(path):
    directory = path.name.removesuffix('.tar.gz').removesuffix('.zip')
    name = directory + '/runtime.json'
    if path.suffix == '.zip':
        with zipfile.ZipFile(path) as bundle:
            with bundle.open(name) as stream:
                raw = stream.read(LIMIT + 1)
    else:
        with tarfile.open(path, 'r:gz') as bundle:
            member = bundle.getmember(name)
            require(member.isfile(), 'Invalid managed Connect runtime inventory')
            with bundle.extractfile(member) as stream:
                raw = stream.read(LIMIT + 1)
    require(len(raw) <= LIMIT, 'Managed Connect runtime inventory is too large')
    body = json.loads(raw)
    require(isinstance(body, dict), 'Invalid managed Connect runtime inventory')
    return body


def stage_managed(source, destination, version):
    source, destination = Path(source), Path(destination)
    checksums = {}
    for line in (source / 'SHA256SUMS').read_text(encoding='ascii').splitlines():
        parts = line.split()
        require(len(parts) == 2, 'Invalid managed Connect checksum entry')
        sha, name = parts
        require(name in MANAGED and name not in checksums and DIGEST.fullmatch(sha),
                'Unexpected managed Connect checksum entry')
        checksums[name] = sha
    require(set(checksums) == set(MANAGED), 'Expected checksums for all managed Connect archives')

    destination.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.connect-bundles-', dir=destination.parent) as temporary:
        staging = Path(temporary)
        installers = []
        for name, (system, arch) in MANAGED.items():
            path, target = source / name, staging / name
            require(path.is_file() and not path.is_symlink() and 0 < path.stat().st_size <= MAX_ARCHIVE,
                    'Invalid managed Connect archive: ' + name)
            shutil.copyfile(path, target)
            require(digest_file(target) == checksums[name], 'Managed Connect checksum differs: ' + name)
            body = bundle_inventory(target)
            require(body.get('connect') == version and body.get('platform') == system
                    and str(body.get('arch')).lower() == arch.lower(),
                    'Managed Connect archive version or target differs: ' + name)
            if body.get('installer') == 1:
                installers.append(name)
        if installers:
            (staging / INSTALLERS).write_text(json.dumps(installers) + '\n')
        for payload in staging.iterdir():
            payload.replace(destination / payload.name)


def stage_runtime(source, runtime, version):
    destination = Path(runtime) / 'connect'
    stage_managed(source, destination, version)
    marker = destination / INSTALLERS
    require(marker.is_file() and set(json.loads(marker.read_text())) == set(MANAGED),
            'Native release requires installable managed Connect downloads for all three targets')
