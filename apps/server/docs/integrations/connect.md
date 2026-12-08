# Aixand Connect integration

Server coordinates paired-device work through the authenticated agents gateway.
Connect owns companion behavior and remote receipts. File bytes go directly from
the Suite host to the companion; the browser and model do not carry them.

## Control and transfer paths

## Implementation status

The authenticated agents gateway routes device management, remote Codex Chat, file transfers, project copies, tests, and comparisons. Suite pins the paired receiver and conversation identities and reads the device journal on reconnect. See [source coverage](../implementation-status.md).

```mermaid
flowchart TD
    accTitle: Connect separates control from file transfer
    accDescr: The browser or scoped chat requests an operation through Server. The Server Connect adapter sends file bytes directly to the paired companion and returns receipt observations through the existing gateway.
    Client[Browser or scoped chat] --> Gateway[Agents gateway]
    Gateway --> Adapter[Server Connect adapter]
    Adapter -->|File bytes| Device[Paired companion]
    Device -->|Durable receipt| Adapter
    Adapter -->|Progress and outcome| Gateway
```

| Boundary | Contract |
| --- | --- |
| Public transport | `/api/agents/ws` validates `connect-*`; existing session, subscriptions, and backpressure apply |
| Worker/storage | `SuiteChats` loads `services/connect` for device operations. The private workspace SQLite database keeps settings, devices, and revocation receipts |
| Source setup | Suite-root `./dev.sh prepare`; `AIXAND_CONNECT_SOURCE` is an explicit development override |
| Concurrency | HTTP/hash/streaming on bounded worker threads; four concurrent transfers; at most four progress events per second per transfer |
| Chat authority | Profile/thread/active-turn/call ID derive the source; files stay inside the saved project; no arbitrary host, directory, chat, or credentials |
| Retry/control | Matching sends in one turn reuse the saved operation; status/cancel stay conversation-scoped; setup belongs to Settings |
| Events | `connect-transfer-updated`, `connect-project-updated`, and activity events use the authorized connection; browser loss does not stop work |

## Remote chats and project snapshots

```mermaid
flowchart TD
    accTitle: Project delivery precedes optional test execution
    accDescr: Suite captures one source snapshot, transfers it, and the companion verifies and publishes a new workspace. Copy ends with the directory. Test additionally starts or reconciles the recorded chat and assigned turn before reporting command evidence.
    Snapshot[Capture source snapshot] --> Transfer[Verified delivery]
    Transfer --> Publish[Publish remote workspace]
    Publish --> Copy[Copy result: directory]
    Publish --> Test[Recorded test chat and turn]
    Test --> Report[Command-backed report]
```

| Path | Contract |
| --- | --- |
| Direct Codex | File transfer/direct chats need no Undercurrent. Companion `--project-root` advertises remote Codex support |
| Preflight | `connect-codex-inspect` verifies live NetBird identity, installation/login, and remote directory |
| Routing | `chat-create` with `deviceId` uses [remote_chats.py](../../agent-bridge/application/services/remote_chats.py). It pins the receiver and selects an Auto or named device profile for managed Codex |
| Native execution | One stdio `codex app-server` per live chat; four-process cap; bounded buffers; allowlisted requests and durable mutation receipts |
| Reconnect | Reload retained thread history/approvals; a buffer gap requires reopening; never replay uncertain input or fall back to the Suite host |
| Project copy | `connect-project-copy/check/cancel` requires `projectSnapshots`. The copy ends at a verified remote folder |
| Project test | `connect-project-start/check/cancel` uses an existing verified copy from the same chat, an explicit command, and a managed Codex profile. The linked chat uses Workspace write with approvals |
| Snapshot | `snapshot.py` builds a bounded ZIP with checksums, exclusions, portable-path validation; `project_workspace.py` publishes under a new UUID in the first project root |
| Repeated preparation | Return the existing workspace, preserving remote edits; a lost response never creates another test turn |
| Result/control | The origin chat shows the retained run, verified folder, and link to the remote chat |
| Passing report | One matching command execution from the assigned native turn supplies the exit code and bounded output. Missing evidence keeps the result unconfirmed |

### Multi-machine comparison

| Property | Rule |
| --- | --- |
| Entry | The saved-project chat submits `connect-project-compare` with two paired device IDs and one command |
| Targets | Both workspace receipts use the same manifest and archive SHA-256. Each device uses its selected Agent Manager profile |
| Isolation | Each companion publishes its own copy and starts a linked managed conversation in that copy |
| Control | Check and Stop accept the comparison ID and an optional target ID. Each machine’s approval and command result belongs to its linked chat |
| Restart | Suite reloads the shared snapshot identity and the per-device work. Check reads the existing copy or test receipt |

## Optional device managers

| Selection or capability | Behavior |
| --- | --- |
| Discovery | `managerDiscovery`; `/v1/managers`; gateway `connect-managers-inspect`; tool `inspect_device_managers`; package/profile/preflight report, no launch or secret contents |
| Auto | `chat-create` with `deviceId`, `profile: null`; Agent Manager selects the profile on the receiver |
| Specific | `profileSelection: {mode: "specific", profile: "personal"}`; legacy `remoteProfile` remains an exact-profile alias |
| Direct | The companion retains the direct CLI protocol. The current Suite route requires a managed profile |
| Managed transport | `remote_chats.py`; `/v1/managers/sessions/<chat UUID>` uses a fixed allowlist and the paired instance |
| Helper | The managed bundle selects its private interpreter, or administrators can provide `--manager-python` |
| Authority | Agent Manager resolves the profile and local login. Conversation Manager owns the conversation worker, approvals, receipts and journal |
| Pinning | Save interpreter, manager/runtime binding, create/launch IDs, account/profile/session before delivery; helper exit only disconnects |
| Per-target policy | Project start accepts `profileSelection`; comparisons also accept `targetProfiles: [{deviceId, profileSelection}]`; omitted selection is independent Auto |
| Readiness | Check before target upload; quota choice at launch; file-only copies need neither agents nor profile selection |

Retries keep the original account, route, runtime, and session. Read-only recovery
does not launch a worker. Linked tasks resolve the assigned native turn through
its retained send receipt. Credentials remain on the device.

## Checks

Run from `apps/server` in the existing compatible SDK environment:

```sh
npm run build
npm run lint
npm test -- src/agents/connect-protocol.spec.ts src/agents/protocol.spec.ts
PYTHONPATH=shared:agent-bridge:../../services/connect:../../mcps/orchestration/src \
  python3 -m unittest discover -s agent-bridge/tests -p 'test_sdk_chat_routes.py' -v
```

From `apps/web`:

```sh
npm run build
npm run lint
npm run test:connect
```

| Evidence | Scope |
| --- | --- |
| Remote chat / snapshot / matrix tests | Pairing, real dispatcher/receiver/journals, exclusions, extraction, loss/restart recovery, independent control, native-command report rules |
| Browser fixtures | Mock WebSockets; pairing, progress, stale events, reloads, remote chats, scoped comparisons, mobile/accessibility |
| `test_remote_managers_live.py` | Isolated real Undercurrent/Codex with local model fixture; set `UC_TEST_BIN`, `CODEX_TEST_BIN`; Manager SDKs and native Server Manager dependencies required |
| `services/connect/tests/test_managers.py` | Authentication, fixed arguments, unavailable runtime, interpreter/route pinning, ambiguity, bundled helper |
| Recorded Linux/Mac checks | Live NetBird chat/file/Stop/reconnect, four-test snapshot report, copy of 645 files without a new Codex session, matching three-test comparison |
| Privacy / limits | Recorded live checks used isolated Suite state and retained original files; Windows native remote execution remains unverified |

## Conversation deletion and retained work

| Operation | Effect |
| --- | --- |
| Delete history | Local and available offline; retain frozen `chat_deletion_details`, project/workflow records, and explicit terminal-control release |
| Parent/subtree delete | Atomic, idempotent; deleted chats reject user input, disappear from search/broadcasts, and lose visible links |
| `connect-activity-list/check/stop` | Inspect/control unresolved work independently of chat visibility |
| `workflow-run-action` | Control an accessible run by its retained identity after origin deletion |
| `chat-delete-stop` | Validate captured family/work, cancel, verify outcome, then ordinary deletion; cancellation acknowledgement alone is insufficient |
| `GET /v1/codex/sessions/<id>` | Read-only inspection without `ensure`; optional `turnId` / `operationId` recover `codex_turns` evidence and receipts |
| Pending workflow report | Persist terminal evidence/report before Carrier; retry the existing `native_messages` identity without a live provider |
| Deleted worker | Retain only assigned workflow-report read capability until execution ends; Runner owns dependency advancement |

Update companions for read-only inspection support. Regression evidence includes
`test_history_activity.py`, `test_suite_resources.py`, `test_sdk_workflows.py`,
companion `test_codex.py`, and browser `chat-delete.spec.ts` / `background-work.spec.ts`.

[Companion setup, limits, storage, platform scope](../../../../services/connect/README.md)
