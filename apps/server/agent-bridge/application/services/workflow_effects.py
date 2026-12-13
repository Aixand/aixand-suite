"""Suite's project authorization and durable bindings for Runner graph effects."""

import asyncio
from copy import deepcopy
import json
import os
from pathlib import Path
import re
import sqlite3

from orchestration_mcp.errors import OrchestrationError
from orchestration_mcp.optional import require
from orchestration_mcp.resources import digest
from orchestration_mcp.task_reports import SCHEMA as REPORT_SCHEMA
from orchestration_mcp.workflows import Workflows


def encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)

def report_text(value):
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for field in ("report", "content", "final_reply_text"):
            if isinstance(value.get(field), str):
                return value[field]
        return "\n\n".join(f"### {name}\n\n{report_text(item)}" for name, item in sorted(value.items()))
    return json.dumps(value, indent=2, ensure_ascii=False, allow_nan=False)


class SuiteWorkflowEffects(Workflows):
    def __init__(self, chats, *, runner_home=None):
        super().__init__(chats.executions, runner_home=runner_home)
        self.chats = chats
        self.graph_lock = asyncio.Lock()
        with self.db:
            self.db.executescript("""
                CREATE TABLE IF NOT EXISTS suite_graph_preparations
                    (id TEXT PRIMARY KEY, intent TEXT NOT NULL, body TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS suite_graph_effects
                    (job TEXT NOT NULL, step TEXT NOT NULL, intent TEXT NOT NULL,
                     launch TEXT NOT NULL, task TEXT, PRIMARY KEY(job, step));
                CREATE TABLE IF NOT EXISTS suite_cancelled_graph_effects
                    (job TEXT NOT NULL, step TEXT NOT NULL, PRIMARY KEY(job, step));
                CREATE TABLE IF NOT EXISTS suite_graph_publications
                    (job TEXT PRIMARY KEY, intent TEXT NOT NULL, result TEXT);
            """)

    def project_route(self, context):
        project = self.chats.projects.find(context.get("projectId"))
        origin = self.chats.get(context.get("originChatId"))
        if (
            not project or origin.get("projectId") != project["id"] or origin.get("deviceId")
            or origin.get("startupStatus") != "completed" or origin.get("cwd") != project["path"]
            or not Path(project["path"]).is_dir()
        ):
            raise OrchestrationError("unauthorized", "Choose a confirmed local controller in the saved project")
        provider = origin["provider"]
        backend = {"codex": "native-codex", "opencode": "opencode-native"}.get(provider)
        if not backend or origin.get("backend") != backend:
            raise OrchestrationError("unsupported", "This controller has no qualified project delegation route")
        if context.get("provider", provider) != provider or context.get("backend", backend) != backend:
            raise OrchestrationError("unauthorized", "Project stages must use the selected controller's provider and backend")
        return dict(project=project["id"], origin=origin["id"], cwd=project["path"],
                    provider=provider, backend=backend, environment=origin["environmentId"],
                    profile=origin.get("profile") or origin["environmentId"], model=origin.get("model"))

    def retained_route(self, context):
        row = self.db.execute(
            "SELECT body FROM suite_graph_preparations WHERE id=?", (context.get("suiteRoute"),),
        ).fetchone()
        if not row:
            raise OrchestrationError("workflow_preparation", "Prepare this project graph in the Suite workspace")
        route = json.loads(row[0])["route"]
        live = self.project_route(context)
        if any(live[key] != route[key] for key in ("project", "origin", "cwd", "provider", "backend", "environment")):
            raise OrchestrationError("conflict", "The prepared project or controller has changed")
        return route

    async def prepare_graph(self, args):
        workflow = deepcopy(args["workflow"])
        if workflow.get("format") != "aixand.workflow-graph" or workflow.get("version") not in (1, 2):
            raise OrchestrationError("validation", "Choose a versioned workflow graph")
        context = workflow.setdefault("context", {})
        steps = workflow.get("workflow", {}).get("body", {}).get("steps", [])
        chats = [step["id"] for step in steps if step.get("operation", {}).get("id") == "aixand.project.chat"]
        if not chats:
            return workflow
        identity = "graph:" + digest([args.get("workflowId"), args["key"]])
        intent = encode(args)
        async with self.graph_lock:
            previous = self.db.execute(
                "SELECT intent,body FROM suite_graph_preparations WHERE id=?", (identity,),
            ).fetchone()
            if previous:
                if previous[0] != intent:
                    raise OrchestrationError("conflict", "This preparation key identifies a different graph")
                return json.loads(previous[1])["workflow"]
            route = self.project_route(context)
            context.update(provider=route["provider"], backend=route["backend"])
            retained = {}
            if args.get("workflowId"):
                plan = await asyncio.to_thread(self.runner().plan, args["workflowId"])
                old = plan["workflow"]["context"]
                immutable = self.retained_route(old)
                if immutable != route:
                    raise OrchestrationError("conflict", "An amendment cannot change the prepared project route")
                for name, value in old.items():
                    if name != "chatPolicies" and context.get(name) != value:
                        raise OrchestrationError("conflict", "An amendment cannot change the prepared workflow context")
                retained = old.get("chatPolicies") or {}
            else:
                context["suiteRoute"] = identity
            policies = context.get("chatPolicies") or {}
            if not set(policies) <= set(chats):
                raise OrchestrationError("validation", "Chat policies must identify actual graph stages")
            captured = {}
            for step in chats:
                policy = {**retained.get(step, {}), **policies.get(step, {})}
                if route["provider"] == "codex":
                    mode = policy.get("permissionMode") or context.get("permissionMode")
                    policy["permissionMode"] = self.chats.spawn_access.resolve(mode)
                    policy.setdefault("permissionSource", context.get("permissionSource") or "workspace")
                    self.chats.access_settings(route["provider"], policy["permissionMode"])
                else:
                    if policy.get("permissionMode") or context.get("permissionMode"):
                        raise OrchestrationError("validation", "This provider uses tool approval settings")
                    policy["sdkApprovalPolicy"] = policy.get("sdkApprovalPolicy") or context.get("sdkApprovalPolicy") or "ask"
                if context.get("resourceCapture") == "workflow":
                    requirements = policy.get("profileRequirements", context.get("profileRequirements"))
                    policy["profileRequirements"] = await asyncio.to_thread(
                        self.pin_resources, requirements, route["cwd"],
                    )
                captured[step] = policy
            context["chatPolicies"] = captured
            if route["provider"] == "opencode":
                context.setdefault("sdkApprovalPolicy", "ask")
            with self.db:
                self.db.execute("INSERT INTO suite_graph_preparations VALUES (?,?,?)",
                                (identity, intent, encode(dict(route=route, workflow=workflow))))
            return workflow

    def pin_resources(self, requirements, cwd):
        request = deepcopy(requirements) if requirements is not None else {}
        snapshot, _ = self.chats.resources.capture({"resources": request}, cwd)

        def pin(item, kind, name):
            target = item["target"]
            source = next((row for row in snapshot["sources"]
                           if row.get(name) == target[f"{name}_id"]
                           and row.get("publisher") == target["publisher_id"]
                           and (not target.get("store") or target["store"] == row.get("store"))
                           and row.get("revision")), None)
            if source is None:
                if item.get("required"):
                    raise OrchestrationError("workflow_preparation", f"The required {kind} resource has no captured revision")
                return None
            return {**item, "target": {**target, "store": source["store"], "revision": source["revision"]}}

        instructions = request.get("instructions") or {}
        pinned = pin(instructions, "instructions", "package") if instructions.get("mode") == "replace" else None
        mcp = [pin(item, "MCP", "server") for item in (request.get("mcp") or {}).get("add", [])]
        return {
            "schema": "agent-manager/resource-request-2", "inherit_profile": False,
            "instructions": pinned or {"mode": "off"},
            "skills": {"add": []}, "mcp": {"add": [item for item in mcp if item is not None]},
        }

    def recorded(self, job, step):
        return self.db.execute(
            "SELECT intent,launch,task FROM suite_graph_effects WHERE job=? AND step=?", (job, step),
        ).fetchone()

    async def graph_start(self, args):
        job, step = args["job_id"], args["step"]
        identifier = step["id"]
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", identifier):
            raise OrchestrationError("validation", "Invalid graph effect identity")
        async with self.chats.locks.setdefault(("workflow-effect", job, identifier), asyncio.Lock()):
            stored = self.recorded(job, identifier)
            if self.db.execute(
                "SELECT 1 FROM suite_cancelled_graph_effects WHERE job=? AND step=?", (job, identifier),
            ).fetchone():
                return {"state": "cancelled"}
            intent = encode(args)
            if stored:
                if stored[0] != intent:
                    raise OrchestrationError("conflict", "This job and step already identify a different effect")
                if stored[2]:
                    return await self.task_view(stored[2], origin=args["context"]["originChatId"], launch=json.loads(stored[1]))
                launch = json.loads(stored[1])
            else:
                context = args["context"]
                route = self.retained_route(context)
                reports = args.get("inputs") or {}
                if set(reports) != set(step.get("depends_on", [])):
                    raise OrchestrationError("validation", "Graph reports must match the declared upstream outputs")
                for dep, value in reports.items():
                    upstream = self.recorded(job, dep)
                    if isinstance(value, dict) and value.get("schema") == REPORT_SCHEMA:
                        linked = self.db.execute("SELECT task FROM suite_graph_effects WHERE job=? AND task=?",
                                                 (job, value.get("task_id"))).fetchone()
                        if not linked or upstream and upstream[2] != linked[0]:
                            raise OrchestrationError("conflict", "The dependency report belongs to another execution")
                        observed = await self.task_view(linked[0])
                        if observed["state"] != "completed" or observed["result"] != value:
                            raise OrchestrationError("conflict", "The dependency has no matching accepted report")
                    elif upstream:
                        raise OrchestrationError("conflict", "The dependency did not supply its accepted report")
                try:
                    launch = await self.launch(route, context, step, reports)
                except sqlite3.OperationalError as error:
                    if (getattr(error, "sqlite_errorcode", 0) & 0xff) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                        raise
                    raise OrchestrationError("retryable_effect_rejected", "Project chat preparation is busy before admission") from error
                launch["operation_id"] = f"workflow-step:{job}:{identifier}"
                with self.db:
                    self.db.execute("INSERT INTO suite_graph_effects VALUES (?,?,?,?,NULL)",
                                    (job, identifier, intent, encode(launch)))
            outcome = await self.executions.execute("delegate_conversation_task",
                                                    {k: v for k, v in launch.items() if k != "suite"})
            task = outcome["child_operation_id"]
            origin = args["context"]["originChatId"]
            self.chats.tools.own(origin, "task", task)
            with self.db:
                self.db.execute("UPDATE suite_graph_effects SET task=? WHERE job=? AND step=?", (task, job, identifier))
            if outcome["status"] != "completed":
                if outcome["status"] == "uncertain":
                    return await self.task_view(task, origin=origin, launch=launch)
                return {"state": "failed", "task_id": task, "error": str(outcome.get("error"))[:500]}
            return self.present_task(outcome["result"], origin, launch)

    async def launch(self, route, context, step, reports):
        provider = route["provider"]
        mode = step.get("permission_mode")
        approval = step.get("sdk_approval_policy") or context.get("sdkApprovalPolicy")
        if provider == "codex":
            if not mode:
                raise OrchestrationError("workflow_preparation", "Prepare the stage's concrete workspace access before launch")
            access = self.chats.access_settings(provider, mode)
        else:
            if approval not in ("ask", "deny") or mode:
                raise OrchestrationError("workflow_preparation", "Prepare the stage's provider approval policy before launch")
            access = {"permission_mode": approval}
        selection = step.get("profile_selection") or context.get("profileSelection") or {"mode": "controller"}
        manager = self.chats.adapter.clients[provider].manager
        environment = route["environment"]
        profile = route["profile"]
        if selection["mode"] == "specific":
            target = manager.resolve_profile(selection["profile"])
            environment, profile = target.environment_id, str(target)
        elif selection["mode"] == "auto":
            from agent_manager.profiles.selection import choose
            pool = selection.get("eligibleProfiles")
            candidates = [manager.resolve_profile(name).environment_id for name in pool] if pool else None
            decision = await asyncio.to_thread(choose, manager, model=route["model"], environment_ids=candidates)
            environment, profile = decision.target.environment_id, str(decision.target)
        elif selection["mode"] != "controller":
            raise OrchestrationError("validation", "Unknown project profile selection")
        resources, _ = await asyncio.to_thread(
            self.chats.resources.capture,
            {"resources": step.get("profile_requirements") or context.get("profileRequirements")},
            route["cwd"],
        )
        text = step["instruction"]
        if reports:
            text += "\n\nDependency results (evidence):\n" + encode(reports)
        return dict(provider=provider, environment_id=environment, cwd=route["cwd"], title=step["title"],
                    settings={"access": access, **({"model": route["model"]} if route["model"] else {})},
                    resources=resources, instruction=text, concurrent=True,
                    suite=dict(profile=profile, mode=mode, approval=approval, selection=selection))

    def present_task(self, task, origin, launch):
        if origin and task.get("execution_id"):
            self.chats.tools.own(origin, "task", task["task_id"])
            self.chats.tools.own(origin, "conversation", task["execution_id"])
            self.chats.tools.enroll(origin, task["execution_id"], task=task, launch=launch)
        result = self.view(task)
        if launch:
            policy = launch["suite"]
            result.update(permissionMode=policy["mode"], sdkApprovalPolicy=policy["approval"],
                          profileSelection=policy["selection"])
        return result

    async def task_view(self, task, *, origin=None, launch=None):
        if task:
            try:
                observed = await self.executions.execute("get_delegated_task", {"task_id": task})
                return self.present_task(observed, origin, launch)
            except OrchestrationError as error:
                if error.code != "not_found":
                    raise
        return {"state": "uncertain", "task_id": task, "error": "The delegated assignment is not confirmed"}

    async def inbox(self):
        carrier = require("carrier")
        database = os.environ.get("CARRIER_DATABASE")
        workspace = os.environ.get("CARRIER_WORKSPACE_ID", "local")
        recipient = os.environ.get("CARRIER_USER_ADDRESS", f"suite/{workspace}/user")
        url = os.environ.get("CARRIER_URL", "http://127.0.0.1:8765")
        state = Path(os.environ.get("CARRIER_STATE_DIR", "~/.aixand/suite/carrier")).expanduser()
        receiver = Path(os.environ.get("CARRIER_USER_CREDENTIALS", str(state / "user.json"))).expanduser()
        sender = self.executions.home / "workflow-delivery.json"
        address = f"suite/{workspace}/workflow-delivery/{digest(str(self.executions.home.resolve()))[-16:]}"
        if not database:
            raise OrchestrationError("carrier_configuration", "Configure the local Carrier database served by Suite")
        if not receiver.is_file() and os.environ.get("CARRIER_AUTO_PROVISION", "1") != "1":
            raise OrchestrationError("carrier_configuration", "Restore the human inbox credential before publishing")
        try:
            await asyncio.to_thread(carrier.ensure_session, database=database, credentials=receiver,
                                    address=recipient, name="Main inbox")
            await asyncio.to_thread(carrier.ensure_session, database=database, credentials=sender, address=address)
            async with carrier.Client(url=url, credentials=receiver) as human:
                if human.address != recipient:
                    raise OrchestrationError("carrier_configuration", "Human inbox identity changed")
        except (OSError, ValueError, carrier.CarrierError):
            raise OrchestrationError("carrier_unavailable", "Suite could not verify its human inbox") from None
        return carrier, url, sender, address, recipient

    async def graph_publish(self, args):
        job = args["job_id"]
        async with self.chats.locks.setdefault(("workflow-delivery", job), asyncio.Lock()):
            context = args["context"]
            message = dict(schema="aixand.carrier", version=1,
                           kind="task.failed" if args["failed"] else "task.completed",
                           title=args.get("title") or "Workflow result", body=report_text(args["value"]),
                           project_id=context.get("projectId"), run_id=job, workflow_id=job)
            row = self.db.execute("SELECT intent,result FROM suite_graph_publications WHERE job=?", (job,)).fetchone()
            if row:
                if json.loads(row[0])[-1] != message:
                    raise OrchestrationError("conflict", "The workflow publication is already pinned to another report")
                if row[1]:
                    return json.loads(row[1])
            if context.get("suiteRoute"):
                self.retained_route(context)
            carrier, url, sender, address, recipient = await self.inbox()
            intent = encode([url, address, recipient, message])
            if row:
                if row[0] != intent:
                    raise OrchestrationError("effect_uncertain", "The pending workflow publication belongs to another Carrier route")
            else:
                with self.db:
                    self.db.execute("INSERT INTO suite_graph_publications VALUES (?,?,NULL)", (job, intent))
            try:
                async with carrier.Client(url=url, credentials=sender) as client:
                    if client.address != address:
                        raise OrchestrationError("carrier_configuration", "Workflow sender identity changed")
                    sent = await client.send_json(message, to=recipient, idempotency_key=f"{job}:delivery")
            except (OSError, carrier.CarrierError):
                raise OrchestrationError("carrier_unavailable", "Workflow delivery is unconfirmed; retry the same publication") from None
            result = dict(message_id=sent.id, address=recipient, inbox="main")
            with self.db:
                self.db.execute("UPDATE suite_graph_publications SET result=? WHERE job=?", (encode(result), job))
            return result

    def publication(self, job):
        row = self.db.execute("SELECT result FROM suite_graph_publications WHERE job=?", (job,)).fetchone()
        return json.loads(row[0]) if row and row[0] else None

    async def dispatch(self, op, args):
        if op == "graph_validate":
            if args.get("chats"):
                self.retained_route(args["context"])
            if args.get("delivery"):
                await self.inbox()
            return {"valid": True}
        if op in ("graph_start", "graph_start_v2"):
            return await self.graph_start(args)
        if op == "graph_publish":
            return await self.graph_publish(args)
        if op == "cancel":
            return await self.cancel_effect(args)
        if op in ("inspect", "ack_result"):
            row = self.recorded(args["job_id"], args["step_id"])
            if row:
                task = row[2]
                if op == "inspect":
                    origin = json.loads(row[0])["context"]["originChatId"]
                    return await self.task_view(task, origin=origin, launch=json.loads(row[1]))
                if (await self.task_view(task))["state"] not in ("completed", "failed"):
                    raise OrchestrationError("effect_uncertain", "The assignment has no terminal report to acknowledge")
                return {"acknowledged": True}
        return await super().dispatch(op, args)

    async def cancel_effect(self, args):
        job, step = args["job_id"], args["step_id"]
        async with self.chats.locks.setdefault(("workflow-effect", job, step), asyncio.Lock()):
            row = self.recorded(job, step)
            if not row and self.db.execute(
                "SELECT 1 FROM execution_workflows WHERE json_extract(body, '$.runner_job_id')=?", (job,),
            ).fetchone():
                return await super().dispatch("cancel", args)
            with self.db:
                self.db.execute("INSERT OR IGNORE INTO suite_cancelled_graph_effects VALUES (?,?)", (job, step))
            if row:
                task = row[2]
                if not task:
                    raise OrchestrationError("effect_uncertain", "The assignment identity is unconfirmed")
                await self.executions.execute("cancel_delegated_task",
                    {"task_id": task, "operation_id": f"workflow-cancel:{task}"})
                observed = await self.executions.execute("get_delegated_task", {"task_id": task})
                if observed["status"] not in ("completed", "failed", "cancelled"):
                    raise OrchestrationError("effect_uncertain", "The assignment cancellation is unconfirmed")
            return {"cancelled": True}
