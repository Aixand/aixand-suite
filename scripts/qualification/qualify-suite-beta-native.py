"""Exercise the packages emitted by the pinned Suite beta candidate builds."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import plistlib
import shutil
import signal
import subprocess
import tempfile
import time


SOURCE = Path(__file__).resolve().parents[2]
VERSION = os.environ['SUITE_CANDIDATE_VERSION']
SEQUENCE = int(os.environ['SUITE_CANDIDATE_SEQUENCE'])
REVISION = os.environ['SUITE_CANDIDATE_SOURCE']


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def read_json(path):
    return json.loads(path.read_text())


def runtime_build(runtime, record):
    manifest = read_json(runtime / 'manifest.json')
    assert manifest['version'] == VERSION and manifest['releaseSequence'] == SEQUENCE
    assert manifest['build'] == record['build']
    trust = read_json(runtime / 'update-config.json')
    assert trust['enabled'] and trust['origin'] == 'https://downloads.aixand.org'
    kit = read_json(runtime / 'products/catalog.json')
    actual = {assembly['id']: next(iter(assembly['products'].values()))['version']
              for assembly in kit['assemblies']}
    assert actual == {
        'undercurrent': '0.1.0-beta.1', 'carrier': '0.1.0-beta.1',
        'agent-manager': '0.1.3-beta.2', 'conversation-manager': '0.1.3-beta.1',
        'mcp-manager': '0.1.0-beta.1', 'prompt-manager': '0.1.0-beta.1',
        'skill-manager': '0.1.0-beta.1', 'runner': '0.1.0-alpha.3',
        'orchestration-mcp': '0.1.0-alpha.3',
    }, actual
    return manifest


class Fixture:
    def __init__(self, work, evidence):
        self.work = work
        self.evidence = evidence
        home = work / 'home'
        home.mkdir()
        self.workspace = work / 'state'
        self.workspace.mkdir()
        self.marker = self.workspace / 'retained-user-data'
        self.marker.write_text('synthetic qualification data')
        self.env = {
            'PATH': '/usr/bin:/bin:/usr/sbin:/sbin',
            'HOME': str(home),
            'USERPROFILE': str(home),
            'XDG_CONFIG_HOME': str(home / 'config'),
            'XDG_DATA_HOME': str(home / 'data'),
            'XDG_CACHE_HOME': str(home / 'cache'),
            'XDG_STATE_HOME': str(home / 'state'),
            'AIXAND_LOCAL_HOME': str(self.workspace),
            'AIXAND_SHARED_PRODUCT_PREFIX': str(work / 'products'),
            'AIXAND_SKIP_PATH_REGISTRATION': '1',
            'SUITE_CONNECT_RECEIPTS': os.environ.get('SUITE_CONNECT_RECEIPTS', ''),
        }
        self.checks = []

    def run(self, label, *args, timeout=900):
        print(f'{self.evidence.name} {label}', flush=True)
        with (self.evidence / (label + '.log')).open('w') as log:
            subprocess.run(args, env=self.env, cwd=self.work, stdout=log,
                           stderr=subprocess.STDOUT, timeout=timeout, check=True)
        self.checks.append(label)

    def retained(self):
        assert self.marker.read_text() == 'synthetic qualification data'

    def verify_runtime(self, runtime, record, verifier, *options):
        manifest = runtime_build(runtime, record)
        self.run('runtime', runtime / 'node/bin/node', SOURCE / 'scripts/runtime' / verifier,
                 runtime, *options)
        assert 'Verified three authenticated Connect downloads' in (self.evidence / 'runtime.log').read_text()
        self.checks.append('managed-connect-downloads')
        return manifest


def launch_mac(fixture, app):
    info = plistlib.loads((app / 'Contents/Info.plist').read_bytes())
    executable = app / 'Contents/MacOS' / info['CFBundleExecutable']
    assert executable.is_file()
    with (fixture.evidence / 'launch.log').open('w') as log:
        process = subprocess.Popen([executable], env=fixture.env, cwd=fixture.work,
                                   stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            time.sleep(12)
            assert process.poll() is None, 'Application exited before the launch check'
            listeners = subprocess.run(['/usr/sbin/lsof', '-nP', '-a', '-p', str(process.pid),
                                        '-iTCP', '-sTCP:LISTEN'], capture_output=True, text=True)
            assert listeners.returncode == 1 and not listeners.stdout.strip()
            fixture.checks.append('native-process-and-no-listener')
        finally:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait()


def mac_bundle(fixture, role, package, record):
    mount = fixture.work / 'mount'
    mount.mkdir()
    fixture.run('mount', '/usr/bin/hdiutil', 'attach', '-readonly', '-nobrowse',
                '-mountpoint', mount, package, timeout=240)
    try:
        source, = mount.glob('*.app')
        installed = fixture.work / source.name
        fixture.run('install', '/usr/bin/ditto', source, installed)
        fixture.run('code-signature', '/usr/bin/codesign', '--verify', '--deep', '--strict', installed)
        runtime = installed / 'Contents/Resources/runtime'
        if role == 'desktop':
            fixture.verify_runtime(runtime, record, 'verify-products.mjs', '--installed-package')
        else:
            assert not runtime.exists(), 'Client must exclude the local runtime'
        launch_mac(fixture, installed)
        shutil.rmtree(installed)
        fixture.run('repair', '/usr/bin/ditto', source, installed)
        fixture.run('repaired-code-signature', '/usr/bin/codesign', '--verify', '--deep', '--strict', installed)
        fixture.retained()
        shutil.rmtree(installed)
        assert not installed.exists()
        fixture.retained()
        fixture.checks.append('uninstall-preserves-data')
    finally:
        fixture.run('detach', '/usr/bin/hdiutil', 'detach', mount, timeout=90)


def deb_package(fixture, role, package, record):
    name = subprocess.check_output(['dpkg-deb', '--field', package, 'Package'], text=True).strip()
    version = subprocess.check_output(['dpkg-deb', '--field', package, 'Version'], text=True).strip()
    expected = VERSION.replace('-', '~', 1) + '-' + str(SEQUENCE) if role == 'desktop' else VERSION
    assert version == expected, (version, expected)
    binary = Path('/usr/bin/aixand-' + role)
    try:
        fixture.run('install', 'dpkg', '-i', package)
        owned = subprocess.check_output(['dpkg-query', '--listfiles', name], text=True).splitlines()
        assert str(binary) in owned and binary.is_file()
        if role == 'desktop':
            fixture.verify_runtime(Path('/usr/lib/Aixand/runtime'), record, 'verify-products.mjs', '--installed-package')
        else:
            assert not any('/runtime/python/' in item for item in owned)
        fixture.run('window', 'xvfb-run', '-a', 'dbus-run-session', '--', '/usr/bin/python3',
                    SOURCE / 'scripts/qualification/alpha4-linux-window.py', binary, role)
        fixture.run('repair', 'dpkg', '-i', package)
        fixture.retained()
        fixture.run('uninstall', 'dpkg', '-r', name)
        assert not binary.exists()
        fixture.retained()
        fixture.checks.append('uninstall-preserves-data')
    finally:
        if binary.exists():
            fixture.run('cleanup', 'dpkg', '-r', name)


def server_setup(fixture, package, record, mac):
    # ZIP extraction on Actions does not preserve executable mode.
    if not os.access(package, os.X_OK):
        package.chmod(0o755)
    if mac:
        fixture.run('code-signature', '/usr/bin/codesign', '--verify', '--strict', package)
    destination = fixture.work / 'app'
    receipt = destination / 'server-installation.json'
    fixture.run('installer-version', package, '--version')
    assert (fixture.evidence / 'installer-version.log').read_text().strip() == VERSION
    try:
        fixture.run('install', package, 'install', '--directory', destination, '--configure-later',
                    '--installation-mode', 'isolated', '--yes')
        assert Path(read_json(receipt)['workspace']).resolve() == fixture.workspace.resolve()
        fixture.run('installed-version', destination / 'bin/aixand-server', '--version')
        assert (fixture.evidence / 'installed-version.log').read_text().strip() == VERSION
        fixture.verify_runtime(destination / 'runtime', record, 'verify-server.mjs')
        fixture.run('repair', package, 'repair', '--directory', destination, '--configure-later', '--yes')
        fixture.retained()
        fixture.run('uninstall', package, 'uninstall', '--directory', destination,
                    '--remove-target', 'application', '--yes')
        assert not receipt.exists() and not (destination / 'bin/aixand-server').exists()
        fixture.retained()
        fixture.checks.append('uninstall-preserves-data')
    finally:
        if receipt.exists():
            fixture.run('cleanup', package, 'uninstall', '--directory', destination,
                        '--remove-target', 'application', '--yes')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('artifact', type=Path)
    parser.add_argument('evidence', type=Path)
    parser.add_argument('target', choices=('linux-x86_64-gnu', 'macos-arm64'))
    parser.add_argument('--role', choices=('client', 'desktop', 'server'))
    args = parser.parse_args()
    receipt, = args.artifact.resolve().rglob('installers.json')
    records = {item['role']: item for item in read_json(receipt)['editions']}
    assert set(records) == {'client', 'desktop', 'server'}
    mac = args.target == 'macos-arm64'
    roles = (args.role,) if args.role else ('desktop', 'client', 'server')
    results = {}
    for role in roles:
        evidence = args.evidence.resolve() / role
        evidence.mkdir(parents=True)
        record = records[role]
        extension = '.dmg' if mac else '.deb'
        names = [name for name in record['installers']
                 if name.endswith('-setup' if role == 'server' else extension)]
        filename, = names
        assert Path(filename).name == filename
        package = receipt.parent / role / filename
        package_hash = digest(package)
        assert package_hash == record['installer_sha256'][filename]
        if role == 'client':
            assert record['releaseSequence'] == SEQUENCE and record['version'] == VERSION
            assert record['nativeUpdater']['trust']['enabled']
        with tempfile.TemporaryDirectory(prefix='a4-native-', dir='/tmp') as work:
            fixture = Fixture(Path(work).resolve(), evidence)
            try:
                if role == 'server':
                    server_setup(fixture, package, record, mac)
                elif mac:
                    mac_bundle(fixture, role, package, record)
                else:
                    deb_package(fixture, role, package, record)
                passed = True
            except (AssertionError, OSError, subprocess.SubprocessError) as error:
                print(repr(error), flush=True)
                passed = False
            results[role] = {'passed': passed, 'target': args.target, 'role': role, 'version': VERSION,
                             'sequence': SEQUENCE, 'sourceRevision': REVISION, 'build': record['build'],
                             'package': filename, 'packageSha256': package_hash, 'checks': fixture.checks}
        (args.evidence / 'result.json').write_text(json.dumps(results, indent=2) + '\n')
    if not all(record['passed'] for record in results.values()):
        raise SystemExit(1)


if __name__ == '__main__':
    main()
