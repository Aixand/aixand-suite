# Workflow IR source

Conductor owns `workflow/ir`, including the Rust crates, CLI, compiler, schemas, catalogs, examples, and conformance fixtures. Suite keeps a pinned snapshot at `workflow/ir` so its workflow bridge, Runner, and editor fixtures can build from a Suite checkout. Make IR changes in Conductor and update the snapshot from a Conductor source artifact.

Suite uses the pinned [authoring API](ir/docs/authoring.md) for editor requests through the workflow bridge.

The local Suite jobs gateway can use Conductor's definition registry to publish and submit exact IR revisions. Set `SUITE_CONDUCTOR_DEFINITIONS_MODULE`, `SUITE_CONDUCTOR_DEFINITIONS_HOME`, and `SUITE_CONDUCTOR_IR_CLI` to absolute paths on the local Suite host. The `submit_definition` command resolves the reference through Conductor and submits the materialized workflow to Runner.

[The source pin](../release/workflow-ir.lock.json) is the artifact manifest produced by Conductor's `workflow/ir/scripts/package.py`. It records the archive SHA-256 and a SHA-256 for every portable source file. Suite checks the source inventory and bytes before its full-stack native build and its IR and Runner component builds.

Verify from the Suite root.

```sh
python3 -B scripts/verify-workflow-ir.py
```

## Update the pin

1. In the Conductor checkout, run `python3 -B workflow/ir/scripts/package.py package --output /path/to/new-ir-artifact`.
2. Verify the new artifact with `python3 -B workflow/ir/scripts/package.py verify /path/to/new-ir-artifact --check`.
3. Extract the archive to a staging directory. Sync the files listed under `release.files` in the artifact manifest into Suite's `workflow/ir`, removing source files dropped by the release. Leave local `.venv` and `target` directories in place.
4. Copy the artifact's `manifest.json` to `release/workflow-ir.lock.json`. Run the snapshot verifier and the consuming tests below. Review the snapshot and pin together.

```sh
python3 -B scripts/verify-workflow-ir.py
cargo test --locked --manifest-path apps/server/workflow-bridge/Cargo.toml
cargo test --locked --manifest-path workflow/runner/Cargo.toml \
  --features sdk --test graph --test jobs --test workflow_transport
```
