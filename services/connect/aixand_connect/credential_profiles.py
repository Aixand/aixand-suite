"""Provision and clear credentials in a dedicated local Codex profile."""
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess

from .credential_crypto import MAX_CREDENTIAL, decode
from .protocol import ConnectError, identifier


def linked(path):
    return path.is_symlink() or getattr(path, "is_junction", lambda: False)()


def read_credential(path):
    try:
        if linked(path):
            raise OSError()
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        fd = os.open(path, flags)
        with os.fdopen(fd, "rb") as file:
            if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                raise OSError()
            data = file.read(MAX_CREDENTIAL + 1)
        if len(data) > MAX_CREDENTIAL or not isinstance(json.loads(data), dict):
            raise ValueError()
        return data
    except (OSError, ValueError):
        raise ConnectError("This Codex profile needs a readable, file-based sign-in. Authorize on the device to use another login.") from None


def export_profile(manager, profile):
    from agent_manager import Error
    try:
        target = manager.resolve_profile(profile)
        if target.environment_id in granted_environments(manager.state()):
            raise ConnectError("Choose a regular Server Codex profile")
        return read_credential(manager.home(target) / "auth.json")
    except Error:
        raise ConnectError("The selected Server Codex profile is unavailable") from None


def profile_name(key):
    return "connect-" + identifier(key)


def grant_id(profile):
    if isinstance(profile, str) and profile.startswith("connect-"):
        try:
            return identifier(profile.removeprefix("connect-"))
        except (ValueError, TypeError):
            pass
    return None


def has_marker(home, key):
    marker = home / ".aixand-connect-profile"
    if any(linked(path) for path in (home, *home.parents)) or linked(marker) or not marker.is_file():
        return False
    return marker.read_bytes() == key.encode("ascii")


def granted_environments(state):
    return {key for key, row in state["environments"].items()
            if row["ownership"] == "managed" and (Path(row["home"]) / ".aixand-connect-profile").is_file()}


def owned_home(manager, key, *, create=False):
    name = profile_name(key)
    state = manager.state()
    if name not in state["profiles"]:
        if not create:
            if manager.managed_homes.is_dir():
                for home in manager.managed_homes.iterdir():
                    if home.is_dir() and has_marker(home, key):
                        identifier(home.name)
                        return None, home
            return None, None
        from agent_manager.storage.files import atomic
        manager.new_profile(name)
        target = manager.resolve_profile(name)
        home = manager.home(target)
        atomic(home / ".aixand-connect-profile", key.encode("ascii"))
        atomic(home / "config.toml", b'cli_auth_credentials_store = "file"\n')
    target = manager.resolve_profile(name)
    home = manager.home(target)
    if home != manager.profile_directory(target).resolve() or not has_marker(home, key):
        raise ConnectError("The grant does not own this Codex profile")
    return target, home


def codex_login_command(manager, home, *args):
    try:
        return subprocess.run(manager.launch_command(home, [manager.config["executable"], *args]),
                              env=manager.launch_environment(home), capture_output=True, stdin=subprocess.DEVNULL,
                              timeout=10, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None


def signed_in(manager, home):
    result = codex_login_command(manager, home, "login", "status")
    return result is not None and result.returncode == 0


def logout_device_profile(manager, home):
    result = codex_login_command(manager, home, "logout")
    if result is not None and result.returncode == 0:
        return
    status = codex_login_command(manager, home, "login", "status")
    if status is None or status.returncode == 0 or b"not logged in" not in (status.stdout + status.stderr).lower():
        raise ConnectError("Codex could not confirm sign-out on the device. Retry removal after checking Codex.")


def granted_manager(store, key, *, register=False):
    from agent_manager import Manager
    from agent_manager.storage.files import atomic

    path = store / ".credential-profiles" / (identifier(key) + ".json")
    if linked(path):
        raise ConnectError("The Codex authorization settings changed")
    if path.is_file():
        record = json.loads(path.read_text())
        if set(record) != {"root", "config", "homes"} or any(not Path(value).is_absolute() for value in record.values()):
            raise ConnectError("The Codex authorization settings changed")
        # Each helper handles one request. Restore the local profile location
        # even if the companion's default Agent Manager configuration changed.
        os.environ.update(AGENT_MANAGER_CONFIG=record["config"], AGENT_MANAGER_HOMES_ROOT=record["homes"])
        return Manager("codex", root=record["root"], _allow_missing_config=True)
    if not register:
        return None
    manager = Manager("codex")
    record = {"root": str(manager.root.parent.resolve()), "config": str(manager.configuration_source.resolve()),
              "homes": str(manager.managed_homes.parent.resolve())}
    atomic(path, json.dumps(record).encode())
    return manager


async def manage_profile(body):
    from agent_manager import Error
    from agent_manager.storage.files import atomic
    from agent_manager.storage.locks import locks

    key = identifier(body["id"])
    method = body["method"]
    store = Path(body["store"])
    creating = method == "profile-create"
    manager = granted_manager(store, key, register=creating)
    if manager is None and body.get("provisioned"):
        raise ConnectError("The companion could not locate this authorization's profile settings to confirm removal")
    target, home = owned_home(manager, key, create=creating) if manager else (None, None)
    if home is None:
        if method == "profile-remove":
            return {"removed": True}
        raise ConnectError("This profile authorization is unavailable")
    auth = home / "auth.json"
    staging = home / ".aixand-connect-auth"
    native_login = body.get("mode") == "device"
    if method == "profile-status":
        return {"signedIn": (native_login or auth.is_file() and not linked(auth)) and signed_in(manager, home)}
    if method == "profile-remove":
        await close_grant_chats(store, home.name, key)
    try:
        with locks(manager.lock_root, "environment-" + home.name):
            if linked(auth) or linked(staging):
                raise ConnectError("The credential path changed. Check the profile on the device.")
            if method == "profile-create":
                if body.get("auth") is not None and not auth.exists():
                    atomic(staging / "auth.json", decode(body["auth"], MAX_CREDENTIAL))
                    os.replace(staging / "auth.json", auth)
                if staging.is_dir():
                    shutil.rmtree(staging)
                return {"signedIn": auth.is_file() and signed_in(manager, home)}
            if method != "profile-remove":
                raise ConnectError("Unknown Codex profile operation")
            if auth.exists() and not auth.is_file():
                raise ConnectError("The credential path changed. Check the profile on the device.")
            if native_login:
                logout_device_profile(manager, home)
            auth.unlink(missing_ok=True)
            if staging.is_dir():
                shutil.rmtree(staging)
            if target is not None:
                from agent_manager.profiles.operations import delete_profile
                delete_profile(manager, target)
            return {"removed": True}
    except (Error, OSError, RuntimeError):
        raise ConnectError("Stop any work using this profile and retry the credential change.") from None


async def close_grant_chats(store, environment_id, key):
    import asyncio
    from conversation_manager import ConversationClient, ConversationError

    for path in store.glob("*.json"):
        row = json.loads(path.read_text())
        if row.get("environmentId") != environment_id:
            continue
        chat = identifier(row["id"])
        client = ConversationClient(store / "conversations" / chat)
        operation_id = "connect-profile-remove:" + key + ":" + chat
        runtime = (row.get("connectionRef") or {}).get("runtime_ref")
        try:
            result = (await client.terminate_runtime(runtime, operation_id=operation_id) if runtime else
                      await client.stop_startup("connect-create:" + chat, operation_id=operation_id))
        except ConversationError as error:
            if not runtime and error.code == "not_found":
                continue  # The exclusive Agent Manager lease still guards against an active process.
            raise ConnectError("The companion could not confirm that the Codex session closed. Retry removal.") from None
        runtime = runtime or result.get("recovery", {}).get("runtime_ref")
        for _ in range(12):
            if result.get("status") == "completed" and (result.get("result") or {}).get("stopped"):
                break
            if runtime and (await client.inspect_runtime(runtime)).get("state") in ("stopped", "exited", "failed"):
                break
            await asyncio.sleep(.25)
        else:
            raise ConnectError("The Codex session is still closing. Retry removal.")
