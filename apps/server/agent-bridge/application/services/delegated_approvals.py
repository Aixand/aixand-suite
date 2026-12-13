"""Show pending worker approvals in the Suite Chat that owns the assignment."""

import json

from conversation_manager import ConversationError
from orchestration_mcp.errors import OrchestrationError

from application.behavior import is_permission_request
from application.services.conductor_conversation import existing_chat_delegation_route, run_chat_delegation


def active_assignment(task, child_id):
    return (
        task
        and task.get("mode") == "conversation"
        and task.get("execution_id") == child_id
        and task.get("turn_id")
        and task["status"] not in ("completed", "cancelled", "failed")
    )


async def enroll_conductor_children(chats, parent):
    if parent["provider"] != "codex" or not (
        parent.get("conductor") or existing_chat_delegation_route(chats, parent["id"], adopt=False)
    ):
        return

    after = 0
    while after is not None:
        page = await run_chat_delegation(chats, parent, {"name": "approval-children", "after": after})
        children = page["children"]
        tasks = chats.executions.recorded_delegated_tasks([child["assignmentId"] for child in children])
        for child in children:
            child_id = child["childConversationId"]
            task = tasks.get(child["assignmentId"])
            if (active_assignment(task, child_id) and task.get("attempt_id") == child["attemptId"]
                    and task["turn_id"] == child["turnId"]):
                chats.tools.enroll(parent["id"], child_id, task=task, conductor=True)
        after = page["nextAfter"]


async def delegated_approvals(chats, args):
    parent = chats.get(args["chatId"])
    if parent.get("deviceId") or parent.get("startupStatus") != "completed":
        return {"approvals": []}
    await enroll_conductor_children(chats, parent)

    rows = chats.db.execute(
        """SELECT record FROM suite_sdk_chats
           WHERE json_extract(record, '$.originChatId')=?
             AND json_extract(record, '$.parentChatId')=?
             AND id NOT IN (SELECT id FROM deleted_chats)""",
        (parent["id"], parent["id"]),
    )
    children = {}
    for (body,) in rows:
        child = json.loads(body)
        if child.get("deviceId") or child.get("startupStatus") != "completed":
            continue
        try:
            binding = chats.executions.binding(child["sdkExecutionId"], "conversation")
        except OrchestrationError as error:
            if error.code not in ("not_found", "uncertain"):
                raise
            continue
        if binding.get("task_id"):
            children[child["id"]] = (child, binding["task_id"])

    approvals = []
    task_ids = list(dict.fromkeys(task_id for _, task_id in children.values()))
    tasks = {}
    for start in range(0, len(task_ids), 100):
        tasks.update(chats.executions.recorded_delegated_tasks(task_ids[start:start + 100]))
    for child, task_id in children.values():
        task = tasks.get(task_id)
        if not active_assignment(task, child["sdkExecutionId"]):
            continue
        try:
            state = await chats.call("inspect_conversation", chats.cid(child))
        except (ConversationError, OrchestrationError) as error:
            if error.code not in ("not_found", "closed", "connection_lost", "runtime_stopped"):
                raise
            continue
        active_turn = (state.get("active_turn") or {}).get("turn_id")
        if state.get("closed") or active_turn != task["turn_id"]:
            continue
        for request in state.get("requests", []):
            if request.get("turn_id") == active_turn and is_permission_request(request):
                approvals.append({
                    "childChatId": child["id"],
                    "title": child["title"],
                    "request": chats.request_view(child["id"], request),
                })
    return {"approvals": approvals}
