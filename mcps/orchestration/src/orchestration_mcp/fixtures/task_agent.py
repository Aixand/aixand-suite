"""A fixture agent invokes its scoped report tool; final text is never its result authority."""

import json
import asyncio

from conversation_manager.fixture_sdk import Driver as BaseDriver
from ..task_reports import ReportBackend
from ..broker import RemoteBackend
from ..errors import OrchestrationError


class Driver(BaseDriver):
    async def supervisor_tool(self, backend, name, arguments, key):
        async with asyncio.timeout(10):
            while True:
                try:
                    return await backend.execute(name, arguments, key)
                except OrchestrationError as error:
                    if error.code != "evaluation_revoked":
                        raise
                    await asyncio.sleep(.05)

    async def prompt(self, text, command=None):
        if text == "limit":
            return await super().prompt(text, command)
        descriptors = (self.settings.get("mcp") or {}).get("servers", [])
        if text.startswith("Fixture: use controller scope\n"):
            server = next(value for value in descriptors if value["server_name"] == "agent_manager_suite_tools")
            backend = RemoteBackend(server["args"][server["args"].index("--connection") + 1])
            await backend.execute("register_project", {
                "path": text.split("\n", 1)[1], "name": "Controller workspace", "operation_id": "controller-register",
            }, "controller-register")
            text = "Controller registration accepted."
        if text.startswith("Evaluate the saved mandate during this turn."):
            evaluation = json.loads(text.split("\n", 1)[1])
            instruction = evaluation["instruction"]
            if instruction.startswith(("Fixture: checkpoint supervision", "Fixture: assign child audit",
                                       "Fixture: finish child audit", "Fixture: escalate to human",
                                       "Fixture: reassign work", "Fixture: run saved workflow", "Fixture: replace delegated task",
                                       "Fixture: queue follow-up", "Fixture: cancel delegated task", "Fixture: check supervisor scope")):
                server = next(value for value in descriptors if value["server_name"] == "agent_manager_suite_tools")
                backend = RemoteBackend(server["args"][server["args"].index("--connection") + 1])
                actor = {"monitorId": evaluation["monitorId"], "authority": evaluation["authority"]}
                key = evaluation["evaluationId"]
                progress, memory, state, evidence = "Fixture checkpoint accepted.", "Durable fixture memory.", "waiting", []
                if instruction.startswith("Fixture: assign child audit") and not evaluation["memory"]:
                    child = await self.supervisor_tool(backend, "spawn_child_monitor", {
                        **actor, "title": "Child audit", "instruction": "Fixture: finish child audit.",
                        "watches": [{"kind": "receipt", "targetId": "nested-report"}],
                    }, key + ":child")
                    progress, memory = "The child audit was assigned.", child["id"]
                elif instruction.startswith(("Fixture: assign child audit", "Fixture: finish child audit")):
                    evidence = [item["id"] for item in evaluation["observations"] if item["outcome"] == "completed"]
                    progress = "The audit evidence was accepted."
                    state = "completed"
                elif instruction.startswith("Fixture: escalate to human"):
                    await self.supervisor_tool(backend, "escalate_monitor", {
                        **actor, "recipient": "human", "reason": "Please approve the audit.",
                    }, key + ":escalate")
                    progress, state = "Operator approval requested.", "needs_input"
                elif instruction.startswith("Fixture: reassign work"):
                    target = evaluation["workAssignments"][0]
                    action = await self.supervisor_tool(backend, "reassign_monitored_work", {
                        **actor, "workspaceId": target["workspaceId"], "workItemId": target["workItemId"],
                        "assignmentId": target["assignmentId"], "expectedVersion": 1,
                        "newActorId": target["replacementActorIds"][0], "reason": "Hand off the unfinished review.",
                    }, key + ":reassign")
                    if action["receipt"]["status"] != "completed":
                        raise RuntimeError("The fixture reassignment was rejected")
                    progress, state = "The original assignment was handed off.", "needs_input"
                elif instruction.startswith("Fixture: run saved workflow"):
                    if not evaluation["memory"]:
                        target = evaluation["workflowGrants"][0]
                        run = await self.supervisor_tool(backend, "run_command_workflow", {
                            **actor, "workflowId": target["workflowId"], "revision": target["revision"],
                            **({"inputs": {"note": "Named graph input"}} if target["title"] == "Changed" else {}),
                        }, key + ":workflow")
                        if not run["accepted"]:
                            raise RuntimeError("The saved workflow was not accepted")
                        progress, memory = "The saved workflow started.", run["id"]
                    else:
                        evidence = [item["id"] for item in evaluation["observations"] if item["outcome"] == "completed"]
                        progress = "The saved workflow result was observed."
                        state = "completed"
                elif instruction.startswith("Fixture: replace delegated task"):
                    previous = json.loads(evaluation["memory"]) if evaluation["memory"] else None
                    if not previous:
                        first = await self.supervisor_tool(backend, "delegate_monitor_task", {
                            **actor, "title": "Original review", "objective": "Record the original review.",
                        }, key + ":delegate")
                        accepted = first["receipt"]
                        progress, memory = "The original review was assigned.", json.dumps({
                            "assignmentId": accepted["assignmentId"], "attemptId": accepted["attemptId"]
                        })
                    elif previous.get("replacement"):
                        evidence = [item["id"] for item in evaluation["observations"] if item["outcome"] == "completed"]
                        progress, state = "The replacement report was observed.", "completed"
                    else:
                        replacement = await self.supervisor_tool(backend, "reassign_monitor_task", {
                            **actor, **previous, "title": "Replacement review", "objective": "Record a replacement review.",
                        }, key + ":replacement")
                        if replacement["receipt"]["status"] != "completed":
                            raise RuntimeError("The replacement was not accepted")
                        progress, memory = "The replacement review was assigned.", json.dumps({"replacement": True})
                elif instruction.startswith("Fixture: queue follow-up"):
                    if not evaluation["memory"]:
                        target = json.loads(instruction.split("\n", 1)[1])
                        action = await self.supervisor_tool(backend, "queue_monitor_follow_up", {
                            **actor, **target, "mode": "after_turn", "text": "Queued review requested.",
                        }, key + ":queue")
                        if action["receipt"]["status"] not in ("accepted", "uncertain"):
                            raise RuntimeError("The follow-up was not queued")
                        progress, memory = "The follow-up was requested.", action["receipt"].get("queueId") or action["id"]
                    else:
                        evidence = [item["id"] for item in evaluation["observations"] if item["outcome"] == "completed"]
                        progress, state = "The queued follow-up finished.", "completed"
                elif instruction.startswith("Fixture: cancel delegated task"):
                    if not evaluation["memory"]:
                        first = await self.supervisor_tool(backend, "delegate_monitor_task", {
                            **actor, "title": "Pending review", "objective": "hold",
                        }, key + ":delegate")
                        attempt = first["receipt"]
                        cancellation = await self.supervisor_tool(backend, "cancel_monitor_task", {
                            **actor, "assignmentId": attempt["assignmentId"], "attemptId": attempt["attemptId"],
                        }, key + ":cancel")
                        if cancellation["receipt"]["status"] not in ("accepted", "completed"):
                            raise RuntimeError("Delegation did not accept cancellation")
                        progress, memory = "Cancellation requested.", attempt["assignmentId"]
                    else:
                        if not any(item["outcome"] == "cancelled" for item in evaluation["observations"]):
                            raise RuntimeError("The delegated attempt did not settle as cancelled")
                        progress, state = "The delegated attempt was cancelled.", "needs_input"
                elif instruction.startswith("Fixture: check supervisor scope"):
                    for tool, args, code in (
                        ("register_project", {"path": instruction.split("\n", 1)[1], "name": "Out of scope",
                                              "operation_id": "supervisor-register"}, "unauthorized"),
                        ("create_monitor", {"title": "Out of scope", "instruction": "Do unrelated work."}, "scope"),
                    ):
                        try:
                            await backend.execute(tool, args, key + ":" + tool)
                        except OrchestrationError as error:
                            if error.code != code:
                                raise
                        else:
                            raise RuntimeError("An ordinary controller action escaped the monitor mandate")
                    progress, state = "Supervision scope enforced.", "needs_input"
                await self.supervisor_tool(backend, "checkpoint_monitor", {
                    **actor, "state": state, "progress": progress, "memory": memory, "evidence": evidence,
                }, key)
                text = "Fixture evaluation ended."
        descriptor = next(
            (
                value
                for value in descriptors
                if value.get("server_name") == "agent_manager_task_result"
            ),
            None,
        )
        if descriptor and "\nTask identity: " in text:
            objective = text.partition("\nTask: ")[2].rsplit("\nTask identity: ", 1)[0]
            if objective in ("hold", "permission", "question"):
                return await super().prompt(objective)
            if objective != "no-report":
                path = descriptor["args"][
                    descriptor["args"].index("--context-file") + 1
                ]
                backend = ReportBackend(path)
                await backend.execute(
                    "submit_task_result",
                    {
                        "outcome": "failed" if objective == "fail-report" else "completed",
                        "report": "Carrier fixture report: " + objective[:200],
                        "operation_id": "fixture-report",
                    },
                    "fixture",
                )
            text = (
                json.dumps({"outcome": "completed", "report": "A final-text claim is not a Carrier result"})
                if objective == "no-report"
                else "The task finished. Its result belongs in Carrier, not this final response."
            )
        return await super().prompt(text, command)


class Services:
    def sdk_driver(
        self, protocol, settings, identity, directory, restore, callbacks, env
    ):
        driver = Driver(settings, identity, directory, restore, callbacks, env)
        driver.protocol = protocol
        return driver


def factory(options):
    return Services()
