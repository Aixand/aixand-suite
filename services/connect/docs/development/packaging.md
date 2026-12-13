# Companion packaging and platforms

The companion is available as a deterministic Python zipapp. The managed companion build adds a private portable Python with Agent Manager, Conversation Manager, and their dependencies. Both builds run as a process on the receiving device.

## Build contract

From the Suite root, preserve the existing commands:

```sh
python3 -m pip install ./services/connect
python3 services/connect/build_companion.py build/connect/companion.pyz
```

`./dev.sh prepare` also builds the archive. Frontend `npm run dev` and `npm run build` do not rebuild it. Rebuild after companion source changes. [build_companion.py](../../build_companion.py) fixes ZIP timestamps, file order and modes, includes LICENSE and a generated entry point, and explicitly includes receiver/protocol/Codex/snapshot/workspace/manager/profile modules. It excludes `service.py`, tests and optional dependency packages. Consequently sender-side snapshot building is not an advertised zipapp capability, though receiver-side unpacking is bundled.

[pyproject.toml](../../pyproject.toml) defines the `aixand-connect` entry point and optional `managers` extras. Optional resource capture additionally imports orchestration MCP support at request time. Inventory reports absent optional packages rather than installing them.

## Managed companion bundle

Build on the target OS and architecture. Supply the portable Python root
and a reviewed wheelhouse for that target. The builder installs offline and
records the Connect version, resolved dependencies, and wheel hashes in `runtime.json`.
Include a compatible `cryptography` wheel and its dependencies to build the
managed bundle with encrypted Codex credential transfer.

```sh
python3 services/connect/build_managed_companion.py \
  --python-root /path/to/portable-python \
  --wheelhouse /path/to/reviewed-wheels \
  --output build/connect/managed
```

Download the platform archive from **Settings → Devices → Add device → Companion
setup**. Extract it on the receiving device and run `./install.sh --start` or
`.\install.cmd --start`. The installer uses the local NetBird address when it
can read it. Use `--bind` to provide the address explicitly. Choose an existing
project folder when prompted to enable remote Chat and tests. The terminal
prints the installed launch path and the first pairing code.

Use the installed launcher for later starts. To upgrade, stop the running
companion and run the installer from the new archive with the same install
directory. The installer keeps settings and receiver state alongside the
versioned runtimes. Each retained chat pins its original interpreter. On the
first install, `--state-dir` can adopt the state directory of an existing
portable receiver. Use `--install-dir` to choose a separate installation.

The portable launchers in `bin/` still accept direct configuration flags.
`bin/agent` manages the device’s native profiles. Install and sign in to a
compatible Codex CLI locally before starting Chat.

## Server distribution boundary

[ConnectController](../../../../apps/server/src/connect/connect.module.ts) serves `GET /connect/companion`, selecting absolute `AIXAND_CONNECT_COMPANION` or `build/connect/companion.pyz` relative to Server's working directory. It rejects missing, symlink, empty or over-16-MiB artifacts, returns private/no-store ZIP download headers, and never rebuilds or executes the archive. [connect.spec.ts](../../../../apps/server/src/connect/connect.spec.ts) tests that boundary. Server's application authentication applies separately from companion bearer pairing.

To make a reviewed bundle available in **Settings → Devices → Add device → Companion setup**, archive the directory from the managed build using the name expected by the setup instructions.

```sh
tar -czf build/connect/aixand-connect-managed-linux-x86_64.tar.gz \
  -C /path/to/staging aixand-connect-managed-linux-x86_64
```

For Apple silicon, use `aixand-connect-managed-macos-arm64` as the directory
name and `aixand-connect-managed-macos-arm64.tar.gz` as the archive name.

On Windows x86-64, create the ZIP from the build directory's parent.

```powershell
& .\aixand-connect-managed-windows-x86_64\python\python.exe -I -B -m zipfile -c `
  aixand-connect-managed-windows-x86_64.zip aixand-connect-managed-windows-x86_64
```

The development server looks in `build/connect`. Packaged servers look beside
their configured companion zipapp. Set `AIXAND_CONNECT_MANAGED_LINUX_X64`,
`AIXAND_CONNECT_MANAGED_MACOS_ARM64`, or `AIXAND_CONNECT_MANAGED_WINDOWS_X64` to
serve an archive from another absolute path. Suite streams the configured
artifact up to 128 MiB to authenticated users.
The release stager writes `managed-installers.json` from the reviewed bundle
inventories. Keep that file beside the archives so Devices shows the installer
commands for supported bundles.

`AIXAND_CONNECT_SOURCE` in [python.ts](../../../../apps/server/src/agents/python.ts) adds the package source path to the bridge environment. Installing into `AGENTS_PYTHON` is another loading option. See [implementation status](../reference/status.md) for available Suite routes.

| Platform concern | Present source and limitation |
| --- | --- |
| Sender | POSIX directory-descriptor flags; intended Linux Suite host; sender tests skip non-POSIX |
| Receiver | Windows/macOS/Linux code paths; hard-link-capable destination filesystem required, such as NTFS/APFS/ext4 |
| Bind | Literal private IPv4, TCP 47831 default; firewall/tunnel policy external |
| Direct Codex | Native binary and native login on device; Windows native execution remains unverified |
| Managed chats | Agent Manager and Conversation Manager share a private runtime. Windows state and local IPC use account-specific ACLs |
| Terminal/desktop | No interactive terminal attachment or remote desktop implementation in this component |
| Windows storage | Use user-specific ACLs; POSIX chmod semantics do not establish equivalent ACL enforcement |

See [receiver setup and pairing qualification](setup.md) for exact launch examples and restart instructions. See [verification](verification.md) for fixture scope and the [retained UI note](../reference/retained-ui.md#historical-qualification-note) for limited historical observations.
