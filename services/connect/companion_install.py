"""Install and launch a per-user managed companion from a verified bundle."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile

from aixand_filesystem import lock_file, secure_file


BUNDLE = Path(__file__).resolve().parent
sys.path.insert(0, str(BUNDLE / "companion.pyz"))
from aixand_connect import __version__, companion
from aixand_connect.protocol import ConnectError, PORT, address

WINDOWS = os.name == "nt"
PYTHON = Path("python/python.exe" if WINDOWS else "python/bin/python3")
SETTINGS = "receiver.json"
PAYLOAD = ("python", "bin", "companion.pyz", "runtime.json", "install.py")


def default_root():
    home = Path.home()
    if WINDOWS:
        return Path(os.environ.get("LOCALAPPDATA") or home / "AppData/Local") / "Aixand/Connect"
    if sys.platform == "darwin":
        return home / "Library/Application Support/Aixand/Connect"
    return Path(os.environ.get("XDG_DATA_HOME") or home / ".local/share") / "aixand/connect"


def is_link(path):
    return path.is_symlink() or getattr(path, "is_junction", lambda: False)()


def private_directory(path):
    if is_link(path):
        raise ConnectError("Choose a real installation directory")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if WINDOWS:
        from aixand_filesystem import private_path
        private_path(path)
    return path


def atomic_write(path, text, executable=False):
    if is_link(path):
        raise ConnectError("Installation files cannot be links")
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            secure_file(stream)
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        if executable:
            os.chmod(temporary, 0o700)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def settings_at(root):
    path = root / SETTINGS
    if is_link(path):
        raise ConnectError("The companion settings cannot be a link")
    try:
        settings = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(settings, dict) or settings.get("schema") != 1:
        raise ConnectError("Unsupported installed companion settings")
    return settings


def detected_address():
    try:
        status = subprocess.check_output(["netbird", "status", "--json"], timeout=4, stderr=subprocess.DEVNULL)
        ip = json.loads(status).get("netbirdIp", "").split("/")[0]
        return address(ip)
    except (OSError, ValueError, AttributeError, subprocess.SubprocessError):
        return None


def selected_settings(args, root):
    previous = settings_at(root)
    ip = args.bind or previous.get("bind") or detected_address()
    if not ip and sys.stdin.isatty():
        ip = input("This device’s NetBird IPv4 address: ").strip()
    if not ip:
        raise ConnectError("Connect this device to NetBird or pass its private IPv4 address with --bind")
    port = args.port if args.port is not None else previous.get("port", PORT)
    if not 1 <= port <= 65535:
        raise ConnectError("Choose a port between 1 and 65535")
    receives = args.receive_dir or previous.get("receiveDir") or Path.home() / "Downloads/Aixand"
    projects = args.project_root if args.project_root is not None else previous.get("projectRoots")
    if projects is None:
        value = input("Project folder for remote Chat and tests (optional): ").strip() if sys.stdin.isatty() else ""
        projects = [value] if value else []
    roots = [Path(path).expanduser().absolute() for path in projects]
    if any(not root.is_dir() for root in roots):
        raise ConnectError("Choose an existing project folder")
    state = Path(args.state_dir or previous.get("stateDir") or root / "state").expanduser().absolute()
    if previous and Path(previous["stateDir"]) != state:
        raise ConnectError("This installation already uses a receiver state directory")
    codex = args.codex or previous.get("codex")
    if codex:
        codex = str(Path(codex).expanduser().absolute())
    return dict(schema=1, bind=address(ip), port=port, receiveDir=str(Path(receives).expanduser().absolute()),
                projectRoots=[str(path) for path in roots], stateDir=str(state), codex=codex)


def bundle_identity(bundle):
    metadata = json.loads((bundle / "runtime.json").read_text(encoding="utf-8"))
    version = metadata.get("connect")
    if (not isinstance(version, str) or not re.fullmatch(r"[0-9][0-9A-Za-z.-]{1,63}", version)
            or metadata.get("platform") != platform.system()
            or str(metadata.get("arch", "")).lower() != platform.machine().lower()
            or metadata.get("installer") != 1 or not (bundle / PYTHON).is_file()):
        raise ConnectError("Use the managed companion installer for this operating system and architecture")
    identity = hashlib.sha256()
    for name in ("runtime.json", "companion.pyz", "install.py"):
        identity.update(hashlib.sha256((bundle / name).read_bytes()).digest())
    return f"{version}-{identity.hexdigest()[:16]}"


def install_bundle(root, bundle):
    identity = bundle_identity(bundle)
    versions = private_directory(root / "versions")
    installed = versions / identity
    if is_link(installed):
        raise ConnectError("An installed runtime cannot be a link")
    if installed.exists():
        if bundle_identity(installed) != identity:
            raise ConnectError("The existing runtime differs from this bundle")
        return installed
    with tempfile.TemporaryDirectory(prefix=".install-", dir=versions) as scratch:
        staged = Path(scratch) / "runtime"
        staged.mkdir(mode=0o700)
        for name in PAYLOAD:
            source = bundle / name
            if is_link(source):
                raise ConnectError("A managed companion payload cannot be a link")
            if source.is_dir():
                shutil.copytree(source, staged / name, symlinks=True, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            else:
                shutil.copy2(source, staged / name)
        for path in staged.rglob("*"):
            if is_link(path) and (not path.is_symlink() or path.readlink().is_absolute() or not path.resolve().is_relative_to(staged)):
                raise ConnectError("The managed runtime contains an external link")
        staged.rename(installed)
    return installed


def write_launcher(root, bundle):
    relative = bundle.relative_to(root).as_posix()
    if WINDOWS:
        path = root / "aixand-connect.cmd"
        runtime = relative.replace("/", "\\")
        command = (f'@echo off\nsetlocal DisableDelayedExpansion\n'
                   f'"%~dp0{runtime}\\python\\python.exe" -I -X utf8 -B "%~dp0{runtime}\\install.py" --run "%~dp0." %*\n')
    else:
        path = root / "aixand-connect"
        command = ('#!/bin/sh\nset -eu\nroot=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)\n'
                   f'exec "$root/{relative}/python/bin/python3" -I -B "$root/{relative}/install.py" --run "$root" "$@"\n')
    atomic_write(path, command, executable=not WINDOWS)
    return path


def launch(root, *, pair=False):
    settings = settings_at(root)
    if not settings:
        raise ConnectError("Run the companion installer first")
    args = ["--bind", settings["bind"], "--port", str(settings["port"]), "--state-dir", settings["stateDir"],
            "--receive-dir", settings["receiveDir"], "--manager-python", str(BUNDLE / PYTHON)]
    for path in settings["projectRoots"]:
        args.extend(["--project-root", path])
    if settings["codex"]:
        args.extend(["--codex", settings["codex"]])
    if pair:
        args.append("--pair")
    companion.main(args)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Install the managed Aixand Connect companion for this user")
    parser.add_argument("--version", action="version", version=__version__)
    parser.add_argument("--install-dir", type=Path, default=default_root())
    parser.add_argument("--bind", help="Private IPv4 address of this device")
    parser.add_argument("--port", type=int)
    parser.add_argument("--receive-dir")
    parser.add_argument("--project-root", action="append")
    parser.add_argument("--state-dir", help="Existing receiver state to adopt when installing for the first time")
    parser.add_argument("--codex")
    parser.add_argument("--start", action="store_true", help="Start the installed companion in this terminal")
    parser.add_argument("--pair", action="store_true", help="Create a new one-time pairing code when starting")
    parser.add_argument("--run", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        if args.run is not None:
            launch(args.run, pair=args.pair)
            return
        if args.pair and not args.start:
            parser.error("--pair requires --start")
        root = args.install_dir.expanduser().absolute()
        if root.resolve().is_relative_to(BUNDLE):
            raise ConnectError("Choose an installation directory outside the extracted bundle")
        private_directory(root)
        lock = root / ".install.lock"
        if is_link(lock):
            raise ConnectError("The installation lock cannot be a link")
        with lock.open("a+b") as stream:
            secure_file(stream)
            lock_file(stream, blocking=True)
            settings = selected_settings(args, root)
            bundle = install_bundle(root, BUNDLE)
            atomic_write(root / SETTINGS, json.dumps(settings, indent=2) + "\n")
            launcher = write_launcher(root, bundle)
        print(f"Installed Aixand Connect {__version__}. Start it with: {launcher}", flush=True)
        if args.start:
            command = [str(bundle / PYTHON), "-I", "-B", str(bundle / "install.py"), "--run", str(root)]
            if args.pair:
                command.append("--pair")
            if not WINDOWS:
                os.execv(command[0], command)
            raise SystemExit(subprocess.call(command))
    except KeyboardInterrupt:
        raise SystemExit(130) from None
    except (OSError, ValueError, KeyError) as error:
        parser.exit(1, f"Could not set up Aixand Connect: {error}\n")


if __name__ == "__main__":
    main()
