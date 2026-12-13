"""Exercise the assignment peer inbox against real Carrier identities."""

import asyncio
import json
import unittest
from unittest.mock import patch
from uuid import uuid4

from carrier import Client, TransportError

import test_delegations
from orchestration_mcp.errors import OrchestrationError
from orchestration_mcp.peer_mailbox import SCHEMA
from orchestration_mcp.task_reports import ReportBackend


class TaskPeerTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = test_delegations.ConversationDelegationTests.asyncSetUp
    asyncTearDown = test_delegations.ConversationDelegationTests.asyncTearDown
    new_backend = test_delegations.ConversationDelegationTests.new_backend

    async def assignment(self, group):
        receipt = await self.backend.execute(
            "delegate_conversation_task",
            {
                "provider": "codex",
                "environment_id": "fixture-env",
                "cwd": str(self.root),
                "instruction": "no-report",
                "operation_id": str(uuid4()),
                "peer_group_id": group,
            },
            "fixture",
        )
        self.assertEqual(receipt["status"], "completed", receipt)
        row = receipt["result"]
        reports = self.backend.executions.task_services().reports
        return reports.descriptor(row)

    def reporter(self, descriptor):
        return ReportBackend(descriptor["args"][-1])

    async def call(self, reporter, name, **args):
        return await reporter.execute(name, args, "fixture")

    async def test_peer_identity_and_receipts_survive_a_lost_reply_and_reopen(self):
        group = str(uuid4())
        sender_descriptor = await self.assignment(group)
        sender = self.reporter(sender_descriptor)
        receiver_descriptor = await self.assignment(group)
        receiver = self.reporter(receiver_descriptor)
        outsider = self.reporter(await self.assignment(str(uuid4())))
        target = {
            "recipient_task_id": receiver.context["task_id"],
            "recipient_attempt_id": receiver.context["attempt_id"],
        }

        process = await asyncio.create_subprocess_exec(
            sender_descriptor["command"],
            *sender_descriptor["args"],
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
        )
        try:

            async def rpc(identifier, method, params):
                request = {
                    "jsonrpc": "2.0",
                    "id": identifier,
                    "method": method,
                    "params": params,
                }
                process.stdin.write(json.dumps(request).encode() + b"\n")
                await process.stdin.drain()
                return json.loads(
                    await asyncio.wait_for(process.stdout.readline(), 10)
                )["result"]

            await rpc(
                1,
                "initialize",
                {
                    "protocolVersion": "2024-11-05",
                    "clientInfo": {"name": "fixture", "version": "1"},
                    "capabilities": {},
                },
            )
            tools = await rpc(2, "tools/list", {})
            self.assertEqual(
                {tool["name"] for tool in tools["tools"]},
                {
                    "submit_task_result",
                    "list_task_peers",
                    "send_task_peer_message",
                    "read_task_peer_messages",
                    "acknowledge_task_peer_message",
                },
            )
            directory = await rpc(
                3, "tools/call", {"name": "list_task_peers", "arguments": {}}
            )
            self.assertEqual(
                directory["structuredContent"],
                {
                    "peers": [
                        {
                            "task_id": target["recipient_task_id"],
                            "attempt_id": target["recipient_attempt_id"],
                        }
                    ]
                },
            )
        finally:
            process.stdin.close()
            await asyncio.wait_for(process.wait(), 10)

        send = {**target, "text": "Ready for review", "operation_id": "handoff"}
        with self.assertRaises(OrchestrationError) as foreign:
            await self.call(outsider, "send_task_peer_message", **send)
        self.assertEqual(foreign.exception.code, "not_found")
        with self.assertRaises(OrchestrationError) as wrong_attempt:
            await self.call(
                sender,
                "send_task_peer_message",
                **{**send, "recipient_attempt_id": str(uuid4())},
            )
        self.assertEqual(wrong_attempt.exception.code, "conflict")
        with self.assertRaises(OrchestrationError) as override:
            await self.call(
                sender,
                "send_task_peer_message",
                **send,
                sender_task_id=outsider.context["task_id"],
            )
        self.assertEqual(override.exception.code, "validation")

        async with Client(
            url=outsider.context["url"], credentials=outsider.context["credentials"]
        ) as client:
            forged = await client.send_json(
                {
                    "schema": SCHEMA,
                    "group_id": group,
                    "sender_task_id": sender.context["task_id"],
                    "sender_attempt_id": sender.context["attempt_id"],
                    **target,
                    "text": "Forged identity",
                },
                to=receiver.context["sender"],
            )

        original = Client.send_json

        async def lose_publish_reply(client, *args, **kwargs):
            await original(client, *args, **kwargs)
            raise TransportError("fixture lost the publication reply")

        with patch.object(Client, "send_json", lose_publish_reply):
            with self.assertRaises(OrchestrationError) as publication:
                await self.call(sender, "send_task_peer_message", **send)
            self.assertTrue(publication.exception.uncertain)
        sender = self.reporter(sender_descriptor)
        publication = await self.call(sender, "send_task_peer_message", **send)
        message_id = publication["carrier_message_id"]
        pagination = await self.call(receiver, "read_task_peer_messages", limit=1)
        self.assertEqual(pagination, {"messages": [], "next_after": forged.id})
        received = await self.call(
            receiver, "read_task_peer_messages", after=pagination["next_after"]
        )
        self.assertEqual(
            [message["carrier_message_id"] for message in received["messages"]],
            [message_id],
        )
        self.assertEqual(
            received["messages"][0]["sender_task_id"], sender.context["task_id"]
        )
        self.assertEqual(
            received["messages"][0]["sender_attempt_id"], sender.context["attempt_id"]
        )
        with self.assertRaises(OrchestrationError) as rejected_ack:
            await self.call(
                receiver, "acknowledge_task_peer_message", carrier_message_id=forged.id
            )
        self.assertEqual(rejected_ack.exception.code, "not_found")
        with self.assertRaises(OrchestrationError) as conflicting_retry:
            await self.call(
                sender, "send_task_peer_message", **{**send, "text": "Changed text"}
            )
        self.assertEqual(conflicting_retry.exception.code, "conflict")

        original_ack = Client.ack

        async def lose_ack_reply(client, identifier):
            await original_ack(client, identifier)
            raise TransportError("fixture lost the acknowledgment reply")

        with patch.object(Client, "ack", lose_ack_reply):
            with self.assertRaises(OrchestrationError) as lost_ack:
                await self.call(
                    receiver,
                    "acknowledge_task_peer_message",
                    carrier_message_id=message_id,
                )
            self.assertTrue(lost_ack.exception.uncertain)
        receiver = self.reporter(receiver_descriptor)
        acknowledged = await self.call(
            receiver, "acknowledge_task_peer_message", carrier_message_id=message_id
        )
        self.assertEqual(acknowledged["status"], "acknowledged")
        self.assertEqual(
            await self.call(
                receiver, "acknowledge_task_peer_message", carrier_message_id=message_id
            ),
            acknowledged,
        )
        self.assertEqual(
            (await self.call(receiver, "read_task_peer_messages"))["messages"], []
        )
        reply = await self.call(
            receiver,
            "send_task_peer_message",
            recipient_task_id=sender.context["task_id"],
            recipient_attempt_id=sender.context["attempt_id"],
            reply_to=message_id,
            operation_id="review-reply",
            text="Reviewing now",
        )
        inbox = await self.call(sender, "read_task_peer_messages")
        self.assertEqual(
            [
                (message["carrier_message_id"], message["reply_to"])
                for message in inbox["messages"]
            ],
            [(reply["carrier_message_id"], message_id)],
        )
