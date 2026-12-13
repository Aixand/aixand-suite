# Runner source

Conductor owns `workflow/runner`. Suite keeps a source snapshot at the existing path for its native build, standalone packaging, Python client, and tests. The [combined source pin](../release/workflow-runner.lock.json) names the Conductor archive containing both Runner and its matching IR workspace. Suite's verifier checks file hashes and confirms that the combined archive selects the same IR as the standalone IR pin.

```sh
python3 -B scripts/verify-workflow-ir.py --runner
```

Suite's full-stack development build and native source staging verify the snapshots before building Runner. Release staging supplies the existing pinned Undercurrent source for the Windows IPC adapter. Runner's CLI, product name and version, IPC protocol, and explicitly configured job state home carry over from the extracted workspace.

## Update the snapshots

Make source changes in Conductor and build its standalone IR and combined IR and Runner source archives. Verify the combined archive against the pinned Undercurrent source tarball before updating Suite. Sync the `ir/` and `runner/` source inventories into Suite's `workflow/ir` and `workflow/runner`. Copy the standalone and combined archive manifests into `release/workflow-ir.lock.json` and `release/workflow-runner.lock.json`, respectively. Keep local build outputs, virtual environments, and job state outside the snapshot update.

Run the snapshot verifier and the native Runner and Python client checks. Follow [Runner's existing install and activation guide](runner/docs/installation.md) for packaging and local qualification. Publication of a new product release follows the separate release process.

## Verify a native candidate

Run the release builder from the Suite checkout on a host matching the target. It verifies the pinned source, builds in a fresh staging directory, and runs installation verification against a temporary product store. Use a fresh output directory for each build.

```sh
python -B scripts/release/build.py --component runner --target <target> --output <fresh-output>
```

| Host | Target |
| --- | --- |
| Linux x86-64 with glibc | `linux-x86_64-gnu` |
| Linux ARM64 with glibc | `linux-arm64-gnu` |
| macOS on Intel | `macos-x86_64` |
| macOS on Apple Silicon | `macos-arm64` |
| Windows x86-64 with the MSVC build tools | `windows-x86_64-msvc` |

Retain `verification.json` and `handoff/product-descriptor.json` from the output. The verification record should report the matching target and both `verified` and `installation_tested` as `true`. The handoff binds the installed payload to the package manifest.

## Local Suite cutover

Build Conductor with `pnpm build` in its checkout. Configure these absolute paths in the Suite server's environment and restart that local server.

| Setting | Value |
| --- | --- |
| `SUITE_CONDUCTOR_WORKFLOW_MODULE` | Conductor's `packages/orchestration/workflows/dist/local.js`. |
| `SUITE_CONDUCTOR_WORKFLOW_HOME` | Private persistent directory for the Suite workspace's operation journal. |
| `WORKFLOW_RUNNER_HOME` | The selected Runner service home from the state qualification. Use one authorized Suite workspace per route. |
| `SUITE_CONDUCTOR_RUNNER_ROUTE` | Stable route ID for that Runner home. The default is `suite-workflow-runner`. |
| `SUITE_CONDUCTOR_DEFINITIONS_MODULE` | Conductor's `packages/workflow/definitions/dist/local.js` if Suite offers published definition revisions. |
| `SUITE_CONDUCTOR_DEFINITIONS_HOME` and `SUITE_CONDUCTOR_IR_CLI` | The existing definition registry and matching IR CLI when published revisions are enabled. |

Suite's jobs gateway routes new submissions through Conductor. This dedicated workspace route preserves raw Runner submission keys, including pre-cutover cancellation tombstones. Existing jobs remain reachable by their original key and ID. Retain the operation journal, route ID, and Runner home together when reopening a configured workspace. Use [the upgrade record](../../conductor/workflow/RUNNER_UPGRADE.md) before changing an owner's service or effect-host address.

The Workflows library opens the IR editor at `#/workflows/authoring/ir`. Its validation and reference lookup use the authoring bridge. With the control module enabled, runs, reconnects, and cancellation use the durable jobs gateway. The legacy editor execution route is available on an unconfigured host. Finish any active direct editor run before enabling the module, since a connection-bound run has no durable job ID.

## Project graph effects

Start Suite's Agent Bridge with `SUITE_WORKFLOW_SOCKET` and point Runner's `--effect-host` at that same private endpoint. The normal graph builder prepares the project, confirmed controller, and stage policies through Suite before submitting. Keep the workspace conversation and orchestration state with that host so its retained task links and Carrier delivery receipts survive restart.

Suite delegates project chats through the existing execution service. The current host supports local native Codex and OpenCode controller routes. The Codex route has a live integration test with an isolated provider fixture. Current tests cover graph v1 and v2, including adoption, revisions, missing prerequisites, and delivery retries. Drain unfinished jobs on their original host before replacing historical effect implementations. The workspace graph host requires its own prepared project binding.

For human delivery, configure `CARRIER_URL` and `CARRIER_DATABASE` for the same Carrier instance. Suite uses its configured main inbox identity and a dedicated workflow sender. `CARRIER_USER_ADDRESS` and `CARRIER_USER_CREDENTIALS` select an existing main inbox. Provision it according to `CARRIER_AUTO_PROVISION` before running delivery stages. The graph result and Suite run view expose the retained Carrier message ID independently of the workspace's task reports.

Authenticated clients can use `human_waits` and `answer_human_wait` on the workflow jobs gateway for Conductor-owned jobs. A prepared composition can assign a call's `humanWait` to `suite-operator`. The gateway supplies that responder from the authenticated connection. Clients submit the job ID, wait ID, decision and stable response key.
