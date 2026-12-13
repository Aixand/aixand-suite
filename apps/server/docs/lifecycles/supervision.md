# Chat supervision

A monitor is a durable responsibility owned by an ordinary saved chat (`/#/chat`).
Its model runs bounded evaluations when evidence arrives, then ends its turn.

## Implementation status

The monitor routes and captured Suite supervisor tools use Conductor when `SUITE_CONDUCTOR_CLI` points to the built conversation CLI and the sibling Supervision package is built. The Server bridge starts the scoped observation and evaluation loop during workspace restoration. Source integration tests exercise the checkpoint, exact receipt, restart, and fresh-session paths. Browser qualification is tracked separately. [Source coverage](../implementation-status.md)

```mermaid
flowchart TD
    accTitle: Supervision sleeps between evidence-driven evaluations
    accDescr: A saved mandate and observation wake an evaluation. It dispatches journaled actions and checkpoints. The host applies the checkpoint after the assigned turn ends, then waits without an active model turn until another observation arrives.
    Mandate[Saved mandate and observations] --> Evaluate[Bounded evaluation]
    Evaluate --> Actions[Journal actions and exact IDs]
    Actions --> Checkpoint[Checkpoint monitor]
    Checkpoint --> End[Assigned turn ends]
    End --> Wait[Wait without a model turn]
    Wait -->|New evidence| Mandate
```

| Capability | Contract |
| --- | --- |
| Creation | Describe ongoing responsibility; controller uses `create_monitor` with complete mandate |
| Actions | Converse with existing chats, launch helpers, read full reports, create/amend workflows; fixed workflow optional |
| Waiting request | Save monitor and end even when user says wait; one quick dispatch snapshot is allowed, not continued polling/history reads |
| Turn ending | A final reply ends the turn; commentary saying it will wait does not |
| UI | Supervising, Needs you, Paused, Completed, Stopped; watched chat shows Supervised by |
| Filter | `/#/chat/supervising`; ordinary history/project/search remain available |
| Compatibility | `/#/command`, `/#/command/<chat-id>`, `/#/command/monitors/<monitor-id>` resolve to owning chat/panel; `command-*` names retained |
| Presentation | Last 100 supervision updates alongside paginated provider history; internal prompts hidden, execution details inspectable; rotations grouped under owner |
| Directions | Persist a new mandate, not steering an old autonomous turn; fresh execution chat preserves visible conversation |

## Execution and persistence

| Owner / event | Rule |
| --- | --- |
| Implementation | Conductor owns monitor state and evaluation. The Suite bridge owns Chat presentation and workspace associations. Nest supplies authentication and the private Carrier source adapter. |
| Durable identity | Scoped SQLite mandate, memory, observations, wakeups, execution history, action journal; execution chats are replaceable |
| Scheduling | Independent async tasks; at most four evaluations; idle watch keeps no active model turn |
| `checkpoint_monitor` | Host applies only after assigned provider turn ends; final brief in progress text, large deliverables with evidence reference |
| Failure | Failed turn, missing checkpoint, unavailable source, or ambiguous submission requires attention |
| Completion | Evidence references required; model assesses whether they substantiate mandate |
| Restart | Reconcile the original supervisor turn and action keys. Unconfirmed actions remain eligible for passive owner checks after the evaluation ends. A checkpoint held for those receipts can take effect after recovery under the same mandate and generation. |
| Reports | Attached tasks already return durably; no duplicate chat watch needed |
| Follow-up watch | `follow_up_monitor` retains the exact accepted send receipt. `queue_monitor_follow_up` keeps the queue item and follows its delivered turn. Fast results remain available before checkpoint. |
| Delegated task | `delegate_monitor_task` starts a helper through the Suite Chat Delegation Service. The exact assignment attempt becomes a watch on its Carrier-backed result. |
| Delegation intervention | `cancel_monitor_task` targets the original attempt. `reassign_monitor_task` links a replacement after the owner confirms that attempt settled. Mandates grant each action explicitly. |
| Evidence | Original spawn report stays immutable; later follow-up has its own full paginated report and completion event |

## Watches and controls

| Feature | Rule |
| --- | --- |
| Observations | Chat turn/status, exact message receipts, workflow settlement, retained Carrier inbox messages, one-shot timers, recurring intervals ≥30 seconds |
| Inbox | Start at current cursor unless `includeExisting`; observation never acknowledges/moves messages |
| Reconciliation | Events plus periodic check for completions missed during disconnection; owned task/workflow reports return directly |
| UI controls | Brief/memory/resources/activity/evidence/actions; pause/resume/stop, directions, limit extension, fresh execution chat |
| Limits | 100 evaluations; 30 actions per evaluation; checkpoint still available at limit; API supports deadlines |
| Pause/cancel/new directions | Revoke old evaluation authority and interrupt exact turn; accepted independent jobs/implementation chats continue |
| Ambiguity | Failed interruption and uncertain receipt stay visible |
| Strategy | `watch_monitor` / `unwatch_monitor` change observations |

## Workflow library

| Entry | Behavior |
| --- | --- |
| Make available to supervisors | Compile browser draft into server executable library; browser storage alone is insufficient |
| Library tools | Controller tools save, list and get saved templates. `run_command_workflow` requires the exact revision in the active evaluation's `workflowGrants`. |
| Formats | Version 2 native plans or executable graphs; Runner validates graph semantics at submit |
| Native template | Bind the project and controller at launch. Reuse project graph effects for stage dependencies, access, profiles and resources. Use an executable graph for named inputs. |
| Executable graph | Named inputs supported |
| Reporting | The accepted Runner job becomes an exact watch on the monitor. Workflow graphs may declare their own human delivery. |

## Setup and current support

| Dependency / API | Contract |
| --- | --- |
| Runtime | Build the Conductor workspace and configure `SUITE_CONDUCTOR_CLI` for Suite Server. The existing agent bridge runs the local monitor loop independently of browser sessions. |
| Workflow library | Reuse `SUITE_CONDUCTOR_DEFINITIONS_HOME` and `SUITE_CONDUCTOR_IR_CLI` from the workspace definition registry. Existing chats can update their captured Suite tool contract. |
| Archived history | Set `SUITE_SUPERVISION_LEGACY_DATABASE` to an absolute path to a quiesced Suite database snapshot. Archive inspection is read-only. |
| Work reassignment | Set `SUITE_WORK_MANAGER_DATABASE`, `SUITE_WORK_MANAGER_WORKSPACE` and `SUITE_WORK_MANAGER_ACTOR` to the installed Work Manager owner's local configuration. The monitor grant names the assignment and eligible replacement actors. |
| Backend stopped | Evaluations pause until reopening the same state directory |
| Supervisor | Local native Codex backend/profile/access; other supported provider chats may be observed |
| Tool updates | New controllers receive tools; existing captures require Update Suite tools/new chat; explicit adoption upgrades idle controller and preserves history |
| Runner/Carrier | Runner owns workflow jobs. Carrier supports delegated reports, human escalation and inbox watches. Chat-only monitoring uses Conversation Manager. |
| Workflow watches | A sequenced uncertain result is recorded once. The exact job remains watched for a later outcome after reconciliation in Suite or Runner. |
| Inbox embedding | Suite private Carrier IPC; other apps inject `automation_source` |
| Watch availability | `command-capabilities` checks Runner health and authenticated Carrier inbox reads. Delegation availability reflects the configured report transport. Each watch still resolves its exact authorized target when created. |
| Watch recovery | An unavailable source keeps its exact watch and retained cursor. Suite shows the issue on that watch and clears it after a successful read. Independent watches and evaluation outcomes retain their own status. |
| Evaluation deadline | An expired deadline requires operator attention and revokes the active evaluation's tool authority. Conductor requests an interrupt for that turn and retains its identity until the owner confirms the outcome. |
| Project view | Home project cards link to associated monitors and show their progress. The monitor detail shows completion criteria. Update them with `command-update` or the captured `update_monitor` tool and the current revision. |
| Public API | Authenticated `command-list`, `command-get`, `command-activity`, `command-create`, `command-update`, `command-pause`, `command-resume`, `command-cancel`, `command-evidence`, `command-action`, `command-capabilities`, library requests |
| Activity history | The Supervision panel loads older decisions from a scoped sequence cursor. Use `command-activity` with `before` for older pages or `after` for forward reads. The same cursor rules apply to archived monitors. |
| Authority | Browser cannot impersonate checkpoints/private source replies; mutations retain durable key; lists/evidence/activity/action bodies bounded/paginated |
| Existing supervisor chat | During its evaluation, the current provider attempt matches a retained supervision send and ordinary controller mutations require a monitor action. Later user turns use the chat's saved tool context. |

## Archived supervision

The Supervising view links archived monitors even when their original chat is unavailable. Archived detail includes the retained result of each recorded action and the history of its workflow submissions.

Use `legacy: true` with `command-workflows` and `command-workflow-get` to inspect historical saved templates. The old store retained the latest saved revision. `command-workflow-run-history` pages a historical monitor's submissions, and `command-workflow-run-get` reads the exact stored submission in pages. An archived submission's state reflects the original journal. The archive reader performs no Runner queries or submissions.

## Validation

| Evidence | Scope |
| --- | --- |
| Web `npm run test:command:ui` | Browser and accessibility |
| Web `npm run test:command` | Current Nest, Python, Agent Manager, Undercurrent, Conductor and Carrier paths with an offline provider. Exercises exact follow-ups, full reports, browser closure and backend restart. |
| Web `npm run test:command -- --api-only` | Same checkout and architecture scenarios through the authenticated Suite WebSocket with Chromium disabled. |
| `agent-bridge/tests/test_sdk_chat_routes.py` | Current monitor lifecycle, captured evaluation authority, restored state, exact Runner and Carrier receipts, and archived history. |

Build the Conductor workspace before either `test:command` run. The fixture resolves the sibling checkout by default. Set `AIXAND_TEST_CONDUCTOR_ROOT`, `AGENTS_TEST_PYTHON`, or `UNDERCURRENT_BIN_DIR` when those dependencies use different paths.

[Conversation return contracts](../integrations/conversation-tools.md) ·
[Workflow coordination](workflows.md)
