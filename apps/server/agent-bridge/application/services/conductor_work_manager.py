"""The configured Suite caller and its exact Work Manager owner route."""

from hashlib import sha256
import json
import os
from pathlib import Path
from uuid import UUID

from conversation_manager import ConversationError


def configured_owner():
    try:
        database = Path(os.environ["SUITE_WORK_MANAGER_DATABASE"]).expanduser()
        if not database.is_absolute() or not database.is_file():
            raise ValueError("Local Work Manager database is unavailable")
        database = database.resolve()
        workspace = UUID(os.environ["SUITE_WORK_MANAGER_WORKSPACE"])
        actor = UUID(os.environ["SUITE_WORK_MANAGER_ACTOR"])
    except (KeyError, OSError, ValueError) as error:
        raise ConversationError(
            "configuration", "Configure the Suite Work Manager database, workspace and caller."
        ) from error
    route = sha256(json.dumps([str(database), str(workspace), str(actor)]).encode()).hexdigest()
    return database, workspace, actor, route


def work_manager():
    try:
        from work_manager import WorkManagerError, open_work_manager
    except ModuleNotFoundError as error:
        raise ConversationError("unavailable", "The Suite bridge needs Work Manager installed.") from error
    return open_work_manager, WorkManagerError


def require_assignment(manager, workspace, value):
    if UUID(value["workspaceId"]) != workspace:
        raise ConversationError("scope", "The assignment is outside the configured Work Manager workspace.")
    assignment = manager.get_assignment(workspace, UUID(value["assignmentId"]))
    if assignment.work_item_id != UUID(value["workItemId"]):
        raise ConversationError("scope", "The assignment belongs to a different work item.")
    return assignment


def capture_assignments(values):
    if not values:
        return []
    database, workspace, _, route = configured_owner()
    open_manager, failure = work_manager()
    try:
        with open_manager(database) as manager:
            captured = []
            for value in values:
                assignment = require_assignment(manager, workspace, value)
                if not assignment.active:
                    raise ConversationError("state", "Choose an active work assignment.")
                replacements = list(dict.fromkeys(value["replacementActorIds"]))
                for actor in replacements:
                    manager.get_actor(workspace, UUID(actor))
                captured.append({**value, "replacementActorIds": replacements, "owner": route})
            return captured
    except failure as error:
        raise ConversationError(str(error.code), str(error)) from error


def reassign(value, lookup):
    database, workspace, actor, route = configured_owner()
    if value["owner"] != route:
        raise ConversationError("owner_changed", "The reassignment's retained Work Manager route is unavailable.")
    open_manager, failure = work_manager()
    receipt = {key: value[key] for key in ("operationId", "workspaceId", "workItemId", "assignmentId", "newActorId")}
    receipt["kind"] = "work_reassignment"
    try:
        with open_manager(database) as manager:
            require_assignment(manager, workspace, value)
            method = manager.get_reassignment_receipt if lookup else manager.reassign_work_responsibility
            result = method(
                workspace, UUID(value["assignmentId"]), UUID(value["newActorId"]), value["expectedVersion"],
                {"workspace_id": workspace, "actor_id": actor}, idempotency_key=value["operationId"],
                reason=value["reason"],
            )
    except failure as error:
        if lookup:
            raise ConversationError(str(error.code), str(error)) from error
        return {**receipt, "status": "failed", "replacementAssignmentId": None,
                "error": {"code": str(error.code), "message": str(error)}}
    if result is None:
        return None
    if (result.previous_assignment.id != UUID(value["assignmentId"])
            or result.new_assignment.work_item_id != UUID(value["workItemId"])
            or result.new_assignment.actor_id != UUID(value["newActorId"])):
        raise ConversationError("owner_receipt", "Work Manager returned a different assignment.")
    return {**receipt, "status": "completed", "replacementAssignmentId": str(result.new_assignment.id)}
