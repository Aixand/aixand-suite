"""Build and smoke-test a native Connect download using checksum-pinned wheels."""
import argparse
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'scripts/runtime'))

import dependencies
from artifacts import require
from components import inventory
from connect_payload import MANAGED, bundle_inventory

TARGETS = dict(zip(
    ('linux-x86_64-gnu', 'macos-arm64', 'windows-x86_64-msvc'), MANAGED, strict=True))
MANAGERS = ('aixand-agent-manager', 'aixand-conversation-manager',
            'aixand-lib-filesystem', 'aixand-lib-local-runtime')


def run(*args):
    return subprocess.check_output([str(arg) for arg in args], text=True).strip()


def verify_install(bundle, work, version, *, windows):
    python = bundle / ('python/python.exe' if windows else 'python/bin/python3')
    project = work / 'project'
    project.mkdir()
    install = work / 'installed'
    args = (python, '-I', '-B', bundle / 'install.py', '--install-dir', install)
    subprocess.run([*args, '--bind', '100.64.0.1', '--project-root', project], check=True)
    settings = install / 'receiver.json'
    original = settings.read_bytes()
    subprocess.run(args, check=True)
    require(settings.read_bytes() == original, 'Connect reinstall changed receiver settings')
    runtime, = (install / 'versions').iterdir()
    installed_python = runtime / ('python/python.exe' if windows else 'python/bin/python3')
    require(run(installed_python, '-I', '-B', runtime / 'companion.pyz', '--version') == version,
            'Installed Connect version disagrees')
    run(installed_python, '-I', '-B', '-c',
        'import agent_manager, conversation_manager; '
        'from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey; '
        'X25519PrivateKey.generate()')


def build(target, output):
    name = TARGETS[target]
    output.mkdir(parents=True, exist_ok=True)
    version = inventory(ROOT)['connect']['version']
    extra = json.loads((ROOT / 'release/connect-companion-wheels.json').read_text())
    require(extra['schema'] == 1, 'Unsupported Connect wheel lock')
    python_lock = dependencies.locked()['python']
    wheels = {key: python_lock[key] for key in MANAGERS} | extra['common'] | extra['targets'][target]
    windows = target.startswith('windows-')
    with tempfile.TemporaryDirectory(prefix='connect-build-') as directory:
        work = Path(directory).resolve()
        wheelhouse = work / 'wheels'
        for wheel in wheels.values():
            dependencies.download(wheel, wheelhouse / wheel['filename'])
        python = Path(run('uv', 'python', 'find', '--managed-python', '3.12.14')).resolve()
        python_root = python.parent if windows else python.parent.parent
        bundle_name = name.removesuffix('.tar.gz').removesuffix('.zip')
        bundle = work / bundle_name
        subprocess.run([sys.executable, '-B', ROOT / 'services/connect/build_managed_companion.py',
                        '--python-root', python_root, '--wheelhouse', wheelhouse, '--output', bundle], check=True)
        archive = work / name
        if windows:
            with zipfile.ZipFile(archive, 'w', compression=zipfile.ZIP_DEFLATED) as stream:
                for file in sorted(bundle.rglob('*')):
                    if file.is_file():
                        stream.write(file, file.relative_to(work).as_posix())
        else:
            with tarfile.open(archive, 'w:gz', compresslevel=6) as stream:
                stream.add(bundle, arcname=bundle_name)
        unpacked = work / 'unpacked'
        if windows:
            with zipfile.ZipFile(archive) as stream:
                stream.extractall(unpacked)
        else:
            with tarfile.open(archive) as stream:
                stream.extractall(unpacked, filter='data')
        body = bundle_inventory(archive)
        system, arch = MANAGED[name]
        require(body['connect'] == version and body['platform'] == system and body['arch'].lower() == arch.lower(),
                'Connect archive version or platform differs')
        require(body['wheels'] == {wheel['filename']: wheel['sha256'] for wheel in wheels.values()},
                'Connect archive wheel inventory differs')
        verify_install(unpacked / bundle_name, work, version, windows=windows)
        shutil.copyfile(archive, output / name)
        print(f'{dependencies.digest(output / name)}  {name}')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--target', required=True, choices=TARGETS)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    build(args.target, args.output)
