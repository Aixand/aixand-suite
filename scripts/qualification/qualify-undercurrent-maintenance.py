"""Rehearse a shared beta-to-beta.1 upgrade and recovery in disposable stores."""
import argparse
from hashlib import file_digest
import json
import os
from pathlib import Path
import shutil
from subprocess import run
import sys
from tempfile import TemporaryDirectory


def digest(file):
    with file.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def read(file):
    return json.loads(file.read_text(encoding="utf-8"))


def qualify(previous, candidate, consumer, embedded_python, report):
    old = read(previous / "release-manifest.json")
    new = read(candidate / "release-manifest.json")
    assert old["selection"] == new["selection"] == "undercurrent"
    assert old["target"] == new["target"]
    original = old["products"]["undercurrent"]
    proposed = new["products"]["undercurrent"]
    assert (original["version"], proposed["version"]) == ("0.1.0-beta", "0.1.0-beta.1")
    assert original["release"] != proposed["release"]
    license_hash = original["license_acceptance"]["sha256"]
    assert license_hash == proposed["license_acceptance"]["sha256"]
    suffix = ".exe" if os.name == "nt" else ""
    parent = None if os.name == "nt" else "/tmp" if sys.platform == "darwin" else "/var/tmp"

    with TemporaryDirectory(prefix="ucm-", dir=parent) as temporary:
        base = Path(temporary).resolve()
        store, home, backup = (base / name for name in ("store", "home", "backup"))
        user = base / "user"
        user.mkdir()
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(("UNDERCURRENT_", "UC_", "XDG_")) and key not in
               {"PYTHONHOME", "PYTHONPATH", "VIRTUAL_ENV"}}
        env.update(HOME=str(user), USERPROFILE=str(user), PIP_NO_INDEX="1", UV_OFFLINE="1")

        def invoke(*args, runtime_home=None, success=True):
            actual = env if runtime_home is None else env | {"UNDERCURRENT_HOME": str(runtime_home)}
            result = run([str(part) for part in args], cwd=base, env=actual,
                         capture_output=True, text=True, encoding="utf-8", timeout=240)
            if (result.returncode == 0) != success:
                raise RuntimeError(f"{args!r} exited with {result.returncode}\n{result.stdout}\n{result.stderr}")
            return result.stdout

        def install(action, assembly):
            invoke(embedded_python, "-I", "-B", consumer, action, "--artifact", assembly,
                   "--prefix", store, "--scope", "shared", "--owner", "user",
                   "--accept-license", license_hash)

        def receipt():
            return read(store / "installation-receipt.json")["products"]["undercurrent"]

        def command(name):
            return store / "bin" / (name + suffix)

        def smoke(runtime_home, operation):
            entry = receipt()
            payload = store / entry["payload"]
            result = json.loads(invoke(entry["python"], "-I", "-B",
                                       payload / "share/undercurrent/verify.py",
                                       "--payload", payload, "--state-home", runtime_home,
                                       "--action", operation))
            assert result["verified"]
            return result

        def files(directory):
            return {entry.relative_to(directory).as_posix(): digest(entry)
                    for entry in directory.rglob("*") if entry.is_file()}

        install("install", previous)
        assert receipt()["product"]["release"] == original["release"]
        assert invoke(command("uc"), "--version").strip() == "uc 0.1.0-beta"
        old_runtime = smoke(home, "full")
        expected = old_runtime["sessions"]
        assert expected and old_runtime["pty_io"]
        config = home / "config.toml"
        assert not any((home / filename).exists() for filename in ("config.toml", "config.yaml", "config.yml"))
        config.write_text('schema_version = "0.1.0-beta"\n\n[local]\n', encoding="utf-8")
        config.chmod(0o600)
        expected_config = config.read_bytes()

        # The verifier owns its daemon and waits for it to exit before returning.
        invoke(command("uc"), "--json", "daemon", "status", runtime_home=home, success=False)
        shutil.copytree(home, backup, ignore=lambda folder, names:
                        set(names) & {"run", "logs"} if Path(folder) == home else ())
        backup_hashes = files(backup)
        assert "state/undercurrent.db" in backup_hashes and "config.toml" in backup_hashes
        assert all(digest(home / name) == value for name, value in backup_hashes.items())

        install("upgrade", candidate)
        assert receipt()["product"]["release"] == proposed["release"]
        assert invoke(command("uc"), "--version").strip() == "uc 0.1.0-beta.1"
        assert invoke(command("uc-daemon"), "--version").strip() == "uc-daemon 0.1.0-beta.1"
        assert config.read_bytes() == expected_config
        assert smoke(home, "inspect")["sessions"] == expected

        invoke(command("uc"), "daemon", "start", runtime_home=home)
        try:
            probe = """import asyncio, json, sys
from importlib.metadata import version
from undercurrent import Client
assert version("aixand-undercurrent-sdk") == "0.1.0b0"
async def check():
    async with Client(home=sys.argv[1], bridge=sys.argv[2]) as client:
        print(json.dumps(sorted(row.id for row in await client.list())))
asyncio.run(check())
"""
            found = json.loads(invoke(embedded_python, "-I", "-B", "-c", probe,
                                      home, command("uc-python-bridge")))
            assert found == expected
        finally:
            invoke(command("uc"), "daemon", "stop", runtime_home=home)

        recovered = base / "recovered"
        shutil.copytree(backup, recovered)
        assert files(recovered) == backup_hashes
        assert smoke(recovered, "inspect")["sessions"] == expected
        assert (recovered / "config.toml").read_bytes() == expected_config
        assert files(backup) == backup_hashes

    result = {"target": new["target"], "previousVersion": original["version"],
              "version": proposed["version"], "previousManifestSha256": digest(previous / "release-manifest.json"),
              "manifestSha256": digest(candidate / "release-manifest.json"), "release": proposed["release"],
              "verified": True, "checks": {"sharedUpgrade": True, "quiescedBackup": True,
              "restoreIntoDisposableHome": True, "configurationRetained": True,
              "sessionsRetained": True, "existingSuitePythonSdkCompatible": True}}
    report.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(result))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("previous", "candidate", "consumer", "embedded-python", "report"):
        parser.add_argument("--" + name, type=Path, required=True)
    qualify(**{key: value.absolute() for key, value in vars(parser.parse_args()).items()})
