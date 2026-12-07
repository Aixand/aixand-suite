#!/usr/bin/env python3
"""Prepare Suite's pinned or editable development interpreter."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import tomllib

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts/runtime'))
import dependencies

PYTHON_VERSION = '3.12.14'
PROFILE = ROOT / '.aixand/dev/sources.json'
SUITE_PROJECTS = ('workflow/runner/python', 'sdks/python', 'services/connect', 'mcps/orchestration')
EXTRAS = {'aixand-lib-local-runtime': '[websocket]', 'aixand-agent-manager': '[mcp,undercurrent]',
          'aixand-conversation-manager': '[claude-sdk]'}
SOURCE_PROJECTS = {
    **{name: (f'manager-suites/{name}', f'aixand-{name}', name.replace('-', '_'))
       for name in dependencies.MANAGERS},
    'filesystem': ('aixand-libraries/filesystem', 'aixand-lib-filesystem', 'aixand_filesystem'),
    'local-runtime': ('aixand-libraries/local-runtime', 'aixand-lib-local-runtime', 'aixand_local_runtime'),
    'github-source': ('aixand-libraries/github-source', 'aixand-lib-github-source', 'github_source'),
    'carrier': ('carrier', 'aixand-carrier-mcp', 'carrier'),
    'undercurrent': ('undercurrent/python', 'aixand-undercurrent-sdk', 'undercurrent'),
}


def source_projects(requested):
    selected = {}
    for item in requested:
        name, separator, override = item.partition('=')
        if name not in SOURCE_PROJECTS or name in selected or (separator and not override):
            raise ValueError(f'Invalid or duplicate source {item!r}. Choose from: {", ".join(SOURCE_PROJECTS)}')
        sibling, distribution, module = SOURCE_PROJECTS[name]
        path = (Path(override).expanduser() if separator else ROOT.parent / sibling).resolve()
        if name == 'undercurrent' and (path / 'python/pyproject.toml').is_file():
            path = path / 'python'
        metadata = path / 'pyproject.toml'
        if not metadata.is_file():
            raise ValueError(f'{name}: missing {metadata}')
        project = tomllib.loads(metadata.read_text(encoding='utf-8')).get('project', {})
        if project.get('name') != distribution:
            raise ValueError(f'{name}: expected {distribution} in {metadata}')
        selected[name] = {'path': str(path), 'distribution': distribution, 'module': module}
    return selected


def install(environment, selected):
    python = python_path(environment)
    if not python.is_file():
        subprocess.run(['uv', 'venv', '--python', PYTHON_VERSION, str(environment)], check=True)
    editable = {item['distribution']: item['path'] for item in selected.values()}
    with tempfile.TemporaryDirectory(prefix='suite-dependencies-') as temporary:
        temporary = Path(temporary)
        requirements = []
        for name, record in dependencies.locked()['python'].items():
            extras = EXTRAS.get(name, '')
            if name in editable:
                requirements.extend(('--editable', editable[name] + extras))
            else:
                wheel = dependencies.download(record, temporary / record['filename'])
                requirements.append(f'{name}{extras} @ {wheel.as_uri()}')
        if selected:
            for project in SUITE_PROJECTS:
                requirements.extend(('--editable', str(ROOT / project)))
        else:
            for project in SUITE_PROJECTS:
                subprocess.run(['uv', 'build', '--wheel', '--no-sources', '--python', str(python),
                    '--out-dir', str(temporary), str(ROOT / project)], check=True)
            external = {record['filename'] for record in dependencies.locked()['python'].values()}
            requirements += [str(path) for path in temporary.glob('*.whl') if path.name not in external]
        subprocess.run(['uv', 'pip', 'install', '--python', str(python), '--no-sources',
            '--find-links', str(temporary), *requirements], check=True)
    subprocess.run(['uv', 'pip', 'check', '--python', str(python)], check=True)


def python_path(environment):
    return environment / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')


def build_companion():
    destination = ROOT / 'build/connect/companion.pyz'
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.companion-', dir=destination.parent) as temporary:
        candidate = Path(temporary) / destination.name
        subprocess.run([sys.executable, '-B', str(ROOT / 'services/connect/build_companion.py'),
                        str(candidate)], check=True)
        candidate.replace(destination)


def source_environment(selected, key):
    for marker in PROFILE.parent.glob('venv-*/.suite-source'):
        if marker.read_text(encoding='utf-8') == key and python_path(marker.parent).is_file():
            return marker.parent
    # Editable entry points retain absolute paths. Install at the final location.
    environment = Path(tempfile.mkdtemp(prefix='venv-', dir=PROFILE.parent))
    try:
        install(environment, selected)
    except BaseException:
        shutil.rmtree(environment)
        raise
    (environment / '.suite-source').write_text(key, encoding='utf-8')
    return environment


def prepare_sources(selected, native_undercurrent, profile_output=PROFILE):
    PROFILE.parent.mkdir(parents=True, exist_ok=True)
    paths = [dependencies.LOCK, Path(__file__), *(ROOT / path / 'pyproject.toml' for path in SUITE_PROJECTS),
             *(Path(item['path']) / 'pyproject.toml' for item in selected.values())]
    inputs = [PYTHON_VERSION, selected, {str(path): dependencies.digest(path) for path in paths}]
    key = hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()
    environment = source_environment(selected, key)
    build_companion()
    profile = {'schema': 1, 'key': key, 'python': str(python_path(environment)), 'sources': selected}
    if native_undercurrent:
        profile['nativeUndercurrent'] = True
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=PROFILE.parent, delete=False) as stream:
        pending = Path(stream.name)
        json.dump(profile, stream, indent=2)
        stream.write('\n')
    try:
        pending.replace(profile_output)
    finally:
        pending.unlink(missing_ok=True)
    print('Suite source Python environment: ' + profile['python'])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--environment', type=Path)
    parser.add_argument('--profile-output', type=Path, help=argparse.SUPPRESS)
    parser.add_argument('--native-undercurrent', action='store_true',
                        help='Run the selected Undercurrent checkout build in a private daemon')
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument('--local-sources', action='store_true', help='Select all sibling Python projects')
    selection.add_argument('--source', action='append', metavar='COMPONENT[=PATH]', help='Select a sibling Python project')
    args = parser.parse_args()
    try:
        selected = source_projects(SOURCE_PROJECTS if args.local_sources else args.source or [])
        if args.profile_output and (not selected or args.environment is not None):
            raise ValueError('A prepared profile requires a local source selection')
        if args.native_undercurrent and ('undercurrent' not in selected or args.environment is not None):
            raise ValueError('--native-undercurrent requires an Undercurrent source selection for this workspace')
        if selected and args.environment is None:
            prepare_sources(selected, args.native_undercurrent, args.profile_output or PROFILE)
        else:
            environment = (args.environment or ROOT / '.venv').resolve()
            install(environment, selected)
            build_companion()
            if args.environment is None:
                PROFILE.unlink(missing_ok=True)
            print('Suite Python environment: ' + str(python_path(environment)))
    except (ValueError, OSError, subprocess.CalledProcessError) as error:
        sys.exit(str(error))
