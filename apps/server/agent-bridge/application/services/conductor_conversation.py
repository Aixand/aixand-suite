"""Conductor dispatch for Suite project and retained Chat operations."""

import asyncio
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from hashlib import sha256
import json
import os
from pathlib import Path
from secrets import compare_digest, token_hex
import socket
from uuid import UUID, uuid4

from conversation_manager import ConversationError
from orchestration_mcp.errors import OrchestrationError


COMMANDS = {"targets", "start", "send", "operation", "inspect", "events", "result", "queue", "delivery",
            "attach", "capabilities", "resume", "fork", "close", "interrupt", "steer", "answer"}
MUTATIONS = {"start", "send", "queue", "resume", "fork", "close", "interrupt", "steer", "answer"}
REMOTE_RPC = {"create", "state", "chat_state", "events", "turn_result", "capabilities",
              "operation", "send", "cancel", "respond"}
REMOTE_MUTATIONS = {"create", "send", "cancel", "respond"}
SDK_MUTATIONS = {
    "send_conversation_message", "steer_conversation", "cancel_conversation_turn",
    "answer_conversation_request", "queue_conversation_message", "change_conversation_queue",
    "set_conversation_setting", "run_conversation_command", "close_conversation",
    "stop_conversation_background_process",
}
DELEGATION_COMMANDS = {"assign", "adopt", "operation", "inspect", "result", "cancel", "cancellation",
                       "reassign", "lineage", "notify-parent", "parent-notification"}
DELEGATION_TOOLS = {
    "delegate_conversation_task", "inspect_execution_operation", "get_delegated_task",
    "inspect_delegated_task_binding",
    "cancel_delegated_task", "get_conversation_result", "queue_conversation_followup", "inspect_conversation_delivery",
}
MAX_REPLY = 1024 * 1024


def remote_target(project_id):
    try:
        targets = json.loads(os.environ.get("SUITE_CONDUCTOR_REMOTE_TARGETS", "{}"))
        target = targets[project_id]
        if (
            isinstance(target, dict)
            and set(target) == {"deviceId", "deviceInstanceId", "profile", "environmentId", "cwd"}
            and all(isinstance(value, str) and value for value in target.values())
        ):
            return target
    except (ValueError, KeyError, TypeError):
        pass
    raise ConversationError("unavailable", "Configure a paired Conductor target for this Suite project")


def launch_resources(payload, environment):
    selection = payload.get("resources")
    if selection is None:
        return
    selection = dict(selection)
    roots = []
    for field, setting in (("instructions", "PROMPT_MANAGER_HOME"), ("mcp", "MCP_MANAGER_HOME")):
        requested = selection.get(field)
        if not requested:
            continue
        home = environment.get(setting)
        if not home or not Path(home).is_absolute() or not Path(home).is_dir():
            raise ConversationError("configuration", f"Configure {setting} on Suite Server to select this resource")
        store = str(Path(home).resolve())
        roots.append(store)
        if field == "instructions":
            selection[field] = {**requested, "store": store}
        else:
            selection[field] = [{**server, "store": store} for server in requested]
    payload["resources"] = selection
    environment["CONDUCTOR_RESOURCE_ROOTS"] = os.pathsep.join(roots)


async def serve_receipt(connection, dispatch, *, multiple=False):
    if isinstance(connection, tuple):
        reader, writer = connection
    else:
        reader, writer = await asyncio.open_connection(sock=connection, limit=MAX_REPLY)
    try:
        while line := await reader.readline():
            try:
                response = {"result": await dispatch(json.loads(line))}
            except (ConversationError, OrchestrationError) as error:
                response = {"error": {"code": error.code, "message": error.message, "uncertain": error.uncertain}}
            writer.write(json.dumps(response).encode("utf-8") + b"\n")
            await writer.drain()
            if not multiple:
                break
    finally:
        writer.close()
        await writer.wait_closed()


@asynccontextmanager
async def loopback_relay(dispatch, *, multiple):
    """Give one child a short-lived capability to its parent's scoped owner."""
    token = token_hex(32)
    expected = token.encode("ascii") + b"\n"
    connections = set()
    accepted = False

    async def authenticate(reader, writer):
        nonlocal accepted
        try:
            async with asyncio.timeout(5):
                supplied = await reader.readexactly(len(expected))
            if accepted or not compare_digest(supplied, expected):
                return
            accepted = True
            server.close()
            await serve_receipt((reader, writer), dispatch, multiple=multiple)
        except (TimeoutError, OSError, ValueError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()
            with suppress(OSError):
                await writer.wait_closed()

    def finished(task):
        connections.discard(task)
        if not task.cancelled():
            task.exception()

    def connected(reader, writer):
        if len(connections) >= 8:
            writer.close()
            return
        task = asyncio.create_task(authenticate(reader, writer))
        connections.add(task)
        task.add_done_callback(finished)

    server = await asyncio.start_server(connected, "127.0.0.1", 0, limit=MAX_REPLY)
    try:
        yield f"loopback:{server.sockets[0].getsockname()[1]}:{token}"
    finally:
        server.close()
        tasks = tuple(connections)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await server.wait_closed()


async def remote_request(remote, target, request):
    method = request["method"]
    if method not in REMOTE_RPC or not isinstance(request["args"], dict):
        raise ConversationError("unsupported", "This paired action is unavailable")
    session = str(UUID(request["session"]))
    args = request["args"]
    if method == "create":
        args = {"cwd": target["cwd"], "profile": target["profile"],
                "expectedEnvironmentId": target["environmentId"], "permissionMode": "read-only"}
    return await remote.rpc(target, session, method, args, mutation=method in REMOTE_MUTATIONS)


async def execute(projects, args, remote=None):
    if not os.environ.get("SUITE_CONDUCTOR_CLI"):
        raise ConversationError("unsupported", "The Suite Conductor route is disabled")
    project = projects.find(args["projectId"])
    if project is None:
        raise ConversationError("not_found", "Choose a registered Suite project")
    command = args["command"]
    action = command["name"]
    if action not in COMMANDS:
        raise ConversationError("unsupported", "This Conductor action is unavailable in Suite")
    payload = {key: value for key, value in command.items() if key != "name"}
    if action == "start":
        payload["cwd"] = "."

    environment = {**os.environ, "CONDUCTOR_AUTHORITY": "suite:" + project["id"],
                   "CONDUCTOR_WORKSPACE": project["path"]}
    environment.pop("CONDUCTOR_CONNECT_FD", None)
    environment.pop("CONDUCTOR_CONNECT_ROUTE", None)
    environment.pop("CONDUCTOR_RESOURCE_ROOTS", None)
    relay = None
    if args.get("remote"):
        if "resources" in payload:
            raise ConversationError("unsupported", "The paired Conductor route cannot deliver launch resources")
        if remote is None:
            raise ConversationError("unavailable", "Connect is required on the Suite Server")
        target = remote_target(project["id"])
        environment["CONDUCTOR_CONNECT_ROUTE"] = json.dumps(target)
        relay = lambda request: remote_request(remote, target, request)
    elif action == "start":
        launch_resources(payload, environment)
    return await run_cli(action, payload, environment, action in MUTATIONS, relay, "CONDUCTOR_CONNECT_FD")


def embedded_owner(executions):
    return sha256(os.fsencode(executions.home.resolve())).hexdigest()


def chat_route(executions, chat_database):
    if os.environ.get("SUITE_CONDUCTOR_CHAT_ROUTE") != "1":
        return None
    return new_chat_route(executions, chat_database)


def new_chat_route(executions, chat_database):
    state = Path(os.environ.get("CONDUCTOR_STATE_DIR") or chat_database.with_suffix(".conductor"))
    return {"scope": str(uuid4()), "state": str(state.resolve()), "owner": embedded_owner(executions)}


def existing_chat_delegation_route(chats, chat_id, *, adopt):
    query = "SELECT route FROM suite_conductor_delegation_routes WHERE chat_id=?"
    row = chats.db.execute(query, (chat_id,)).fetchone()
    if row is None and adopt:
        route = new_chat_route(chats.executions, chats.state.path)
        with chats.db:
            chats.db.execute("INSERT OR IGNORE INTO suite_conductor_delegation_routes VALUES (?,?)",
                             (chat_id, json.dumps(route)))
        row = chats.db.execute(query, (chat_id,)).fetchone()
    return json.loads(row[0]) if row else None


async def chat_operation(executions, route, tool, operation_id, arguments=None, *, execute=None, **options):
    if embedded_owner(executions) != route["owner"]:
        raise ConversationError("owner_changed", "Recover this chat on its original Suite execution owner")
    payload = {"operationId": operation_id}
    if arguments is not None:
        intent = json.dumps([tool, arguments, options], sort_keys=True, allow_nan=False)
        payload["intent"] = sha256(intent.encode()).hexdigest()

    retained = None
    execute = execute or executions.execute

    async def owner(request):
        nonlocal retained
        if request.get("operationId") != operation_id:
            raise ConversationError("conflict", "The owner operation does not match the Suite request")
        if request.get("method") == "lookup":
            evidence = await execute("inspect_execution_operation", {"operation_id": operation_id})
            operation = evidence["operation"]
            sdk_receipt = evidence.get("sdk_evidence")
            if (operation["status"] == "uncertain" and tool in SDK_MUTATIONS
                    and isinstance(sdk_receipt, dict)
                    and sdk_receipt.get("schema") == "conversation-manager/operation-1"
                    and sdk_receipt.get("operation_id") == operation["child_operation_id"]
                    and sdk_receipt.get("status") in ("accepted", "completed")):
                operation = {**operation, "status": "completed", "result": sdk_receipt, "error": None}
        elif request.get("method") == "dispatch" and arguments is not None:
            operation = await execute(tool, {**arguments, "operation_id": operation_id}, **options)
        else:
            raise ConversationError("unsupported", "This execution request is read-only")
        if operation.get("tool") != tool or operation.get("operation_id") != operation_id:
            raise ConversationError("conflict", "The recorded receipt belongs to another operation")
        retained = operation
        return {key: operation[key] for key in ("operation_id", "child_operation_id", "status", "error")
                if key in operation}

    environment = {**os.environ, "CONDUCTOR_STATE_DIR": route["state"],
                   "CONDUCTOR_SUITE_CHAT": route["scope"], "CONDUCTOR_SUITE_OWNER": route["owner"]}
    receipt = await run_cli("suite-operation", payload, environment, arguments is not None, owner, "CONDUCTOR_SUITE_FD")
    if (retained is not None and retained["operation_id"] == receipt["ownerOperationId"]
            and retained["child_operation_id"] == receipt["ownerAttemptId"]
            and retained["status"] == receipt["status"]):
        return retained
    error = receipt.get("error") or {}
    status = receipt["status"]
    if retained is None and status in ("failed", "unsupported"):
        return {"schema": "orchestration-mcp/execution-operation-1", "tool": tool,
                "operation_id": operation_id, "child_operation_id": None, "result": None,
                "status": status, "error": error}
    raise ConversationError(
        error.get("code", "uncertain"),
        error.get("message", "The Suite owner receipt is unavailable. Inspect the original operation."),
        uncertain=status in ("pending", "uncertain", "completed"), operation_id=operation_id,
    )


async def chat_activity(chats, args):
    configured = os.environ.get("SUITE_CONDUCTOR_OPERATIONS_CLI")
    if not configured:
        raise ConversationError("unsupported", "Configure the Suite Conductor operation activity CLI")
    record = chats.get(args["chatId"])
    if record.get("deviceId"):
        raise ConversationError("unsupported", "This activity route uses the recorded local Suite owner")
    executions = chats.executions
    current_owner = embedded_owner(executions)
    route = record.get("conductor")
    if route and route["owner"] != current_owner:
        raise ConversationError("owner_changed", "Inspect this chat on its original Suite execution owner")

    conversation = record.get("sdkExecutionId")
    startup = record["startupOperation"]
    config = {
        "chat": record["id"], "owner": current_owner, "ownerHome": str(executions.home.resolve()),
        "startup": startup, "projectionHome": str(chats.state.path.with_suffix(".activity").resolve()),
        "controls": os.environ.get("SUITE_CONDUCTOR_OPERATION_CONTROLS") == "1",
    }
    if conversation:
        config["conversation"] = conversation
    if route:
        config["journal"] = {"scope": route["scope"], "directory": route["state"]}

    async def owner(request):
        method, query = request["name"], request["args"]
        key = query["key"]
        row = executions.db.execute("SELECT body FROM execution_operations WHERE id=?", (key,)).fetchone()
        if row is None:
            raise ConversationError("not_found", "No owner receipt for this Suite Chat")
        operation = json.loads(row[0])
        authorized = operation["tool"] == "start_conversation" if key == startup else (
            conversation and operation["target_id"] == conversation and "conversation" in operation["tool"]
        )
        if not authorized:
            raise ConversationError("not_found", "No owner receipt for this Suite Chat")
        async with asyncio.timeout(2):
            if method == "events":
                if not conversation:
                    raise ConversationError("not_found", "The Suite conversation is unconfirmed")
                return await executions.execute("read_conversation_history", {
                    "conversation_id": conversation, "cursor": query["after"],
                    "limit": query["limit"], "include_transcript": False,
                })
            evidence = await executions.execute("inspect_execution_operation", {"operation_id": key})
            if method == "lookup":
                return evidence
            value = evidence["operation"]
            result = value.get("result") or {}
            if value["status"] == "uncertain":
                sdk = evidence.get("sdk_evidence")
                terminal = (sdk.get("result") or {}) if isinstance(sdk, dict) else {}
                terminal_send = (
                    value["tool"] == "send_conversation_message" and terminal.get("turn_id")
                    and terminal.get("turn_result_ref") and terminal.get("status") in ("cancelled", "failed")
                )
                if (isinstance(sdk, dict) and sdk.get("operation_id") == value["child_operation_id"]
                        and (sdk.get("status") in ("accepted", "completed") or terminal_send)):
                    result = sdk
            if result.get("schema") == "conversation-manager/operation-1":
                result = result.get("result") or {}
            turn = result.get("turn_id")
            if value["tool"] == "queue_conversation_message":
                queue = value["child_operation_id"]
                if any(item.get("queue_id") == queue for item in result.get("items", [])):
                    if method == "delivery" and query["queueId"] != queue:
                        raise ConversationError("not_found", "No matching chat delivery")
                    delivery = await executions.execute("inspect_conversation_delivery", {
                        "conversation_id": conversation, "queue_id": queue,
                    })
                    turn = ((delivery.get("receipt") or {}).get("result") or {}).get("turn_id")
                    if method == "delivery":
                        return {"turn_id": turn}
            if method == "turn-result" and turn and query["turnId"] == turn and conversation:
                return await executions.execute("get_conversation_result", {
                    "conversation_id": conversation, "turn_id": turn,
                })
            if method == "cancel-turn":
                if not config["controls"] or value["tool"] not in ("send_conversation_message", "queue_conversation_message"):
                    raise ConversationError("unsupported", "Cancellation is disabled for this Suite Chat operation")
                if not turn or query["turnId"] != turn or not conversation:
                    raise ConversationError("conflict", "The cancellation turn does not match the recorded turn")
                return await executions.execute("cancel_conversation_turn", {
                    "conversation_id": conversation, "turn_id": turn, "operation_id": query["ownerKey"],
                })
        raise ConversationError("not_found", "No matching turn or delivery for this Suite Chat operation")

    async def observe(request):
        try:
            return await owner(request)
        except TimeoutError:
            raise ConversationError("owner_timeout", "The original Suite owner did not respond") from None

    return await run_cli(
        "suite-chat", {"action": args["action"], "query": args.get("query", {})},
        {**os.environ, "CONDUCTOR_SUITE_ACTIVITY": json.dumps(config)}, False, observe,
        "CONDUCTOR_SUITE_ACTIVITY_FD", configured=configured, multiple=True,
    )


async def chat_delegation(chats, args):
    record = chats.get(args["chatId"])
    command = args["command"]
    if command["name"] not in DELEGATION_COMMANDS:
        raise ConversationError("unsupported", "This Suite Chat delegation action is unavailable")
    if command["name"] == "adopt":
        if not chats.tools.owns(record["id"], "task", command["assignmentId"]):
            raise ConversationError("not_found", "The assignment was not recorded for this Suite Chat")
        try:
            original = chats.tools.call_id(record["id"], command["sourceOperationId"])
        except OrchestrationError:
            raise ConversationError("not_found", "The original launch operation was not recorded for this Suite Chat") from None
        command = {**command, "sourceOperationId": original}
    if command["name"] == "reassign" or (command["name"] == "assign" and command.get("notifyParent") is True):
        return await chats.delegation_notifications.admit(record, command)
    return await run_chat_delegation(chats, record, command)


async def run_chat_delegation(chats, record, command, *, before_dispatch=None):
    if record.get("deviceId") or record["provider"] != "codex":
        raise ConversationError("unsupported", "Conductor delegation requires a local managed Codex chat")
    parent = chats.cid(record)["conversation_id"]
    executions = chats.executions
    original_route = record.get("conductor")
    route = original_route or existing_chat_delegation_route(
        chats, record["id"], adopt=command["name"] == "adopt",
    )
    if not route:
        raise ConversationError("unsupported", "Adopt an owned assignment to open delegation for this retained chat")
    if embedded_owner(executions) != route["owner"]:
        raise ConversationError("owner_changed", "Recover this chat on its original Suite execution owner")
    startup_operation = record.get("startupOperation")
    if not startup_operation and not original_route:
        startup_operation = executions.binding(parent, "conversation").get("operation_id")
    if not startup_operation:
        raise ConversationError("assignment_not_ready", "Suite could not verify the parent conversation's original launch")
    async def owner(request):
        tool, arguments = request["name"], request["args"]
        if tool not in DELEGATION_TOOLS:
            raise ConversationError("unsupported", "This delegation owner action is unavailable")
        if tool == "inspect_delegated_task_binding" and (
            command["name"] != "adopt"
            or arguments != {
                "source_operation_id": command["sourceOperationId"],
                "task_id": command["assignmentId"], "attempt_id": command["attemptId"],
            }
        ):
            raise ConversationError("conflict", "The binding request does not match the Suite Chat adoption")
        if tool in {"queue_conversation_followup", "inspect_conversation_delivery"} and arguments.get("conversation_id") != parent:
            raise ConversationError("conflict", "The delivery does not match the retained Suite chat")
        if tool == "delegate_conversation_task":
            if (arguments.get("provider") != record["provider"]
                    or arguments.get("environment_id") != record["environmentId"]
                    or arguments.get("cwd") != str(Path(record["cwd"]).resolve())):
                raise ConversationError("conflict", "The assignment does not match the retained Suite target")
            arguments = {**arguments, "settings": {
                "access": chats.access_settings("codex", record.get("permissionMode") or "read-only"),
            }}
        return await executions.execute(tool, arguments, enabled_modes={"conversations"})

    configured = os.environ.get("SUITE_CONDUCTOR_CLI")
    if not configured:
        raise ConversationError("unsupported", "Configure the Suite Conductor CLI")
    cli = Path(configured)
    if not cli.is_absolute() or len(cli.parents) < 3:
        raise ConversationError("unavailable", "Configure an absolute path to the built Conductor CLI")
    delegation_cli = cli.parents[2] / "delegation/dist/cli.js"
    if not delegation_cli.is_file():
        raise ConversationError("unavailable", "Build the Conductor delegation CLI")
    environment = {
        **os.environ,
        "CONDUCTOR_STATE_DIR": route["state"],
        "CONDUCTOR_SUITE_CHAT": route["scope"],
        "CONDUCTOR_SUITE_OWNER": route["owner"],
        "CONDUCTOR_SUITE_STARTUP": startup_operation,
        "CONDUCTOR_SUITE_CONVERSATION": parent,
        "CONDUCTOR_SUITE_ENVIRONMENT": record["environmentId"],
        "CONDUCTOR_SUITE_EXISTING_CHAT": "0" if original_route else "1",
        "CONDUCTOR_WORKSPACE": record["cwd"],
    }
    if before_dispatch is not None:
        before_dispatch()
    return await run_cli(
        "suite-chat", command, environment,
        command["name"] in {"assign", "adopt", "reassign", "cancel", "notify-parent", "sweep-parent-notifications"},
        owner, "CONDUCTOR_SUITE_DELEGATION_FD", configured=str(delegation_cli), multiple=True,
    )


class ChatDelegationNotifications:
    """Keep Suite routes available to Conductor's notification sweep after restart."""

    def __init__(self, chats):
        self.chats = chats
        self.db = chats.db
        self.task = None
        self.locks = {}
        self.cursors = {}
        with self.db:
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS suite_delegation_notification_routes (chat_id TEXT PRIMARY KEY)"
            )

    async def admit(self, record, command):
        chat_id = record["id"]
        async with self.locks.setdefault(chat_id, asyncio.Lock()):
            return await run_chat_delegation(
                self.chats, record, command, before_dispatch=lambda: self.remember(chat_id),
            )

    def remember(self, chat_id):
        # Save the route before admitting work so a lost response still
        # leaves a way to reach Conductor's opt-in and assignment journal.
        with self.db:
            self.db.execute(
                "INSERT OR IGNORE INTO suite_delegation_notification_routes VALUES (?)", (chat_id,),
            )
        self.start()

    def start(self):
        if not self.chats.closing and (self.task is None or self.task.done()):
            self.task = asyncio.create_task(self.run())

    async def close(self):
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)

    async def run(self):
        after = ""
        page_size = 4
        while True:
            routes = self.db.execute(
                "SELECT chat_id FROM suite_delegation_notification_routes WHERE chat_id > ? ORDER BY chat_id LIMIT ?",
                (after, page_size),
            ).fetchall()
            if not routes and not after:
                return
            await asyncio.gather(*(self.sweep(chat_id) for chat_id, in routes))
            after = routes[-1][0] if len(routes) == page_size else ""
            await asyncio.sleep(0.5)

    def forget(self, chat_id):
        self.cursors.pop(chat_id, None)
        with self.db:
            self.db.execute("DELETE FROM suite_delegation_notification_routes WHERE chat_id = ?", (chat_id,))

    async def sweep(self, chat_id):
        lock = self.locks.setdefault(chat_id, asyncio.Lock())
        if lock.locked():
            return
        async with lock:
            try:
                record = self.chats.get(chat_id)
            except ConversationError as error:
                if error.code == "not_found":
                    self.forget(chat_id)
                return
            try:
                page = await run_chat_delegation(self.chats, record, {
                    "name": "sweep-parent-notifications", "after": self.cursors.get(chat_id, ""),
                })
            except ConversationError:
                # Keep the route through owner, journal, or subprocess outages.
                return
            if isinstance(page, dict) and page.get("pending") is True:
                self.cursors[chat_id] = page.get("nextAfter") or ""
            elif isinstance(page, dict) and page.get("pending") is False:
                self.forget(chat_id)


async def run_cli(action, payload, environment, mutation, dispatch, fd_name, *, configured=None, multiple=False):
    configured = configured or os.environ.get("SUITE_CONDUCTOR_CLI")
    if not configured:
        raise ConversationError("unsupported", "Configure the Suite Conductor CLI")
    cli = Path(configured)
    if not cli.is_absolute() or not cli.is_file():
        raise ConversationError("unavailable", "Configure an absolute path to the built Conductor CLI")
    environment.pop(fd_name, None)
    async with AsyncExitStack() as lifetime:
        relay = child = None
        child_options = {}
        if dispatch:
            if os.name == "nt":
                environment[fd_name] = await lifetime.enter_async_context(
                    loopback_relay(dispatch, multiple=multiple)
                )
            else:
                relay, child = socket.socketpair()
                environment[fd_name] = str(child.fileno())
                child_options["pass_fds"] = (child.fileno(),)

        try:
            process = await asyncio.create_subprocess_exec(
                os.environ.get("SUITE_CONDUCTOR_NODE", "node"),
                str(cli),
                action,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=environment,
                **child_options,
            )
        except (OSError, asyncio.CancelledError) as error:
            if relay is not None:
                relay.close()
            if isinstance(error, asyncio.CancelledError):
                raise
            raise ConversationError("unavailable", "Could not start the Conductor client") from None
        finally:
            if child is not None:
                child.close()
        relay_task = None
        if relay is not None:
            relay_task = asyncio.create_task(
                serve_receipt(relay, dispatch, multiple=True) if multiple else serve_receipt(relay, dispatch)
            )
        try:
            async with asyncio.timeout(85):
                stdout, stderr = await process.communicate(json.dumps(payload).encode("utf-8"))
        except (TimeoutError, asyncio.CancelledError) as error:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            await process.wait()
            if isinstance(error, asyncio.CancelledError):
                raise
            raise ConversationError(
                "timeout", "Conductor did not return in time. Inspect the original operation.",
                uncertain=mutation,
            ) from None
        finally:
            if relay_task is not None:
                relay_task.cancel()
                await asyncio.gather(relay_task, return_exceptions=True)
                relay.close()

    try:
        if max(len(stdout), len(stderr)) > MAX_REPLY:
            raise ValueError("Reply is too large")
        if process.returncode == 0:
            return json.loads(stdout)
        failure = json.loads(stderr)
        if isinstance(failure.get("code"), str) and isinstance(failure.get("message"), str):
            raise ConversationError(failure["code"], failure["message"])
    except (AttributeError, ValueError, UnicodeError):
        pass
    raise ConversationError(
        "unavailable", "Conductor did not return a valid response. Inspect the original operation.",
        uncertain=mutation,
    )
