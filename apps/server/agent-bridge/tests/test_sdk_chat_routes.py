"""Suite UI routes through real retained SDK workers, without Server Manager."""

import asyncio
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
