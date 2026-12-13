"""Route supervisor actions to the existing Suite Chat Delegation Service."""

from conversation_manager import ConversationError

from .conductor_conversation import existing_chat_delegation_route, run_chat_delegation


def delegation_route(chats, record, *, open_scope=False):
    return record.get("conductor") or existing_chat_delegation_route(
        chats, record["id"], adopt=open_scope,
    )


async def delegation_status(chats, record, route, assignment, *, result=False):
    current = delegation_route(chats, record)
    if current is None or current["scope"] != route:
        raise ConversationError("owner_changed", "Open the original Suite Chat delegation scope")
    return await run_chat_delegation(chats, record, {
        "name": "result" if result else "inspect", "assignmentId": assignment,
    })


async def delegation_action(chats, record, args, *, lookup):
    request, operation = args["request"], args["operationId"]
    kind = request["kind"]
    target = args.get("target")
    route = delegation_route(chats, record, open_scope=(kind == "delegate" and not lookup))
    if route is None and lookup and kind == "delegate":
        return None
    if route is None or target and route["scope"] != target.get("ownerRoute"):
        raise ConversationError("owner_changed", "Recover this attempt in its original Suite Chat delegation scope")

    def receipt(value):
        return dict(
            kind=kind, operationId=value["operationId"], status=value["status"],
            assignmentId=value.get("assignmentId"), attemptId=value.get("attemptId"),
            ownerConversationId=args["ownerConversationId"], ownerRoute=route["scope"],
            error=value.get("error"),
        )

    names = {"delegate": "assign", "cancel_delegation": "cancel", "reassign_delegation": "reassign"}
    name = ("cancellation" if kind == "cancel_delegation" else "operation") if lookup else names[kind]
    command = dict(name=name, operationId=operation)
    if not lookup:
        command.update({key: request[key] for key in ("objective", "title", "assignmentId", "attemptId") if key in request})
    try:
        value = await run_chat_delegation(chats, record, command)
    except ConversationError as error:
        if lookup and error.code == "not_found":
            return None
        if not lookup and error.code in {"assignment_not_settled", "assignment_not_ready", "validation"}:
            return receipt(dict(operationId=operation, status="failed", error={"code": error.code, "message": error.message}))
        raise
    if kind != "cancel_delegation" and value.get("parentConversationId") != args["ownerConversationId"]:
        raise ConversationError("conflict", "Delegation did not return the original parent conversation")
    return receipt(value)
