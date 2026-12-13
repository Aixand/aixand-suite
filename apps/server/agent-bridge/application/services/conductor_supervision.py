"""Suite presentation, authorization, and owner dispatch for Conductor supervision."""

import asyncio
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from time import time
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from conversation_manager import ConversationError
from orchestration_mcp.automation_contract import ID, LIMITS, TEXT, WATCHES, TOOLS as MONITOR_TOOLS, obj
from orchestration_mcp.errors import OrchestrationError
from orchestration_mcp.executions import task_reports_configured
from .conductor_conversation import embedded_owner, run_cli
from .conductor_work_manager import capture_assignments, reassign
from .supervision_history import SupervisionHistory
from .saved_workflows import prepare_saved_workflow
from .supervision_delegation import delegation_action, delegation_route, delegation_status


READS = {
    "inspect_conversation", "read_conversation_history", "get_conversation_result", "inspect_conversation_delivery",
}
EFFECTS = {"send_conversation_message", "cancel_conversation_turn", "steer_conversation", "queue_conversation_message"}
CONTROL = {"pause", "resume", "cancel", "update"}
MONITOR_READS = {"get", "activity", "evidence", "action"}
LIBRARY = {"workflows", "workflow-get", "workflow-save"}
SUPERVISION_TOOLS = {
    "create_monitor": "create", "list_monitors": "list", "get_monitor": "get",
    "update_monitor": "update", "pause_monitor": "pause", "resume_monitor": "resume", "cancel_monitor": "cancel",
    "list_command_workflows": "workflows", "get_command_workflow": "workflow-get",
    "save_command_workflow": "workflow-save",
}
EVALUATION_TOOLS = {
    "checkpoint_monitor": "checkpoint", "watch_monitor": "watch", "unwatch_monitor": "unwatch",
    "read_monitor_evidence": "provider-evidence", "read_monitor_action": "provider-action",
    "follow_up_monitor": "follow-up",
    "queue_monitor_follow_up": "queue-follow-up",
    "delegate_monitor_task": "delegation-action",
    "cancel_monitor_task": "delegation-action",
    "reassign_monitor_task": "delegation-action",
    "spawn_child_monitor": "spawn-child", "get_child_monitor": "child-status",
    "steer_monitor": "steer", "escalate_monitor": "escalate",
    "control_monitored_workflow": "workflow-intervention",
    "reassign_monitored_work": "work-reassignment",
    "run_command_workflow": "workflow-launch",
}
ACTIVITY = {
    "created": "Monitor accepted.", "revised": "Direction saved.",
    "paused": "Supervision paused.", "resumed": "Supervision resumed.",
    "cancelled": "Supervision stopped.", "observed": "New evidence recorded.",
    "evaluation_admitted": "Supervisor evaluation started.",
    "checkpoint_staged": "Checkpoint saved. Waiting for the assigned turn to finish.",
    "checkpoint_recovered": "The saved checkpoint took effect after the owner confirmed the action.",
    "action_recovered": "The original action outcome was recovered.",
    "evaluation_finished": "Supervisor evaluation settled.",
    "owner_unavailable": "A supervision source could not be reconciled.",
    "watch_recovered": "A watched source is available again.",
    "evaluation_limit": "The monitor reached an evaluation limit.",
    "evaluation_deadline": "The monitor reached its deadline.",
    "child_created": "A subordinate monitor was assigned.",
    "escalated": "The supervising parent received an escalation.",
    "human_escalation": "Human escalation recorded.",
    "workflow_intervention": "Runner returned a workflow control receipt.",
    "work_reassignment": "Work Manager returned a reassignment receipt.",
    "workflow_launch": "Runner accepted the saved workflow revision.",
    "delegation_action": "Delegation returned an assignment receipt.",
    "parent_state_changed": "The parent monitor's authority changed.",
}
NESTING = obj({"maxDepth": {"type": "integer", "minimum": 1, "maximum": 3},
               "maxChildren": {"type": "integer", "minimum": 1, "maximum": 16}},
              ["maxDepth", "maxChildren"])
WORKFLOW_ACTION = {"type": "string", "enum": ["hold", "release", "cancel", "resume"]}
DELEGATION_ACTIONS = {"type": "array", "maxItems": 3, "uniqueItems": True,
                      "items": {"type": "string", "enum": ["assign", "cancel", "reassign"]}}
OPAQUE_ID = {"type": "string", "minLength": 1, "maxLength": 256}
DELEGATION_OBJECTIVE = {"type": "string", "minLength": 1, "maxLength": 30000}
DELEGATION_TITLE = {"type": "string", "minLength": 1, "maxLength": 120}
DELEGATION_ATTEMPT = {"assignmentId": OPAQUE_ID, "attemptId": OPAQUE_ID}
WORKFLOW_GRANTS = {"type": "array", "maxItems": 16, "items": obj({
    "workflowId": ID, "revision": {"type": "integer", "minimum": 1},
}, ["workflowId", "revision"])}
WORK_ASSIGNMENTS = {"type": "array", "maxItems": 64, "items": obj({
    "workspaceId": ID, "workItemId": ID, "assignmentId": ID,
    "replacementActorIds": {"type": "array", "minItems": 1, "maxItems": 64, "items": ID},
}, ["workspaceId", "workItemId", "assignmentId", "replacementActorIds"])}


class SuiteSupervision:
    def __init__(self, chats):
        self.chats = chats
        self.history = SupervisionHistory(chats)
        self.pending_sources = {}
        self.task = None
        self.wake = asyncio.Event()
        self.cursor = 0
        self.closed = False
        with chats.db:
            chats.db.execute(
                "CREATE TABLE IF NOT EXISTS suite_supervision_context "
                "(key TEXT PRIMARY KEY, intent TEXT NOT NULL, record TEXT NOT NULL)"
            )
            chats.db.execute(
                "CREATE TABLE IF NOT EXISTS suite_supervision_launches "
                "(key TEXT PRIMARY KEY, context_key TEXT NOT NULL REFERENCES suite_supervision_context(key))"
            )
            chats.db.execute(
                "CREATE TABLE IF NOT EXISTS suite_supervision_prompts "
                "(chat_id TEXT NOT NULL, digest TEXT NOT NULL, PRIMARY KEY(chat_id,digest))"
            )
            chats.db.execute(
                "CREATE TABLE IF NOT EXISTS suite_supervision_sends "
                "(chat_id TEXT NOT NULL, digest TEXT NOT NULL, operation_id TEXT NOT NULL, PRIMARY KEY(chat_id,digest))"
            )

    def cli(self):
        configured = os.environ.get("SUITE_CONDUCTOR_CLI")
        if not configured:
            return None
        path = Path(configured)
        if not path.is_absolute() or not path.is_file() or len(path.parents) < 3:
            return None
        cli = path.parents[2] / "supervision/dist/cli.js"
        return cli if cli.is_file() else None

    def library_available(self):
        directory = Path(os.environ.get("SUITE_CONDUCTOR_DEFINITIONS_HOME", ""))
        ir_cli = Path(os.environ.get("SUITE_CONDUCTOR_IR_CLI", ""))
        return (self.cli() is not None and directory.is_absolute()
                and (not directory.exists() or directory.is_dir())
                and ir_cli.is_absolute() and ir_cli.is_file() and os.access(ir_cli, os.X_OK))

    async def inbox_available(self):
        try:
            status = await self.carrier_source({}, "carrier-observation-capability", timeout=3)
        except ConversationError:
            return False
        return status == {"available": True}

    async def capabilities(self):
        if self.cli() is None:
            return {"supervisorBackends": [], "watchKinds": [], "workflowFormats": [], "maxConcurrentEvaluations": 0}
        runner, inbox = await asyncio.gather(self.chats.workflows.runner_available(), self.inbox_available())
        supervisor_backends = ["native-codex"] if "codex" in self.chats.adapter.clients else []
        return {
            "supervisorBackends": supervisor_backends,
            "watchKinds": ["chat", "receipt", *(["workflow"] if runner else []),
                           *(["inbox"] if inbox else []), "timer",
                           *(["delegation"] if task_reports_configured(self.chats.executions) else [])],
            "workflowFormats": ["aixand.chat-workflow", "aixand.workflow-graph"] if self.library_available() else [],
            "maxConcurrentEvaluations": 4 if supervisor_backends else 0,
        }

    def runner_socket(self):
        return str(Path(self.chats.workflows.runner().socket_path).resolve())

    def tools(self):
        if not self.cli():
            return []
        definitions = [deepcopy(tool) for tool in MONITOR_TOOLS
                       if tool["name"] in SUPERVISION_TOOLS or tool["name"] in EVALUATION_TOOLS]
        if not self.library_available():
            definitions = [tool for tool in definitions
                           if SUPERVISION_TOOLS.get(tool["name"]) not in LIBRARY and tool["name"] != "run_command_workflow"]
        definitions.append({
            "name": "follow_up_monitor",
            "description": "Send a follow-up to a conversation authorized in this mandate. The exact result becomes a new observation.",
            "inputSchema": {"type": "object", "additionalProperties": False,
                            "properties": {"monitorId": {"type": "string", "format": "uuid"},
                                           "chatId": {"type": "string", "format": "uuid"},
                                           "text": {"type": "string", "minLength": 1, "maxLength": 32000}},
                            "required": ["monitorId", "chatId", "text"]},
        })
        definitions.extend([
            {"name": "delegate_monitor_task",
             "description": "Assign a helper in the monitor's authorized workspace and observe its accepted report.",
             "inputSchema": obj({"monitorId": ID, "objective": DELEGATION_OBJECTIVE, "title": DELEGATION_TITLE},
                                ["monitorId", "objective"])},
            {"name": "cancel_monitor_task",
             "description": "Request cancellation of an exact authorized delegated attempt.",
             "inputSchema": obj({"monitorId": ID, **DELEGATION_ATTEMPT}, ["monitorId", "assignmentId", "attemptId"])},
            {"name": "reassign_monitor_task",
             "description": "Assign a replacement for an exact settled attempt and observe the replacement's report.",
             "inputSchema": obj({"monitorId": ID, **DELEGATION_ATTEMPT, "objective": DELEGATION_OBJECTIVE, "title": DELEGATION_TITLE},
                                ["monitorId", "assignmentId", "attemptId", "objective"])},
            {"name": "queue_monitor_follow_up",
             "description": "Queue a follow-up in an authorized chat against its exact current turn. The monitor observes the delivered result.",
             "inputSchema": obj({"monitorId": ID, "chatId": ID, "turnId": {"type": "string", "minLength": 1, "maxLength": 256},
                                 "mode": {"type": "string", "enum": ["after_turn", "next_tool_completion"]}, "text": TEXT},
                                ["monitorId", "chatId", "turnId", "mode", "text"])},
            {"name": "reassign_monitored_work",
             "description": "Reassign an authorized Work Manager assignment at its current version to a permitted actor.",
             "inputSchema": obj({"monitorId": ID, "workspaceId": ID, "workItemId": ID, "assignmentId": ID,
                                 "expectedVersion": {"type": "integer", "minimum": 1}, "newActorId": ID,
                                 "reason": {"type": "string", "minLength": 1, "maxLength": 4000}},
                                ["monitorId", "workspaceId", "workItemId", "assignmentId", "expectedVersion", "newActorId", "reason"])},
            {"name": "control_monitored_workflow",
             "description": "Hold, release, or cancel an authorized exact Runner job. Resume reconciles the recorded uncertain attempt.",
             "inputSchema": obj({"monitorId": ID, "targetId": {"type": "string", "minLength": 1, "maxLength": 256},
                                 "action": WORKFLOW_ACTION, "expectedAttemptId": {"type": "string", "minLength": 1, "maxLength": 256}},
                                ["monitorId", "targetId", "action"])},
            {"name": "spawn_child_monitor",
             "description": "Assign a subordinate supervisor to inherited targets from this mandate.",
             "inputSchema": obj({"monitorId": ID, "title": {"type": "string", "minLength": 1, "maxLength": 120},
                                 "instruction": TEXT, "completionCriteria": {"type": "string", "maxLength": 4000},
                                 "watches": WATCHES, "followUpChatIds": {"type": "array", "items": ID, "maxItems": 64},
                                 "workAssignments": WORK_ASSIGNMENTS,
                                 "limits": LIMITS}, ["monitorId", "title", "instruction"])},
            {"name": "get_child_monitor", "description": "Read the progress of a subordinate monitor.",
             "inputSchema": obj({"monitorId": ID, "childMonitorId": ID}, ["monitorId", "childMonitorId"])},
            {"name": "steer_monitor", "description": "Redirect an exact active turn on an authorized conversation.",
             "inputSchema": obj({"monitorId": ID, "chatId": ID, "turnId": {"type": "string", "minLength": 1, "maxLength": 256},
                                 "text": TEXT}, ["monitorId", "chatId", "turnId", "text"])},
            {"name": "escalate_monitor", "description": "Ask the authorized parent monitor or workspace human to intervene.",
             "inputSchema": obj({"monitorId": ID, "recipient": {"type": "string", "enum": ["parent", "human"]},
                                 "reason": {"type": "string", "minLength": 1, "maxLength": 4000}},
                                ["monitorId", "reason"])},
        ])
        for tool in definitions:
            if tool["name"] == "list_command_workflows":
                tool["inputSchema"]["properties"].update(
                    workflowId=ID, before={"type": "integer", "minimum": 1},
                    limit={"type": "integer", "minimum": 1, "maximum": 100}, legacy={"type": "boolean"},
                )
            if tool["name"] == "get_command_workflow":
                tool["inputSchema"]["properties"]["revision"] = {"type": "integer", "minimum": 1}
                tool["inputSchema"]["properties"]["legacy"] = {"type": "boolean"}
            if tool["name"] == "create_monitor":
                tool["inputSchema"]["properties"].update({
                    "nesting": NESTING, "groupId": {"type": "string", "minLength": 1, "maxLength": 256},
                    "completionCriteria": {"type": "string", "maxLength": 4000},
                    "allowSteering": {"type": "boolean"},
                    "followUpChatIds": {"type": "array", "maxItems": 64, "uniqueItems": True, "items": ID},
                    "delegationActions": DELEGATION_ACTIONS,
                    "allowHumanEscalation": {"type": "boolean"},
                    "workflowActions": {"type": "array", "maxItems": 4, "uniqueItems": True, "items": WORKFLOW_ACTION},
                    "workflowGrants": WORKFLOW_GRANTS,
                    "workAssignments": WORK_ASSIGNMENTS,
                })
            if tool["name"] not in EVALUATION_TOOLS:
                continue
            schema = tool["inputSchema"]
            if tool["name"] == "run_command_workflow":
                schema["properties"].pop("projectId", None)
                schema["properties"].update(monitorId=ID, revision={"type": "integer", "minimum": 1})
                schema["required"].extend(["monitorId", "revision"])
            if tool["name"] == "spawn_child_monitor":
                schema["properties"]["workflowGrants"] = WORKFLOW_GRANTS
                schema["properties"]["delegationActions"] = DELEGATION_ACTIONS
            schema["properties"]["authority"] = {"type": "string", "format": "uuid"}
            schema["required"].append("authority")
            if tool["name"] == "unwatch_monitor":
                schema["properties"]["watchIds"]["items"] = {"type": "string", "maxLength": 256}
            if tool["name"] == "read_monitor_action":
                schema["properties"]["actionId"] = {"type": "string", "maxLength": 256}
        return definitions

    def start(self):
        if not self.closed and self.cli():
            self.wake.set()
            if self.task is None or self.task.done():
                self.task = asyncio.create_task(self.loop())

    async def close(self):
        self.closed = True
        self.wake.set()
        if self.task is not None:
            try:
                await asyncio.wait_for(self.task, timeout=3)
            except TimeoutError:
                pass

    def saved(self, key):
        row = self.chats.db.execute(
            "SELECT record FROM suite_supervision_context WHERE key=?", (key,)
        ).fetchone()
        return json.loads(row[0]) if row else {}

    async def conversation_updates(self, record, items):
        if not self.cli() or record.get("deviceId"):
            return []
        identifier = record["id"]
        keys = [row[0] for row in self.chats.db.execute(
            "SELECT key FROM suite_supervision_context WHERE json_extract(record, '$.sourceChatId')=? "
            "OR json_extract(record, '$.supervisorChatId')=? ORDER BY rowid DESC LIMIT 50",
            (identifier, identifier),
        )]
        was_supervised = self.chats.db.execute(
            "SELECT 1 FROM suite_supervision_prompts WHERE chat_id=? LIMIT 1", (identifier,),
        ).fetchone()
        if not keys and not was_supervised:
            return []
        try:
            updates = await self.runtime({"name": "conversation-updates",
                                          "conversationId": record["sdkExecutionId"], "monitorKeys": keys})
        except ConversationError:
            return []
        visible = [item for item in items if item["type"] != "supervisionEvent"]
        anchors = {item["turnId"]: item["id"] for item in visible if item.get("turnId")}
        return [
            dict(id="supervision-" + update["id"], type="agentMessage", text=update["text"], supervisionUpdate=True,
                 afterItemId=anchors.get(update["turnId"]) or (visible[-1]["id"] if visible else None))
            for update in updates
        ]

    def chat_for(self, owner_id, *, required=False):
        if owner_id:
            row = self.chats.db.execute(
                "SELECT id FROM suite_sdk_chats WHERE json_extract(record, '$.sdkExecutionId')=?"
                " AND id NOT IN (SELECT id FROM deleted_chats) LIMIT 1", (owner_id,)
            ).fetchone()
            if row:
                return self.chats.get(row[0])
        if required:
            raise ConversationError("not_found", "The managed conversation is unavailable in this Suite workspace")
        return {}

    def source_chat(self, chat_id):
        row = self.chats.get(chat_id)
        if row.get("startupStatus") != "completed" or row.get("deviceId") or not row.get("sdkExecutionId"):
            raise ConversationError("unsupported", "Choose a confirmed local Suite conversation")
        return row

    async def carrier_source(self, arguments, operation="carrier-observations", *, timeout=25):
        key = str(uuid4())
        result = asyncio.get_running_loop().create_future()
        self.pending_sources[key] = result
        self.chats.output({"type": "command-source-request", "id": key,
                           "operation": operation, "args": arguments})
        try:
            return await asyncio.wait_for(result, timeout=timeout)
        except TimeoutError as error:
            raise ConversationError("carrier_unavailable", "The Carrier owner route did not respond.") from error
        finally:
            self.pending_sources.pop(key, None)

    def source_response(self, arguments):
        result = self.pending_sources.get(arguments["id"])
        if result and not result.done():
            if "error" in arguments:
                code = arguments.get("code")
                if not isinstance(code, str) or not re.fullmatch(r"[a-z0-9_]{1,64}", code):
                    code = "carrier_unavailable"
                result.set_exception(ConversationError(code, str(arguments["error"])[:350]))
            elif "result" in arguments:
                result.set_result(arguments["result"])
        return {"accepted": bool(result)}

    def launch_receipt(self, key, record):
        child = "suite-create:" + key
        status = record.get("startupStatus")
        if status == "completed":
            context = self.launched(key)
            with self.chats.db:
                self.chats.db.execute(
                    "UPDATE suite_supervision_context SET record=json_set(record, '$.conversationChatId', ?)"
                    " WHERE key=? AND json_extract(record, '$.conversationChatId') IS NULL",
                    (record["id"], context[0]),
                )
            return dict(operation_id=key, child_operation_id=child, status="completed",
                        result={"conversation_id": record["sdkExecutionId"]})
        state = "failed" if status == "failed" else "uncertain"
        return dict(operation_id=key, child_operation_id=child, status=state,
                    error={"code": state, "message": "The Suite supervisor launch is unconfirmed."})

    def launched(self, key):
        return self.chats.db.execute(
            "SELECT context_key FROM suite_supervision_launches WHERE key=?", (key,)
        ).fetchone()

    async def supervising_turn(self, record):
        if self.launched(record["id"]):
            return True
        owner_id = record.get("sdkExecutionId")
        if not owner_id or not self.chats.db.execute(
            "SELECT 1 FROM suite_supervision_prompts WHERE chat_id=? LIMIT 1", (record["id"],),
        ).fetchone():
            return False
        state = await self.chats.executions.execute("inspect_conversation", {"conversation_id": owner_id})
        attempt = (state.get("active_turn") or {}).get("operation_id")
        if not attempt:
            return False
        send = self.chats.executions.recorded_conversation_send(owner_id, attempt)
        if not send or not isinstance(send[1], str):
            return False
        key = (record["id"], self.prompt_digest(send[1]))
        retained = self.chats.db.execute(
            "SELECT operation_id FROM suite_supervision_sends WHERE chat_id=? AND digest=?", key,
        ).fetchone()
        if retained:
            return retained[0] == send[0]
        # Earlier Suite versions retained the prompt digest before admission.
        return bool(self.chats.db.execute(
            "SELECT 1 FROM suite_supervision_prompts WHERE chat_id=? AND digest=?", key,
        ).fetchone())

    async def launch(self, args):
        if args.get("provider") != "codex" or args.get("resources"):
            raise ConversationError("unsupported", "Supervision requires a local managed Codex controller")
        key = str(UUID(args["operation_id"]))
        cwd = str(Path(args["cwd"]).resolve())
        selected = self.saved(args["owner_context"])
        if (not selected or selected["cwd"] != cwd
                or selected["environmentId"] != args["environment_id"]
                or selected["model"] != (args.get("settings") or {}).get("model")):
            raise ConversationError("unauthorized", "The supervisor launch is outside the captured Suite context")
        with self.chats.db:
            self.chats.db.execute("INSERT OR IGNORE INTO suite_supervision_launches VALUES (?,?)",
                                  (key, args["owner_context"]))
            if self.launched(key)[0] != args["owner_context"]:
                raise ConversationError("conflict", "The supervisor launch key belongs to another mandate")
        create = dict(key=key, provider="codex", profile=selected["profile"], cwd=cwd,
                      mode="chat", suiteTools=True, permissionMode=selected["permissionMode"])
        if selected.get("model"):
            create["model"] = selected["model"]
        if selected.get("projectId"):
            create["projectId"] = selected["projectId"]
        await self.chats.create(create)
        return self.launch_receipt(key, self.chats.get(key))

    async def owner(self, frame):
        name, args = frame["name"], frame["args"]
        if name == "carrier-observations":
            return await self.carrier_source(args)
        if name in {"carrier-escalation-status", "carrier-escalation-publish"}:
            return await self.carrier_source(args, name)
        if name == "supervision-receipt":
            return await self.receipt(args["operationId"])
        if name in {"supervision-workflow-status", "supervision-workflow-result"}:
            return await self.workflow_observation(args["key"], name.endswith("-result"))
        if name in {"supervision-workflow-control", "supervision-workflow-control-status"}:
            return await self.workflow_control(args, name.endswith("-status"))
        if name == "supervision-prepare-workflow":
            source = self.chat_for(args["conversationId"], required=True)
            return await prepare_saved_workflow(self.chats, source, args)
        if name in {"supervision-work-reassignment", "supervision-work-reassignment-status"}:
            return await asyncio.to_thread(reassign, args, name.endswith("-status"))
        if name in {"supervision-delegation-inspect", "supervision-delegation-result"}:
            record = self.chat_for(args["ownerConversationId"], required=True)
            return await delegation_status(self.chats, record, args["ownerRoute"], args["assignmentId"],
                                           result=name.endswith("-result"))
        if name in {"supervision-delegation-lookup", "supervision-delegation-action"}:
            record = self.chat_for(args["ownerConversationId"], required=True)
            return await delegation_action(self.chats, record, args, lookup=name.endswith("-lookup"))
        if name == "start_conversation":
            return await self.launch(args)
        if name == "inspect_execution_operation":
            key = str(UUID(args["operation_id"]))
            if self.launched(key):
                return {"operation": self.launch_receipt(key, self.chats.get(key))}
            value = await self.chats.executions.execute(name, {"operation_id": key})
            operation = value.get("operation") or {}
            if operation.get("tool") not in EFFECTS:
                raise ConversationError("not_found", "No supervision operation has this identity")
            self.chat_for(operation.get("target_id"), required=True)
            return value
        if name in READS or name in EFFECTS:
            record = self.chat_for(args["conversation_id"], required=True)
            self.source_chat(record["id"])
            if name in EFFECTS:
                args = {**args, "operation_id": str(UUID(args["operation_id"]))}
            if name == "send_conversation_message":
                text = args["text"]
                if text.startswith("Evaluate the saved mandate during this turn.") and (
                    self.launched(record["id"]) or self.chats.db.execute(
                        "SELECT 1 FROM suite_supervision_context WHERE json_extract(record, '$.supervisorId')=?",
                        (args["conversation_id"],),
                    ).fetchone()
                ):
                    with self.chats.db:
                        digest = self.prompt_digest(text)
                        self.chats.db.execute("INSERT OR IGNORE INTO suite_supervision_prompts VALUES (?,?)",
                                              (record["id"], digest))
                        self.chats.db.execute("INSERT OR IGNORE INTO suite_supervision_sends VALUES (?,?,?)",
                                              (record["id"], digest, args["operation_id"]))
                    # A full Suite stop can shut down the saved supervisor worker.
                    # Reopen it only before a new send. A retained send must use
                    # its existing owner receipt, even if the worker has exited.
                    try:
                        await self.chats.executions.execute(
                            "inspect_execution_operation", {"operation_id": args["operation_id"]},
                            enabled_modes={"conversations"},
                        )
                    except OrchestrationError as error:
                        if error.code != "not_found":
                            raise
                        async with self.chats.locks.setdefault(record["id"], asyncio.Lock()):
                            await self.chats.executions.reconnect_conversation(args["conversation_id"])
                            self.chats.watch(record["id"])
            return await self.chats.executions.execute(name, args, enabled_modes={"conversations"})
        raise ConversationError("unsupported", "This Suite supervision owner route is unavailable")

    @staticmethod
    def prompt_digest(text):
        return sha256(text.strip().encode()).hexdigest()

    def public_history(self, chat_id, items):
        def present(item):
            text = item.get("text", "")
            if item.get("type") == "userMessage" and text.startswith("Evaluate the saved mandate during this turn."):
                if self.chats.db.execute("SELECT 1 FROM suite_supervision_prompts WHERE chat_id=? AND digest=?",
                                         (chat_id, self.prompt_digest(text))).fetchone():
                    return {**item, "type": "supervisionEvent", "text": "Supervision evaluated new observations."}
            return item
        return [present(item) for item in items]

    async def workflow_observation(self, key, result):
        try:
            runner = self.chats.workflows.runner()
            job = await asyncio.to_thread(runner.lookup, key)
            if job and result:
                return await asyncio.to_thread(runner.result, job["id"])
        except (OSError, RuntimeError, ValueError) as error:
            raise ConversationError("runner_unavailable", "The watched Runner job could not be read") from error
        if result:
            raise ConversationError("not_found", "The watched Runner job is unavailable")
        return {"reference": {"jobId": job["id"]}} if job else None

    async def workflow_control(self, args, lookup):
        runner = self.chats.workflows.runner()
        request = dict(
            operation_id=args["operationId"], job_id=args["jobId"], submission_key=args["workflowKey"],
            action=args["action"], expected_attempt_id=args.get("expectedAttemptId"),
        )
        try:
            return await asyncio.to_thread(runner.request, "job_control_receipt" if lookup else "job_control", control=request)
        except (OSError, RuntimeError, ValueError) as error:
            raise ConversationError(getattr(error, "code", "runner_unavailable"),
                                    "Runner could not confirm the exact workflow control.", uncertain=not lookup) from error

    async def receipt(self, identifier):
        key = identifier if identifier.startswith("suite:chat-send:") else "suite:chat-send:" + identifier
        row = self.chats.db.execute(
            "SELECT tool, arguments FROM suite_sdk_operations WHERE id=?", (key,)
        ).fetchone()
        if not row or row[0] != "send_conversation_message":
            raise ConversationError("not_found", "The watched Suite send receipt is unavailable")
        target = json.loads(row[1])["conversation_id"]
        self.chat_for(target, required=True)
        receipt = dict(operationId=identifier, kind="send", conversationId=target, status="pending", turnId=None)
        try:
            observed = await self.chats.executions.execute("inspect_execution_operation", {"operation_id": key})
        except OrchestrationError as error:
            if error.code == "not_found":
                return receipt
            raise
        operation = observed["operation"]
        if operation["target_id"] != target or operation["tool"] != row[0]:
            raise ConversationError("conflict", "The retained receipt belongs to another Suite operation")
        sdk = observed.get("sdk_evidence") or operation.get("result") or {}
        turn = (sdk.get("result") or {}).get("turn_id")
        if sdk.get("operation_id") == operation["child_operation_id"] and turn and sdk.get("status") in {"accepted", "completed"}:
            return {**receipt, "status": "accepted", "turnId": turn}
        return {**receipt, "status": operation["status"]}

    async def runtime(self, command, *, mutation=False):
        cli = self.cli()
        if cli is None:
            raise ConversationError("unsupported", "The Suite Conductor supervision runtime is unavailable")
        state = Path(os.environ.get("CONDUCTOR_STATE_DIR") or self.chats.state.path.with_suffix(".conductor"))
        environment = {
            **os.environ,
            "CONDUCTOR_STATE_DIR": str(state.resolve()),
            "CONDUCTOR_WORKSPACE": Path(self.chats.adapter.cwd).resolve().anchor,
            "CONDUCTOR_SUITE_OWNER": embedded_owner(self.chats.executions),
        }
        try:
            environment["CONDUCTOR_SUITE_RUNNER_SOCKET"] = self.runner_socket()
        except (AttributeError, ImportError, OrchestrationError):
            environment.pop("CONDUCTOR_SUITE_RUNNER_SOCKET", None)
        return await run_cli("suite", command, environment, mutation, self.owner,
                             "CONDUCTOR_SUITE_SUPERVISION_FD", configured=str(cli), multiple=True)

    def present(self, value, *, watched=None):
        context = self.saved(value["key"])
        root_context = context or self.saved(value.get("rootKey", value["key"]))
        supervisor = self.chat_for(value.get("supervisorId")).get("id")
        original = context.get("sourceChatId") or context.get("supervisorChatId") or context.get("conversationChatId") or supervisor
        deleted = bool(original and self.chats.db.execute(
            "SELECT 1 FROM deleted_chats WHERE id=?", (original,)
        ).fetchone())
        conversation = supervisor if deleted else original
        identifier = value["id"]
        if watched is None:
            watched = [chat["id"] for ref in value.get("watchedConversations", [])
                       if (chat := self.chat_for(ref))]
        return {
            **{key: value[key] for key in (
                "id", "title", "instruction", "generation", "state", "progress", "memory",
                "limits", "evaluations", "error", "createdAt", "updatedAt", "revision", "evidence"
            )},
            "instructionRevision": value["revision"], "currentRunId": value.get("currentId"),
            "completionCriteria": value.get("completionCriteria"),
            "projectId": root_context.get("projectId"), "supervisorChatId": supervisor or context.get("supervisorChatId"),
            "parentMonitorId": value.get("parentId"), "assignment": value.get("assignment"),
            "suspendedByParent": value.get("suspendedByParent", False),
            "nesting": value.get("nesting"), "subtreeEvaluations": value.get("subtreeEvaluations"),
            "sourceChatId": context.get("sourceChatId"), "conversationChatId": conversation,
            "conversationDeleted": deleted, "watchedChatIds": list(watched),
            "profile": root_context.get("profile"), "model": root_context.get("model"),
            "permissionMode": root_context.get("permissionMode", "read-only"),
            "url": ("#/chat/" + (conversation + "/" if conversation else "") + "supervision/" + identifier),
        }

    def present_watch(self, row):
        target = row["target"]
        kind = target["kind"]
        item = {"id": row["id"], "done": not row["active"]}
        if row.get("error"):
            item["error"] = row["error"]
        if kind.startswith("conversation_") and target.get("conversationId"):
            return {**item, "kind": "chat", "targetId": self.chat_for(target["conversationId"]).get("id"),
                    **({"queueId": target["queueId"]} if kind == "conversation_queue" else {})}
        if kind == "timer":
            return {**item, **target}
        if kind == "delegated_report":
            parent = self.chat_for(target.get("ownerConversationId"))
            return {**item, "kind": kind, "targetId": target["assignmentId"], "attemptId": target["attemptId"],
                    "parentChatId": parent.get("id")}
        return {**item, "kind": {"carrier_inbox": "inbox", "conversation_receipt": "receipt",
                                "workflow_job": "workflow"}.get(kind, kind),
                "targetId": next((target[key] for key in ("mailbox", "jobId", "operationId", "assignmentId", "monitorId")
                                  if key in target), None)}

    def present_activity(self, item):
        data = item["data"]
        return {
            "sequence": item["sequence"], "kind": item["kind"], "createdAt": item["recordedAt"],
            "text": ACTIVITY.get(item["kind"], item["kind"].replace("_", " ").capitalize() + "."),
            **{key: data[key] for key in ("evidenceId", "actionId", "watchId", "state") if key in data},
            **({"executionId": data["evaluationId"]} if "evaluationId" in data else {}),
        }

    def detail(self, raw):
        watches = [self.present_watch(item) for item in raw["watches"]]
        watched = {item["id"]: item for item in watches}
        monitor = self.present(raw["monitor"], watched=list(dict.fromkeys(
            item["targetId"] for item in watches if item["kind"] == "chat" and item["targetId"] and not item["done"]
        )))
        run = raw.get("evaluation")
        execution = (dict(id=run["id"], state=run["phase"],
                          chatId=self.chat_for(run.get("conversationId")).get("id"), turnId=run["turnId"])
                     if run else None)
        return dict(
            monitor=monitor, watches=watches, execution=execution, workAssignments=raw.get("workAssignments", []),
            activity=[self.present_activity(item) for item in raw["activity"]],
            nextActivityBefore=raw.get("nextActivityBefore"),
            observations=[{"id": item["id"], "evidenceId": item["id"],
                           "kind": watched.get(item["watchId"], {}).get("kind", "instruction"),
                           "targetId": watched.get(item["watchId"], {}).get("targetId")}
                          for item in raw["observations"]],
            actions=[dict(id=item["id"], executionId=item["evaluationId"], state=item["status"], tool=item["tool"])
                     for item in raw["actions"]],
        )

    async def watch(self, value):
        kind, identifier = value["kind"], value.get("targetId")
        if kind == "chat" and identifier:
            return {"kind": "conversation_history", "conversationId": self.source_chat(identifier)["sdkExecutionId"],
                    "includeExisting": value.get("includeExisting", False)}
        if kind == "inbox" and identifier:
            return {"kind": "carrier_inbox", "mailbox": identifier,
                    "includeExisting": value.get("includeExisting", False)}
        if kind == "receipt" and identifier:
            await self.receipt(identifier)
            return {"kind": "conversation_receipt", "operationId": identifier}
        if kind == "delegation" and identifier and value.get("parentChatId") and value.get("attemptId"):
            record = self.source_chat(value["parentChatId"])
            route = delegation_route(self.chats, record)
            if route is None:
                raise ConversationError("not_found", "Select a delegated attempt retained by this Suite Chat")
            status = await delegation_status(self.chats, record, route["scope"], identifier)
            if status["attemptId"] != value["attemptId"] or status["parentConversationId"] != record["sdkExecutionId"]:
                raise ConversationError("scope", "The delegated attempt does not belong to the selected Suite Chat")
            return {"kind": "delegated_report", "assignmentId": identifier, "attemptId": status["attemptId"],
                    "ownerConversationId": record["sdkExecutionId"], "ownerRoute": route["scope"]}
        if kind == "workflow" and identifier:
            runner = self.chats.workflows.runner()
            records = self.chats.workflows.records()
            record = next((row for row in records if identifier in (row.get("id"), row.get("key"), row.get("runner_key"))), None)
            if record and (key := record.get("runner_key")):
                job = await asyncio.to_thread(runner.lookup, key)
            else:
                job = await asyncio.to_thread(runner.inspect, (record or {}).get("id") or identifier)
            if not job or not job.get("submission", {}).get("key"):
                raise ConversationError("not_found", "Choose an accepted Runner job")
            return {"kind": "workflow_job", "key": job["submission"]["key"], "jobId": job["id"]}
        if kind == "timer":
            return {"kind": kind, **{key: int(value[key]) for key in ("at", "intervalSeconds") if key in value}}
        raise ConversationError("unsupported", "Select a supported watch with an exact target")

    async def create(self, args, *, source=None):
        key = args["key"]
        signature = json.dumps([args, source], sort_keys=True, separators=(",", ":"))
        previous = self.chats.db.execute(
            "SELECT intent, record FROM suite_supervision_context WHERE key=?", (key,)
        ).fetchone()
        if previous:
            if previous[0] != signature:
                raise ConversationError("conflict", "This monitor key already names a different request")
            context = json.loads(previous[1])
        else:
            selected = self.source_chat(args["supervisorChatId"]) if args.get("supervisorChatId") else None
            if selected and (selected["provider"] != "codex" or not selected.get("suiteToolContext") or selected.get("toolsRevoked")):
                raise ConversationError("unsupported", "Choose a local Codex controller with active Suite tools")
            project_id = args.get("projectId") or (selected or {}).get("projectId")
            project = self.chats.projects.find(project_id) if project_id else None
            if project_id and project is None:
                raise ConversationError("not_found", "The Suite project is unavailable")
            if selected and args.get("projectId") and selected.get("projectId") != project_id:
                raise ConversationError("conflict", "The supervisor is assigned to a different project")
            profile = args.get("profile") or (selected or {}).get("profile")
            manager = self.chats.adapter.clients["codex"].manager
            if profile is None:
                profile = (await asyncio.to_thread(manager.select_profile, model=args.get("model")))["profile"]
            target = manager.resolve_profile(profile)
            model = args.get("model") or (selected or {}).get("model")
            permission = args.get("permissionMode") or (selected or {}).get("permissionMode") or "read-only"
            context = dict(
                projectId=project_id, profile=str(target), environmentId=target.environment_id,
                model=model, permissionMode=permission, sourceChatId=source,
                supervisorChatId=(selected or {}).get("id"), supervisorId=(selected or {}).get("sdkExecutionId"),
                cwd=str(Path((selected or {}).get("cwd") or (project["path"] if project else self.chats.adapter.cwd)).resolve()),
                watches=[await self.watch(value) for value in args.get("watches", [])],
                followUpTargets=[self.source_chat(chat)["sdkExecutionId"] for chat in args.get("followUpChatIds", [])],
            )
            if args.get("allowHumanEscalation"):
                context["humanEscalation"] = await self.carrier_source({}, "carrier-escalation-target")
            if args.get("workAssignments"):
                context["workAssignments"] = await asyncio.to_thread(capture_assignments, args["workAssignments"])
            if args.get("workflowGrants"):
                runner_route = sha256(self.runner_socket().encode()).hexdigest()
                context["workflowGrants"] = []
                for grant in args["workflowGrants"]:
                    saved = await self.execute("command-workflow-get", grant)
                    workflow = saved["workflow"]
                    project = workflow.get("project_id") or (workflow.get("context") or {}).get("projectId")
                    if project and project != project_id:
                        raise ConversationError("scope", "The saved workflow is bound to a different project")
                    context["workflowGrants"].append(dict(
                        reference=saved["reference"], title=saved["title"], projectId=project_id, runnerRoute=runner_route,
                    ))
            with self.chats.db:
                self.chats.db.execute(
                    "INSERT OR IGNORE INTO suite_supervision_context VALUES (?,?,?)",
                    (key, signature, json.dumps(context)),
                )
            chosen = self.chats.db.execute(
                "SELECT intent, record FROM suite_supervision_context WHERE key=?", (key,)
            ).fetchone()
            if chosen[0] != signature:
                raise ConversationError("conflict", "This monitor key already names a different request")
            context = json.loads(chosen[1])
        launch = {"provider": "codex", "environmentId": context["environmentId"], "cwd": context["cwd"],
                  **({"model": context["model"]} if context["model"] else {})}
        supervisor = {"launch": launch}
        if context["supervisorId"]:
            supervisor["conversationId"] = context["supervisorId"]
        mandate = dict(title=args["title"], instruction=args["instruction"], supervisor=supervisor,
                       watches=context["watches"], evaluateOnCreate=True, limits=args.get("limits", {}),
                       followUpTargets=list(dict.fromkeys([
                           *context.get("followUpTargets", []),
                           *(watch["conversationId"] for watch in context["watches"] if watch["kind"] == "conversation_history"),
                       ])))
        if "completionCriteria" in args:
            mandate["completionCriteria"] = args["completionCriteria"]
        if "nesting" in args:
            mandate["nesting"] = args["nesting"]
        if "allowSteering" in args:
            mandate["allowSteering"] = args["allowSteering"]
        if "delegationActions" in args:
            mandate["delegationActions"] = args["delegationActions"]
        if "workflowActions" in args:
            mandate["workflowActions"] = args["workflowActions"]
        if context.get("workflowGrants"):
            mandate["workflowGrants"] = context["workflowGrants"]
        if context.get("humanEscalation"):
            mandate["humanEscalation"] = context["humanEscalation"]
        if context.get("workAssignments"):
            mandate["workAssignments"] = context["workAssignments"]
        if args.get("groupId"):
            mandate["assignment"] = {"kind": "group", "id": args["groupId"]}
        elif context.get("projectId"):
            mandate["assignment"] = {"kind": "project", "id": context["projectId"]}
        return await self.runtime({"name": "create", "key": key, "mandate": mandate}, mutation=True)

    async def execute(self, op, args, *, source=None):
        action = op.removeprefix("command-")
        if action == "capabilities":
            return await self.capabilities()
        if action in LIBRARY:
            if args.get("legacy") and action == "workflows":
                return self.history.list_workflows(**{key: args[key] for key in ("workflowId", "before", "limit") if key in args})
            if args.get("legacy") and action == "workflow-get":
                return self.history.get_workflow(args["workflowId"], args.get("revision"))
            return await self.runtime({"name": action, **args}, mutation=action == "workflow-save")
        if action == "workflow-run-history":
            return self.history.workflow_run_history(args["monitorId"], **{key: args[key] for key in ("before", "limit") if key in args})
        if action == "workflow-run-get":
            return self.history.workflow_run_detail(args["monitorId"], args["runKey"], args.get("offset", 0))
        if action == "list":
            page = {key: args[key] for key in ("before",) if key in args}
            page["limit"] = min(args.get("limit", 20), 20)
            if args.get("legacy"):
                return self.history.list(**page)
            try:
                has_history = self.history.has_history()
            except ConversationError as error:
                if error.code != "legacy_unavailable" or not self.cli():
                    raise
                has_history = False
            if has_history and not self.cli():
                return {"monitors": [], "nextBefore": None, "legacyAvailable": True}
            result = await self.runtime({"name": action, **page})
            return {**result, "legacyAvailable": has_history, "monitors": [self.present(value) for value in result["monitors"]]}
        if action == "create":
            detail = await self.create(args, source=source)
        elif action in CONTROL | MONITOR_READS:
            if args.get("legacy") or not self.cli():
                prior = self.history.read(action, args)
                if prior is not None:
                    return prior
                if args.get("legacy"):
                    raise ConversationError("not_found", "The historical monitor was not found.")
            try:
                detail = await self.current_monitor(action, {key: value for key, value in args.items() if key != "legacy"})
            except ConversationError as error:
                if error.code != "not_found":
                    raise
                prior = self.history.read(action, args)
                if prior is None:
                    raise
                return prior
            if action in MONITOR_READS:
                return detail
        else:
            raise ConversationError("unsupported", "This Command operation is unavailable")
        self.start()
        view = self.detail(detail)
        self.chats.output({"type": "command-updated", "monitor": view["monitor"]})
        return {"accepted": True, **view}

    async def current_monitor(self, action, args):
        if action in CONTROL:
            name = "revise" if action == "update" else action
            control = dict(name=name, key=args["key"], monitorId=args["monitorId"])
            if name == "revise":
                fields = ("expectedRevision", "instruction", "direction", "completionCriteria", "freshSession", "limits")
                control["revision"] = {field: args[field] for field in fields if field in args}
            return await self.runtime({"name": "control", "control": control}, mutation=True)
        result = await self.runtime({"name": action, **args})
        if action == "get":
            return self.detail(result)
        if action == "activity":
            result["entries"] = [self.present_activity(item) for item in result["entries"]]
        return result

    async def tool(self, name, arguments, request_id, source):
        args = dict(arguments)
        request_key = "suite-tool:" + str(uuid5(NAMESPACE_URL, json.dumps(
            [source["id"], name, request_id or str(uuid4())], separators=(",", ":")
        )))
        if name in EVALUATION_TOOLS:
            route = EVALUATION_TOOLS[name]
            owner_id = self.source_chat(source["id"])["sdkExecutionId"]
            state = await self.chats.executions.execute("inspect_conversation", {"conversation_id": owner_id})
            turn_id = (state.get("active_turn") or {}).get("turn_id")
            if not turn_id:
                raise ConversationError("evaluation_revoked", "The supervisor tool requires a current provider turn")
            command = dict(name=route, monitorId=args.pop("monitorId"), authority=args.pop("authority"),
                           conversationId=owner_id, turnId=turn_id)
            if route in {"checkpoint", "watch", "spawn-child"} and "watches" in args:
                args["watches"] = [await self.watch(target) for target in args["watches"]]
            if route == "checkpoint":
                command["checkpoint"] = args
            elif route in {"follow-up", "steer", "queue-follow-up"}:
                command["request"] = dict(key=request_key,
                                          conversationId=self.source_chat(args["chatId"])["sdkExecutionId"],
                                          text=args["text"])
                if route == "steer":
                    command["request"].update(kind="steer", turnId=args["turnId"])
                if route == "queue-follow-up":
                    command["request"].update(kind="queue", turnId=args["turnId"], mode=args["mode"])
            elif route == "escalate":
                human = args.get("recipient") == "human"
                if human:
                    command["name"] = "escalate-human"
                command["request"] = dict(key=request_key, kind="human_escalation" if human else "escalation",
                                          reason=args["reason"])
            elif route == "workflow-intervention":
                target = await self.watch({"kind": "workflow", "targetId": args["targetId"]})
                command["request"] = dict(key=request_key, kind="workflow_intervention",
                                          workflowKey=target["key"], jobId=target["jobId"], action=args["action"])
                if "expectedAttemptId" in args:
                    command["request"]["expectedAttemptId"] = args["expectedAttemptId"]
            elif route == "work-reassignment":
                command["request"] = dict(key=request_key, kind="work_reassignment", **args)
            elif route == "delegation-action":
                kind = {"delegate_monitor_task": "delegate", "cancel_monitor_task": "cancel_delegation",
                        "reassign_monitor_task": "reassign_delegation"}[name]
                command["request"] = dict(key=request_key, kind=kind, **args)
            elif route == "workflow-launch":
                command["request"] = dict(key=request_key, kind="workflow_launch", **args)
            elif route == "spawn-child":
                targets = args.pop("followUpChatIds", [])
                if args.get("workAssignments"):
                    args["workAssignments"] = await asyncio.to_thread(capture_assignments, args["workAssignments"])
                command["request"] = dict(key=request_key, mandate={
                    **args, "followUpTargets": [self.source_chat(chat)["sdkExecutionId"] for chat in targets],
                })
            else:
                command.update(args)
            result = await self.runtime(command, mutation=route in {"checkpoint", "watch", "unwatch", "follow-up", "spawn-child",
                                                                  "steer", "queue-follow-up", "delegation-action", "escalate",
                                                                  "workflow-intervention", "work-reassignment", "workflow-launch"})
            if route == "workflow-launch":
                self.start()
                receipt = result.get("receipt")
                return {"accepted": bool(receipt), "actionId": result["id"], **(
                    {"id": receipt["jobId"], "key": receipt["key"], "url": "#/workflows/runs/" + receipt["jobId"]}
                    if receipt else {}
                )}
            if route in {"spawn-child", "child-status"}:
                self.start()
                return self.present(result)
            return result
        action = SUPERVISION_TOOLS[name]
        if action in LIBRARY:
            if action == "workflow-save":
                if await self.supervising_turn(source):
                    raise ConversationError("scope", "A supervisor cannot publish new saved workflow revisions")
                args["key"] = request_key
            return await self.execute("command-" + action, args)
        if action not in {"get", "list"} and await self.supervising_turn(source):
            raise ConversationError("scope", "A supervisor can only mutate its assigned evaluation through the monitor tools")
        if action == "create":
            args["key"] = request_key
            if "projectId" not in args and source.get("projectId"):
                args["projectId"] = source["projectId"]
        elif action == "list":
            result = await self.execute("command-list", args)
            return {**result, "monitors": [row for row in result["monitors"]
                                           if source["id"] in {row["sourceChatId"], row["supervisorChatId"]}]}
        else:
            current = await self.execute("command-get", {"monitorId": args["monitorId"]})
            monitor = current["monitor"]
            if source["id"] not in {monitor["sourceChatId"], monitor["supervisorChatId"]}:
                raise ConversationError("not_found", "This monitor is outside the Suite chat context")
            if action == "get":
                return current
            args["key"] = request_key
        return await self.execute("command-" + action, args, source=source["id"])

    async def loop(self):
        while not self.closed:
            self.wake.clear()
            delay = 1
            try:
                result = await self.runtime({"name": "tick", "after": self.cursor})
                self.cursor = result["after"]
                for row in result["monitors"]:
                    self.chats.output({"type": "command-updated", "monitor": self.present(row)})
                if not result["active"] and not result["monitors"] and not self.wake.is_set():
                    next_check = result.get("nextReceiptCheck")
                    if next_check is None:
                        return
                    delay = max(.1, next_check / 1000 - time())
            except ConversationError:
                # Retain durable state and retry the same scoped tick after the owner recovers.
                pass
            try:
                await asyncio.wait_for(self.wake.wait(), timeout=delay)
            except TimeoutError:
                pass
