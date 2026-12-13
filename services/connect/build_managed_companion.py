"""Assemble an offline Connect runtime from a portable Python and reviewed wheels."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile


REQUIRED = ('aixand-agent-manager', 'aixand-conversation-manager')
ROOT = Path(__file__).resolve().parent
WINDOWS = os.name == 'nt'
PYTHON_PATH = Path('python.exe') if WINDOWS else Path('bin/python3')
PACKAGE_INVENTORY = '''
import importlib.metadata as metadata
import json
import platform
import agent_manager
from conversation_manager import ConversationClient
from aixand_local_runtime import websocket
assert all(hasattr(ConversationClient, method) for method in ('start_conversation', 'attach_conversation', 'history'))
print(json.dumps(dict(python=platform.python_version(), platform=platform.system(), arch=platform.machine(),
                     packages={row.metadata['Name']: row.version for row in metadata.distributions()})))
'''


def launchers(root):
    bin_dir = root / 'bin'
    bin_dir.mkdir()
    if WINDOWS:
        prefix = '@echo off\nsetlocal\nset "PYTHONHOME="\nset "PYTHONPATH="\nset "PYTHONNOUSERSITE=1"\n'
        python = '%~dp0..\\python\\python.exe'
        commands = {
            'aixand-connect.cmd': f'"%~dp0..\\companion.pyz" %* --manager-python "{python}"',
            'agent.cmd': '-m agent_manager %*',
        }
        for name, args in commands.items():
            (bin_dir / name).write_text(prefix + f'"{python}" -I -X utf8 -B {args}\n', encoding='ascii')
        return bin_dir / 'aixand-connect.cmd', bin_dir / 'agent.cmd'

    prefix = '''#!/bin/sh
set -eu
root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
unset PYTHONPATH PYTHONHOME
export PYTHONNOUSERSITE=1 PYTHONDONTWRITEBYTECODE=1
'''
    commands = {
        'aixand-connect': '"$root/companion.pyz" "$@" --manager-python "$root/python/bin/python3"',
        'agent': '-m agent_manager "$@"',
    }
    for name, args in commands.items():
        path = bin_dir / name
        path.write_text(prefix + f'exec "$root/python/bin/python3" -I -B {args}\n')
        path.chmod(0o755)
    return bin_dir / 'aixand-connect', bin_dir / 'agent'


def installer(root, *, windows=WINDOWS):
    shutil.copy2(ROOT / 'companion_install.py', root / 'install.py')
    if windows:
        (root / 'install.cmd').write_text(
            '@echo off\nsetlocal DisableDelayedExpansion\n'
            '"%~dp0python\\python.exe" -I -X utf8 -B "%~dp0install.py" %*\n', encoding='ascii')
    else:
        path = root / 'install.sh'
        path.write_text('#!/bin/sh\nset -eu\nroot=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)\n'
                        'exec "$root/python/bin/python3" -I -B "$root/install.py" "$@"\n')
        path.chmod(0o755)


def build(python_root, wheelhouse, output):
    if output.exists() or output.is_symlink():
        raise ValueError('Choose a new output directory')
    if not (python_root / PYTHON_PATH).is_file():
        raise ValueError('Provide the root of a portable Python distribution for this target')

    wheels = sorted(wheelhouse.glob('*.whl'))
    required = []
    for name in REQUIRED:
        matching = [path for path in wheels if path.name.startswith(name.replace('-', '_') + '-')]
        if len(matching) != 1:
            raise ValueError(f'Provide one reviewed {name} wheel in the wheelhouse')
        required.append(str(matching[0]))

    output = output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.managed-connect-', dir=output.parent) as staging:
        bundle = Path(staging).resolve() / 'bundle'
        private_python = bundle / 'python'
        shutil.copytree(python_root, private_python, symlinks=True,
                        ignore=shutil.ignore_patterns('site-packages', '__pycache__', '*.pyc'))
        for link in (path for path in private_python.rglob('*') if path.is_symlink()):
            if link.readlink().is_absolute() or not link.resolve().is_relative_to(private_python):
                raise ValueError('Provide a relocatable portable Python without external links')
        python = private_python / PYTHON_PATH
        packages = Path(subprocess.check_output([python, '-I', '-B', '-c',
            "import sysconfig; print(sysconfig.get_path('purelib'))"], text=True).strip())
        if not packages.is_relative_to(private_python):
            raise ValueError('Portable Python resolved packages outside the staged runtime')
        subprocess.run(['uv', '--no-config', 'pip', 'install', '--offline', '--no-index', '--only-binary', ':all:',
                        '--python', python, '--target', packages, '--find-links', wheelhouse, 'cryptography>=45,<51', *required], check=True)
        subprocess.run(['uv', '--no-config', 'pip', 'check', '--python', python], check=True)
        inventory = json.loads(subprocess.check_output([python, '-I', '-B', '-c', PACKAGE_INVENTORY], text=True))
        for metadata in packages.glob('*.dist-info/direct_url.json'):
            metadata.unlink()
        subprocess.run([python, '-I', '-B', ROOT / 'build_companion.py', bundle / 'companion.pyz'], check=True)
        connect, agent = launchers(bundle)
        installer(bundle)
        inventory['connect'] = subprocess.check_output([connect, '--version'], text=True).strip()
        inventory['installer'] = 1
        subprocess.run([agent, '--version'], check=True)
        inventory['wheels'] = {}
        for wheel in wheels:
            with wheel.open('rb') as stream:
                inventory['wheels'][wheel.name] = hashlib.file_digest(stream, 'sha256').hexdigest()
        (bundle / 'runtime.json').write_text(json.dumps(inventory, indent=2, sort_keys=True) + '\n')
        bundle.rename(output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--python-root', type=Path, required=True)
    parser.add_argument('--wheelhouse', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    build(args.python_root.resolve(), args.wheelhouse.resolve(), args.output.absolute())


if __name__ == '__main__':
    main()
