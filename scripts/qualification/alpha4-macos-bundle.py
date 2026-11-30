"""Verify the exact Desktop update archive against its candidate disk image."""

import hashlib
import json
from pathlib import Path
import os
import stat
import subprocess
import sys
import tarfile
import tempfile


def tree(bundle):
    entries = []
    for path in sorted(bundle.rglob('*')):
        relative = path.relative_to(bundle).as_posix()
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode):
            entries.append([relative, 'symlink', os.readlink(path)])
        elif stat.S_ISDIR(info.st_mode):
            entries.append([relative, 'directory'])
        elif stat.S_ISREG(info.st_mode):
            with path.open('rb') as stream:
                digest = hashlib.file_digest(stream, 'sha256').hexdigest()
            entries.append([relative, 'file', digest, info.st_size, info.st_mode & 0o111])
        else:
            raise ValueError(f'Unexpected entry inside the app bundle: {relative}')
    return entries


dmg, archive, expected_build, report = sys.argv[1:]
with tempfile.TemporaryDirectory(prefix='a4-bundle-', dir='/tmp') as scratch:
    base = Path(scratch).resolve()
    mount, unpacked = base / 'image', base / 'update'
    mount.mkdir()
    unpacked.mkdir()
    subprocess.run(['hdiutil', 'attach', '-readonly', '-nobrowse', '-mountpoint', mount, dmg],
                   check=True, capture_output=True, timeout=240)
    try:
        with tarfile.open(archive) as package:
            package.extractall(unpacked, filter='data')
        native, = mount.glob('*.app')
        update, = unpacked.glob('*.app')
        entries = tree(native)
        assert entries == tree(update), 'Update archive and installer bundle differ'
        for app in (native, update):
            subprocess.run(['codesign', '--verify', '--deep', '--strict', app], check=True, timeout=120)
            manifest = json.loads((app / 'Contents/Resources/runtime/manifest.json').read_text())
            assert manifest['build'] == expected_build
            assert manifest['version'] == '0.1.0-alpha.4' and manifest['releaseSequence'] == 4
        Path(report).write_text(json.dumps({'verified': True, 'build': expected_build, 'entries': len(entries),
            'bundleSha256': hashlib.sha256(json.dumps(entries, separators=(',', ':')).encode()).hexdigest()}, indent=2) + '\n')
    finally:
        subprocess.run(['hdiutil', 'detach', mount], check=True, capture_output=True, timeout=90)
