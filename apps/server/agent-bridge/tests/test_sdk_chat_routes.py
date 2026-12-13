"""Suite UI routes through real retained SDK workers, without Server Manager."""

import asyncio
from contextlib import closing
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
import uuid
from unittest.mock import Mock, AsyncMock, patch

from conversation_manager import (
    ConversationClient,
    ConversationError,
    PreparedLaunch,
    StandaloneLauncher,
)
from orchestration_mcp.executions import ExecutionServices

BRIDGE = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "suite_sdk_chat_routes", BRIDGE / "application/chats.py"
)
sdk = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sdk)


class CopilotChatRoutes(unittest.IsolatedAsyncioTestCase):
    async def test_copilot_profile_launch_and_restore_use_the_sdk(self):
        from agent_manager import Client

        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        config = root / 'providers.toml'
        config.write_text(f'[providers.copilot]\nexecutable={json.dumps(sys.executable)}\n')
        agents = {provider: Client(provider, root=root / 'agents', config=config, runtime=object())
                  for provider in ('codex', 'copilot')}
        created = await agents['copilot'].manage_profiles('create_profile', {'name': 'work'})
        environment_id = created['profile']['environment_id']
        launches, credentials = [], []

        class FixtureClient(ConversationClient):
            async def launch(self, prepared, *, operation_id, process=None):
                credentials.append(prepared.credential_refs)
                fixture = StandaloneLauncher(self.home, service_factory='conversation_manager.fixture_sdk:factory')
                result = await super().launch(prepared, launcher=fixture, operation_id=operation_id)
                launches.append((fixture, result['result']['connection_ref']['runtime_ref']))
                return result

        async def stop_workers():
            for launcher, ref in launches:
                await launcher.terminate(ref, operation_id='cleanup:' + uuid.uuid4().hex)

        executions = ExecutionServices(root / 'execution', config=config, manager_home=root / 'agents',
                                       conversation_factory=FixtureClient)
        adapter = SimpleNamespace(clients=agents, cwd=str(root), runtime=SimpleNamespace(connection_options={'home': str(root / 'runtime')}))
        chats = sdk.SuiteChats(adapter, output=lambda _: None, state_path=root / 'suite.sqlite3', executions=executions)
        self.addAsyncCleanup(stop_workers)
        self.addAsyncCleanup(chats.close)
        chat = await chats.execute('chat-create', dict(key='copilot-create', provider='copilot', profile='work', backend='copilot-sdk'))
        record = chats.get(chat['id'])
        self.assertEqual(chat['backend'], 'copilot-sdk')
        self.assertEqual(record['environmentId'], environment_id)
        original = executions.binding(record['sdkExecutionId'], 'conversation')['reference']
        await launches[0][0].terminate(launches[0][1], operation_id='stop-for-restore')
        await chats.execute('chat-backend-resume', {'chatId': chat['id'], 'key': 'restore-copilot'})
        restored = executions.binding(record['sdkExecutionId'], 'conversation')
        self.assertEqual(restored['reference']['native_session_id'], original['native_session_id'])
        self.assertEqual(credentials, [[dict(provider='copilot', method='copilot-login', id=environment_id)]] * 2)


class ClaudeChatRoutes(unittest.IsolatedAsyncioTestCase):
    async def test_managed_chat_requires_assigned_key_and_restores_same_session_after_rotation(self):
        from agent_manager import Client
        from application.onboarding import profile_view
        from application.services.claude_credentials import ClaudeCredentials

        temporary = self.enterContext(tempfile.TemporaryDirectory())
        root = Path(temporary)
        self.enterContext(patch.dict(os.environ, {"AGENTS_STATE_DIR": temporary}))
        sdk_support = dict(compatible=True)
        self.enterContext(patch("conversation_manager.managed_claude.claude_sdk_support", return_value=sdk_support))
        config = root / "providers.toml"
        config.write_text(f"[providers.claude]\nexecutable={json.dumps(sys.executable)}\n")
        agents = {provider: Client(provider, root=root / "agents", config=config, runtime=object())
                  for provider in ("codex", "claude")}
        created = await agents["claude"].manage_profiles("create_profile", {"name": "work"})
        profile = created["profile"]
        credentials = ClaudeCredentials(agents["claude"].manager, root / "runtime")
        self.assertFalse(profile_view({**profile, "login": {"state": "signed-in"}},
                                      credentials=credentials, sdk=sdk_support)["readiness"]["chat"]["ready"])
        launches = []

        class FixtureClient(ConversationClient):
            async def launch(self, prepared, *, operation_id, process=None):
                fixture = StandaloneLauncher(self.home, service_factory="conversation_manager.fixture_sdk:factory")
                result = await super().launch(prepared, launcher=fixture, operation_id=operation_id)
                launches.append((fixture, result["result"]["connection_ref"]["runtime_ref"]))
                return result

        async def stop_workers():
            for launcher, ref in launches:
                await launcher.terminate(ref, operation_id="cleanup:" + uuid.uuid4().hex)

        executions = ExecutionServices(root / "execution", config=config, manager_home=root / "agents",
            conversation_factory=FixtureClient, resolve_claude_credential=credentials.resolve)
        adapter = SimpleNamespace(clients=agents, cwd=temporary, claude_credentials=lambda: credentials,
            runtime=SimpleNamespace(connection_options={"home": str(root / "runtime")}))
        chats = sdk.SuiteChats(adapter, output=lambda _: None, state_path=root / "suite.sqlite3", executions=executions)
        self.addAsyncCleanup(stop_workers)
        self.addAsyncCleanup(chats.close)
        args = dict(key="claude-create", provider="claude", profile="work", mode="chat")
        with self.assertRaisesRegex(ConversationError, "Assign an Anthropic API key"):
            await chats.execute("chat-create", args)
        self.assertFalse(launches)
        key = "fixture-only-claude-key"
        credential = credentials.save(dict(name="work-key", apiKey=key))
        credentials.assign(profile["profile_id"], credential["name"])
        ready = profile_view({**profile, "login": {"state": "signed-out"}},
                             credentials=credentials, sdk=sdk_support)["readiness"]
        self.assertFalse(ready["terminal"]["ready"])
        self.assertTrue(ready["chat"]["ready"])
        chat = await chats.execute("chat-create", args)
        original = executions.binding(chats.get(chat["id"])["sdkExecutionId"], "conversation")
        self.assertEqual(chat["backend"], "claude-sdk")
        self.assertNotIn(key, json.dumps(chat))
        self.assertNotIn(key, (root / "suite.sqlite3").read_bytes().decode(errors="replace"))
        self.assertNotIn(key, json.dumps(credentials.list()))
        self.assertEqual((await chats.execute("chat-create", args))["id"], chat["id"])
        self.assertEqual(len(launches), 1)
        renamed = await agents["claude"].manage_profiles("rename_profile", {
            "profile": "work", "newName": "renamed", "expectedRevision": profile["revision"],
        })
        self.assertEqual(renamed["profile"]["profile_id"], profile["profile_id"])
        self.assertEqual(credentials.assigned(renamed["profile"]["profile_id"]), credential)
        rotated = credentials.save(dict(name=credential["name"], apiKey="fixture-key-after-rotation",
                                        expectedRevision=credential["revision"]))
        self.assertEqual(rotated["id"], credential["id"])
        await launches[0][0].terminate(launches[0][1], operation_id="stop-claude-fixture")
        await chats.execute("chat-backend-resume", {"chatId": chat["id"], "key": "restore-claude"})
        restored = executions.binding(original["id"], "conversation")
        self.assertEqual(restored["reference"]["native_session_id"], original["reference"]["native_session_id"])
        self.assertEqual(len(launches), 2)


class ProviderHistoryProjectionTests(unittest.IsolatedAsyncioTestCase):
    async def test_idle_observer_reconciles_late_history_for_both_subscribers(self):
        user = dict(id="turn:user", type="userMessage", text="Shared input")
        received = [[], []]
        owner = SimpleNamespace(closing=False, locks={}, history_views={"chat": {}},
            get=lambda _: {}, cid=lambda _: {}, call=AsyncMock(return_value={"observed_sequence": 1}),
            approvals=SimpleNamespace(apply=AsyncMock(return_value=False), get=lambda: {"revision": 1}))
        reads = 0
        async def snapshot(identifier, watch=False):
            nonlocal reads
            reads += 1
            owner.history_views[identifier].update(reconcile_pending=reads == 1, retry_at=0)
            if reads == 2:
                owner.closing = True
            return {"id": identifier, "revision": reads, "items": [] if reads == 1 else [user]}
        owner.snapshot = snapshot
        owner.output = lambda event: [client.append(event) for client in received]
        await sdk.SuiteChats.observe(owner, "chat")
        self.assertEqual(reads, 2)
        for client in received:
            self.assertEqual(client[-1]["chat"]["items"], [user])

    async def test_worker_disconnect_retains_reconciled_messages(self):
        user = dict(id="turn:user", type="userMessage", text="Keep this input")
        events = []
        record = dict(id="chat", revision=1)
        owner = SimpleNamespace(closing=False, locks={}, history_views={"chat": {"provider_items": [user]}},
            get=lambda _: record, cid=lambda _: {}, call=AsyncMock(side_effect=RuntimeError("Disconnected")),
            save=Mock(), public=lambda *args, **kwargs: {}, output=events.append)
        await sdk.SuiteChats.observe(owner, "chat")
        self.assertEqual(events[0]["chat"]["items"], [user])
        self.assertTrue(events[0]["chat"]["historyUnavailable"])

    async def test_reconcile_replaces_deltas_and_preserves_cache_on_read_failure(self):
        user = dict(id="turn:user", type="userMessage", text="Saved input", turnId="turn")
        reply = dict(id="turn:reply", type="agentMessage", text="Saved reply", turnId="turn")
        def page(cursor, **extra):
            return dict(entries=[], cursor=cursor, has_more=False, **extra)
        owner = SimpleNamespace(history_views={}, cid=lambda record: {}, call=AsyncMock(side_effect=[
            page(1, transcript=dict(complete=True, items=[user, reply])),
            page(1, transcript=dict(complete=True, items=[user, reply])),
            page(1, transcript_unavailable=True),
            page(1, transcript_unavailable=True),
        ]))
        record = {"id": "chat"}
        first = await sdk.SuiteChats.history(owner, record)
        self.assertEqual(first, [user, reply])
        self.assertEqual(await sdk.SuiteChats.history(owner, record), first)
        self.assertEqual(await sdk.SuiteChats.history(owner, record), first)
        self.assertTrue(owner.history_views["chat"]["unavailable"])
        with self.assertRaises(ConversationError):
            await sdk.SuiteChats.history(owner, record, complete=True)

    async def test_journal_user_completion_does_not_duplicate_start_and_end(self):
        events = [dict(kind="message.completed", event_id=str(index), turn_id="t",
                       payload=dict(role="user", item_id="u", text="Hello")) for index in range(2)]
        self.assertEqual([item["text"] for item in sdk.project_items(events)], ["Hello"])


class CompletionReadStateTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.record = dict(id="chat", startupStatus="completed", sdkExecutionId="sdk-chat",
                           revision=1, status="ready", latestCompletedTurnId=None)
        self.events = []
        self.store = sdk.SuiteChats.__new__(sdk.SuiteChats)
        import sqlite3
        self.store.db = sqlite3.connect(Path(self.tmp.name) / "read.sqlite3")
        self.store.db.execute("CREATE TABLE suite_sdk_chats (id TEXT PRIMARY KEY, record TEXT NOT NULL)")
        self.store.save(self.record)
        self.store.get = lambda identifier: json.loads(self.store.db.execute(
            "SELECT record FROM suite_sdk_chats WHERE id=?", (identifier,)).fetchone()[0])
        self.store.history_views = {"chat": {"last_turn": "turn-1"}}
        self.store.fingerprints = {}
        self.store.locks = {}
        self.store.watch = Mock()
        self.store.supervision = Mock(conversation_updates=AsyncMock(return_value=[]))
        self.store.output = self.events.append
        self.store.history = AsyncMock(return_value=[dict(id="reply", type="agentMessage", text="Finished")])
        self.outcome = "completed"

        async def call(name, args):
            return {
                "inspect_conversation": {},
                "get_conversation_settings": {"options": []},
                "list_conversation_commands": {"state": "ready", "commands": []},
                "get_conversation_capabilities": {"operations": {}},
                "get_conversation_result": {"status": self.outcome},
            }[name]
        self.store.call = call

    async def asyncTearDown(self):
        self.store.db.close()
        self.tmp.cleanup()

    async def test_successful_completion_and_read_marker_are_durable(self):
        completed = await self.store.snapshot("chat")
        self.assertEqual(completed["latestCompletedTurnId"], "turn-1")
        self.assertNotIn("lastReadTurnId", completed)
        read = await self.store.execute("chat-mark-read", {"chatId": "chat", "turnId": "turn-1"})
        self.assertEqual(read["lastReadTurnId"], "turn-1")
        self.assertEqual(self.events[-1]["chat"]["lastReadTurnId"], "turn-1")
        # Reopen SQLite independently, as another server process would.
        import sqlite3
        with sqlite3.connect(Path(self.tmp.name) / "read.sqlite3") as connection:
            saved = json.loads(connection.execute("SELECT record FROM suite_sdk_chats").fetchone()[0])
        self.assertEqual(saved["lastReadTurnId"], saved["latestCompletedTurnId"])
        event_count = len(self.events)
        await self.store.execute("chat-mark-read", {"chatId": "chat", "turnId": "turn-1"})
        self.assertEqual(len(self.events), event_count)

    async def test_stale_acknowledgement_does_not_clear_a_new_completion(self):
        await self.store.execute("chat-mark-read", {"chatId": "chat", "turnId": "turn-1"})
        self.store.history_views["chat"]["last_turn"] = "turn-2"
        latest = await self.store.execute("chat-mark-read", {"chatId": "chat", "turnId": "turn-1"})
        self.assertEqual(latest["latestCompletedTurnId"], "turn-2")
        self.assertEqual(latest["lastReadTurnId"], "turn-1")

    async def test_failed_and_cancelled_turns_do_not_create_unread_success(self):
        for outcome in ("failed", "cancelled"):
            self.outcome = outcome
            snapshot = await self.store.snapshot("chat")
            self.assertEqual(snapshot["status"], outcome)
            self.assertIsNone(snapshot.get("latestCompletedTurnId"))

    async def test_stopped_antigravity_chat_opens_from_the_saved_journal(self):
        self.store.save({**self.record, 'provider': 'antigravity', 'backend': 'antigravity-acp'})
        self.store.call = AsyncMock(side_effect=ConversationError('runtime_stopped', 'Worker stopped'))
        snapshot = await self.store.execute('chat-open', {'chatId': 'chat'})
        self.assertEqual((snapshot['status'], snapshot['statusReason']), ('offline', 'session_ended'))
        self.assertEqual(snapshot['items'][0]['text'], 'Finished')
        self.assertFalse(snapshot['chatCapabilities']['queue'])
        self.store.watch.assert_not_called()


class SuiteConductorRelay(unittest.IsolatedAsyncioTestCase):
    async def test_connection_requires_capability_and_retains_the_owner_for_multiple_requests(self):
        from application.services.conductor_conversation import loopback_relay

        dispatch = AsyncMock(side_effect=lambda request: request["sequence"])
        async with loopback_relay(dispatch, multiple=True) as descriptor:
            _, port, capability = descriptor.split(":")
            address = ("127.0.0.1", int(port))
            async with asyncio.timeout(5):
                denied, writer = await asyncio.open_connection(*address)
                try:
                    writer.write(b"x" * 64 + b'\n{"sequence":0}\n')
                    await writer.drain()
                    self.assertEqual(await denied.read(), b"")
                    dispatch.assert_not_awaited()
                finally:
                    writer.close()
                    await writer.wait_closed()

                allowed, writer = await asyncio.open_connection(*address)
                try:
                    writer.write(capability.encode("ascii") + b'\n{"sequence":1}\n{"sequence":2}\n')
                    await writer.drain()
                    self.assertEqual(json.loads(await allowed.readline()), {"result": 1})
                    self.assertEqual(json.loads(await allowed.readline()), {"result": 2})
                    self.assertEqual(dispatch.await_count, 2)
                finally:
                    writer.close()
                    await writer.wait_closed()


class SuiteSdkChatRoutes(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.events, self.launches, self.route_start_settings = [], [], []
        owner = self

        class Client(ConversationClient):
            async def available_agents(self, **kwargs):
                return [
                    dict(
                        target={"environment_id": "fixture-env"},
                        reference={"id": "fixture-env"},
                        conversation={"supported": True},
                    )
                ]

            async def start_conversation(
                self, *, agent, cwd, settings=None, operation_id
            ):
                owner.route_start_settings.append(dict(settings or {}))
                # The fixture uses Claude SDK. Check Codex access at the boundary.
                settings = {key: value for key, value in (settings or {}).items() if key != "access"}
                launcher = StandaloneLauncher(
                    self.home,
                    service_factory="orchestration_mcp.fixtures.task_agent:factory",
                )
                receipt = await self.launch(
                    PreparedLaunch(
                        backend_id="claude",
                        adapter_id="claude-sdk",
                        protocol="claude-agent-sdk",
                        argv=[],
                        cwd=cwd,
                        transport={"kind": "sdk"},
                    ),
                    launcher=launcher,
                    operation_id=operation_id,
                )
                ref = receipt["result"]["connection_ref"]
                owner.launches.append((launcher, ref))
                connection = await self.connect(ref)
                return await connection.create_conversation(
                    settings, operation_id=operation_id + ":create"
                )

        class Target:
            environment_id = "fixture-env"
            profile_id = "fixture-profile"

            def __str__(self):
                return "work"

        manager = SimpleNamespace(
            provider="codex",
            root=self.root / "agents/codex",
            config_path=None,
            resolve_profile=lambda profile: Target(),
            select_profile=lambda **kwargs: {"profile": "work"},
        )
        self.adapter = SimpleNamespace(
            clients={"codex": SimpleNamespace(manager=manager)},
            cwd=str(self.root),
            runtime=SimpleNamespace(
                connection_options={"home": str(self.root / "runtime")}
            ),
        )
        self.factory = Client
        self.chats = self.new()

    def new(self):
        return sdk.SuiteChats(
            self.adapter,
            output=self.events.append,
            state_path=self.root / "suite.sqlite3",
            executions=ExecutionServices(
                self.root / "execution",
                conversation_factory=lambda *args, **kwargs: self.factory(
                    self.root / "conversations"
                ),
            ),
        )

    async def asyncTearDown(self):
        await self.chats.close()
        for launcher, ref in self.launches:
            await launcher.terminate(
                ref["runtime_ref"], operation_id="cleanup-" + uuid.uuid4().hex
            )
        self.tmp.cleanup()

    @unittest.skipUnless(os.environ.get("RUNNER_TEST_BIN") and os.name == "posix",
                         "Set RUNNER_TEST_BIN to a built Conductor Runner")
    async def test_project_graph_host_restart_amendment_and_human_delivery(self):
        from copy import deepcopy
        import sqlite3
        import subprocess

        import carrier
        import runner_client
        from orchestration_mcp.errors import OrchestrationError

        sys.path.insert(0, str(BRIDGE.parents[2] / "mcps/orchestration/tests"))
        try:
            from carrier_support import start_carrier
        finally:
            sys.path.pop(0)
        _, carrier_url = await start_carrier(self, self.root)
        runner_home = self.root / "runner"
        socket = self.root / "workflow.sock"
        receiver = self.root / "human.json"
        self.enterContext(patch.dict(os.environ, {
            "SUITE_WORKFLOW_SOCKET": str(socket),
            "WORKFLOW_RUNNER_HOME": str(runner_home),
            "CARRIER_USER_ADDRESS": "suite/test/user",
            "CARRIER_USER_CREDENTIALS": str(receiver),
            "CARRIER_AUTO_PROVISION": "1",
        }))
        self.chats.workflows.runner_factory = runner_client.Client
        project = self.chats.projects.create({"name": "Graph project", "path": str(self.root)})
        origin = "project-controller"
        await self.chats.execute("chat-create", {"key": origin, "profile": "work", "projectId": project["id"]})

        def literal(value):
            return {"kind": "literal", "value": value}

        def ref(step, output="result"):
            return {"kind": "ref", "source": "step", "step": step, "output": output}

        def operation(identifier, binding, **inputs):
            return dict(kind="operation", id=identifier, operation=dict(id=binding, version="1.0.0"), inputs=inputs)

        def chat(identifier, instruction, reports=None):
            return operation(identifier, "aixand.project.chat", title=literal(identifier), instruction=literal(instruction),
                             reports={"kind": "object", "fields": reports or {}})

        def graph(version):
            return {
                "format": "aixand.workflow-graph", "version": version,
                "context": {"projectId": project["id"], "originChatId": origin},
                "dependencies": {"left": [], "right": [], "join": ["left", "right"], "deliver": ["join"]},
                "groups": {step: [step] for step in ("left", "right", "join", "deliver")},
                "workflow": {"ir_version": "0.1", "name": "Project graph", "inputs": {},
                    "body": {"kind": "sequence", "steps": [
                        chat("left", "First report"), chat("right", "Second report"),
                        chat("join", "Original join", {"left-node": ref("left"), "right-node": ref("right")}),
                        operation("deliver", "carrier.human.deliver", title=literal("Project graph"), value=ref("join")),
                    ]},
                    "outputs": {"report": {"type": {"kind": "json"}, "value": ref("join")},
                                "delivery": {"type": {"kind": "json"}, "value": ref("deliver", "delivery")}}},
            }

        async def eventually(read, condition, timeout=12):
            async with asyncio.timeout(timeout):
                while True:
                    value = await read()
                    if condition(value):
                        return value
                    await asyncio.sleep(0.05)

        prepare = "chat-workflow-prepare"
        portable = await self.chats.execute(prepare, {"key": "graph-v2", "workflow": graph(2)})
        host = self.chats.tools.backend.workflow_adapter
        original_dispatch = host.dispatch
        starts = set()
        lost_starts = set()

        async def interrupt_host(op, args):
            if op == "graph_start_v2":
                identity = (args["job_id"], args["step"]["id"])
                starts.add(identity)
                value = await original_dispatch(op, args)
                if identity not in lost_starts:
                    lost_starts.add(identity)
                    raise OrchestrationError("suite_unavailable", "Injected lost assignment acceptance")
                return value
            if op == "ack_result":
                raise OrchestrationError("suite_unavailable", "Wait for the Suite host to restart")
            return await original_dispatch(op, args)

        host.dispatch = interrupt_host
        process = subprocess.Popen([os.environ["RUNNER_TEST_BIN"], "--home", str(runner_home),
                                    "serve", "--effect-host", str(socket)])

        def stop_runner():
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=12)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
        self.addCleanup(stop_runner)
        runner = runner_client.Client(home=runner_home, timeout=5)

        async def health():
            try:
                return await asyncio.to_thread(runner.health)
            except (OSError, ConnectionError):
                return {}
        await eventually(health, lambda value: value.get("protocol") == 1)
        job = (await asyncio.to_thread(runner.submit, portable, key="project-graph"))["job"]["id"]

        async def originals():
            return {step for current, step in starts if current == job}
        await eventually(originals, lambda steps: steps == {"left", "right"})
        await asyncio.to_thread(runner.hold, job)
        stale = deepcopy(portable)
        stale["workflow"]["body"]["steps"][0]["inputs"]["instruction"] = literal("Cannot change a claimed step")
        with self.assertRaises(runner_client.RunnerError) as locked:
            await asyncio.to_thread(runner.amend, job, stale, key="bad-edit", expected_revision=1)
        self.assertEqual(locked.exception.code, "step_locked")
        next_plan = deepcopy(portable)
        next_plan["workflow"]["body"]["steps"][2]["inputs"]["instruction"] = literal("Revised join")
        next_plan = await self.chats.execute(prepare, {"key": "amend-join", "workflow": next_plan, "workflowId": job})
        revised = await asyncio.to_thread(runner.amend, job, next_plan, key="good-edit", expected_revision=1)
        self.assertEqual(revised["revision"], 2)

        follow_up = json.loads((BRIDGE.parents[2] / "workflow/runner/examples/verify.json").read_text())
        target = {"key": "template", "workflow": follow_up, "inputs": {"title": "Graph report"}}
        child = await asyncio.to_thread(runner.continue_with, job, target, key="after", input_map={"body": "/report/report"})
        self.assertIsNone(child["child_id"])
        await self.chats.close()
        self.chats = self.new()
        self.chats.workflows.runner_factory = runner_client.Client
        await self.chats.restore()
        host = self.chats.tools.backend.workflow_adapter

        send = carrier.Client.send_json
        lost_delivery = set()

        async def drop_delivery(client, value, **opts):
            message = await send(client, value, **opts)
            if value.get("workflow_id") == job and job not in lost_delivery:
                lost_delivery.add(job)
                raise OSError("Discard the Carrier delivery response after acceptance")
            return message

        with patch.object(carrier.Client, "send_json", drop_delivery):
            await asyncio.to_thread(runner.release, job)
            result = await eventually(lambda: asyncio.to_thread(runner.result, job),
                                      lambda value: value["state"] not in ("queued", "running"))
        self.assertEqual(result["state"], "completed", result)
        self.assertEqual(lost_delivery, {job})
        self.assertEqual(host.publication(job), result["result"]["delivery"])
        status = await self.chats.execute("chat-workflow-open", {"workflowId": job})
        self.assertEqual(status["delivery"], host.publication(job))
        self.assertIn("Revised join", result["result"]["report"]["report"])
        self.assertEqual(len(self.launches), 4)  # Controller and exactly three stages.
        repeated = await asyncio.to_thread(runner.continue_with, job, target, key="after", input_map={"body": "/report/report"})
        self.assertEqual(repeated["id"], child["id"])
        saved = await eventually(lambda: asyncio.to_thread(runner.continuations, job),
                                 lambda items: len(items) == 1 and items[0]["child_id"])
        continuation = await eventually(lambda: asyncio.to_thread(runner.result, saved[0]["child_id"]),
                                        lambda value: value["state"] not in ("queued", "running"))
        self.assertEqual(continuation["state"], "completed")
        async with carrier.Client(url=carrier_url, credentials=receiver) as human:
            inbox = await human.receive()
        publications = [message for message in inbox.messages if json.loads(message.content).get("workflow_id") == job]
        self.assertEqual([message.id for message in publications], [host.publication(job)["message_id"]])
        self.assertIn("Revised join", json.loads(publications[0].content)["body"])

        version_one = await self.chats.execute(prepare, {"key": "graph-v1", "workflow": graph(1)})
        dispatch = host.dispatch
        first_ack = asyncio.Event()

        async def hold_legacy_ack(op, args):
            if op == "ack_result":
                first_ack.set()
                raise OrchestrationError("suite_unavailable", "Wait for explicit graph adoption")
            return await dispatch(op, args)

        host.dispatch = hold_legacy_ack
        original = (await asyncio.to_thread(runner.submit, version_one, key="project-graph-v1"))["job"]["id"]
        async with asyncio.timeout(12):
            await first_ack.wait()
        adopted = await asyncio.to_thread(runner.enable_edits, original, key="adopt-v1")
        self.assertTrue(adopted["held"])
        self.assertEqual(adopted["revision"], 1)
        host.dispatch = dispatch
        await asyncio.to_thread(runner.release, original)
        result = await eventually(lambda: asyncio.to_thread(runner.result, original),
                                  lambda value: value["state"] not in ("queued", "running"))
        self.assertEqual(result["state"], "completed", result)
        self.assertEqual(len(self.launches), 7)

        failed = graph(2)
        failed["workflow"]["body"]["steps"][0]["inputs"]["instruction"] = literal("fail-report")
        failed["retryPolicies"] = {"left": {"version": 1, "maxAttempts": 3, "delayMs": 10}}
        failed = await self.chats.execute(prepare, {"key": "graph-failed", "workflow": failed})
        launch = host.launch
        busy = False

        async def busy_before_admission(route, context, step, reports):
            nonlocal busy
            if step["id"] == "left" and not busy:
                busy = True
                error = sqlite3.OperationalError("fixture database is busy before delegation")
                error.sqlite_errorcode = sqlite3.SQLITE_BUSY
                raise error
            return await launch(route, context, step, reports)

        async def drop_failed_delivery(client, value, **opts):
            message = await send(client, value, **opts)
            if value.get("kind") == "task.failed":
                raise OSError("Discard the Carrier failure-delivery response after acceptance")
            return message

        with patch.object(carrier.Client, "send_json", drop_failed_delivery), patch.object(host, "launch", busy_before_admission):
            failed_job = (await asyncio.to_thread(runner.submit, failed, key="graph-failed"))["job"]["id"]
            result = await eventually(lambda: asyncio.to_thread(runner.result, failed_job),
                                      lambda value: value["state"] not in ("queued", "running"))
        self.assertEqual(result["state"], "uncertain", result)
        self.assertIsNone(host.publication(failed_job))
        await asyncio.to_thread(runner.resume, failed_job)
        result = await eventually(lambda: asyncio.to_thread(runner.result, failed_job),
                                  lambda value: value["state"] not in ("queued", "running"))
        self.assertEqual(result["state"], "failed", result)
        self.assertIsNone(host.recorded(failed_job, "join"))
        events = await asyncio.to_thread(runner.events, failed_job)
        retries = [event["data"]["attempt"]["ordinal"] for event in events["events"] if event["kind"] == "retry_scheduled"]
        self.assertTrue(busy)
        self.assertEqual(retries, [2])
        async with carrier.Client(url=carrier_url, credentials=receiver) as human:
            inbox = await human.receive()
        failure = [json.loads(message.content) for message in inbox.messages
                   if json.loads(message.content).get("workflow_id") == failed_job]
        self.assertEqual([message["kind"] for message in failure], ["task.failed"])

    @unittest.skipUnless(os.environ.get("AIXAND_TEST_CONDUCTOR_ROOT") and os.name == "posix",
                         "Set AIXAND_TEST_CONDUCTOR_ROOT to the built Conductor checkout")
    async def test_supervision_advertises_optional_sources_from_their_owner_routes(self):
        conductor = Path(os.environ["AIXAND_TEST_CONDUCTOR_ROOT"])
        ir_cli = self.root / "ir"
        self.enterContext(patch.dict(os.environ, {
            "SUITE_CONDUCTOR_CLI": str(conductor / "packages/orchestration/conversation/dist/cli.js"),
            "SUITE_CONDUCTOR_DEFINITIONS_HOME": str(self.root / "definition-state"),
            "SUITE_CONDUCTOR_IR_CLI": str(ir_cli),
            "CARRIER_DATABASE": "",
        }))
        runner = Mock()
        runner.health.side_effect = [OSError("offline"), {"service": "runner", "protocol": 1}]
        self.chats.workflows.runner_factory = lambda **kwargs: runner
        available = False

        def reply(event):
            if event["type"] != "command-source-request":
                return
            self.assertEqual(event["operation"], "carrier-observation-capability")
            self.assertEqual(event["args"], {})
            self.chats.supervision.source_response(
                {"id": event["id"], "result": {"available": True}} if available else
                {"id": event["id"], "error": "Mailbox unavailable.", "code": "carrier_unavailable"}
            )

        self.chats.output = reply
        offline = await self.chats.execute("command-capabilities", {})
        self.assertEqual(offline["watchKinds"], ["chat", "receipt", "timer"])
        self.assertEqual(offline["supervisorBackends"], ["native-codex"])
        self.assertEqual(offline["workflowFormats"], [])
        ir_cli.touch(mode=0o700)
        available = True
        with patch.dict(os.environ, {"CARRIER_DATABASE": str(self.root / "carrier.db")}):
            online = await self.chats.execute("command-capabilities", {})
        self.assertEqual(online["watchKinds"], ["chat", "receipt", "workflow", "inbox", "timer", "delegation"])
        self.assertEqual(online["workflowFormats"], ["aixand.chat-workflow", "aixand.workflow-graph"])
        self.assertEqual(runner.health.call_count, 2)

    async def test_supervision_reopens_a_stopped_worker_only_before_a_new_send(self):
        from orchestration_mcp.errors import OrchestrationError

        with patch.object(self.chats, "watch"):
            await self.create()
        record = self.chats.get("created")
        with self.chats.db:
            self.chats.db.execute("INSERT INTO suite_supervision_launches VALUES (?,?)",
                                  (record["id"], "fixture-monitor"))
        conversation = record["sdkExecutionId"]
        operation = str(uuid.uuid4())
        arguments = {
            "conversation_id": conversation, "operation_id": operation,
            "text": "Evaluate the saved mandate during this turn.\nFixture observation",
        }
        order = []
        receipt = {"operation_id": operation, "status": "completed"}
        dispatched = False

        async def execute(name, args, **options):
            nonlocal dispatched
            order.append(name)
            if name == "inspect_execution_operation":
                self.assertEqual(args["operation_id"], operation)
                if not dispatched:
                    raise OrchestrationError("not_found", "Operation not found")
                return {"operation": receipt}
            self.assertEqual(args, arguments)
            self.assertIn("reconnect", order)
            dispatched = True
            return receipt

        async def reconnect(identifier):
            self.assertEqual(identifier, conversation)
            order.append("reconnect")

        with patch.object(self.chats.executions, "execute", side_effect=execute), patch.object(
                self.chats.executions, "reconnect_conversation", side_effect=reconnect), patch.object(
                self.chats, "watch") as watch:
            frame = {"name": "send_conversation_message", "args": arguments}
            self.assertEqual(await self.chats.supervision.owner(frame), receipt)
            self.assertEqual(await self.chats.supervision.owner(frame), receipt)
            watch.assert_called_once_with(record["id"])
        self.assertEqual(order, [
            "inspect_execution_operation", "reconnect", "send_conversation_message",
            "inspect_execution_operation", "send_conversation_message",
        ])

    @unittest.skipUnless(os.environ.get("AIXAND_TEST_CONDUCTOR_ROOT") and os.name == "posix",
                         "Set AIXAND_TEST_CONDUCTOR_ROOT to the built Conductor checkout")
    async def test_conductor_supervision_panel_restores_and_checkpoints_through_captured_mcp(self):
        conductor = Path(os.environ["AIXAND_TEST_CONDUCTOR_ROOT"])
        self.enterContext(patch.dict(os.environ, {
            "SUITE_CONDUCTOR_CLI": str(conductor / "packages/orchestration/conversation/dist/cli.js"),
            "CONDUCTOR_STATE_DIR": str(self.root / "conductor"),
            "SUITE_CONDUCTOR_CHAT_ROUTE": "0",
        }))
        project = self.chats.projects.create({"name": "Supervision project", "path": str(self.root)})
        await self.create(projectId=project["id"])
        await self.send("Exact watched report", key="observed")
        await self.settled()
        created = await self.chats.execute("command-create", {
            "key": "create-supervision", "title": "Fixture monitor",
            "instruction": "Fixture: checkpoint supervision.", "profile": "work",
            "projectId": project["id"], "completionCriteria": "Review the retained report.",
            "watches": [{"kind": "timer", "intervalSeconds": 3600},
                        {"kind": "receipt", "targetId": "observed"}],
        })
        identifier = created["monitor"]["id"]

        async def waiting(revision):
            async with asyncio.timeout(15):
                while True:
                    value = await self.chats.execute("command-get", {"monitorId": identifier})
                    monitor = value["monitor"]
                    if monitor["state"] == "needs_input":
                        self.fail(f"Supervisor needs attention: {monitor['error']}; {value['activity']}")
                    if (monitor["revision"] == revision and monitor["evaluations"] == revision
                            and monitor["state"] == "waiting"
                            and monitor["progress"] == "Fixture checkpoint accepted."):
                        return monitor
                    await asyncio.sleep(.10)

        original = await waiting(1)
        self.assertEqual(original["memory"], "Durable fixture memory.")
        self.assertIsNotNone(original["supervisorChatId"])
        self.assertEqual(original["assignment"], {"kind": "project", "id": project["id"]})
        self.assertEqual(original["completionCriteria"], "Review the retained report.")
        detail = await self.chats.execute("command-get", {"monitorId": identifier})
        prefix = await self.chats.execute("command-activity", {
            "monitorId": identifier, "before": detail["activity"][-1]["sequence"], "limit": 1,
        })
        self.assertEqual(prefix["entries"], detail["activity"][-2:-1])
        self.assertEqual(prefix["nextBefore"], detail["activity"][-2]["sequence"])
        report = next(item for item in detail["observations"] if item["kind"] == "receipt")
        evidence = await self.chats.execute("command-evidence", {"monitorId": identifier, "evidenceId": report["evidenceId"]})
        self.assertIn("Exact watched report", evidence["text"])
        history = await self.chats.execute("chat-open", {"chatId": original["supervisorChatId"]})
        self.assertTrue(any(item["type"] == "supervisionEvent" for item in history["items"]))
        self.assertFalse(any('"authority"' in item.get("text", "") for item in history["items"]))
        await self.chats.close()
        self.chats = self.new()
        await self.chats.restore()
        listed = await self.chats.execute("command-list", {})
        self.assertEqual([row["id"] for row in listed["monitors"]], [identifier])
        self.assertEqual(listed["monitors"][0]["projectId"], project["id"])
        direction = {"key": "same-monitor-update", "monitorId": identifier, "expectedRevision": 1,
                     "direction": "Review the next result.", "freshSession": True,
                     "completionCriteria": "Review both retained reports."}
        self.assertEqual((await self.chats.execute("command-update", direction))["monitor"]["revision"], 2)
        self.assertEqual((await self.chats.execute("command-update", direction))["monitor"]["revision"], 2)
        replacement = await waiting(2)
        self.assertNotEqual(replacement["supervisorChatId"], original["supervisorChatId"])
        self.assertEqual(replacement["conversationChatId"], original["conversationChatId"])
        self.assertEqual(replacement["projectId"], project["id"])
        self.assertEqual(replacement["completionCriteria"], "Review both retained reports.")
        with patch.dict(os.environ, {"SUITE_SUPERVISION_LEGACY_DATABASE": str(self.root / "missing-archive.sqlite3")}):
            stopped = await self.chats.execute("command-cancel", {"monitorId": identifier, "key": "cancel-monitor"})
            self.assertEqual([item["id"] for item in (await self.chats.execute("command-list", {}))["monitors"]],
                             [identifier])
            with self.assertRaises(ConversationError) as archive:
                await self.chats.execute("command-list", {"legacy": True})
            self.assertEqual(archive.exception.code, "legacy_unavailable")
        self.assertEqual(stopped["monitor"]["state"], "cancelled")
        self.assertEqual(len(self.launches), 3)

    @unittest.skipUnless(os.environ.get("AIXAND_TEST_CONDUCTOR_ROOT") and os.name == "posix",
                         "Set AIXAND_TEST_CONDUCTOR_ROOT to the built Conductor checkout")
    async def test_conductor_nested_supervisor_wakes_parent_with_linked_receipt(self):
        conductor = Path(os.environ["AIXAND_TEST_CONDUCTOR_ROOT"])
        self.enterContext(patch.dict(os.environ, {
            "SUITE_CONDUCTOR_CLI": str(conductor / "packages/orchestration/conversation/dist/cli.js"),
            "CONDUCTOR_STATE_DIR": str(self.root / "conductor"),
            "SUITE_CONDUCTOR_CHAT_ROUTE": "0",
        }))
        await self.create()
        await self.send("The report for the delegated audit.", key="nested-report")
        await self.settled()
        parent = (await self.chats.execute("command-create", {
            "key": "nested-parent", "title": "Audit supervisor", "instruction": "Fixture: assign child audit.",
            "profile": "work", "groupId": "audit-team", "nesting": {"maxDepth": 1, "maxChildren": 1},
            "watches": [{"kind": "receipt", "targetId": "nested-report"}],
        }))["monitor"]["id"]
        async with asyncio.timeout(25):
            while True:
                detail = await self.chats.execute("command-get", {"monitorId": parent})
                if detail["monitor"]["state"] == "needs_input":
                    self.fail(f"Parent needs attention: {detail['monitor']['error']}; {detail['activity']}")
                if detail["monitor"]["state"] == "completed":
                    break
                await asyncio.sleep(.15)
        nested = next(watch for watch in detail["watches"] if watch["kind"] == "nested_monitor")
        child = await self.chats.execute("command-get", {"monitorId": nested["targetId"]})
        self.assertEqual(child["monitor"]["parentMonitorId"], parent)
        self.assertEqual(child["monitor"]["assignment"], {"kind": "group", "id": "audit-team"})
        self.assertNotEqual(child["monitor"]["supervisorChatId"], detail["monitor"]["supervisorChatId"])
        evidence = await self.chats.execute("command-evidence", {
            "monitorId": parent, "evidenceId": detail["monitor"]["evidence"][0],
        })
        self.assertEqual(json.loads(evidence["text"])["childMonitorId"], child["monitor"]["id"])

    @unittest.skipUnless(os.environ.get("AIXAND_TEST_CONDUCTOR_ROOT") and os.name == "posix",
                         "Set AIXAND_TEST_CONDUCTOR_ROOT to the built Conductor checkout")
    async def test_conductor_supervisor_publishes_human_escalation_through_the_carrier_bridge(self):
        sys.path.insert(0, str(BRIDGE.parents[2] / "mcps/orchestration/tests"))
        try:
            from carrier_support import start_carrier
        finally:
            sys.path.pop(0)
        await start_carrier(self, self.root)
        conductor = Path(os.environ["AIXAND_TEST_CONDUCTOR_ROOT"])
        self.enterContext(patch.dict(os.environ, {
            "SUITE_CONDUCTOR_CLI": str(conductor / "packages/orchestration/conversation/dist/cli.js"),
            "CONDUCTOR_STATE_DIR": str(self.root / "conductor"),
            "CARRIER_STATE_DIR": str(self.root / "carrier-bridge"),
            "CARRIER_USER_ADDRESS": "suite/test/user",
            "CARRIER_AUTO_PROVISION": "1",
        }))
        bridge = importlib.util.spec_from_file_location("supervision_carrier_fixture", BRIDGE.parent / "carrier-bridge/main.py")
        module = importlib.util.module_from_spec(bridge)
        sys.modules[bridge.name] = module
        self.addCleanup(sys.modules.pop, bridge.name, None)
        bridge.loader.exec_module(module)
        carrier_adapter = module.Adapter(output=lambda _: None)
        self.addAsyncCleanup(carrier_adapter.close)
        source_ops = {
            "carrier-escalation-target": "supervision_target",
            "carrier-escalation-status": "supervision_status",
            "carrier-escalation-publish": "supervision_publish",
        }

        async def respond(message):
            result = await carrier_adapter.request(source_ops[message["operation"]], message["args"])
            self.chats.supervision.source_response({"id": message["id"], "result": result})

        def output(event):
            self.events.append(event)
            if event["type"] == "command-source-request":
                asyncio.create_task(respond(event))

        self.chats.output = output
        created = await self.chats.execute("command-create", {
            "key": "human-escalation", "title": "Human escalation", "instruction": "Fixture: escalate to human.",
            "profile": "work", "allowHumanEscalation": True,
        })
        identifier = created["monitor"]["id"]
        async with asyncio.timeout(15):
            while True:
                detail = await self.chats.execute("command-get", {"monitorId": identifier})
                if detail["monitor"]["state"] == "needs_input":
                    break
                await asyncio.sleep(.15)
        self.assertEqual(detail["monitor"]["progress"], "Operator approval requested.")
        action = await self.chats.execute("command-action", {
            "monitorId": identifier, "actionId": detail["actions"][0]["id"],
        })
        receipt = json.loads(action["text"])["receipt"]
        client = await carrier_adapter.client(carrier_adapter.mailboxes["user"])
        pending = (await client.receive()).messages
        self.assertEqual([item.id for item in pending], [receipt["messageId"]])
        self.assertEqual(json.loads(pending[0].content)["body"], "Please approve the audit.")
        self.assertIsNone(pending[0].acknowledged_at)

    @unittest.skipUnless(os.environ.get("AIXAND_TEST_CONDUCTOR_ROOT") and os.name == "posix",
                         "Set AIXAND_TEST_CONDUCTOR_ROOT to the built Conductor checkout")
    @unittest.skipUnless(importlib.util.find_spec("work_manager"), "Install Work Manager for this fixture")
    async def test_conductor_supervisor_reassigns_the_authorized_work_manager_assignment(self):
        from work_manager import open_work_manager

        database = self.root / "work.sqlite3"
        with open_work_manager(database) as manager:
            defaults = manager.initialize_storage().defaults
            workspace = defaults.workspace_id
            first = manager.create_actor({"key": "original-worker", "name": "Original worker", "kind": "agent"})
            second = manager.create_actor({"key": "replacement-worker", "name": "Replacement worker", "kind": "agent"})
            work = manager.create_work_item({"title": "Finish the review"})
            assignment = manager.assign_work_item(workspace, work.id, first.id)
        conductor = Path(os.environ["AIXAND_TEST_CONDUCTOR_ROOT"])
        self.enterContext(patch.dict(os.environ, {
            "SUITE_CONDUCTOR_CLI": str(conductor / "packages/orchestration/conversation/dist/cli.js"),
            "CONDUCTOR_STATE_DIR": str(self.root / "conductor"),
            "SUITE_WORK_MANAGER_DATABASE": str(database),
            "SUITE_WORK_MANAGER_WORKSPACE": str(workspace),
            "SUITE_WORK_MANAGER_ACTOR": str(defaults.system_actor_id),
        }))
        created = await self.chats.execute("command-create", {
            "key": "work-monitor", "title": "Work monitor", "instruction": "Fixture: reassign work.",
            "profile": "work", "workAssignments": [{
                "workspaceId": str(workspace), "workItemId": str(work.id), "assignmentId": str(assignment.id),
                "replacementActorIds": [str(second.id)],
            }],
        })
        identifier = created["monitor"]["id"]
        async with asyncio.timeout(15):
            while True:
                detail = await self.chats.execute("command-get", {"monitorId": identifier})
                if detail["monitor"]["state"] == "needs_input":
                    break
                await asyncio.sleep(.15)
        self.assertEqual(detail["monitor"]["progress"], "The original assignment was handed off.")
        action_id = detail["actions"][0]["id"]
        action = await self.chats.execute("command-action", {"monitorId": identifier, "actionId": action_id})
        receipt = json.loads(action["text"])["receipt"]
        with open_work_manager(database) as manager:
            original = manager.get_assignment(workspace, assignment.id)
            replacement = manager.get_assignment(workspace, uuid.UUID(receipt["replacementAssignmentId"]))
            self.assertFalse(original.active)
            self.assertEqual(original.end_reason, "Hand off the unfinished review.")
            self.assertEqual(replacement.actor_id, second.id)
            self.assertEqual(replacement.work_item_id, work.id)

    @unittest.skipUnless(os.environ.get("AIXAND_TEST_CONDUCTOR_ROOT") and os.environ.get("RUNNER_TEST_BIN"),
                         "Set AIXAND_TEST_CONDUCTOR_ROOT and RUNNER_TEST_BIN for source qualification")
    async def test_supervisor_runs_the_granted_saved_workflow_revision(self):
        import runner_client

        sys.path.insert(0, str(BRIDGE.parents[2] / "mcps/orchestration/tests"))
        try:
            from carrier_support import start_carrier
        finally:
            sys.path.pop(0)
        await start_carrier(self, self.root)

        conductor = Path(os.environ["AIXAND_TEST_CONDUCTOR_ROOT"])
        runner_home = self.root / "runner"
        socket = self.root / "workflow.sock"
        self.enterContext(patch.dict(os.environ, {
            "SUITE_CONDUCTOR_CLI": str(conductor / "packages/orchestration/conversation/dist/cli.js"),
            "CONDUCTOR_STATE_DIR": str(self.root / "conductor"),
            "SUITE_CONDUCTOR_DEFINITIONS_HOME": str(self.root / "definitions"),
            "SUITE_CONDUCTOR_IR_CLI": str(conductor / "workflow/ir/target/debug/aixand-ir"),
            "AIXAND_AUTH_DATABASE": str(self.root / "auth.db"),
            "SUITE_WORKFLOW_SOCKET": str(socket),
            "WORKFLOW_RUNNER_HOME": str(runner_home),
        }))
        self.chats.workflows.runner_factory = runner_client.Client
        process = subprocess.Popen([os.environ["RUNNER_TEST_BIN"], "--home", str(runner_home),
                                    "serve", "--effect-host", str(socket)])

        def stop_runner():
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
        self.addCleanup(stop_runner)
        runner = runner_client.Client(home=runner_home)
        async with asyncio.timeout(5):
            while not (runner_home / "runner.sock").exists():
                if process.poll() is not None:
                    self.fail(f"Runner exited with code {process.returncode}")
                await asyncio.sleep(.05)
        original = {
            "format": "aixand.chat-workflow", "version": 2,
            "permission_mode": "read-only", "profile_selection": {"mode": "inherit"},
            "resource_capture": "workflow", "delivery_step": "audit",
            "steps": [{"id": "audit", "title": "Audit", "instruction": "Audit the pinned checkout.",
                       "permission_mode": "workspace-write", "profile_requirements": {"inherit_profile": False}}],
        }
        request = {"key": "saved-audit-v1", "title": "Audit", "workflow": original}
        saved = await self.chats.execute("command-workflow-save", request)
        graph = {
            "format": "aixand.workflow-graph", "version": 2,
            "context": {"permissionMode": "read-only"},
            "groups": {"collect": ["collect"]}, "dependencies": {"collect": []},
            "workflow": {"ir_version": "0.1", "inputs": {"note": {"type": {"kind": "json"}}},
                "body": {"kind": "sequence", "steps": [{
                "kind": "operation", "id": "collect", "operation": {"id": "workflow.value", "version": "1.0.0"},
                "inputs": {"value": {"kind": "ref", "source": "input", "name": "note"}},
            }]}, "outputs": {"result": {"type": {"kind": "json"},
                "value": {"kind": "ref", "source": "step", "step": "collect", "output": "value"}}}},
        }
        updated = await self.chats.execute("command-workflow-save", {
            "key": "saved-audit-v2", "title": "Changed", "workflow": graph,
            "workflowId": saved["id"], "expectedRevision": 1,
        })
        self.assertEqual(updated["revision"], 2)
        self.assertEqual(await self.chats.execute("command-workflow-save", request), saved)
        self.assertEqual((await self.chats.execute("command-workflow-get", {"workflowId": saved["id"]}))["workflow"], graph)
        self.assertEqual((await self.chats.execute("command-workflows", {"workflowId": saved["id"]}))["workflows"][0]["revision"], 2)
        project = self.chats.projects.create({"name": "Saved workflows", "path": str(self.root)})
        async def run_revision(revision):
            created = await self.chats.execute("command-create", {
                "key": f"saved-audit-monitor-{revision['revision']}", "title": "Saved workflow monitor",
                "instruction": "Fixture: run saved workflow.", "profile": "work", "projectId": project["id"],
                "workflowGrants": [{"workflowId": revision["id"], "revision": revision["revision"]}],
            })
            identifier = created["monitor"]["id"]
            async with asyncio.timeout(30):
                while True:
                    detail = await self.chats.execute("command-get", {"monitorId": identifier})
                    if detail["monitor"]["state"] == "completed":
                        break
                    await asyncio.sleep(.15)
            self.assertEqual(detail["monitor"]["progress"], "The saved workflow result was observed.")
            launch = next(item for item in detail["actions"] if item["tool"] == "run_command_workflow")
            action = await self.chats.execute("command-action", {"monitorId": identifier, "actionId": launch["id"]})
            receipt = json.loads(action["text"])["receipt"]
            self.assertEqual(receipt["reference"], revision["reference"])
            return await asyncio.to_thread(runner.inspect, receipt["jobId"])

        job = await run_revision(saved)
        graph_job = await run_revision(updated)
        jobs = await asyncio.to_thread(runner.list)
        self.assertEqual(len(jobs), 2)
        self.assertEqual(graph_job["state"], "completed")
        self.assertEqual(graph_job["submission"]["inputs"], {"note": "Named graph input"})
        self.assertEqual(graph_job["submission"]["workflow"]["groups"], graph["groups"])
        self.assertEqual(job["state"], "completed")
        context = job["submission"]["workflow"]["context"]
        self.assertEqual(context["permissionMode"], "read-only")
        self.assertEqual(context["chatPolicies"]["audit"]["permissionMode"], "workspace-write")
        self.assertFalse(context["chatPolicies"]["audit"]["profileRequirements"]["inherit_profile"])

    @unittest.skipUnless(os.environ.get("AIXAND_TEST_CONDUCTOR_ROOT"),
                         "Set AIXAND_TEST_CONDUCTOR_ROOT to the built Conductor checkout")
    async def test_supervisor_reassigns_a_settled_delegation_and_observes_both_reports(self):
        sys.path.insert(0, str(BRIDGE.parents[2] / "mcps/orchestration/tests"))
        try:
            from carrier_support import start_carrier
        finally:
            sys.path.pop(0)
        await start_carrier(self, self.root)
        conductor = Path(os.environ["AIXAND_TEST_CONDUCTOR_ROOT"])
        self.enterContext(patch.dict(os.environ, {
            "SUITE_CONDUCTOR_CLI": str(conductor / "packages/orchestration/conversation/dist/cli.js"),
            "CONDUCTOR_STATE_DIR": str(self.root / "conductor"),
            "SUITE_CONDUCTOR_CHAT_ROUTE": "0",
        }))
        created = await self.chats.execute("command-create", {
            "key": "delegate-monitor", "title": "Delegation monitor", "instruction": "Fixture: replace delegated task.",
            "profile": "work", "delegationActions": ["assign", "reassign"],
        })
        identifier = created["monitor"]["id"]
        async with asyncio.timeout(35):
            while True:
                detail = await self.chats.execute("command-get", {"monitorId": identifier})
                if detail["monitor"]["state"] == "needs_input":
                    self.fail(f"Monitor needs input: {detail['monitor']['error']}")
                if detail["monitor"]["state"] == "completed":
                    break
                await asyncio.sleep(.15)
        self.assertEqual(detail["monitor"]["progress"], "The replacement report was observed.")
        actions = {}
        for item in detail["actions"]:
            body = await self.chats.execute("command-action", {"monitorId": identifier, "actionId": item["id"]})
            actions[item["tool"]] = json.loads(body["text"])["receipt"]
        first, replacement = actions["delegate_monitor_task"], actions["reassign_monitor_task"]
        self.assertNotEqual(first["assignmentId"], replacement["assignmentId"])
        self.assertNotEqual(first["attemptId"], replacement["attemptId"])
        self.assertEqual(first["ownerRoute"], replacement["ownerRoute"])
        reports = {}
        for item in detail["observations"]:
            if item["kind"] != "delegated_report":
                continue
            body = await self.chats.execute("command-evidence", {"monitorId": identifier, "evidenceId": item["evidenceId"]})
            evidence = json.loads(body["text"])
            reports[evidence["assignmentId"]] = evidence
        self.assertEqual(set(reports), {first["assignmentId"], replacement["assignmentId"]})
        self.assertTrue(all(report["result"]["carrierMessageId"] > 0 for report in reports.values()))

        cancelled = await self.chats.execute("command-create", {
            "key": "cancel-delegation-monitor", "title": "Cancellation monitor", "profile": "work",
            "instruction": "Fixture: cancel delegated task.", "delegationActions": ["assign", "cancel"],
        })
        identifier = cancelled["monitor"]["id"]
        async with asyncio.timeout(25):
            while True:
                detail = await self.chats.execute("command-get", {"monitorId": identifier})
                if detail["monitor"]["state"] == "needs_input":
                    break
                await asyncio.sleep(.15)
        self.assertEqual(detail["monitor"]["progress"], "The delegated attempt was cancelled.")
        actors = {}
        for item in detail["actions"]:
            body = await self.chats.execute("command-action", {"monitorId": identifier, "actionId": item["id"]})
            actors[item["tool"]] = json.loads(body["text"])["receipt"]
        self.assertEqual(actors["cancel_monitor_task"]["assignmentId"], actors["delegate_monitor_task"]["assignmentId"])
        self.assertEqual(actors["cancel_monitor_task"]["attemptId"], actors["delegate_monitor_task"]["attemptId"])

    @unittest.skipUnless(os.environ.get("AIXAND_TEST_CONDUCTOR_ROOT"),
                         "Set AIXAND_TEST_CONDUCTOR_ROOT to the built Conductor checkout")
    async def test_supervisor_recovers_a_queued_followup_after_restart_without_resending(self):
        conductor = Path(os.environ["AIXAND_TEST_CONDUCTOR_ROOT"])
        self.enterContext(patch.dict(os.environ, {
            "SUITE_CONDUCTOR_CLI": str(conductor / "packages/orchestration/conversation/dist/cli.js"),
            "CONDUCTOR_STATE_DIR": str(self.root / "conductor"),
        }))
        target = str(uuid.uuid4())
        await self.chats.execute("chat-create", {"key": target, "profile": "work"})
        await self.chats.execute("chat-send", {"chatId": target, "key": "begin-long-turn", "text": "tool-queue-demo"})
        record = self.chats.get(target)
        state = await self.chats.executions.execute("inspect_conversation", {"conversation_id": record["sdkExecutionId"]})
        turn = state["active_turn"]["turn_id"]
        dispatches = []
        original_owner = self.chats.supervision.owner

        async def drop_queue_reply(frame):
            name, args = frame["name"], frame["args"]
            if name == "inspect_execution_operation" and args["operation_id"] in dispatches:
                raise ConversationError("unavailable", "The queue receipt lookup is unavailable.")
            response = await original_owner(frame)
            if name == "queue_conversation_message":
                dispatches.append(args["operation_id"])
                raise ConversationError("unavailable", "The accepted queue reply was lost.", uncertain=True)
            return response

        self.chats.supervision.owner = drop_queue_reply
        created = await self.chats.execute("command-create", {
            "key": "queued-followup-monitor", "title": "Queued follow-up", "profile": "work",
            "instruction": "Fixture: queue follow-up\n" + json.dumps({"chatId": target, "turnId": turn}),
            "followUpChatIds": [target],
        })
        identifier = created["monitor"]["id"]
        async with asyncio.timeout(15):
            while True:
                waiting = (await self.chats.execute("command-get", {"monitorId": identifier}))["monitor"]
                if waiting["state"] == "needs_input":
                    break
                await asyncio.sleep(.15)
        self.assertEqual(waiting["error"], "A supervisor action has an unconfirmed outcome.")
        await self.chats.close()
        self.chats = self.new()
        restored_owner = self.chats.supervision.owner

        async def spy_restored_owner(frame):
            if frame["name"] == "queue_conversation_message":
                dispatches.append(frame["args"]["operation_id"])
            return await restored_owner(frame)

        self.chats.supervision.owner = spy_restored_owner
        await self.chats.restore()

        async with asyncio.timeout(25):
            while True:
                detail = await self.chats.execute("command-get", {"monitorId": identifier})
                if detail["monitor"]["state"] == "completed":
                    break
                await asyncio.sleep(.15)
        self.assertEqual(len(dispatches), 1)
        self.assertTrue(any(entry["kind"] == "checkpoint_recovered" for entry in detail["activity"]))
        self.assertEqual(detail["monitor"]["progress"], "The queued follow-up finished.")
        self.assertEqual(detail["monitor"]["evaluations"], 2)
        action = await self.chats.execute("command-action", {"monitorId": identifier, "actionId": detail["actions"][0]["id"]})
        receipt = json.loads(action["text"])["receipt"]
        observed = next(row for row in detail["observations"] if row["kind"] == "chat")
        body = await self.chats.execute("command-evidence", {"monitorId": identifier, "evidenceId": observed["evidenceId"]})
        report = json.loads(body["text"])
        self.assertEqual(report["item"]["queue_id"], receipt["queueId"])
        self.assertEqual(report["item"]["target_turn_id"], turn)
        self.assertNotEqual(report["result"]["turn_id"], turn)

    @unittest.skipUnless(os.environ.get("AIXAND_TEST_CONDUCTOR_ROOT"),
                         "Set AIXAND_TEST_CONDUCTOR_ROOT to the built Conductor checkout")
    async def test_existing_supervisor_chat_uses_monitor_scope_only_during_its_evaluation(self):
        conductor = Path(os.environ["AIXAND_TEST_CONDUCTOR_ROOT"])
        self.enterContext(patch.dict(os.environ, {
            "SUITE_CONDUCTOR_CLI": str(conductor / "packages/orchestration/conversation/dist/cli.js"),
            "CONDUCTOR_STATE_DIR": str(self.root / "conductor"),
            "SUITE_CONDUCTOR_CHAT_ROUTE": "0",
        }))
        directory = self.root / "existing-workspace"
        directory.mkdir()
        chat_id = str(uuid.uuid4())
        await self.chats.execute("chat-create", {"key": chat_id, "profile": "work", "suiteTools": True})
        created = await self.chats.execute("command-create", {
            "key": "selected-supervisor-scope", "title": "Scoped supervisor", "supervisorChatId": chat_id,
            "instruction": "Fixture: check supervisor scope\n" + str(directory),
        })
        identifier = created["monitor"]["id"]
        async with asyncio.timeout(15):
            while True:
                monitor = (await self.chats.execute("command-get", {"monitorId": identifier}))["monitor"]
                if monitor["state"] == "needs_input":
                    break
                await asyncio.sleep(.15)
        self.assertIsNone(monitor["error"])
        self.assertEqual(monitor["progress"], "Supervision scope enforced.")
        self.assertEqual(monitor["supervisorChatId"], chat_id)
        self.assertEqual(self.chats.projects.list_projects(), [])
        listed = await self.chats.execute("command-list", {})
        self.assertEqual([row["id"] for row in listed["monitors"]], [identifier])
        await self.chats.execute("chat-send", {
            "chatId": chat_id, "key": "normal-controller-turn", "text": "Fixture: use controller scope\n" + str(directory),
        })
        async with asyncio.timeout(12):
            while not self.chats.projects.list_projects():
                await asyncio.sleep(.10)
        self.assertEqual(self.chats.projects.list_projects()[0]["name"], "Controller workspace")

    async def test_historical_supervision_reads_the_quiesced_legacy_store_without_adopting_the_turn(self):
        import sqlite3

        path = self.root / "historical.sqlite3"
        identifier, event, run, workflow_id, other_monitor = (str(uuid.uuid4()) for _ in range(5))
        template = {"format": "aixand.workflow-graph", "version": 2, "workflow": {"body": {}}}
        evidence_id = str(uuid.uuid5(uuid.NAMESPACE_URL, "orchestration:command:" +
                                    json.dumps((identifier, event), sort_keys=True)))
        db = sqlite3.connect(path)
        try:
            with db:
                db.executescript("""
                    CREATE TABLE command_monitors(id TEXT PRIMARY KEY, record TEXT);
                    CREATE TABLE command_watches(id TEXT PRIMARY KEY, monitor TEXT, record TEXT);
                    CREATE TABLE command_events(id TEXT PRIMARY KEY, record TEXT);
                    CREATE TABLE command_wakeups(id TEXT PRIMARY KEY, monitor TEXT, event TEXT, state TEXT);
                    CREATE TABLE command_runs(id TEXT PRIMARY KEY, monitor TEXT, record TEXT);
                    CREATE TABLE command_activity(sequence INTEGER PRIMARY KEY, monitor TEXT, record TEXT);
                    CREATE TABLE command_actions(id TEXT PRIMARY KEY, monitor TEXT, run TEXT, signature TEXT, state TEXT, result TEXT);
                    CREATE TABLE command_evidence(id TEXT PRIMARY KEY, monitor TEXT, body TEXT);
                    CREATE TABLE command_workflows(id TEXT PRIMARY KEY, record TEXT NOT NULL);
                    CREATE TABLE command_workflow_runs(id TEXT PRIMARY KEY, monitor TEXT, record TEXT NOT NULL);
                """)
                db.execute("INSERT INTO command_monitors VALUES (?,?)", (identifier, json.dumps(
                    {"id": identifier, "title": "Old monitor", "instruction": "Review the report", "memory": "",
                     "state": "running", "currentRunId": run, "evidence": [event], "_creationSignature": "internal"}
                )))
                db.execute("INSERT INTO command_runs VALUES (?,?,?)", (run, identifier, json.dumps(
                    {"id": run, "state": "active", "chatId": "old-chat", "turnId": "old-turn", "prompt": "Private prompt"}
                )))
                db.execute("INSERT INTO command_activity VALUES (?,?,?)", (1, identifier, '{"text":"Report observed"}'))
                db.execute("INSERT INTO command_activity VALUES (?,?,?)", (4, other_monitor, '{"text":"Other monitor"}'))
                db.executemany("INSERT INTO command_activity VALUES (?,?,?)", (
                    (sequence, identifier, json.dumps({"text": f"Saved event {sequence}"}))
                    for sequence in range(6, 56)
                ))
                db.execute("INSERT INTO command_evidence VALUES (?,?,?)", (evidence_id, identifier, "Historical report"))
                db.execute("INSERT INTO command_workflows VALUES (?,?)", (workflow_id, json.dumps({
                    "id": workflow_id, "title": "Archived review", "revision": 4, "updatedAt": 400,
                    "workflow": template, "_lastRequest": "private-request",
                })))
                for key, owner, job, state in (
                    ("older-run", identifier, "JOB-archived", "accepted"),
                    ("pending-run", identifier, None, "submitting"),
                    ("separate-run", other_monitor, "JOB-separate", "accepted"),
                ):
                    row = {"state": state, "jobId": job, "submission": {
                        "key": key, "workflow": template, "inputs": {"note": "Recorded input"},
                        "metadata": {"agent_context": {"labels": {"private": "context"}}},
                    }}
                    db.execute("INSERT INTO command_workflow_runs VALUES (?,?,?)", (key, owner, json.dumps(row)))
        finally:
            db.close()
        self.enterContext(patch.dict(os.environ, {
            "SUITE_SUPERVISION_LEGACY_DATABASE": str(path), "SUITE_CONDUCTOR_CLI": "",
        }))
        before = path.read_bytes()
        available = await self.chats.execute("command-list", {})
        self.assertTrue(available["legacyAvailable"])
        history = await self.chats.execute("command-list", {"legacy": True})
        self.assertEqual(history["monitors"][0]["id"], identifier)
        opened = await self.chats.execute("command-get", {"monitorId": identifier})
        self.assertTrue(opened["monitor"]["legacyReadOnly"])
        self.assertNotIn("_creationSignature", opened["monitor"])
        self.assertEqual(opened["execution"]["turnId"], "old-turn")
        self.assertNotIn("prompt", opened["execution"])
        self.assertEqual([item["sequence"] for item in opened["activity"]], list(range(6, 56)))
        self.assertEqual(opened["nextActivityBefore"], 6)
        self.assertEqual(await self.chats.execute("command-activity", {
            "monitorId": identifier, "before": 6, "limit": 2, "legacy": True,
        }), {"entries": [{"sequence": 1, "text": "Report observed"}], "nextBefore": None})
        self.assertEqual(await self.chats.execute("command-activity", {
            "monitorId": identifier, "after": 0, "limit": 2, "legacy": True,
        }), {"entries": [{"sequence": 1, "text": "Report observed"},
                         {"sequence": 6, "text": "Saved event 6"}], "nextAfter": 6})
        self.assertEqual((await self.chats.execute("command-evidence", {
            "monitorId": identifier, "evidenceId": event,
        }))["text"], "Historical report")
        definitions = await self.chats.execute("command-workflows", {"legacy": True})
        self.assertEqual(definitions["workflows"], [
            {"id": workflow_id, "title": "Archived review", "revision": 4, "updatedAt": 400, "legacyReadOnly": True},
        ])
        saved = await self.chats.execute("command-workflow-get", {"legacy": True, "workflowId": workflow_id, "revision": 4})
        self.assertEqual(saved["workflow"], template)
        self.assertNotIn("_lastRequest", saved)
        self.assertNotIn("reference", saved)
        with self.assertRaises(ConversationError) as missing_revision:
            await self.chats.execute("command-workflow-get", {"legacy": True, "workflowId": workflow_id, "revision": 3})
        self.assertEqual(missing_revision.exception.code, "not_found")
        self.assertEqual([item["key"] for item in opened["workflowHistory"]["runs"]], ["pending-run", "older-run"])
        page = await self.chats.execute("command-workflow-run-history", {"monitorId": identifier, "limit": 1})
        self.assertEqual(page["runs"], [{"key": "pending-run", "jobId": None, "state": "submitting"}])
        previous = await self.chats.execute("command-workflow-run-history", {"monitorId": identifier, "before": page["nextBefore"], "limit": 1})
        self.assertEqual(previous["runs"], [{"key": "older-run", "jobId": "JOB-archived", "state": "accepted"}])
        self.assertIsNone(previous["nextBefore"])
        archived = await self.chats.execute("command-workflow-run-get", {"monitorId": identifier, "runKey": "older-run"})
        archived = json.loads(archived["text"])
        self.assertEqual(archived["submission"]["inputs"], {"note": "Recorded input"})
        self.assertNotIn("metadata", archived["submission"])
        with self.assertRaises(ConversationError) as other_run:
            await self.chats.execute("command-workflow-run-get", {"monitorId": identifier, "runKey": "separate-run"})
        self.assertEqual(other_run.exception.code, "not_found")
        with self.assertRaises(ConversationError) as error:
            await self.chats.execute("command-resume", {"monitorId": identifier, "key": "resume-old"})
        self.assertEqual(error.exception.code, "legacy_read_only")
        self.assertEqual(path.read_bytes(), before)

    @unittest.skipUnless(os.environ.get("AIXAND_TEST_CONDUCTOR_ROOT"),
                         "Set AIXAND_TEST_CONDUCTOR_ROOT to the built Conductor checkout")
    async def test_conductor_adopts_legacy_suite_assignment_with_its_recorded_parent(self):
        sys.path.insert(0, str(BRIDGE.parents[2] / "mcps/orchestration/tests"))
        try:
            from carrier_support import start_carrier
        finally:
            sys.path.pop(0)

        conductor = Path(os.environ["AIXAND_TEST_CONDUCTOR_ROOT"])
        self.enterContext(patch.dict(os.environ, {
            "SUITE_CONDUCTOR_CLI": str(conductor / "packages/orchestration/conversation/dist/cli.js"),
            "CONDUCTOR_STATE_DIR": str(self.root / "conductor"),
            "SUITE_CONDUCTOR_CHAT_ROUTE": "0",
        }))
        await start_carrier(self, self.root)
        legacy = await self.create()
        await self.chats.execute("chat-create", {"key": "other", "profile": "work"})
        retained_parent = self.chats.get(legacy["id"])
        parent_id = retained_parent["sdkExecutionId"]
        retained_parent.pop("startupOperation")
        self.chats.save(retained_parent)
        source = {"operation_id": "legacy-assignment", "provider": "codex", "environment_id": "fixture-env",
                  "cwd": str(self.root), "instruction": "Produce a retained report."}
        tool = "delegate_conversation_task"
        owner_operation = self.chats.tools.claim(legacy["id"], tool, source)
        original = await self.chats.executions.execute(tool, {**source, "operation_id": owner_operation})
        self.assertEqual(original["status"], "completed", original)
        task = original["result"]
        self.chats.tools.own(legacy["id"], "task", task["task_id"])
        async with asyncio.timeout(10):
            while True:
                accepted = await self.chats.executions.execute("get_delegated_task", {"task_id": task["task_id"]})
                if accepted.get("carrier_receipt", {}).get("acknowledged"):
                    break
                await asyncio.sleep(0.05)
        count = len(self.launches)
        os.environ["SUITE_CONDUCTOR_CHAT_ROUTE"] = "1"
        identity = {"assignmentId": task["task_id"]}
        command = {**identity, "attemptId": task["attempt_id"], "operationId": "adopt-legacy-task",
                   "sourceOperationId": source["operation_id"]}

        async def delegation(name, chat="created", **fields):
            return await self.chats.execute("chat-delegation", {
                "chatId": chat, "command": {"name": name, **fields},
            })

        with self.assertRaises(ConversationError) as other_chat:
            await delegation("adopt", "other", **command)
        self.assertEqual(other_chat.exception.code, "not_found")
        adopted = await delegation("adopt", **command)
        self.assertEqual(adopted["status"], "completed")
        self.assertEqual(adopted["parentConversationId"], parent_id)
        self.assertEqual(adopted["childConversationId"], task["execution_id"])
        self.assertEqual(adopted["turnId"], task["turn_id"])
        self.assertEqual(len(self.launches), count)
        self.assertNotIn("conductor", self.chats.get(legacy["id"]))
        report = await delegation("result", **identity)
        self.assertEqual(report["result"]["carrierMessageId"], accepted["carrier_receipt"]["message_id"])
        self.assertEqual(report["result"]["report"], accepted["result"]["report"])
        self.assertIsNone(await delegation("parent-notification", **identity))

        await self.chats.close()
        self.chats = self.new()
        os.environ["CONDUCTOR_STATE_DIR"] = str(self.root / "different-state")
        self.assertEqual(await delegation("result", **identity), report)
        self.assertEqual(await delegation("adopt", **command), adopted)
        await delegation("notify-parent", **identity)
        async with asyncio.timeout(10):
            while True:
                notification = await delegation("parent-notification", **identity)
                if notification["status"] == "completed":
                    break
                await asyncio.sleep(0.05)
        self.assertEqual(notification["parentConversationId"], parent_id)
        self.assertEqual(len(self.launches), count)
        self.assertFalse((self.root / "different-state").exists())

    @unittest.skipUnless(os.environ.get("AIXAND_TEST_CONDUCTOR_ROOT"),
                         "Set AIXAND_TEST_CONDUCTOR_ROOT to the built Conductor checkout")
    async def test_conductor_cutover_and_rollback_preserve_existing_chat_and_pending_operations(self):
        import sqlite3
        from application.services import conductor_conversation

        conductor = Path(os.environ["AIXAND_TEST_CONDUCTOR_ROOT"])
        state = self.root / "conductor"
        environment = {
            "SUITE_CONDUCTOR_CLI": str(conductor / "packages/orchestration/conversation/dist/cli.js"),
            "SUITE_CONDUCTOR_OPERATIONS_CLI": str(conductor / "packages/orchestration/operation-management/dist/cli.js"),
            "CONDUCTOR_STATE_DIR": str(state),
            "SUITE_CONDUCTOR_CHAT_ROUTE": "0",
        }
        with patch.dict(os.environ, environment):
            async def activity(chat_id, action, **query):
                return await self.chats.execute(
                    "chat-activity", {"chatId": chat_id, "action": action, "query": query},
                )

            legacy = await self.create()
            original = self.chats.get(legacy["id"])["sdkExecutionId"]
            self.assertNotIn("conductor", self.chats.get(legacy["id"]))
            previous_turn = await self.chats.execute(
                "chat-send", {"chatId": legacy["id"], "key": "legacy-turn", "text": "hold"},
            )
            legacy_operations = (await activity(legacy["id"], "list"))["operations"]
            legacy_send = next(op for op in legacy_operations if op["key"] == "suite:chat-send:legacy-turn")
            self.assertEqual(legacy_send["phase"], "accepted")
            self.assertEqual(next(link["target"]["id"] for link in legacy_send["links"]
                                  if link["relation"] == "turn"), previous_turn["turnId"])

            async def drop_after_dispatch(connection, dispatch, *, multiple=False):
                async def lose_reply(request):
                    await dispatch(request)
                    raise OSError("Fixture lost the owner reply")
                await serve_receipt(connection, lose_reply, multiple=multiple)

            serve_receipt = conductor_conversation.serve_receipt
            launch = {"key": "conductor-chat", "profile": "work", "mode": "chat", "permissionMode": "workspace-write"}
            os.environ["SUITE_CONDUCTOR_CHAT_ROUTE"] = "1"
            with patch.object(conductor_conversation, "serve_receipt", side_effect=drop_after_dispatch):
                with self.assertRaises(ConversationError) as lost:
                    await self.chats.execute("chat-create", launch)
                self.assertTrue(lost.exception.uncertain)
            self.assertEqual(len(self.launches), 2)
            self.assertEqual(self.route_start_settings[-1]["access"]["sandbox"], "workspace-write")
            self.assertTrue(self.chats.get(launch["key"])["conductor"])

            await self.chats.close()
            self.chats = self.new()
            os.environ["SUITE_CONDUCTOR_CHAT_ROUTE"] = "0"
            # A configuration rollback affects new admissions. Retained keys use their recorded journal.
            os.environ["CONDUCTOR_STATE_DIR"] = str(self.root / "another-state")
            created = await self.chats.execute("chat-create-status", {"key": launch["key"]})
            self.assertTrue(created["sessionConfirmed"])
            self.assertEqual((await self.chats.execute("chat-create", launch))["id"], launch["key"])
            self.assertEqual(len(self.launches), 2)
            self.assertEqual(self.chats.get(legacy["id"])["sdkExecutionId"], original)
            old_chat = await self.chats.execute("chat-open", {"chatId": legacy["id"]})
            self.assertEqual(old_chat["turnId"], previous_turn["turnId"])

            send = {"chatId": launch["key"], "key": "conductor-turn", "text": "hold"}
            # Lose the reply after the SDK commits the send but before the
            # execution wrapper can persist its completed receipt.
            with patch.object(conductor_conversation, "serve_receipt", side_effect=drop_after_dispatch), \
                    patch.object(self.chats.executions, "finish", side_effect=lambda receipt: receipt):
                with self.assertRaises(ConversationError) as lost:
                    await self.chats.execute("chat-send", send)
                self.assertTrue(lost.exception.uncertain)
            page = await activity(launch["key"], "list")
            send_view = next(op for op in page["operations"] if op["key"] == "suite:chat-send:conductor-turn")
            self.assertEqual(send_view["phase"], "uncertain")
            inspected = await activity(launch["key"], "inspect", id=send_view["id"])
            self.assertEqual(inspected["phase"], "accepted")
            self.assertEqual(inspected["id"], send_view["id"])
            self.assertTrue(any(link["relation"] == "turn" for link in inspected["links"]))
            with self.assertRaises(ConversationError) as foreign:
                await activity(legacy["id"], "inspect", id=send_view["id"])
            self.assertEqual(foreign.exception.code, "not_found")
            sent = await self.chats.execute("chat-send", send)
            self.assertEqual((await self.chats.execute("chat-send", send))["turnId"], sent["turnId"])
            steered = await self.chats.execute("chat-steer", {
                "chatId": launch["key"], "key": "conductor-steer", "expectedTurnId": sent["turnId"],
                "text": "Follow the revised instructions",
            })
            self.assertEqual(steered["turnId"], sent["turnId"])
            queued = await self.chats.execute("chat-queue", {
                "chatId": launch["key"], "key": "conductor-queue", "text": "Run after the active turn",
            })
            self.assertEqual([message["text"] for message in queued["queue"]["messages"]], ["Run after the active turn"])
            await self.chats.execute("chat-interrupt", {
                "chatId": launch["key"], "key": "conductor-interrupt", "expectedTurnId": sent["turnId"],
            })
            settled = await activity(launch["key"], "wait", id=send_view["id"],
                                     condition="settled", timeoutMs=3000)
            self.assertFalse(settled["timedOut"], settled)
            result = await activity(launch["key"], "result", id=send_view["id"])
            self.assertIsNotNone(result["result"], result)
            self.assertEqual(result["result"]["turn_id"], sent["turnId"])
            self.assertTrue(result["operation"]["settled"])
            events = await activity(launch["key"], "events", id=send_view["id"])
            self.assertGreater(len(events["events"]), 1)
            owner_events = await activity(launch["key"], "owner-events", id=send_view["id"], limit=1)
            self.assertLessEqual(len(owner_events["page"]["entries"]), 1)
            self.assertEqual(owner_events["page"]["schema"], "conversation-manager/history-1")
            with self.assertRaises(ConversationError) as unsupported:
                await activity(legacy["id"], "cancel", id=legacy_send["id"], key="activity-cancel", expectedRevision=legacy_send["revision"])
            self.assertEqual(unsupported.exception.code, "unsupported")
            with patch.dict(os.environ, {"SUITE_CONDUCTOR_OPERATION_CONTROLS": "1"}):
                legacy_current = await activity(legacy["id"], "inspect", id=legacy_send["id"])
                request = dict(id=legacy_send["id"], key="activity-cancel", expectedRevision=legacy_current["revision"])
                cancelled = await activity(legacy["id"], "cancel", **request)
                self.assertEqual(cancelled["receipt"]["state"], "acknowledged", cancelled)
                repeated = await activity(legacy["id"], "cancel", **request)
                self.assertEqual(repeated["receipt"], cancelled["receipt"])
                history = await activity(legacy["id"], "controls", id=legacy_send["id"])
                self.assertEqual(len(history["controls"]), 1)
                self.assertEqual(history["controls"][0]["receipt"], cancelled["receipt"])
            rolled_back = await self.create()
            self.assertNotIn("conductor", self.chats.get(rolled_back["id"]))
            self.assertFalse((self.root / "another-state").exists())
            with closing(sqlite3.connect(state / "conversations.sqlite3")) as journal:
                self.assertEqual(journal.execute(
                    "SELECT operation_id, status FROM conversation_operations ORDER BY rowid",
                ).fetchall(), [
                    ("suite-create:conductor-chat", "completed"),
                    ("suite:chat-send:conductor-turn", "completed"),
                    ("suite:chat-steer:conductor-steer", "completed"),
                    ("suite:chat-queue:conductor-queue", "completed"),
                    ("suite:chat-interrupt:conductor-interrupt", "completed"),
                ])

    @unittest.skipUnless(os.environ.get("AIXAND_TEST_CONDUCTOR_ROOT"),
                         "Set AIXAND_TEST_CONDUCTOR_ROOT to the built Conductor checkout")
    async def test_conductor_returns_one_carrier_report_notification_to_the_exact_suite_parent(self):
        from application.services import conductor_conversation
        sys.path.insert(0, str(BRIDGE.parents[2] / "mcps/orchestration/tests"))
        try:
            from carrier_support import start_carrier
        finally:
            sys.path.pop(0)

        conductor = Path(os.environ["AIXAND_TEST_CONDUCTOR_ROOT"])
        self.enterContext(patch.dict(os.environ, {
            "SUITE_CONDUCTOR_CLI": str(conductor / "packages/orchestration/conversation/dist/cli.js"),
            "CONDUCTOR_STATE_DIR": str(self.root / "conductor"),
            "SUITE_CONDUCTOR_CHAT_ROUTE": "1",
        }))
        await start_carrier(self, self.root)
        await self.create(permissionMode="workspace-write")
        await self.chats.execute("chat-create", {"key": "other", "profile": "work"})

        async def delegation(name, chat="created", **fields):
            return await self.chats.execute("chat-delegation", {
                "chatId": chat, "command": {"name": name, **fields},
            })

        async def ready(read, predicate):
            async with asyncio.timeout(10):
                while True:
                    observed = await read()
                    if predicate(observed):
                        return observed
                    await asyncio.sleep(0.05)

        busy = await self.send("question")
        waiting = await ready(
            lambda: self.chats.execute("chat-open", {"chatId": "created"}),
            lambda view: view["requests"],
        )
        # The same caller key can name a chat launch and a delegation in their respective journals.
        operation_id = self.chats.get("created")["startupOperation"]
        assigned = await delegation("assign", operationId=operation_id, objective="Summarize status")
        self.assertEqual(assigned["status"], "completed", assigned)
        self.assertEqual(assigned["parentConversationId"], self.chats.get("created")["sdkExecutionId"])
        self.assertEqual(self.route_start_settings[-1]["access"]["sandbox"], "workspace-write")
        self.assertEqual(await delegation("operation", operationId=operation_id), assigned)
        identity = {"assignmentId": assigned["assignmentId"]}
        report = await ready(lambda: delegation("result", **identity), lambda row: row["result"])
        with self.assertRaises(ConversationError) as denied:
            await delegation("notify-parent", "other", **identity)
        self.assertEqual(denied.exception.code, "not_found")

        serve_receipt = conductor_conversation.serve_receipt

        async def lose_queue_reply(connection, dispatch, **options):
            async def lose_after_commit(request):
                result = await dispatch(request)
                if request.get("name") == "queue_conversation_followup":
                    raise EOFError("Fixture lost the queue reply")
                return result
            await serve_receipt(connection, lose_after_commit, **options)

        with patch.object(conductor_conversation, "serve_receipt", side_effect=lose_queue_reply):
            lost = await delegation("notify-parent", **identity)
        self.assertEqual(lost["status"], "uncertain")
        await self.chats.close()
        self.chats = self.new()
        recovered = await delegation("parent-notification", **identity)
        self.assertEqual(recovered["status"], "accepted", recovered)
        self.assertEqual(recovered["queueState"], "queued")
        queue = (await self.chats.execute("chat-open", {"chatId": "created"}))["queue"]
        self.assertTrue(queue["paused"])
        self.assertEqual(recovered["notificationId"], lost["notificationId"])
        self.assertEqual(recovered["carrierMessageId"], report["result"]["carrierMessageId"])
        self.assertEqual((await delegation("notify-parent", **identity))["queueId"], recovered["queueId"])

        await self.chats.execute("chat-answer", {
            "key": "answer-for-handoff", "chatId": "created",
            "requestId": waiting["requests"][0]["requestId"], "answers": {"choice": "chosen"},
        })
        await self.chats.execute("chat-queue-resume", {"key": "resume-handoff", "chatId": "created"})
        completed = await ready(
            lambda: delegation("parent-notification", **identity),
            lambda receipt: receipt["status"] == "completed",
        )
        self.assertEqual(completed["queueId"], recovered["queueId"])
        self.assertNotEqual(completed["parentTurnId"], busy["turnId"])
        view = await self.chats.execute("chat-open", {"chatId": "created"})
        notices = [item for item in view["items"] if item["type"] == "userMessage"
                   and item["text"].startswith("Delegation report ready.")]
        self.assertEqual(len(notices), 1, [(item["id"], item["turnId"]) for item in notices])
        self.assertEqual(notices[0]["turnId"], completed["parentTurnId"])
        self.assertIn(assigned["attemptId"], notices[0]["text"])
        self.assertEqual(await delegation("notify-parent", **identity), completed)
        self.assertEqual(await delegation("result", **identity), report)

        held = await delegation("assign", operationId="suite-hold", objective="hold")
        request = {"operationId": "suite-cancel-exact", "assignmentId": held["assignmentId"],
                   "attemptId": held["attemptId"]}
        with self.assertRaises(ConversationError) as cross_chat:
            await delegation("cancel", "other", **request)
        self.assertEqual(cross_chat.exception.code, "not_found")
        await delegation("cancel", **request)
        stopped = await ready(
            lambda: delegation("cancellation", operationId=request["operationId"]),
            lambda receipt: receipt["assignmentStatus"] == "cancelled",
        )
        self.assertEqual(stopped["turnId"], held["turnId"])
        self.assertEqual(stopped["childConversationId"], held["childConversationId"])
        self.assertEqual(await delegation("result", **identity), report)

    @unittest.skipUnless(os.environ.get("AIXAND_TEST_CONDUCTOR_ROOT") and os.name == "posix",
                         "Set AIXAND_TEST_CONDUCTOR_ROOT to the built Conductor checkout")
    async def test_parent_chat_answers_only_its_delegated_worker_approvals_after_restart(self):
        sys.path.insert(0, str(BRIDGE.parents[2] / "mcps/orchestration/tests"))
        try:
            from carrier_support import start_carrier
        finally:
            sys.path.pop(0)

        conductor = Path(os.environ["AIXAND_TEST_CONDUCTOR_ROOT"])
        self.enterContext(patch.dict(os.environ, {
            "SUITE_CONDUCTOR_CLI": str(conductor / "packages/orchestration/conversation/dist/cli.js"),
            "CONDUCTOR_STATE_DIR": str(self.root / "conductor"),
            "SUITE_CONDUCTOR_CHAT_ROUTE": "1",
        }))
        await start_carrier(self, self.root)
        await self.create()
        await self.chats.execute("chat-create", {"key": "unrelated", "profile": "work"})

        async def assign(operation, objective):
            return await self.chats.execute("chat-delegation", {
                "chatId": "created",
                "command": {"name": "assign", "operationId": operation, "objective": objective},
            })

        async def pending(chat="created"):
            result = await self.chats.execute("chat-delegated-approvals", {"chatId": chat})
            return result["approvals"]

        question = await assign("worker-question", "question")
        for choice, expected in (("allow_once", "approved"), ("reject_once", "denied")):
            assignment = await assign(expected, "permission")
            child_id = assignment["childConversationId"]
            async with asyncio.timeout(10):
                while not (approvals := await pending()):
                    await asyncio.sleep(0.05)
            self.assertEqual([row["childChatId"] for row in approvals], [child_id])
            self.assertEqual(await pending("unrelated"), [])
            await self.chats.close()
            self.chats = self.new()
            self.assertEqual(await pending(), approvals)

            request = approvals[0]["request"]
            request_id = request["requestId"]
            option = next(row["optionId"] for row in request["params"]["choices"] if row["kind"] == choice)
            with self.assertRaises(ConversationError):
                await self.chats.execute("chat-answer", {
                    "key": "wrong-target-" + expected, "chatId": "unrelated", "requestId": request_id,
                    "response": {"outcome": "selected", "option_id": option},
                })
            await self.chats.execute("chat-answer", {
                "key": expected, "chatId": child_id, "requestId": request_id,
                "response": {"outcome": "selected", "option_id": option},
            })
            self.assertEqual(await pending(), [])
            async with asyncio.timeout(10):
                while True:
                    view = await self.chats.execute("chat-open", {"chatId": child_id})
                    if view["status"] == "completed":
                        self.assertIn(expected, " ".join(item.get("text", "") for item in view["items"]))
                        break
                    await asyncio.sleep(0.05)

        view = await self.chats.execute("chat-open", {"chatId": question["childConversationId"]})
        self.assertEqual(len(view["requests"]), 1)

    @unittest.skipUnless(os.environ.get("AIXAND_TEST_CONDUCTOR_ROOT"),
                         "Set AIXAND_TEST_CONDUCTOR_ROOT to the built Conductor checkout")
    async def test_conductor_resumes_opted_in_parent_delivery_after_suite_restart(self):
        import sqlite3
        sys.path.insert(0, str(BRIDGE.parents[2] / "mcps/orchestration/tests"))
        try:
            from carrier_support import start_carrier
        finally:
            sys.path.pop(0)

        conductor = Path(os.environ["AIXAND_TEST_CONDUCTOR_ROOT"])
        journal = self.root / "conductor"
        self.enterContext(patch.dict(os.environ, {
            "SUITE_CONDUCTOR_CLI": str(conductor / "packages/orchestration/conversation/dist/cli.js"),
            "CONDUCTOR_STATE_DIR": str(journal),
            "SUITE_CONDUCTOR_CHAT_ROUTE": "1",
        }))
        await start_carrier(self, self.root)
        await self.create()

        async def delegation(name, **fields):
            return await self.chats.execute("chat-delegation", {
                "chatId": "created", "command": {"name": name, **fields},
            })

        async def drain_notification_routes():
            async with asyncio.timeout(10):
                while self.chats.db.execute("SELECT 1 FROM suite_delegation_notification_routes").fetchone():
                    await asyncio.sleep(0.05)

        busy = await self.send("question")
        async with asyncio.timeout(10):
            while not (waiting := await self.chats.execute("chat-open", {"chatId": "created"}))["requests"]:
                await asyncio.sleep(0.05)

        # Interrupt Suite after Carrier accepts the result and before a sweep runs.
        with patch.object(self.chats.delegation_notifications, "start"):
            opted = await delegation("assign", operationId="auto", objective="Summarize", notifyParent=True)
            manual_only = await delegation("assign", operationId="manual", objective="Summarize", notifyParent=False)
            identity = {"assignmentId": opted["assignmentId"]}
            for assignment_id in (opted["assignmentId"], manual_only["assignmentId"]):
                async with asyncio.timeout(10):
                    while not (await delegation("result", assignmentId=assignment_id))["result"]:
                        await asyncio.sleep(0.05)
            self.assertIsNone(await delegation("parent-notification", **identity))
        await self.chats.close()
        self.chats = self.new()

        automatic_queued = asyncio.Event()
        release_auto = asyncio.Event()
        operation_ids = []
        execute = self.chats.executions.execute

        async def collide(name, args, **options):
            result = await execute(name, args, **options)
            if name == "queue_conversation_followup":
                operation_ids.append(args["operation_id"])
                automatic_queued.set()
                await release_auto.wait()
            return result

        with patch.object(self.chats.executions, "execute", side_effect=collide):
            await self.chats.restore()
            try:
                async with asyncio.timeout(10):
                    await automatic_queued.wait()
                    manual = await delegation("notify-parent", **identity)
            finally:
                release_auto.set()
        self.assertEqual(manual["status"], "accepted", manual)
        self.assertEqual(operation_ids, [manual["notificationId"]])
        self.assertIsNone(await delegation("parent-notification", assignmentId=manual_only["assignmentId"]))

        await self.chats.execute("chat-answer", {
            "key": "answer-for-auto", "chatId": "created",
            "requestId": waiting["requests"][0]["requestId"], "answers": {"choice": "chosen"},
        })
        queued = (await self.chats.execute("chat-open", {"chatId": "created"}))["queue"]
        self.assertTrue(queued["paused"])
        self.assertEqual([item["id"] for item in queued["messages"]], [manual["queueId"]])
        await self.chats.execute("chat-queue-resume", {"key": "resume-auto", "chatId": "created"})

        # Wait on the background journal update without asking the API to reconcile.
        await drain_notification_routes()
        with closing(sqlite3.connect(journal / "conversations.sqlite3")) as db:
            deliveries = db.execute(
                "SELECT assignment_id, status, turn_id FROM conversation_operations WHERE kind = 'parent-notification'",
            ).fetchall()
        [(assignment_id, status, receiving_turn)] = deliveries
        self.assertEqual((assignment_id, status), (opted["assignmentId"], "completed"))
        self.assertTrue(receiving_turn)
        self.assertNotEqual(receiving_turn, busy["turnId"])
        self.assertEqual((await delegation("notify-parent", **identity))["parentTurnId"], receiving_turn)
        view = await self.chats.execute("chat-open", {"chatId": "created"})
        notices = [item for item in view["items"] if item["type"] == "userMessage"
                   and item["text"].startswith("Delegation report ready.")]
        self.assertEqual([item["turnId"] for item in notices], [receiving_turn])

        fresh = await delegation("assign", operationId="live-auto", objective="Summarize again", notifyParent=True)
        await drain_notification_routes()
        with closing(sqlite3.connect(journal / "conversations.sqlite3")) as db:
            status, turn_id = db.execute(
                "SELECT status, turn_id FROM conversation_operations WHERE kind = 'parent-notification' AND assignment_id = ?",
                (fresh["assignmentId"],),
            ).fetchone()
        self.assertEqual(status, "completed")
        self.assertTrue(turn_id)
        self.assertNotEqual(turn_id, receiving_turn)

        replacement = await delegation("reassign", operationId="suite-replacement",
                                       assignmentId=fresh["assignmentId"], attemptId=fresh["attemptId"],
                                       objective="Summarize the replacement work")
        self.assertEqual(replacement["status"], "completed", replacement)
        self.assertEqual(replacement["parentConversationId"], fresh["parentConversationId"])
        self.assertNotEqual(replacement["attemptId"], fresh["attemptId"])
        lineage = await delegation("lineage", assignmentId=replacement["assignmentId"])
        self.assertEqual(lineage["previous"]["assignmentId"], fresh["assignmentId"])
        await drain_notification_routes()
        delivered = await delegation("parent-notification", assignmentId=replacement["assignmentId"])
        self.assertEqual(delivered["status"], "completed")
        self.assertEqual(delivered["parentConversationId"], fresh["parentConversationId"])

    async def test_connect_device_registry_is_routed_without_starting_remote_work(self):
        if importlib.util.find_spec('aixand_connect') is None:
            self.skipTest('Aixand Connect is missing from the test environment')
        self.assertEqual(await self.chats.execute('connect-devices', {}), {
            'configured': False, 'apiUrl': 'https://api.netbird.io/api', 'inventoryError': None,
            'devices': [], 'remoteOperationsAvailable': False, 'managedChatAvailable': True,
        })
        self.assertFalse(self.launches)
        with self.assertRaisesRegex(ConversationError, 'unavailable'):
            await self.chats.execute('connect-project-targets', {})

    async def test_saved_project_file_delivery_reconciles_and_restores_in_chat(self):
        if importlib.util.find_spec('aixand_connect') is None:
            self.skipTest('Aixand Connect is missing from the test environment')
        from threading import Thread
        from aixand_connect.companion import Receiver, Server
        from aixand_connect.protocol import ConnectError, request
        from aixand_connect.service import Connect

        project_path = self.root / 'project'
        project_path.mkdir()
        data = b'fixture data' * 32768
        (project_path / 'build.zip').write_bytes(data)
        receiver = Receiver(self.root / 'companion', self.root / 'received')
        server = Server(('127.0.0.1', 0), receiver)
        thread = Thread(target=server.serve_forever)
        thread.start()
        peer = dict(id='fixture', name='Windows fixture', ip='127.0.0.1', connected=True)

        async def settle(args):
            sent = await self.chats.execute('connect-send', args)
            await self.chats.device_connections.tasks[sent['id']]
            rows = await self.chats.execute('connect-transfers', {'chatId': args['chatId']})
            return next(row for row in rows['transfers'] if row['id'] == sent['id'])

        def lose_receipt(*args, **kwargs):
            if args[3] == 'GET' and args[4].startswith('/v1/transfers/'):
                raise OSError('Connection lost')
            return request(*args, **kwargs)

        try:
            self.chats.device_connections = Connect(self.chats.db, self.events.append, self.chats.get,
                                                    peers_fetch=lambda *_: [peer], allow_loopback=True)
            await self.chats.execute('connect-configure', dict(apiUrl='https://example.test/api', token='fixture-api-token'))
            pair = await self.chats.execute('connect-pair', dict(key=str(uuid.uuid4()), peerId=peer['id'],
                name=peer['name'], port=server.server_port, code=receiver.pairing_code()))
            project = await self.chats.execute('project-create', dict(name='Builds', path=str(project_path)))
            chat = await self.create(projectId=project['id'])
            self.assertTrue(chat['fileTransfersAvailable'])
            args = dict(chatId=chat['id'], key=str(uuid.uuid4()), deviceId=pair['id'], path='build.zip')

            with self.assertRaisesRegex(ConnectError, 'inside'):
                await self.chats.execute('connect-send', {**args, 'path': '../build.zip'})
            with patch('aixand_connect.service.response_json', side_effect=OSError('Lost upload response')), \
                    patch('aixand_connect.service.request', side_effect=lose_receipt):
                row = await settle(args)
            self.assertEqual(row['status'], 'uncertain')
            self.assertEqual((await self.chats.execute('connect-send', args))['id'], row['id'])
            with self.assertRaisesRegex(ConversationError, 'pending file transfers'):
                await self.chats.execute('chat-delete', dict(chatId=chat['id'], key=str(uuid.uuid4())))
            with self.assertRaisesRegex(ConnectError, 'unconfirmed'):
                await self.chats.execute('connect-send', {**args, 'key': str(uuid.uuid4())})

            receipt = await self.chats.execute('connect-check', dict(chatId=chat['id'], transferId=row['id']))
            self.assertEqual(receipt['status'], 'completed')
            self.assertEqual(receipt['sha256'], hashlib.sha256(data).hexdigest())
            self.assertEqual(Path(receipt['destination']).read_bytes(), data)
            reopened = await self.chats.execute('chat-open', dict(chatId=chat['id']))
            self.assertEqual(reopened['transfers'], [receipt])
            self.assertTrue(any(event.get('transfer', {}).get('status') == 'sending' for event in self.events))

            (project_path / 'build.zip').write_bytes(b'different file with the same name')
            collision = await settle({**args, 'key': str(uuid.uuid4())})
            self.assertEqual(collision['status'], 'failed')
            self.assertIn('already exists', collision['error'])
            self.assertEqual(Path(receipt['destination']).read_bytes(), data)

            pending = await self.chats.execute('connect-send', {**args, 'key': str(uuid.uuid4()), 'name': 'cancel.zip'})
            self.assertEqual((await self.chats.execute('connect-cancel', dict(chatId=chat['id'], transferId=pending['id'])))['status'], 'cancelling')
            await self.chats.device_connections.tasks[pending['id']]
            self.assertFalse((receiver.root / 'cancel.zip').exists())
            reopened = await self.chats.execute('chat-open', dict(chatId=chat['id']))
            self.assertEqual(reopened['transfers'][0]['status'], 'cancelled')
        finally:
            await self.chats.device_connections.close()
            await asyncio.to_thread(server.shutdown)
            thread.join()
            server.server_close()
            receiver.close()

    async def test_project_copy_reconciles_the_existing_workspace_after_restart(self):
        if importlib.util.find_spec('aixand_connect') is None:
            self.skipTest('Aixand Connect is missing from the test environment')
        from threading import Thread
        from aixand_connect.companion import Receiver, Server
        from aixand_connect.protocol import ConnectError
        from aixand_connect.service import Connect

        local = self.root / 'project'
        local.mkdir()
        remote = self.root / 'remote'
        remote.mkdir()
        (local / 'included.txt').write_text('current source')
        (local / '.env').write_text('excluded value')
        (local / 'node_modules').mkdir()
        (local / 'node_modules' / 'dependency').touch()
        receiver = Receiver(self.root / 'companion', self.root / 'received', project_roots=[remote])
        server = Server(('127.0.0.1', 0), receiver)
        thread = Thread(target=server.serve_forever)
        thread.start()
        peer = dict(id='fixture', name='Companion fixture', ip='127.0.0.1', connected=True)

        def connect():
            return Connect(self.chats.db, self.events.append, self.chats.get,
                           peers_fetch=lambda *_: [peer], allow_loopback=True)

        try:
            transport = self.chats.device_connections = connect()
            await self.chats.execute('connect-configure', dict(apiUrl='https://example.test/api', token='fixture-api-token'))
            pair = await self.chats.execute('connect-pair', dict(key=str(uuid.uuid4()), peerId=peer['id'],
                name=peer['name'], port=server.server_port, code=receiver.pairing_code()))
            project = await self.chats.execute('project-create', dict(name='Source', path=str(local)))
            chat = await self.create(projectId=project['id'])
            self.assertTrue(chat['projectCopyAvailable'])
            args = dict(chatId=chat['id'], key=str(uuid.uuid4()), deviceId=pair['id'])
            lookup = dict(chatId=chat['id'], runId=args['key'])
            remote_request = transport.remote_request

            async def lose_publication_reply(key, path, body=None, **options):
                result = await remote_request(key, path, body, **options)
                if body is not None:
                    raise OSError('Lost the workspace receipt')
                return result

            with self.assertRaisesRegex(ConnectError, 'saved project'):
                await self.chats.execute('connect-project-copy', {**args, 'projectId': str(uuid.uuid4())})
            with patch.object(transport, 'remote_request', side_effect=lose_publication_reply):
                accepted = await self.chats.execute('connect-project-copy', args)
                self.assertEqual(accepted['status'], 'preparing')
                await transport.copies.tasks[accepted['id']]
            self.assertEqual(transport.copies.history(chat['id'])[0]['status'], 'uncertain')
            self.assertEqual((await self.chats.execute('connect-project-copy', args))['id'], accepted['id'])
            with self.assertRaisesRegex(ConnectError, 'existing project copy'):
                await self.chats.execute('connect-project-copy', {**args, 'key': str(uuid.uuid4())})
            with self.assertRaisesRegex(ConnectError, 'publishing'):
                await self.chats.execute('connect-project-cancel', lookup)
            with self.assertRaisesRegex(ConversationError, 'pending project copies'):
                await self.chats.execute('chat-delete', dict(chatId=chat['id'], key=str(uuid.uuid4())))

            await transport.close()
            transport = self.chats.device_connections = connect()
            with patch.object(transport, 'remote_request', wraps=transport.remote_request) as remote_requests:
                verified = await self.chats.execute('connect-project-check', lookup)
                self.assertEqual(remote_requests.await_count, 1)
                self.assertEqual(len(remote_requests.await_args.args), 2)
            self.assertEqual(verified['status'], 'completed')
            self.assertEqual(verified['fileCount'], 1)
            workspace = Path(verified['cwd'])
            self.assertEqual((workspace / 'included.txt').read_text(), 'current source')
            self.assertFalse((workspace / '.env').exists())
            self.assertFalse((workspace / 'node_modules').exists())
            (workspace / 'included.txt').write_text('edited on the companion')
            self.assertEqual(await self.chats.execute('connect-project-copy', args), verified)
            self.assertEqual((workspace / 'included.txt').read_text(), 'edited on the companion')

            second = await self.chats.execute('connect-project-copy', {**args, 'key': str(uuid.uuid4())})
            await self.chats.execute('connect-project-cancel', dict(chatId=chat['id'], runId=second['id']))
            await transport.copies.tasks[second['id']]
            reopened = await self.chats.execute('chat-open', dict(chatId=chat['id']))
            self.assertEqual([row['status'] for row in reopened['projectRuns']], ['cancelled', 'completed'])
            self.assertEqual(list((remote / 'aixand-snapshots').iterdir()), [workspace])
        finally:
            await self.chats.device_connections.close()
            await asyncio.to_thread(server.shutdown)
            thread.join()
            server.server_close()
            receiver.close()

    @unittest.skipUnless(os.name == 'posix', 'Managed Connect runs on POSIX')
    async def test_project_test_recovers_the_original_send_and_command_receipt(self):
        if importlib.util.find_spec('aixand_connect') is None:
            self.skipTest('Aixand Connect is missing from the test environment')
        from threading import Thread
        from aixand_connect.companion import Receiver, Server
        from aixand_connect.protocol import ConnectError
        from aixand_connect.service import Connect

        root = self.root
        local, remote = root / 'source', root / 'copies'
        local.mkdir()
        remote.mkdir()
        (local / 'test_snapshot.py').write_text(
            'from pathlib import Path\nimport unittest\n'
            'class ProjectTest(unittest.TestCase):\n'
            '    def test_copy(self):\n'
            '        with Path("times-ran").open("a") as runs:\n'
            '            runs.write("once\\n")\n'
        )
        source = BRIDGE.parents[2] / 'services/connect/tests/fake_codex.py'
        executable = root / 'codex'
        executable.write_text(f'#!{sys.executable}\n' + source.read_text())
        executable.chmod(0o700)
        (root / '.codex').mkdir()
        config = root / 'remote.toml'
        config.write_text(f'[providers.codex]\nexecutable={json.dumps(str(executable))}\n')
        peer = dict(id='fixture', name='Arch fixture', ip='127.0.0.1', connected=True)

        with patch.dict(os.environ, HOME=str(root), AGENT_MANAGER_CONFIG=str(config), AGENT_MANAGER_HOME=str(root / 'remote-agents')):
            receiver = Receiver(root / 'companion', root / 'received', project_roots=[remote],
                                codex_executable=str(executable), manager_python=sys.executable)
            server = Server(('127.0.0.1', 0), receiver)
            thread = Thread(target=server.serve_forever)
            thread.start()
            try:
                devices = self.chats.device_connections = Connect(self.chats.db, self.events.append, self.chats.get,
                                                                    peers_fetch=lambda *_: [peer], allow_loopback=True)
                await self.chats.execute('connect-configure', dict(apiUrl='https://example.test/api', token='fixture-api-token'))
                device = await self.chats.execute('connect-pair', dict(key=str(uuid.uuid4()), peerId=peer['id'],
                    name=peer['name'], port=server.server_port, code=receiver.pairing_code()))
                project = await self.chats.execute('project-create', dict(name='Source', path=str(local)))
                chat = await self.create(projectId=project['id'])
                copy = await self.chats.execute('connect-project-copy', dict(chatId=chat['id'], key=str(uuid.uuid4()), deviceId=device['id']))
                await devices.copies.tasks[copy['id']]
                args = dict(chatId=chat['id'], key=str(uuid.uuid4()), copyId=copy['id'], command='python -m unittest -q',
                            profileSelection={'mode': 'specific', 'profile': 'default'})
                lookup = dict(chatId=chat['id'], runId=args['key'])
                transport = self.chats.remote_store()
                rejection = ConversationError('device', 'The companion refused to start the managed chat')
                with patch.object(transport, 'create', side_effect=rejection):
                    refused = await self.chats.execute('connect-project-start', {**args, 'key': str(uuid.uuid4())})
                    agent = self.chats.project_tests
                    await agent.tasks[refused['id']]
                self.assertEqual(agent.get(refused['id'])['status'], 'failed')
                self.assertEqual(agent.get(refused['id'])['error'], str(rejection))
                self.assertFalse(agent.pending(device_id=device['id']))
                call = transport.call

                async def lose_send_ack(name, values):
                    receipt = await call(name, values)
                    if name == 'send_conversation_message':
                        raise OSError('Reply lost after sending the test')
                    return receipt

                with patch.object(transport, 'call', side_effect=lose_send_ack):
                    pending = await self.chats.execute('connect-project-start', args)
                    agent = self.chats.project_tests
                    await agent.tasks[pending['id']]
                buffered = agent.get(pending['id'])
                self.assertEqual(buffered['status'], 'uncertain', buffered)
                self.assertEqual(buffered['stage'], 'sending', buffered)
                with self.assertRaisesRegex(ConnectError, 'existing test'):
                    await self.chats.execute('connect-project-start', {**args, 'key': str(uuid.uuid4())})

                await agent.close()
                self.chats.project_tests = None
                await self.chats.execute('connect-project-check', lookup)
                agent = self.chats.project_tests
                await asyncio.wait_for(agent.tasks[pending['id']], 25)
                final = await self.chats.execute('connect-project-check', lookup)
                self.assertEqual(final['status'], 'completed', final)
                self.assertEqual(final['childChatId'], buffered['childChatId'])
                self.assertEqual(final['report']['outcome'], 'passed', final)
                self.assertEqual(final['report']['checks'][0]['exitCode'], 0)
                self.assertIn('Ran 1 test', final['report']['checks'][0]['output'])
                self.assertEqual((Path(final['cwd']) / 'times-ran').read_text(), 'once\n')
                self.assertFalse((local / 'times-ran').exists())
                self.assertEqual(await self.chats.execute('connect-project-start', args), final)
                snapshot = await self.chats.execute('chat-open', dict(chatId=chat['id']))
                self.assertEqual(next(row for row in snapshot['projectRuns'] if row['id'] == final['id']), final)
            finally:
                if self.chats.project_tests:
                    await self.chats.project_tests.close()
                for file in receiver.managers.store.glob('*.json'):
                    reference = json.loads(file.read_text()).get('sessionRef')
                    if reference:
                        client = ConversationClient(receiver.managers.store / 'conversations' / file.stem)
                        await client.terminate_runtime(reference['recovery']['connection_ref']['runtime_ref'], operation_id='cleanup')
                await asyncio.to_thread(server.shutdown)
                thread.join()
                server.server_close()
                receiver.close()

    def test_project_test_matches_exact_powershell_command_receipts(self):
        from application.services.project_tests import command_matches

        command = 'echo qualified'
        powershell = r'"C:\\WINDOWS\\System32\\WindowsPowerShell\\v1.0\\powershell.exe" -Command '
        self.assertTrue(command_matches(powershell + "'echo qualified'", command))
        self.assertTrue(command_matches('pwsh.exe -command "echo qualified"', command))
        self.assertFalse(command_matches(powershell + "'echo qualified; echo extra'", command))
        self.assertFalse(command_matches(powershell + "'echo qualified' extra", command))
        self.assertFalse(command_matches('python -Command "echo qualified"', command))

    @unittest.skipUnless(os.name == 'posix', 'Managed Connect runs on POSIX')
    async def test_comparison_captures_once_and_recovers_only_the_unconfirmed_machine(self):
        if importlib.util.find_spec('aixand_connect') is None:
            self.skipTest('Aixand Connect is missing from the test environment')
        from threading import Thread
        from aixand_connect import snapshot
        from aixand_connect.companion import Receiver, Server
        from aixand_connect.protocol import ConnectError
        from aixand_connect.service import Connect

        root = self.root
        local = root / 'source'
        local.mkdir()
        (local / 'test_snapshot.py').write_text(
            'import unittest\nfrom pathlib import Path\n'
            'class TestSnapshot(unittest.TestCase):\n'
            '    def test_once(self):\n'
            '        with Path("ran").open("a") as runs:\n'
            '            runs.write("one run\\n")\n'
        )
        source = BRIDGE.parents[2] / 'services/connect/tests/fake_codex.py'
        executable = root / 'codex'
        executable.write_text(f'#!{sys.executable}\n' + source.read_text())
        executable.chmod(0o700)
        (root / '.codex').mkdir()
        config = root / 'remote.toml'
        config.write_text(f'[providers.codex]\nexecutable={json.dumps(str(executable))}\n')
        peers = [dict(id=f'peer-{index}', name=f'Device {index}', ip='127.0.0.1', connected=True) for index in (1, 2)]
        receivers = []
        with patch.dict(os.environ, HOME=str(root), AGENT_MANAGER_CONFIG=str(config), AGENT_MANAGER_HOME=str(root / 'remote-agents')):
            try:
                devices = self.chats.device_connections = Connect(self.chats.db, self.events.append, self.chats.get,
                                                                    peers_fetch=lambda *_: peers, allow_loopback=True)
                await self.chats.execute('connect-configure', dict(apiUrl='https://example.test/api', token='fixture-api-token'))
                pairs = []
                for index, peer in enumerate(peers):
                    remote_root = root / f'projects-{index}'
                    remote_root.mkdir()
                    receiver = Receiver(root / f'state-{index}', root / f'receipts-{index}', project_roots=[remote_root],
                                        manager_python=sys.executable)
                    server = Server(('127.0.0.1', 0), receiver)
                    thread = Thread(target=server.serve_forever)
                    thread.start()
                    receivers.append((receiver, server, thread))
                    pairs.append(await self.chats.execute('connect-pair', dict(key=str(uuid.uuid4()), peerId=peer['id'],
                        name=peer['name'], port=server.server_port, code=receiver.pairing_code())))
                project = await self.chats.execute('project-create', dict(name='Shared source', path=str(local)))
                chat = await self.create(projectId=project['id'])
                args = dict(chatId=chat['id'], key=str(uuid.uuid4()), deviceIds=[pair['id'] for pair in pairs],
                            command='python -m unittest -q', targetProfiles=[dict(deviceId=pair['id'],
                                profileSelection={'mode': 'specific', 'profile': 'default'}) for pair in pairs])
                remote = self.chats.remote_store()
                call = remote.call

                async def lose_second_send(name, values):
                    receipt = await call(name, values)
                    if name == 'send_conversation_message' and values['remote_route']['deviceId'] == pairs[1]['id']:
                        raise OSError('The second device reply was lost')
                    return receipt

                with patch.object(snapshot, 'build', wraps=snapshot.build) as capture, patch.object(remote, 'call', side_effect=lose_second_send):
                    accepted = await self.chats.execute('connect-project-compare', args)
                    compares = self.chats.project_comparisons
                    await asyncio.wait_for(compares.tasks[accepted['id']], 25)
                    self.assertEqual(capture.call_count, 1)
                original = compares.get(accepted['id'])
                targets = {item['deviceId']: item for item in original['targets']}
                self.assertEqual(original['status'], 'uncertain', original)
                self.assertEqual(targets[pairs[0]['id']]['report']['outcome'], 'passed')
                second = targets[pairs[1]['id']]
                self.assertEqual(second['status'], 'uncertain')
                lookup = dict(chatId=chat['id'], runId=accepted['id'])
                with self.assertRaisesRegex(ConnectError, 'machine was not found'):
                    await self.chats.execute('connect-project-check', {**lookup, 'targetId': str(uuid.uuid4())})
                self.chats.project_comparisons = None
                await self.chats.execute('connect-project-check', {**lookup, 'targetId': second['id']})
                compares = self.chats.project_comparisons
                await asyncio.wait_for(compares.tasks[accepted['id']], 25)
                result = compares.get(accepted['id'])
                self.assertEqual(result['status'], 'completed', result)
                for target in result['targets']:
                    self.assertEqual(target['snapshotId'], result['snapshotId'])
                    self.assertEqual(devices.copies.get(target['copyId'], chat['id'])['sha256'], result['snapshot']['sha256'])
                    self.assertEqual((Path(target['cwd']) / 'ran').read_text(), 'one run\n')
                self.assertFalse(compares.archive(accepted['id']).exists())
                reopened = await self.chats.execute('chat-open', dict(chatId=chat['id']))
                self.assertEqual(reopened['projectRuns'], [compares.public(result)])
            finally:
                if self.chats.project_comparisons:
                    await self.chats.project_comparisons.close()
                if self.chats.project_tests:
                    await self.chats.project_tests.close()
                for receiver, server, thread in receivers:
                    for file in receiver.managers.store.glob('*.json'):
                        reference = json.loads(file.read_text()).get('sessionRef')
                        if reference:
                            client = ConversationClient(receiver.managers.store / 'conversations' / file.stem)
                            await client.terminate_runtime(reference['recovery']['connection_ref']['runtime_ref'],
                                                           operation_id='cleanup')
                    await asyncio.to_thread(server.shutdown)
                    thread.join()
                    server.server_close()
                    receiver.close()

    @unittest.skipUnless(os.name == 'posix', 'Managed Connect runs on POSIX')
    async def test_remote_native_chat_approval_cancel_and_reopen(self):
        if importlib.util.find_spec('aixand_connect') is None:
            self.skipTest('Aixand Connect is missing from the test environment')
        from threading import Thread
        from aixand_connect.companion import Receiver, Server
        from aixand_connect.service import Connect

        root = self.root
        source = BRIDGE.parents[2] / 'services/connect/tests/fake_codex.py'
        exe = root / 'codex'
        exe.write_text(f'#!{sys.executable}\n' + source.read_text())
        exe.chmod(0o700)
        project = root / 'project'
        project.mkdir()
        (root / '.codex').mkdir()
        config = root / 'remote.toml'
        config.write_text(f'[providers.codex]\nexecutable={json.dumps(str(exe))}\n')
        async def cleanup_worker():
            path = receiver.managers.store / (chat_id + '.json')
            if path.exists():
                reference = json.loads(path.read_text()).get('sessionRef')
                if reference:
                    client = ConversationClient(receiver.managers.store / 'conversations' / chat_id)
                    await client.terminate_runtime(reference['recovery']['connection_ref']['runtime_ref'], operation_id='cleanup')

        with patch.dict(os.environ, HOME=str(root), AGENT_MANAGER_CONFIG=str(config), AGENT_MANAGER_HOME=str(root / 'remote-agents')):
            receiver = Receiver(root / 'companion', root / 'received', project_roots=[project],
                                codex_executable=str(exe), manager_python=sys.executable)
            server = Server(('127.0.0.1', 0), receiver)
            thread = Thread(target=server.serve_forever)
            thread.start()
            peer = dict(id='fixture', name='Remote fixture', ip='127.0.0.1', connected=True)
            chat_id = str(uuid.uuid4())
            try:
                self.chats.device_connections = Connect(self.chats.db, self.events.append, self.chats.get,
                                                        peers_fetch=lambda *_: [peer], allow_loopback=True)
                await self.chats.execute('connect-configure', dict(apiUrl='https://example.test/api', token='fixture-api-token'))
                pair = await self.chats.execute('connect-pair', dict(key=str(uuid.uuid4()), peerId=peer['id'],
                    name=peer['name'], port=server.server_port, code=receiver.pairing_code()))
                await self.chats.execute('chat-create', dict(key=chat_id, deviceId=pair['id'], mode='chat', profile=None,
                    cwd=str(project), profileSelection={'mode': 'specific', 'profile': 'default'}))
                session = self.chats.get(chat_id)['remoteSessionId']
                send = dict(chatId=chat_id, key=str(uuid.uuid4()), text='approval please')
                await self.chats.execute('chat-send', send)
                pending = await self.chats.execute('chat-open', dict(chatId=chat_id))
                self.assertEqual(pending['status'], 'waiting')
                await self.chats.execute('chat-answer', dict(chatId=chat_id, key=str(uuid.uuid4()),
                    requestId=pending['requests'][0]['requestId'], decision='accept'))
                reply = await self.chats.execute('chat-open', dict(chatId=chat_id))
                self.assertTrue(any(str(project) in item['text'] for item in reply['items']))
                replayed = await self.chats.execute('chat-send', send)
                self.assertEqual(sum(item['text'] == send['text'] for item in replayed['items']), 1)
                await self.chats.execute('chat-send', dict(chatId=chat_id, key=str(uuid.uuid4()), text='slow task'))
                stopped = await self.chats.execute('chat-interrupt', dict(chatId=chat_id, key=str(uuid.uuid4())))
                self.assertEqual(stopped['status'], 'cancelled')
                self.assertEqual(self.chats.get(chat_id)['remoteSessionId'], session)
                self.assertFalse(self.launches)
            finally:
                await cleanup_worker()
                await asyncio.to_thread(server.shutdown)
                thread.join()
                server.server_close()
                receiver.close()

    async def create(self, **extra):
        return await self.chats.execute(
            "chat-create",
            dict(key="created", provider="codex", profile="work", mode="chat", **extra),
        )

    async def send(self, text, key="send"):
        return await self.chats.execute(
            "chat-send", dict(key=key, chatId="created", text=text)
        )

    async def settled(self):
        async with asyncio.timeout(10):
            while True:
                snapshot = await self.chats.execute("chat-open", {"chatId": "created"})
                if snapshot["status"] in ("ready", "completed", "cancelled", "failed"):
                    return snapshot
                await asyncio.sleep(0.03)

    async def test_workspace_workflow_list_uses_public_runner_without_starting_a_host(self):
        runner = Mock()
        runner.list.return_value = []
        self.chats.workflows.runner_factory = lambda **kwargs: runner
        page = await self.chats.execute('chat-workflow-runs', {'offset': 0})
        self.assertEqual(page['runs'], [])
        self.assertIsNone(page['nextOffset'])
        self.assertTrue(page['runnerAvailable'])
        self.assertIsNone(self.chats.tools.backend)
        runner.submit.assert_not_called()
        self.assertEqual(self.launches, [])

    async def test_sdk_deletion_preview_and_subtree_deletion_are_durable(self):
        await self.create()
        legacy = dict(id="legacy", parentChatId="created", title="Legacy", status="ready")
        with self.chats.db:
            self.chats.db.execute("INSERT INTO suite_sdk_chats VALUES (?,?)", ("legacy", json.dumps(legacy)))
            for index in range(105):
                row = dict(legacy, id=f"child-{index}", parentChatId="legacy")
                self.chats.db.execute("INSERT INTO suite_sdk_chats VALUES (?,?)", (row["id"], json.dumps(row)))
        preview = await self.chats.execute("chat-delete-preview", {"chatId": "created"})
        self.assertEqual(preview["childCount"], 106)
        self.assertFalse(preview["activity"]["subtree"]["hasWork"])
        self.assertEqual(preview, await self.chats.execute("chat-delete-preview", {"chatId": "created"}))
        args = dict(key="delete", chatId="created", scope="subtree", previewToken=preview["previewToken"])
        result = await self.chats.execute("chat-delete", args)
        self.assertEqual(len(result["deletedIds"]), 107)
        self.assertEqual(await self.chats.execute("chat-list", {}), [])
        self.assertEqual(result, await self.chats.execute("chat-delete", args))
        self.assertTrue(any(event["type"] == "chat-deleted" for event in self.events))
        with self.assertRaises(ConversationError):
            await self.chats.execute("chat-delete", dict(args, scope="conversation"))
        await self.chats.close()
        self.chats = self.new()
        self.assertEqual(result, await self.chats.execute("chat-delete", args))
        self.assertEqual(await self.chats.execute("chat-list", {}), [])
        # Removing Suite history does not close the retained SDK conversation.
        original = json.loads(self.chats.db.execute("SELECT record FROM suite_sdk_chats WHERE id='created'").fetchone()[0])
        state = await self.chats.call("inspect_conversation", self.chats.cid(original))
        self.assertFalse(state.get("closed"))

    async def test_sdk_deletion_rejects_changed_tree_and_preserves_children(self):
        await self.create()
        preview = await self.chats.execute("chat-delete-preview", {"chatId": "created"})
        child = dict(id="child", originChatId="created", title="Child", status="ready")
        with self.chats.db:
            self.chats.db.execute("INSERT INTO suite_sdk_chats VALUES (?,?)", ("child", json.dumps(child)))
        args = dict(key="delete", chatId="created", scope="conversation", previewToken=preview["previewToken"])
        with self.assertRaises(ConversationError):
            await self.chats.execute("chat-delete", args)
        self.assertEqual(self.chats.db.execute("SELECT count(*) FROM deleted_chats").fetchone()[0], 0)
        preview = await self.chats.execute("chat-delete-preview", {"chatId": "created"})
        await self.chats.execute("chat-delete", dict(args, previewToken=preview["previewToken"]))
        self.assertEqual([row["id"] for row in await self.chats.execute("chat-list", {})], ["child"])

    async def test_sdk_stop_for_deletion_checks_the_preview(self):
        await self.create()
        preview = await self.chats.execute("chat-delete-preview", {"chatId": "created"})
        args = dict(key="stop", chatId="created", scope="conversation", previewToken=preview["previewToken"])
        with self.assertRaises(ConversationError):
            await self.chats.execute("chat-delete-stop", dict(args, stopToken="0" * 64))
        self.assertEqual(await self.chats.execute("chat-delete-stop", dict(args,
            stopToken=preview["activity"]["conversation"]["stopToken"])), {"stopped": True})
        self.assertEqual(len(await self.chats.execute("chat-list", {})), 1)

    async def test_sdk_stop_for_deletion_cancels_the_captured_turn(self):
        await self.create()
        await self.send("hold")
        preview = await self.chats.execute("chat-delete-preview", {"chatId": "created"})
        self.assertEqual(preview["activity"]["conversation"]["activeChatIds"], ["created"])
        result = await self.chats.execute("chat-delete-stop", dict(key="stop", chatId="created",
            scope="conversation", previewToken=preview["previewToken"],
            stopToken=preview["activity"]["conversation"]["stopToken"]))
        self.assertEqual(result, {"stopped": True})
        self.assertEqual((await self.settled())["status"], "cancelled")

    async def test_sdk_deletion_rejects_terminal_control_without_hiding_history(self):
        await self.create()
        with self.chats.db:
            self.chats.db.execute("INSERT INTO chat_terminals VALUES (?,?)",
                ("created", json.dumps(dict(status="running"))))
        with self.assertRaises(ConversationError):
            await self.chats.execute("chat-delete", dict(key="delete", chatId="created"))
        self.assertEqual(self.chats.db.execute("SELECT count(*) FROM deleted_chats").fetchone()[0], 0)

    async def test_sdk_offline_worker_does_not_block_hiding_history(self):
        await self.create()
        from unittest.mock import AsyncMock, patch
        with patch.object(self.chats, "call", AsyncMock(side_effect=OSError("offline"))):
            preview = await self.chats.execute("chat-delete-preview", {"chatId": "created"})
            self.assertTrue(preview["activity"]["conversation"]["hasWork"])
            await self.chats.execute("chat-delete", dict(key="delete", chatId="created",
                scope="conversation", previewToken=preview["previewToken"]))
        self.assertEqual(await self.chats.execute("chat-list", {}), [])

    async def test_sdk_subtree_deletion_rejects_a_busy_child(self):
        await self.create()
        child = dict(id="child", parentChatId="created", title="Child", status="ready")
        with self.chats.db:
            self.chats.db.execute("INSERT INTO suite_sdk_chats VALUES (?,?)", ("child", json.dumps(child)))
        preview = await self.chats.execute("chat-delete-preview", {"chatId": "created"})
        async with self.chats.locks.setdefault("child", asyncio.Lock()):
            with self.assertRaises(ConversationError):
                await self.chats.execute("chat-delete", dict(key="delete", chatId="created",
                    scope="subtree", previewToken=preview["previewToken"]))
        self.assertEqual(self.chats.db.execute("SELECT count(*) FROM deleted_chats").fetchone()[0], 0)

    async def test_creation_message_history_and_reconnect_preserve_exact_session(self):
        created = await self.create()
        await self.send("Hello from Suite")
        snapshot = await self.settled()
        self.assertEqual(
            [item["text"] for item in snapshot["items"]],
            ["Hello from Suite", "begin:Hello from Suite"],
        )
        self.assertTrue(any(event["type"] == "chat-created" for event in self.events))
        saved = self.chats.get("created")
        self.assertNotIn("items", saved)
        await self.chats.close()
        self.chats = self.new()
        repeated = await self.create()
        await self.send("Hello from Suite")
        reopened = await self.settled()
        self.assertEqual(len(reopened["items"]), 2)
        self.assertEqual(len(self.launches), 1)
        self.assertEqual(
            self.chats.get("created")["sdkExecutionId"], saved["sdkExecutionId"]
        )
        self.assertEqual(created["id"], repeated["id"])
        self.assertEqual(
            (await self.chats.execute("chat-list", {}))[0]["id"], "created"
        )
        with self.assertRaisesRegex(ConversationError, "different arguments"):
            await self.create(model="different")

    async def test_idle_settings_commands_and_pending_approval(self):
        await self.create()
        snapshot = await self.chats.execute(
            "chat-config-set",
            dict(key="model", chatId="created", configId="model", value="fixture-two"),
        )
        self.assertEqual(snapshot["model"], "fixture-two")
        self.assertTrue(
            any(
                command["name"] == "model" and command["configId"] == "model"
                for command in snapshot["availableCommands"]
            )
        )
        await self.send("permission")
        async with asyncio.timeout(10):
            while True:
                snapshot = await self.chats.execute("chat-open", {"chatId": "created"})
                if snapshot["requests"]:
                    break
                await asyncio.sleep(0.03)
        request = snapshot["requests"][0]
        self.assertEqual(request["method"], "conversation-manager/request")
        await self.chats.execute(
            "chat-answer",
            dict(
                key="answer",
                chatId="created",
                requestId=request["requestId"],
                response={"outcome": "selected", "option_id": "allow_once"},
            ),
        )
        snapshot = await self.settled()
        self.assertIn("begin:approved", [item["text"] for item in snapshot["items"]])
        await self.send("question", key="question")
        async with asyncio.timeout(10):
            while True:
                snapshot = await self.chats.execute("chat-open", {"chatId": "created"})
                if snapshot["requests"]:
                    break
                await asyncio.sleep(0.03)
        await self.chats.execute(
            "chat-answer",
            dict(
                key="question-answer",
                chatId="created",
                requestId=snapshot["requests"][0]["requestId"],
                answers={"choice": "chosen"},
            ),
        )
        self.assertIn(
            "begin:chosen", [item["text"] for item in (await self.settled())["items"]]
        )

    async def test_queue_cancel_and_repeat_cancel_do_not_target_a_later_turn(self):
        await self.create()
        await self.send("hold")
        queued = await self.chats.execute(
            "chat-queue", dict(key="queue", chatId="created", text="queued text")
        )
        item = queued["queue"]["messages"][0]
        await self.chats.execute(
            "chat-queue-edit",
            dict(
                key="edit",
                chatId="created",
                messageId=item["id"],
                expectedRevision=item["revision"],
                text="edited text",
            ),
        )
        with self.assertRaises(ConversationError):
            await self.chats.execute(
                "chat-queue-edit",
                dict(
                    key="stale-edit",
                    chatId="created",
                    messageId=item["id"],
                    expectedRevision=item["revision"],
                    text="stale text",
                ),
            )
        with self.assertRaises(ConversationError):
            await self.chats.call(
                "change_conversation_queue",
                dict(
                    conversation_id=self.chats.get("created")["sdkExecutionId"],
                    action="edit",
                    queue_id=item["id"],
                    text="racing editor",
                    expected_revision=item["revision"],
                    operation_id="external-edit",
                ),
            )
        await self.chats.execute("chat-interrupt", dict(key="cancel", chatId="created"))
        await self.settled()
        await self.send("hold again", key="second-turn")
        repeated = await self.chats.execute(
            "chat-interrupt", dict(key="cancel", chatId="created")
        )
        self.assertEqual(repeated["status"], "running")
        await self.chats.execute(
            "chat-interrupt", dict(key="cancel-second", chatId="created")
        )

    async def test_command_output_and_final_failure_are_visible(self):
        await self.create()
        inspected = await self.chats.execute(
            "chat-command", dict(key="context", chatId="created", command="context")
        )
        self.assertEqual(inspected["commandOutput"]["command"], "context")
        await self.send("limit")
        snapshot = await self.settled()
        self.assertEqual(snapshot["status"], "failed")
        self.assertTrue(snapshot["error"])
        status = await self.chats.execute("chat-create-status", {"key": "created"})
        self.assertEqual(status["requestId"], "created")
        self.assertEqual(status["state"], "created")
        self.assertTrue(status["sessionConfirmed"])

    async def test_tool_completion_queue_keeps_the_assigned_turn(self):
        await self.create()
        sent = await self.send("tool-queue-demo")
        async with asyncio.timeout(10):
            while True:
                snapshot = await self.chats.execute("chat-open", {"chatId": "created"})
                if snapshot["queue"].get("running_tools"):
                    break
                await asyncio.sleep(0.02)
        queued = await self.chats.execute(
            "chat-queue",
            dict(
                key="tool-queue",
                chatId="created",
                text="Tool followup",
                queueMode="next_tool_completion",
            ),
        )
        self.assertEqual(queued["queue"]["messages"][0]["mode"], "next_tool_completion")
        self.assertEqual(queued["turnId"], sent["turnId"])
        async with asyncio.timeout(10):
            while True:
                snapshot = await self.chats.execute("chat-open", {"chatId": "created"})
                if any(item["text"] == "Tool followup" for item in snapshot["items"]):
                    break
                await asyncio.sleep(0.03)
        self.assertEqual(snapshot["turnId"], sent["turnId"])
        await self.chats.execute(
            "chat-interrupt",
            dict(key="stop-tool-turn", chatId="created", expectedTurnId=sent["turnId"]),
        )

    async def test_unsupported_options_do_not_launch(self):
        with self.assertRaises(ConversationError):
            await self.create(useProfileInstructions=True)
        self.assertEqual(len(self.launches), 0)

    async def test_unknown_startup_is_not_replayed(self):
        from unittest.mock import AsyncMock

        client = self.chats.executions.conversation_client()
        client.start_conversation = AsyncMock(side_effect=TimeoutError("lost response"))
        for attempt in range(2):
            with self.assertRaises(ConversationError):
                await self.create()
        client.start_conversation.assert_awaited_once()
        status = await self.chats.execute("chat-create-status", {"key": "created"})
        self.assertFalse(status["sessionConfirmed"])
        self.assertEqual(len(self.launches), 0)

    async def test_open_checks_the_saved_owner_without_creating_another_chat(self):
        from unittest.mock import AsyncMock, patch
        original = await self.create()
        execution = self.chats.get("created")["sdkExecutionId"]
        reconnect = AsyncMock(wraps=self.chats.executions.reconnect_conversation)
        with patch.object(self.chats.executions, 'reconnect_conversation', reconnect):
            opened = await self.chats.execute('chat-open', {'chatId': 'created'})
        reconnect.assert_awaited_once_with(execution)
        self.assertEqual(opened['id'], original['id'])
        self.assertEqual(len(self.launches), 1)

    async def test_behavior_settings_save_conflict_and_restart(self):
        import agent_manager
        self.assertEqual(await self.chats.execute('spawn-settings-get', {}),
                         {'defaultMode': 'read-only', 'revision': 0})
        saved = await self.chats.execute('spawn-settings-set', {'defaultMode': 'workspace-auto', 'expectedRevision': 0})
        approvals = await self.chats.execute('approval-settings-set', {'autoApprove': True, 'expectedRevision': 0})
        with self.assertRaises(agent_manager.Error):
            await self.chats.execute('spawn-settings-set', {'defaultMode': 'full-access', 'expectedRevision': 0})
        with self.assertRaises(agent_manager.Error):
            await self.chats.execute('approval-settings-set', {'autoApprove': False, 'expectedRevision': 0})
        await self.chats.close()
        self.chats = self.new()
        self.assertEqual(await self.chats.execute('spawn-settings-get', {}), saved)
        self.assertEqual(await self.chats.execute('approval-settings-get', {}), approvals)
        self.assertIn({'type': 'spawn-settings-changed', 'settings': saved}, self.events)
        self.assertIn({'type': 'approval-settings-changed', 'settings': approvals}, self.events)

    async def test_saved_access_and_explicit_override_are_captured_at_launch(self):
        await self.chats.execute('spawn-settings-set', {'defaultMode': 'workspace-auto', 'expectedRevision': 0})
        created = await self.create()
        self.assertEqual(created['permissionMode'], 'workspace-auto')
        self.assertEqual(self.route_start_settings[-1]['access'], {'sandbox': 'workspace-write', 'approvalPolicy': 'never'})
        await self.chats.execute('spawn-settings-set', {'defaultMode': 'full-access', 'expectedRevision': 1})
        again = await self.create()
        self.assertEqual(again['permissionMode'], 'workspace-auto')
        await self.chats.execute('chat-create', {'key': 'override', 'provider': 'codex', 'profile': 'work', 'permissionMode': 'read-only'})
        self.assertEqual(self.route_start_settings[-1]['access'], {'sandbox': 'read-only', 'approvalPolicy': 'on-request'})

    async def test_manual_default_requires_access_before_launch(self):
        await self.chats.execute('spawn-settings-set', {'defaultMode': 'manual', 'expectedRevision': 0})
        with self.assertRaisesRegex(Exception, 'Manual'):
            await self.create()
        self.assertEqual(self.launches, [])
        await self.create(permissionMode='workspace-write')

    async def test_enable_approves_pending_permission_but_keeps_questions(self):
        await self.create()
        await self.send('permission')
        async with asyncio.timeout(10):
            while not (await self.chats.execute('chat-open', {'chatId': 'created'}))['requests']:
                await asyncio.sleep(.03)
        await self.chats.execute('approval-settings-set', {'autoApprove': True, 'expectedRevision': 0})
        snapshot = await self.settled()
        self.assertIn('begin:approved', [item['text'] for item in snapshot['items']])
        await self.send('question', key='question')
        async with asyncio.timeout(10):
            while True:
                snapshot = await self.chats.execute('chat-open', {'chatId': 'created'})
                if snapshot['requests']:
                    break
                await asyncio.sleep(.03)
        self.assertEqual(snapshot['requests'][0]['params']['kind'], 'user_input')
        self.assertFalse(self.chats.approvals.errors)


    async def test_failed_auto_approval_stays_visible_without_repeated_delivery(self):
        await self.create()
        original = self.chats.call
        attempts = []

        async def lost(name, args):
            if name == 'answer_conversation_request' and self.chats.approvals.get()['autoApprove']:
                attempts.append(args)
                raise ConversationError('uncertain', 'Approval delivery lost', uncertain=True)
            return await original(name, args)

        self.chats.call = lost
        await self.chats.execute('approval-settings-set', {'autoApprove': True, 'expectedRevision': 0})
        await self.send('permission')
        async with asyncio.timeout(10):
            while True:
                snapshot = await self.chats.execute('chat-open', {'chatId': 'created'})
                if snapshot['requests'] and snapshot['requests'][0].get('autoApprovalError'):
                    break
                await asyncio.sleep(.03)
        self.assertEqual(len(attempts), 1)
        request = snapshot['requests'][0]
        self.assertIn('Approval delivery lost', request['autoApprovalError'])
        await self.chats.execute('approval-settings-set', {'autoApprove': False, 'expectedRevision': 1})
        await self.chats.execute('chat-answer', {'key': 'manual', 'chatId': 'created',
            'requestId': request['requestId'], 'response': {'outcome': 'selected', 'option_id': 'deny_once'}})
        snapshot = await self.settled()
        self.assertEqual(len(attempts), 1)
        self.assertFalse(snapshot['requests'])



class BridgeCatalog(unittest.IsolatedAsyncioTestCase):
    async def test_settings_routes_reach_the_sdk_chat_store(self):
        from unittest.mock import AsyncMock
        main_spec = importlib.util.spec_from_file_location('suite_settings_routes_test', BRIDGE / 'main.py')
        bridge = importlib.util.module_from_spec(main_spec)
        main_spec.loader.exec_module(bridge)
        adapter = bridge.Adapter.__new__(bridge.Adapter)
        store = SimpleNamespace(execute=AsyncMock(return_value={'revision': 1}))
        adapter.chat_store = lambda: store
        for op in ('spawn-settings-get', 'spawn-settings-set', 'approval-settings-get', 'approval-settings-set'):
            self.assertEqual(await adapter._execute(op, {}), {'revision': 1})
            store.execute.assert_awaited_with(op, {})

    async def test_backend_availability_uses_conversation_manager_support(self):
        from unittest.mock import patch
        main_spec = importlib.util.spec_from_file_location('suite_native_support_test', BRIDGE / 'main.py')
        bridge = importlib.util.module_from_spec(main_spec)
        main_spec.loader.exec_module(bridge)
        adapter = bridge.Adapter.__new__(bridge.Adapter)
        adapter.clients, adapter.provider_errors = {'codex': object(), 'opencode': object()}, {}
        def support(provider):
            return {'supported': provider == 'codex', 'reason': None if provider == 'codex' else 'Platform is unsupported'}
        with patch.object(bridge, 'conversation_startup_support', side_effect=support):
            catalog = {row['provider']: row for row in adapter.backend_catalog()}
        self.assertTrue(catalog['codex']['available'])
        self.assertFalse(catalog['opencode']['available'])
        self.assertEqual(catalog['opencode']['reason'], 'Platform is unsupported')

    async def test_public_profile_catalog_has_suite_display_identities(self):
        from unittest.mock import AsyncMock

        main_spec = importlib.util.spec_from_file_location(
            "suite_sdk_main_test", BRIDGE / "main.py"
        )
        bridge = importlib.util.module_from_spec(main_spec)
        main_spec.loader.exec_module(bridge)
        adapter = bridge.Adapter.__new__(bridge.Adapter)
        adapter.clients = {
            "codex": SimpleNamespace(
                providers=AsyncMock(
                    return_value={
                        "providers": [
                            {
                                "provider": "codex",
                                "profiles": [
                                    {
                                        "provider": "codex",
                                        "profile": "work",
                                        "profile_id": "alias",
                                        "environment_id": "environment",
                                    }
                                ],
                                "activeProfiles": [],
                            },
                            {
                                "provider": "claude",
                                "profiles": [{"provider": "claude", "profile": "hidden"}],
                            },
                        ]
                    }
                )
            )
        }
        adapter.provider_errors, adapter.cwd = {}, "/tmp"
        catalog = await adapter.catalog()
        self.assertEqual(catalog["profiles"][0]["id"], "codex/work")
        self.assertEqual([row["provider"] for row in catalog["profiles"]], ["codex", "claude"])
        self.assertEqual(catalog["profiles"][0]["environment_id"], "environment")
        self.assertIsNone(catalog["profiles"][0]["auth"])
        self.assertEqual(catalog["backends"][0]["id"], "native-codex")
        self.assertTrue(catalog["backends"][0]["controls"]["suiteTools"])

    async def test_unsupported_beta_provider_is_rejected_before_dispatch(self):
        main_spec = importlib.util.spec_from_file_location(
            "suite_beta_policy_test", BRIDGE / "main.py"
        )
        bridge = importlib.util.module_from_spec(main_spec)
        main_spec.loader.exec_module(bridge)
        adapter = bridge.Adapter.__new__(bridge.Adapter)
        for operation, arguments in (
            ("profiles", {"provider": "gemini"}),
            ("claude-accounts", {}),
            ("claude-account-delete", {"key": "unchanged"}),
        ):
            with self.subTest(operation=operation):
                with self.assertRaisesRegex(ConversationError, "unavailable in Aixand Suite"):
                    await adapter._execute(operation, arguments)


class BridgeStartup(unittest.TestCase):
    def test_jsonl_bridge_starts_with_current_sdks_without_server_manager(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            config = root / "providers.toml"
            config.write_text('[providers.codex]\nexecutable="unused"\n')
            env = dict(
                os.environ,
                AGENT_MANAGER_HOME=str(root / "agents"),
                AGENT_MANAGER_CONFIG=str(config),
                AGENTS_STATE_DIR=str(root / "state"),
                UNDERCURRENT_HOME=str(root / "runtime"),
            )
            process = subprocess.run(
                [sys.executable, str(BRIDGE / "main.py")],
                input=json.dumps({"id": "list", "op": "chat-list", "args": {}}) + "\n",
                capture_output=True,
                text=True,
                env=env,
                timeout=15,
            )
            messages = [json.loads(line) for line in process.stdout.splitlines()]
            self.assertEqual(process.returncode, 0, process.stderr)
            self.assertTrue(
                any(message["type"] == "ready" for message in messages), messages
            )
            self.assertEqual(
                next(message for message in messages if message.get("id") == "list"),
                {"type": "result", "id": "list", "result": []},
            )
