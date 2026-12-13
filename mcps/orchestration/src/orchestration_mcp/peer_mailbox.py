"""Group-scoped Carrier inbox tools for a delegated conversation."""

from hashlib import sha256

from .errors import OrchestrationError
from .executions import ExecutionServices
from .optional import require
from .task_reports import worker_address
from .tool_groups.common import CURSOR, S, tool, validate

SCHEMA = "orchestration-mcp/task-peer-message-1"
MAX_TEXT = 12_000
MAX_PAGE = 6
MESSAGE_ID = {"type": "integer", "minimum": 1}
FIELDS = {
    "schema",
    "group_id",
    "sender_task_id",
    "sender_attempt_id",
    "recipient_task_id",
    "recipient_attempt_id",
    "text",
}
TOOLS = {
    spec["name"]: spec
    for spec in (
        tool(
            "list_task_peers",
            "List confirmed assignment attempts in your delegation group.",
        ),
        tool(
            "send_task_peer_message",
            "Publish to an exact peer attempt in your group. Supply reply_to for a reply to a received Carrier message.",
            {
                "recipient_task_id": S,
                "recipient_attempt_id": S,
                "text": {"type": "string", "minLength": 1, "maxLength": MAX_TEXT},
                "reply_to": MESSAGE_ID,
            },
            ("recipient_task_id", "recipient_attempt_id", "text"),
            mutation=True,
        ),
        tool(
            "read_task_peer_messages",
            "Read a page of authenticated pending peer messages. Start a new scan at zero after processing a page sequence.",
            {
                "after": CURSOR,
                "limit": {"type": "integer", "minimum": 1, "maximum": MAX_PAGE},
            },
        ),
        tool(
            "acknowledge_task_peer_message",
            "Acknowledge an authenticated peer message in your inbox after processing it.",
            {"carrier_message_id": MESSAGE_ID},
            ("carrier_message_id",),
        ),
    )
}


def available_member(row):
    return (
        row["mode"] == "conversation"
        and row.get("execution_id")
        and row.get("report_channel")
        and not row.get("cancellation_requested")
        and row["status"] not in ("cancelled", "failed")
    )


class PeerMailbox:
    def __init__(self, context, *, client_factory=None):
        self.context = context
        self.group = context["peer_group_id"]
        self.task_id = context["task_id"]
        self.attempt_id = context["attempt_id"]
        self.address = worker_address(self.task_id, self.attempt_id)
        self.executions = ExecutionServices(context["executions_home"])
        self.client_factory = client_factory

    def tools(self):
        return list(TOOLS.values())

    async def execute(self, name, args):
        if name not in TOOLS:
            raise OrchestrationError(
                "unauthorized", "This action is outside the task peer inbox"
            )
        validate(args, TOOLS[name]["inputSchema"])
        members = self.executions.recorded_peer_group(self.group)
        current = members.get(self.task_id)
        if (
            len(members) > 32
            or current is None
            or current["attempt_id"] != self.attempt_id
            or self.context["sender"] != self.address
            or not available_member(current)
        ):
            raise OrchestrationError(
                "unauthorized", "The recorded assignment cannot use this peer inbox"
            )
        carrier = require("carrier")
        client = (
            self.client_factory(self.context)
            if self.client_factory
            else carrier.Client(
                url=self.context["url"], credentials=self.context["credentials"]
            )
        )
        try:
            async with client:
                if client.address != self.address:
                    raise OrchestrationError(
                        "unauthorized",
                        "The authenticated Carrier address is not this attempt's inbox",
                    )
                if name == "list_task_peers":
                    return {
                        "peers": [
                            {"task_id": row["task_id"], "attempt_id": row["attempt_id"]}
                            for row in members.values()
                            if row["task_id"] != self.task_id and available_member(row)
                        ]
                    }
                if name == "send_task_peer_message":
                    return await self.send(client, members, args)
                if name == "read_task_peer_messages":
                    page = await client.receive_pending(
                        after=args.get("after", 0), limit=args.get("limit", MAX_PAGE)
                    )
                    return {
                        "messages": [
                            view
                            for message in page.messages
                            if (view := self.received(message, members)) is not None
                        ],
                        "next_after": page.next_after,
                    }
                message_id = args["carrier_message_id"]
                await self.require_received(client, members, message_id)
                ack = await client.ack(message_id)
                return {
                    "status": "acknowledged",
                    "carrier_message_id": message_id,
                    "acknowledged_at": ack["acknowledged_at"],
                }
        except carrier.ConflictError as error:
            raise OrchestrationError(
                "conflict", "Carrier rejected this peer message intent"
            ) from error
        except carrier.AuthenticationError as error:
            raise OrchestrationError(
                "unauthorized", "Carrier did not authenticate this assignment attempt"
            ) from error
        except carrier.CarrierError as error:
            raise OrchestrationError(
                "carrier_unavailable",
                "The peer inbox operation is unconfirmed. Retry the same request.",
                uncertain=name
                in ("send_task_peer_message", "acknowledge_task_peer_message"),
            ) from error

    async def send(self, client, members, args):
        recipient_id, attempt_id = (
            args["recipient_task_id"],
            args["recipient_attempt_id"],
        )
        recipient = members.get(recipient_id)
        if (
            recipient_id == self.task_id
            or recipient is None
            or not available_member(recipient)
        ):
            raise OrchestrationError(
                "not_found", "Choose a confirmed peer in this delegation group"
            )
        if recipient["attempt_id"] != attempt_id:
            raise OrchestrationError("conflict", "The recipient attempt has changed")
        text = args["text"].strip()
        if not text:
            raise OrchestrationError("validation", "Provide a nonempty peer message")
        reply_to = args.get("reply_to")
        if reply_to is not None:
            original = await self.require_received(client, members, reply_to)
            if (original["sender_task_id"], original["sender_attempt_id"]) != (
                recipient_id,
                attempt_id,
            ):
                raise OrchestrationError(
                    "conflict", "A reply must go to the original sender's attempt"
                )
        body = {
            "schema": SCHEMA,
            "group_id": self.group,
            "sender_task_id": self.task_id,
            "sender_attempt_id": self.attempt_id,
            "recipient_task_id": recipient_id,
            "recipient_attempt_id": attempt_id,
            "text": text,
        }
        message = await client.send_json(
            body,
            to=worker_address(recipient_id, attempt_id),
            reply_to=reply_to,
            idempotency_key="task-peer:"
            + sha256(args["operation_id"].encode()).hexdigest(),
        )
        return {
            "status": "published",
            "carrier_message_id": message.id,
            "reply_to": message.reply_to,
        }

    async def require_received(self, client, members, message_id):
        page = await client.receive(after=message_id - 1, limit=1)
        if page.messages and page.messages[0].id == message_id:
            message = self.received(page.messages[0], members)
            if message is not None:
                return message
        raise OrchestrationError(
            "not_found", "No authenticated peer message with that ID is in this inbox"
        )

    def received(self, message, members):
        if message.recipient != self.address:
            return None
        try:
            body = message.json()
        except (ValueError, RecursionError):
            return None
        if (
            not isinstance(body, dict)
            or set(body) != FIELDS
            or body["schema"] != SCHEMA
            or body["group_id"] != self.group
            or body["recipient_task_id"] != self.task_id
            or body["recipient_attempt_id"] != self.attempt_id
            or not isinstance(body["sender_task_id"], str)
            or body["sender_task_id"] == self.task_id
            or not isinstance(body["text"], str)
            or not body["text"].strip()
            or len(body["text"]) > MAX_TEXT
        ):
            return None
        sender = members.get(body["sender_task_id"])
        if (
            sender is None
            or sender["mode"] != "conversation"
            or not sender.get("execution_id")
            or sender["attempt_id"] != body["sender_attempt_id"]
            or message.sender != worker_address(sender["task_id"], sender["attempt_id"])
        ):
            return None
        return {**body, "carrier_message_id": message.id, "reply_to": message.reply_to}
