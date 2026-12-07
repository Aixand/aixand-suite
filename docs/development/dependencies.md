# Dependencies

Suite owns Runner, IR, and Orchestration MCP. The five managers come from
[Aixand/manager-suite](https://github.com/Aixand/manager-suite).

## Development

From the Suite root, prepare the pinned environment with `./dev.sh prepare`.
It creates `.venv` with Python 3.12.14, verifies first-party wheel hashes, builds
Suite Python packages and the Connect companion, and checks Python dependencies.

Follow the Server, Web, and Runner prerequisites in the
[development guide](README.md) before starting Suite with Agent Manager source.
For a manual setup, build Runner with `--features sdk` and the same Python
version as the selected environment. The [full-stack setup](#run-the-full-stack-from-source)
builds the matching Runner for you.

```sh
./dev.sh prepare --source agent-manager
./dev.sh serve
./dev.sh doctor --sources
./dev.sh check --source agent-manager
```

The selection lives under `.aixand/dev/`. Suite installs selected checkouts and
its in-tree Python packages as editables in a separate interpreter, alongside
verified wheels for the other external packages. `doctor --sources` prints the
resolved Python modules and the Agent Manager import reported by the running bridge.

After editing Agent Manager, run `./dev.sh restart --component agent-manager`.
This restarts the managed Server, its Python workers, and the Runner that embeds
the selected SDK. The source check runs chat and onboarding fixtures with
disposable provider homes.

Repeat `--source` to select several components together. For example,
`--source agent-manager --source carrier` selects both siblings. A path override
such as `--source agent-manager=../my-worktree/agent-manager` points to a directory
containing the package's `pyproject.toml`. Use `--local-sources` for all sibling
Python projects under `../manager-suites`, `../aixand-libraries`, `../carrier`, and
`../undercurrent/python`. Rerun `prepare` with the full selection after changing
package metadata or dependencies. Use plain `./dev.sh prepare` and then
`./dev.sh serve` to return to the pinned environment.

- For Carrier source, Suite uses the selected interpreter for both its bridge
  and the managed Carrier HTTP service. Use
  `./dev.sh restart --component carrier` after editing. Build Server with
  `npm --prefix apps/server run build` before running
  `./dev.sh check --source carrier`, which uses a disposable Carrier database.
- `--source undercurrent` selects the Python SDK. Add `--native-undercurrent`
  to use the sibling checkout's native tools and a daemon with a home dedicated
  to this Suite checkout. `./dev.sh check --source undercurrent` verifies that the
  selected SDK can list sessions through the selected bridge.
- Foreground Server launches can set `AGENTS_PYTHON` explicitly. The existing
  per-package `*_SOURCE` overrides apply to direct foreground development.

### Run the full stack from source

From the Suite root, prepare the stack and start the watcher.

```sh
./dev.sh develop --full-stack
./dev.sh serve --watch-sources
./dev.sh doctor --sources
```

Setup selects sibling Agent Manager, Carrier, and Undercurrent checkouts, installs
Server and Web dependencies, and builds Undercurrent, Runner, and both Server
bridges. It creates a local Server `.env` from the example when needed and
checks the prepared profile before selecting it. Repeating setup reuses the
Python environment, npm dependencies, and Cargo build outputs when inputs match.
The stack starts when you run `serve`.

For backend development with a separate browser or native client, prepare and
start the Server and its source runtimes with:

```sh
./dev.sh develop --full-stack --server-only
./dev.sh serve --server-only --watch-sources
```

This uses the same source profile and skips the Web dependency install and Vite
session. Run `./dev.sh stop` before switching an already-running full stack to
Server-only. Use the [Web development commands](../../apps/web/docs/development.md#develop-locally)
to start Vite separately and set `AIXAND_SERVER_URL` to the Server address.

Use `--source undercurrent=../undercurrent-worktree` to choose another checkout,
or repeat `--source` to add other editable components. Use `--local-sources` to
select all sibling Python projects. Rerun the same setup command after changing
dependency metadata or rebuilding native sources. For a manual native setup,
`AIXAND_UNDERCURRENT_BIN_DIR` can select a different Cargo output directory.

`serve` starts the isolated daemon and generates Runner's SDK config from
the selected Python interpreter and bridge. Runner defaults to Suite's Carrier
URL and database. An existing `WORKFLOW_SDK_CONFIG` serves as the template for
application and connection settings. Suite checks
Runner's embedded Python version and SDK imports before starting the stack.
Vox uses its own interpreter.

`doctor --sources` reports the Agent Manager, Carrier, and Runner modules
loaded by the running processes and compares the selected Undercurrent tools
with the bundle used to launch the daemon. Rebuild Undercurrent after Rust
changes and use `./dev.sh restart --component undercurrent` to replace the
isolated daemon and restart Suite's services. Use `./dev.sh stop` to stop the
isolated daemon and its processes before changing back to the pinned environment.

### Reload source edits

Start the dev stack with `./dev.sh serve --watch-sources` after preparing at least
one of Agent Manager and Carrier. The watcher groups nearby saves and restarts
Server and Runner. A Carrier edit also restarts the managed Carrier service.

A reload stays pending while Runner has queued or running jobs, managed
workspace sessions are open, or activity cannot be checked. The watcher
applies the batch after the workspace is idle. Dependency metadata changes
end the watcher so you can rerun setup. Undercurrent Rust changes
print the rebuild and restart command. Ctrl+C ends watching and leaves the
stack running. If a reload fails during preflight, save a fix to retry.

On Linux, run `node scripts/verify-dev-source-watch.mjs` after the full-stack
build above. It copies source into a disposable checkout, verifies that an
Agent Manager edit waits for a running job and reaches a new bridge process,
and exercises a fixture chat and Runner delivery through Carrier.
Add `--bootstrap` to build from fresh sibling checkouts and check that a second
setup reuses the same environment and binaries before running the smoke test.

## Release inputs

[scripts/runtime/dependencies.lock.json](../../scripts/runtime/dependencies.lock.json)
pins external wheels/native archives and hashes, plus Undercurrent source for Rust
adapters. Release builds use those inputs; packaging `--local-sources` explicitly
opts into sibling Undercurrent source.

Runtime builders install pinned APIs and verified native tools, then build
Suite-owned Runner, IR, and bridges. Runtime locks record resolved packages;
the first-party lock does not pin the entire third-party closure.

The offline kit contains nine products: Undercurrent, Carrier, five managers,
Runner, and Orchestration MCP. From the Suite root, using fresh paths:

```sh
python scripts/package-products.py --build --work FRESH_WORK --output FRESH_KIT
```

Native builders create the kit unless `--product-releases` supplies one.
Individual flags collect existing qualified handoffs; see `--help`.

Orchestration MCP uses root `installation.toml` and
`python scripts/product.py package|verify|export-release`. Libraries stay inside
consumer environments, not separate CLI products.

## Update pins

Review releases, replace lock records, refresh affected Python locks, and qualify
the native kit. Targets require every pinned product's artifact/hash. Shared-store
reuse requires matching manifest hash and product release identity, not only version.
A lock edit does not publish, install, or migrate anything.
