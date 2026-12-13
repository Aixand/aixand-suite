"""Prepare the Suite source stack and qualify it before selecting it."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile


DEFAULT_SOURCES = ('agent-manager', 'carrier', 'undercurrent')


def selected_sources(overrides):
    names = [item.split('=', 1)[0] for item in overrides]
    return [name for name in DEFAULT_SOURCES if name not in names] + overrides


def node_dependencies(root, apps, run):
    runtime = subprocess.check_output(
        ['node', '-p', 'JSON.stringify([process.version, process.platform, process.arch])'], text=True)
    npm = subprocess.check_output(['npm', '--version'], text=True)
    for name in apps:
        command = {'server': 'nest', 'web': 'vite'}[name]
        app = root / 'apps' / name
        inputs = hashlib.sha256()
        inputs.update((runtime + npm).encode())
        for file in ('package.json', 'package-lock.json', '.npmrc'):
            path = app / file
            if path.is_file():
                inputs.update(file.encode())
                inputs.update(path.read_bytes())
        fingerprint = inputs.hexdigest()
        marker = app / 'node_modules/.aixand-develop'
        binary = app / 'node_modules/.bin' / (command + ('.cmd' if os.name == 'nt' else ''))
        if marker.is_file() and marker.read_text() == fingerprint and binary.is_file():
            print(f'Reusing {name} Node dependencies', flush=True)
            continue
        run(['npm', 'ci', '--include=dev', '--no-audit', '--no-fund'], cwd=app)
        if not binary.is_file():
            raise ValueError(f'{name} setup did not install {binary}')
        marker.write_text(fingerprint)


def link_source(source, target):
    if target.is_symlink() and target.resolve() == source.resolve():
        return
    target.symlink_to(source, target_is_directory=source.is_dir())


def cargo_sources(root, undercurrent):
    """Give Cargo the expected sibling layout for an alternate checkout."""
    if undercurrent == (root.parent / 'undercurrent').resolve():
        return root
    key = hashlib.sha256(os.fsencode(undercurrent)).hexdigest()[:16]
    staging = root / 'build/dev-cargo' / key
    suite = staging / 'aixand-suite'
    suite.mkdir(parents=True, exist_ok=True)
    link_source(undercurrent, staging / 'undercurrent')
    (suite / 'workflow').mkdir(exist_ok=True)
    link_source(root / 'workflow/ir', suite / 'workflow/ir')
    for crate in ('workflow/runner', 'apps/server/bridge', 'apps/server/workflow-bridge'):
        source = root / crate
        target = suite / crate
        target.mkdir(parents=True, exist_ok=True)
        for name in ('Cargo.toml', 'Cargo.lock', 'rust-toolchain.toml'):
            file = source / name
            if file.is_file() and (not (target / name).is_file() or file.read_bytes() != (target / name).read_bytes()):
                shutil.copyfile(file, target / name)
        link_source(source / 'src', target / 'src')
    return suite


def build_native(root, profile, run):
    run([sys.executable, '-B', root / 'scripts/verify-workflow-ir.py', '--runner'], cwd=root)
    undercurrent = Path(profile['sources']['undercurrent']['path']).parent.resolve()
    rust = subprocess.check_output(['rustc', '-vV'], cwd=root, text=True)
    host = next(line.removeprefix('host: ') for line in rust.splitlines() if line.startswith('host: '))
    suite = cargo_sources(root, undercurrent)
    env = {**os.environ, 'PYO3_PYTHON': profile['python']}
    suffix = '.exe' if os.name == 'nt' else ''

    def build(manifest, target, extra=()):
        output = root / 'build' / target
        run(['cargo', 'build', '--locked', '--target', host, '--manifest-path', manifest,
             '--target-dir', output, *extra], cwd=manifest.parent, env=env)
        return output / host / 'debug'

    uc = build(undercurrent / 'Cargo.toml', 'dev-undercurrent',
               ('-p', 'undercurrent-cli', '-p', 'undercurrent-daemon', '-p', 'undercurrent-python-bridge'))
    runner = build(suite / 'workflow/runner/Cargo.toml', 'dev-runner', ('--features', 'sdk'))
    terminal = build(suite / 'apps/server/bridge/Cargo.toml', 'dev-server-bridges')
    workflow = build(suite / 'apps/server/workflow-bridge/Cargo.toml', 'dev-server-bridges')
    return {'undercurrent': str(uc), 'runner': str(runner / ('runner' + suffix)),
            'terminalBridge': str(terminal / ('aixand-terminal-bridge' + suffix)),
            'workflowBridge': str(workflow / ('aixand-workflow-bridge' + suffix))}


def develop_full_stack(root, overrides, all_sources, run, *, server_only=False):
    if all_sources and overrides:
        raise ValueError('Choose --local-sources or individual --source overrides')
    missing = [name for name in ('node', 'npm', 'uv', 'cargo', 'rustc') if not shutil.which(name)]
    if missing:
        raise ValueError('Missing development tools: ' + ', '.join(missing))
    directory = root / '.aixand/dev'
    directory.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(directory / 'full-stack.sqlite', timeout=0)) as lock:
        try:
            lock.execute('BEGIN IMMEDIATE')
        except sqlite3.OperationalError as error:
            if error.sqlite_errorcode == sqlite3.SQLITE_BUSY:
                raise ValueError('Full-stack setup is already running for this checkout') from error
            raise
        sources = (['--local-sources'] if all_sources else
                   [arg for item in selected_sources(overrides) for arg in ('--source', item)])
        with tempfile.TemporaryDirectory(prefix='setup-', dir=directory) as temporary:
            profile_path = Path(temporary) / 'sources.json'
            run([sys.executable, '-B', root / 'scripts/prepare-dependencies.py',
                 '--profile-output', profile_path, '--native-undercurrent', *sources])
            profile = json.loads(profile_path.read_text())
            node_dependencies(root, ('server',) if server_only else ('server', 'web'), run)
            profile['nativeBuild'] = build_native(root, profile, run)
            profile_path.write_text(json.dumps(profile, indent=2) + '\n')
            dotenv = root / 'apps/server/.env'
            if not dotenv.exists():
                content = dotenv.with_name('.env.example').read_bytes()
                try:
                    with os.fdopen(os.open(dotenv, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb') as stream:
                        stream.write(content)
                except FileExistsError:
                    pass
            run(['node', root / 'scripts/dev.mjs', 'doctor', '--sources', '--profile-file', profile_path])
            profile_path.replace(directory / 'sources.json')
    target = 'Server' if server_only else 'Full-stack'
    flag = ' --server-only' if server_only else ''
    print(f'{target} development is ready. Start it with ./dev.sh serve{flag} --watch-sources.', flush=True)
