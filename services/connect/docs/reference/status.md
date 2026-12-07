# Implementation status and integration gaps

The current Server routes device management and managed Codex Chat. Browser
download setup covers Linux x86-64, macOS Apple silicon, and Windows x86-64.
Remote file transfers and project orchestration still need Server application
routing.

| Subsystem | Present source | Gap or interpretation |
| --- | --- | --- |
| Pairing and file receiving | [companion.py](../../aixand_connect/companion.py), [protocol.py](../../aixand_connect/protocol.py) | Real bounded receiver API; network policy and actual tunnel reachability remain external |
| Sender registry/transfers | [service.py](../../aixand_connect/service.py) | Suite exposes the registry and revocation. Transfer routing remains a separate milestone |
| Direct Codex | [codex.py](../../aixand_connect/codex.py) | The receiver keeps the direct API. Suite routes new remote chats through its managed adapter |
| Managed conversations | [manager_helper.py](../../aixand_connect/manager_helper.py), [remote_chats.py](../../../../apps/server/agent-bridge/application/services/remote_chats.py) | Suite can select the device profile, start a chat, stream journal updates, answer approvals, cancel, and reattach to the existing worker |
| Snapshot/workspace | [snapshot.py](../../aixand_connect/snapshot.py), [project_workspace.py](../../aixand_connect/project_workspace.py) | Build, verify and publish source; no project matrix scheduling or parent report implementation here |
| Download | [connect.module.ts](../../../../apps/server/src/connect/connect.module.ts) | Current Server endpoint serves existing archive |
| Suite requests | [protocol.ts](../../../../apps/server/src/agents/protocol.ts) | Retains pairing/transfers, inspections, project copy/start/compare and activity schemas; validation is not dispatch |
| Bridge dispatch | [main.py](../../../../apps/server/agent-bridge/main.py), [chats.py](../../../../apps/server/agent-bridge/application/chats.py) | Device operations reach the Connect registry in the private workspace database |
| Web projections | [Connect module guide](../../../../apps/web/docs/modules/connect.md) | Device/transfer/remote-chat/comparison components and fixtures remain; backend availability separate |

## Device trust

The companion validates private IPv4 literals and pairs one device credential; tunnel confidentiality and policy are external. See [pairing and trust](../architecture/trust.md) for credential replacement, identity pinning and direct HTTP constraints.

## Transfer outcomes

Verified publication requires a matching receipt. Lost acknowledgment stays uncertain; no offset resume or automatic replay is implemented. Cancellation preserves already delivered files. See [transfer lifecycle](../lifecycles/transfers.md).

## Remote execution

The companion implements [direct Codex sessions](../integrations/direct-codex.md), [managed conversations](../integrations/managers.md) and [snapshot publication](../lifecycles/projects.md). The managed Chat route keeps the receiver and session identity fixed. Project-run orchestration remains outside that route.

## Historical contracts to preserve without overstating

The [receiver setup](../development/setup.md) retains launch commands and a scoped human qualification procedure. [Retained UI examples](retained-ui.md) preserve useful prompts, labels and a provenance-qualified historical note. The [Server integration guide](../../../../apps/server/docs/integrations/connect.md) owns remote chat/project/comparison and parent-return contracts. None is new evidence of current end-to-end availability.

In particular, comparison target selection, project-run check/cancel, workflow/deleted-conversation activity inspection and return-to-parent reports need current Server orchestration and integration qualification. Companion session UUIDs and workspace receipts alone cannot establish those application associations. The receiver has no independently implemented remote job scheduler in this tree.

Older descriptions of managed chats requiring Server Manager, Undercurrent-backed chat runtime or explicit quota ranking differ from the current helper. Current selection delegates to Agent Manager; current worker ownership uses Conversation Manager local IPC. Undercurrent remains relevant to other Suite terminal paths, not this helper's readiness check. Optional explicit resources require compatible orchestration resource capture; no automatic fallback to direct/native credentials is implemented.

## Qualification rule

| Evidence | Safe conclusion |
| --- | --- |
| Schema or documentation | Retained contract only |
| Source plus fixture test | Tested boundary under fixture/environment constraints |
| Archive built and inspected | Packaging composition, not platform execution qualification |
| Live device/provider record | Only that recorded version, device and result |

Read [verification](../development/verification.md) and [Server status](../../../../apps/server/docs/implementation-status.md) before changing availability language. No migration, dependency installation or live-provider action was added by this documentation work.
