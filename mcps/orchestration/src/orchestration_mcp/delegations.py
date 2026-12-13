"""Durable task effects over execution services. Runner owns dependency scheduling."""

import asyncio
from copy import deepcopy
import json
import uuid
from pathlib import Path

from .errors import OrchestrationError
from .resources import ResourceCapture, digest


class Delegations:
    def __init__(self, executions):
        self.executions = executions
        self.lock = asyncio.Lock()
        self.starting = set()
        self.monitor_task = None
        self.closing = False
        from .task_reports import CarrierReports

        self.reports = executions.report_transport or CarrierReports(executions)

    @property
    def db(self):
        db = self.executions.db
        db.execute(
            "CREATE TABLE IF NOT EXISTS delegated_tasks (id TEXT PRIMARY KEY, body TEXT NOT NULL)"
        )
        return db

    def save(self, row):
        with self.db:
            self.db.execute(
                "INSERT OR REPLACE INTO delegated_tasks VALUES (?,?)",
                (row["task_id"], json.dumps(row)),
            )
        return deepcopy(row)

    def get(self, key):
        found = self.db.execute(
            "SELECT body FROM delegated_tasks WHERE id=?", (key,)
        ).fetchone()
        if not found:
            raise OrchestrationError("not_found", "Delegated task not found")
        return json.loads(found[0])

    async def execute(self, name, args, enabled):
        if name in ("delegate_conversation_task", "delegate_terminal_task"):
            mode = "conversation" if name == "delegate_conversation_task" else "terminal"
            if mode + "s" not in enabled:
                raise OrchestrationError("unavailable", "This task execution mode is disabled")
            if mode == "conversation" and args.get("concurrent"):
                return await self.start_assignment(name, mode, args)
            async with self.lock:
                return await self.start_assignment(name, mode, args)

        async with self.lock:
            if name == "get_delegated_task":
                row = self.get(args["task_id"])
                if row["mode"] + "s" not in enabled:
                    raise OrchestrationError(
                        "unavailable", "This task execution mode is disabled"
                    )
                return row if row["task_id"] in self.starting else await self.inspect(row)
            if name == "read_delegated_task_events":
                row = self.get(args["task_id"])
                if row["mode"] + "s" not in enabled:
                    raise OrchestrationError(
                        "unavailable", "Task execution mode is disabled"
                    )
                if row["task_id"] not in self.starting:
                    await self.inspect(row)
                return self.reports.events(
                    row, args.get("after_sequence", 0), args.get("limit", 50)
                )
            if name == "list_delegated_tasks":
                rows = [
                    json.loads(item[0])
                    for item in self.db.execute(
                        "SELECT body FROM delegated_tasks ORDER BY rowid"
                    )
                ]
                return {
                    "source": "recorded-tasks",
                    "tasks": [row for row in rows if row["mode"] + "s" in enabled],
                }
            row = self.get(args["task_id"])
            mode = row["mode"]
            if mode + "s" not in enabled:
                raise OrchestrationError(
                    "unavailable", "This task execution mode is disabled"
                )
            if row["task_id"] in self.starting:
                raise OrchestrationError(
                    "uncertain", "Startup is unconfirmed; inspect rather than replacing it", uncertain=True,
                )
            exact = ("attempt_id", "execution_id", "turn_id")
            if any(field in args for field in exact) and (
                mode != "conversation"
                or not all(field in args and args[field] == row.get(field) for field in exact)
            ):
                raise OrchestrationError("conflict", "Cancellation must match the recorded assignment attempt and turn")
            if mode == "conversation":
                return await self.cancel_conversation_task(args, row)
            operation, fresh = self.executions.claim(name, args)
            if not fresh:
                return operation
            try:
                row = await self.inspect(row)
                if row["status"] not in ("completed", "failed", "cancelled"):
                    if row.get("execution_outcome") in (
                        "completed",
                        "exited",
                        "stopped",
                        "cancelled",
                        "failed",
                    ):
                        row["status"] = "cancelled"
                    elif row.get("execution_id"):
                        await self.checked(
                            "stop_terminal_execution",
                            {
                                "execution_id": row["execution_id"],
                                "operation_id": "task-cancel:" + operation["child_operation_id"],
                            },
                        )
                    else:
                        raise OrchestrationError(
                            "uncertain",
                            "Startup is unconfirmed; inspect rather than replacing it",
                            uncertain=True,
                        )
                    row["cancellation_requested"] = True
                    self.save(row)
                operation.update(status="completed", result=row)
                operation.pop("message", None)
            except Exception as error:
                self.record_failure(operation, error)
            return self.executions.finish(operation)

    async def cancel_conversation_task(self, args, row):
        operation, fresh = self.executions.claim("cancel_delegated_task", args)
        if not fresh and operation["status"] != "uncertain":
            return operation
        try:
            # Accept a pending Carrier report before establishing the cancellation gate.
            row = await self.inspect(row)
            if row["status"] not in ("completed", "failed", "cancelled"):
                if not row.get("execution_id") or not row.get("turn_id"):
                    raise OrchestrationError(
                        "uncertain", "The assigned turn is unconfirmed", uncertain=True
                    )
                if not row.get("cancellation_requested"):
                    if row.get("execution_outcome") not in (
                        "completed",
                        "cancelled",
                        "failed",
                    ):
                        capabilities = await self.executions.execute(
                            "get_conversation_capabilities",
                            {"conversation_id": row["execution_id"]},
                        )
                        if (
                            not capabilities["operations"]
                            .get("cancel", {})
                            .get("supported")
                        ):
                            raise OrchestrationError(
                                "unsupported",
                                "This conversation cannot cancel its assigned turn",
                            )
                    row.update(
                        cancellation_requested=True,
                        cancellation_operation="task-cancel:"
                        + operation["child_operation_id"],
                    )
                    self.save(row)
                if row.get("execution_outcome") in ("completed", "cancelled", "failed"):
                    row["status"] = "cancelled"
                    self.save(row)
                elif row.get("cancellation_operation"):
                    child = await self.executions.execute(
                        "cancel_conversation_turn",
                        {
                            "conversation_id": row["execution_id"],
                            "turn_id": row["turn_id"],
                            "operation_id": row["cancellation_operation"],
                        },
                    )
                    row = await self.inspect(row)
                    if child["status"] != "completed" and row["status"] != "cancelled":
                        raise OrchestrationError(
                            "uncertain",
                            "The exact assigned turn has not confirmed cancellation",
                            uncertain=True,
                        )
            operation.update(status="completed", result=row)
            operation.pop("message", None)
        except Exception as error:
            self.record_failure(operation, error)
        return self.executions.finish(operation)

    @staticmethod
    def record_failure(operation, error):
        operation.update(
            status="uncertain" if getattr(error, "uncertain", True) else "failed",
            error={"code": getattr(error, "code", "operation_failed"), "message": str(error)[:500]},
        )

    async def start_assignment(self, name, mode, args):
        operation, fresh = self.executions.claim(name, args)
        if not fresh:
            return operation
        key = operation["child_operation_id"]
        self.starting.add(key)
        try:
            result = await self.delegate(mode, args, key)
            operation.update(status="completed", result=result)
            operation.pop("message", None)
        except Exception as error:
            self.record_failure(operation, error)
        finally:
            self.starting.discard(key)
        return self.executions.finish(operation)

    async def checked(self, name, args):
        row = await self.executions.execute(name, args)
        if row["status"] != "completed":
            raise OrchestrationError(
                "execution",
                str(row.get("error") or row.get("message") or row["status"]),
                uncertain=row["status"] == "uncertain",
            )
        value = row["result"]
        if isinstance(value, dict) and value.get("status") in (
            "failed",
            "unsupported",
            "uncertain",
        ):
            raise OrchestrationError(
                "execution",
                str(value.get("error")),
                uncertain=value["status"] == "uncertain",
            )
        return value

    async def delegate(self, mode, args, key):
        peer_group = args.get("peer_group_id")
        if peer_group is not None:
            try:
                if str(uuid.UUID(peer_group)) != peer_group:
                    raise ValueError
            except ValueError:
                raise OrchestrationError("validation", "Provide a canonical peer group ID") from None
            self.db.execute(
                "CREATE INDEX IF NOT EXISTS delegated_peer_groups "
                "ON delegated_tasks(json_extract(body, '$.peer_group_id'), id)"
            )
        cwd = Path(args["cwd"]).expanduser()
        if not cwd.is_absolute() or not cwd.is_dir():
            raise OrchestrationError(
                "validation", "Task workspace must be an existing absolute directory"
            )
        if mode == "terminal" and args.get("args", []).count("{task_prompt}") != 1:
            raise OrchestrationError(
                "validation",
                "Terminal task args must include exactly one literal {task_prompt} argument; no implicit terminal typing",
            )
        captured = (
            ResourceCapture().capture(args.get("resources"), cwd=args["cwd"])
            if mode == "conversation"
            else None
        )
        row = {
            "schema": "orchestration-mcp/delegated-task-2",
            "attempt_id": str(uuid.uuid4()),
            **({"peer_group_id": peer_group} if peer_group is not None else {}),
            "report_transport": "carrier",
            "task_id": key,
            "mode": mode,
            "provider": args["provider"],
            "cwd": str(cwd.resolve()),
            "status": "creating",
            "instruction": args["instruction"],
            **({"title": args["title"]} if "title" in args else {}),
            "execution_id": None,
            "turn_id": None,
            "result": None,
            "resource_snapshot": captured,
            "start_operation": "task-start:" + key,
            "send_operation": "task-send:" + key,
        }
        self.save(row)
        try:
            row["report_channel"] = await self.reports.prepare(row)
            self.save(row)
        except Exception as error:
            row.update(
                status="failed",
                error="Carrier task channel could not be prepared; no execution was launched",
            )
            self.save(row)
            raise OrchestrationError("carrier_unavailable", row["error"]) from error
        prompt = (
            "You have an assigned task. Submit its completed/failed outcome and report using "
            "the submit_task_result tool in agent_manager_task_result. Do not put a JSON report "
            "in your final response or write a report file: those do not complete this task. "
            "A successful tool reply means Carrier stored the result; the host accepts it separately. "
            "Do not claim verified correctness beyond your evidence.\nTask: "
            + args["instruction"]
            + "\nTask identity: "
            + key
            + "\nAttempt identity: "
            + row["attempt_id"]
        )
        if mode == "terminal":
            from .task_reports import reporter_command

            prompt += (
                "\nIf your invocation has no MCP delivery, run this exact helper argv, appending --arguments and JSON result arguments (outcome, report, operation_id).\nTASK_REPORT_ARGV_JSON:"
                + json.dumps(reporter_command(row, self.reports))
            )
        elif peer_group is not None:
            prompt += (
                "\nThis group has a Carrier peer inbox. Use list_task_peers to discover confirmed "
                "peers and the task peer message tools to send, read, reply, and acknowledge messages."
            )
        if mode == "conversation" and len(prompt) > 32000:
            row.update(
                status="failed", error="Task prompt exceeds conversation message bounds"
            )
            self.save(row)
            raise OrchestrationError("validation", row["error"])
        try:
            if mode == "conversation":
                settings = deepcopy(args.get("settings", {}))
                if set(settings) & set(captured["settings"]):
                    raise OrchestrationError(
                        "conflict",
                        "Task settings conflict with captured resource settings",
                    )
                settings.update(captured["settings"])
                mcp = deepcopy(settings.get("mcp") or {})
                if (
                    not isinstance(mcp, dict)
                    or set(mcp) - {"servers", "selection_digest"}
                    or not isinstance(mcp.get("servers", []), list)
                    or len(mcp.get("servers", [])) > 31
                    or any(
                        not isinstance(server, dict)
                        for server in mcp.get("servers", [])
                    )
                ):
                    raise OrchestrationError(
                        "validation", "Task MCP settings require a server list"
                    )
                descriptor = self.reports.descriptor(row)
                if any(
                    server.get("server_name", server.get("name"))
                    == descriptor["server_name"]
                    for server in mcp.get("servers", [])
                ):
                    raise OrchestrationError(
                        "conflict", "The task result server name is reserved"
                    )
                mcp["servers"] = [*mcp.get("servers", []), descriptor]
                mcp["selection_digest"] = digest(mcp["servers"])
                settings["mcp"] = mcp
                started = await self.checked(
                    "start_conversation",
                    {
                        "provider": args["provider"],
                        "environment_id": args["environment_id"],
                        "cwd": row["cwd"],
                        "settings": settings,
                        "task_id": key,
                        "operation_id": row["start_operation"],
                        **({"concurrent": True} if args.get("concurrent") else {}),
                    },
                )
                row.update(execution_id=started["conversation_id"], status="created")
                self.save(row)
                sent = await self.checked(
                    "send_conversation_message",
                    {
                        "conversation_id": row["execution_id"],
                        "text": prompt,
                        "operation_id": row["send_operation"],
                    },
                )
                row["turn_id"] = sent["result"]["turn_id"]
            else:
                started = await self.checked(
                    "start_terminal_execution",
                    {
                        "provider": args["provider"],
                        "profile": args["profile"],
                        **(
                            {"environment_id": args["environment_id"]}
                            if "environment_id" in args
                            else {}
                        ),
                        "cwd": row["cwd"],
                        "args": [
                            prompt if item == "{task_prompt}" else item
                            for item in args["args"]
                        ],
                        **({"model": args["model"]} if args.get("model") else {}),
                        "task_id": key,
                        "operation_id": row["start_operation"],
                    },
                )
                row["execution_id"] = started["execution_id"]
            row["status"] = "running"
            self.start()
            return self.save(row)
        except Exception as error:
            row.update(
                status="uncertain" if getattr(error, "uncertain", True) else "failed",
                error=str(error)[:500],
            )
            self.save(row)
            raise

    async def inspect(self, row):
        if row.get("report_transport") == "carrier":
            row = await self.reports.reconcile(row)
        elif row["status"] not in ("completed", "failed", "cancelled"):
            row.update(
                status="needs_input",
                error="Legacy task has no Carrier assignment; inspect or cancel it explicitly",
            )
            return self.save(row)
        if row["status"] in ("completed", "failed", "cancelled"):
            return self.save(row)
        if (
            not row.get("execution_id")
            or row["mode"] == "conversation"
            and not row.get("turn_id")
        ):
            row.update(
                status="uncertain",
                error="Task dispatch was not confirmed; no replacement is launched",
            )
            return self.save(row)
        try:
            if row["mode"] == "conversation":
                try:
                    state = await self.executions.execute(
                        "get_conversation_result",
                        {
                            "conversation_id": row["execution_id"],
                            "turn_id": row["turn_id"],
                        },
                    )
                    row["execution_outcome"] = state["status"]
                    row["status"] = (
                        "cancelled"
                        if row.get("cancellation_requested")
                        else "awaiting_report"
                    )
                    if state["status"] in ("failed", "cancelled") and not row.get(
                        "cancellation_requested"
                    ):
                        row.update(
                            status="failed",
                            failure_source="execution",
                            error="Assigned execution failed before an accepted Carrier report",
                        )
                except Exception as error:
                    if getattr(error, "code", None) != "not_found":
                        raise
                    state = await self.executions.execute(
                        "inspect_conversation", {"conversation_id": row["execution_id"]}
                    )
                    active = state.get("active_turn")
                    row["status"] = (
                        ("waiting" if state.get("requests") else "running")
                        if active and active["turn_id"] == row["turn_id"]
                        else "awaiting_report"
                    )
            else:
                state = await self.executions.execute(
                    "inspect_terminal_execution", {"execution_id": row["execution_id"]}
                )
                row["execution_outcome"] = state["lifecycle"]
                row["status"] = (
                    (
                        "cancelled"
                        if row.get("cancellation_requested")
                        else "awaiting_report"
                    )
                    if state["lifecycle"] in ("exited", "stopped", "failed")
                    else "running"
                )
                if state["lifecycle"] == "failed" and not row.get(
                    "cancellation_requested"
                ):
                    row.update(
                        status="failed",
                        failure_source="execution",
                        error="Native execution failed before an accepted Carrier report",
                    )
        except Exception:
            row.update(
                status="uncertain",
                error="Execution observation unavailable; retained work was not replayed",
            )
        return self.save(row)

    def start(self):
        if not self.closing and (self.monitor_task is None or self.monitor_task.done()):
            self.monitor_task = asyncio.create_task(self.monitor())

    async def monitor(self):
        after = 0
        while not self.closing:
            async with self.lock:
                selected = self.db.execute(
                    "SELECT rowid,id FROM delegated_tasks WHERE rowid>? AND json_extract(body,'$.report_transport')='carrier' "
                    "AND (json_extract(body,'$.status') NOT IN ('completed','failed','cancelled') "
                    "OR json_extract(body,'$.carrier_receipt.acknowledged')=0) ORDER BY rowid LIMIT 100",
                    (after,),
                ).fetchall()
                after = selected[-1][0] if selected else 0
                for _, task_id in selected:
                    try:
                        if task_id not in self.starting:
                            # A concurrent launch can commit its turn while another task is inspected.
                            await self.inspect(self.get(task_id))
                    except Exception:
                        pass  # Intent and receipt remain durable through integration outages.
            await asyncio.sleep(0.5)

    async def close(self):
        self.closing = True
        if self.monitor_task:
            self.monitor_task.cancel()
            await asyncio.gather(self.monitor_task, return_exceptions=True)
