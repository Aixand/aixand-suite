"""Run one explicit test command in a verified copy using a retained remote chat."""

import asyncio
import http.client
import json
from pathlib import PureWindowsPath
import shlex
import time
import uuid

from conversation_manager import ConversationError
from aixand_connect.profile_selection import validate
from aixand_connect.protocol import ConnectError, identifier


FINAL = ("completed", "failed", "cancelled")

def test_command(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= 2000 or not value.strip()
            or any(character in value for character in ("\0", "\n", "\r"))):
        raise ConnectError("Enter one test command of up to 2,000 characters")
    return value.strip()


def managed_profile(value):
    selection = validate(value)
    if selection["mode"] == "direct":
        raise ConnectError("Choose an Agent Manager profile for this test")
    return selection


def command_matches(observed, expected):
    if not isinstance(observed, str):
        return False
    if observed.strip() == expected:
        return True
    try:
        words = shlex.split(observed)
    except ValueError:
        return False
    if len(words) != 3 or words[2].strip() != expected:
        return False
    shell, flag, _ = words
    if shell.rsplit("/", 1)[-1] in ("bash", "zsh", "sh", "dash"):
        return flag in ("-c", "-lc")
    return (PureWindowsPath(shell).name.casefold() in ("powershell", "powershell.exe", "pwsh", "pwsh.exe")
            and flag.casefold() == "-command")


class ProjectTests:
    def __init__(self, chats, devices):
        self.chats, self.devices, self.db = chats, devices, chats.db
        self.tasks = {}
        with self.db:
            self.db.execute("""CREATE TABLE IF NOT EXISTS connect_project_tests (
                id TEXT PRIMARY KEY, chat TEXT NOT NULL, copy TEXT NOT NULL, device TEXT NOT NULL,
                worker TEXT NOT NULL, status TEXT NOT NULL, record TEXT NOT NULL)""")
            self.db.execute("CREATE INDEX IF NOT EXISTS connect_project_tests_chat ON connect_project_tests(chat)")

    def rows(self, chat_id=None, *, active_only=False):
        query = "SELECT record FROM connect_project_tests"
        if active_only:
            query += " WHERE status NOT IN ('completed', 'failed', 'cancelled')"
            args = ()
        else:
            query += """ WHERE chat=? AND (status NOT IN ('completed','failed','cancelled') OR rowid IN
                (SELECT rowid FROM connect_project_tests WHERE chat=? ORDER BY rowid DESC LIMIT 100))"""
            args = (chat_id, chat_id)
        return [json.loads(raw) for (raw,) in self.db.execute(query, args)]

    def get(self, key):
        row = self.db.execute("SELECT record FROM connect_project_tests WHERE id=?", (identifier(key),)).fetchone()
        return json.loads(row[0]) if row else None

    @staticmethod
    def public(row):
        return {name: value for name, value in row.items()
                if name not in ("deviceInstanceId", "remoteChatKey", "turnId", "cancelSent", "comparisonId")}

    def save(self, row, **changes):
        current = self.get(row["id"])
        if current is not None and all(current.get(name) == value for name, value in changes.items()):
            return current
        row = current or dict(row)
        row.update(changes, revision=row.get("revision", 0) + 1, updatedAt=time.time() * 1000)
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO connect_project_tests VALUES (?, ?, ?, ?, ?, ?, ?)",
                (row["id"], row["chatId"], row["copyId"], row["deviceId"], row["remoteChatKey"], row["status"], json.dumps(row)))
        if not row.get("comparisonId"):
            self.chats.output({"type": "connect-project-updated", "run": self.public(row)})
        return row

    def pending(self, *, chat_id=None, copy_id=None, device_id=None):
        return any(row["copyId"] == copy_id or row["deviceId"] == device_id
                   or chat_id in (row["chatId"], row["remoteChatKey"]) for row in self.rows(active_only=True))

    def start(self, chat, args, *, comparison_id=None):
        key, chat_id = identifier(args["key"]), chat["id"]
        command = test_command(args["command"])
        selection = managed_profile(args.get("profileSelection"))
        intent = (chat_id, args["copyId"], command, selection, comparison_id)
        previous = self.get(key)
        if previous:
            if tuple(previous.get(field) for field in ("chatId", "copyId", "command", "profileSelection", "comparisonId")) != intent:
                raise ConnectError("Test run identity was reused with different arguments")
            return self.public(previous)
        if self.db.execute("SELECT 1 FROM connect_project_copies WHERE id=?", (key,)).fetchone():
            raise ConnectError("This operation identity belongs to a project copy")
        copy = self.devices.copies.get(args["copyId"], chat_id)
        if copy.get("comparisonId") != comparison_id:
            raise ConnectError("Use the comparison to run this test")
        if copy["status"] != "completed" or not copy.get("cwd"):
            raise ConnectError("Finish copying the project before running a test")
        if self.chats.closing or self.devices.device_lock.locked():
            raise ConnectError("Wait for Suite or device pairing to finish")
        if self.pending(copy_id=copy["id"]):
            raise ConnectError("Check the existing test on this copy before starting another")
        if len(self.tasks) >= 4:
            raise ConnectError("Four test runs are active. Wait for a run to finish.")
        device = self.devices.device(copy["deviceId"])
        if not device.get("paired") or device.get("revocationPending") or device["instanceId"] != copy["deviceInstanceId"]:
            raise ConnectError("The copy requires its original paired companion")
        row = {name: copy[name] for name in ("chatId", "deviceId", "device", "deviceInstanceId", "projectId", "project", "snapshotId", "cwd")}
        row.update(id=key, copyId=copy["id"], command=command, profileSelection=selection, remoteChatKey=str(uuid.uuid4()),
                   childChatId=None, createdAt=time.time() * 1000, purpose="test", size=0, bytesSent=0,
                   status="starting", stage="creating", cancelRequested=False, report=None, error=None,
                   comparisonId=comparison_id)
        row = self.save(row)
        self.watch(row)
        return self.public(row)

    def watch(self, row):
        key = row["id"]
        if key not in self.tasks and len(self.tasks) < 4 and row["status"] not in FINAL and not self.chats.closing:
            task = self.tasks[key] = asyncio.create_task(self.run(key))
            task.add_done_callback(lambda _: self.tasks.pop(key, None))

    def history(self, chat_id):
        rows = [row for row in self.rows(chat_id) if not row.get("comparisonId")]
        for row in rows:
            self.watch(row)
        return [self.public(row) for row in rows]

    def inspect(self, chat_id, key, *, cancel=False, comparison_id=None):
        row = self.get(key)
        if row is None:
            return None
        if row["chatId"] != chat_id or row.get("comparisonId") != comparison_id:
            raise ConnectError("Test run was not found in this conversation")
        if row["status"] not in FINAL:
            if cancel:
                row = self.save(row, cancelRequested=True)
            self.watch(row)
        return self.public(row)

    async def create_chat(self, row, remote):
        copy = self.devices.copies.get(row["copyId"], row["chatId"])
        receipt = await self.devices.remote_request(row["deviceId"], "/v1/projects/" + copy["id"],
            instance_id=row["deviceInstanceId"], capability="projectSnapshots")
        expected = dict(id=copy["id"], transferId=copy["id"], snapshotId=copy["snapshotId"], sha256=copy["sha256"],
                        cwd=row["cwd"], status="prepared")
        if not isinstance(receipt, dict) or any(receipt.get(name) != value for name, value in expected.items()):
            raise ConversationError("conflict", "The companion could not verify the saved workspace")
        snapshot = await remote.create(dict(key=row["remoteChatKey"], deviceId=row["deviceId"], profile=None,
            mode="work", cwd=row["cwd"], permissionMode="workspace-write", profileSelection=row["profileSelection"]),
            instance_id=row["deviceInstanceId"], origin_chat_id=row["chatId"])
        if snapshot["cwd"] != row["cwd"]:
            raise ConversationError("conflict", "The remote conversation opened a different workspace")
        return self.save(row, childChatId=snapshot["id"], selectedProfile=snapshot.get("remoteProfile"),
                         profileDecision=snapshot.get("profileDecision"), stage="sending")

    async def send(self, row, remote, child):
        key, command = row["id"], row["command"]
        operation = remote.operation_id(child["id"], "send", "project-test:" + key)
        if row["cancelRequested"]:
            receipt = await remote.rpc(child, child["id"], "operation", {"operationId": operation})
        else:
            text = ("Run exactly the following test command once in this conversation's workspace. "
                    "Wait for it to finish and report its exit code and relevant output. "
                    "Use the existing workspace approval policy. If the command cannot run, report the blocker. "
                    "AIXAND_TEST_REPORT\n" + json.dumps({"command": command}, ensure_ascii=False))
            receipt = await remote.call("send_conversation_message", {**self.chats.cid(child),
                "operation_id": "project-test:" + key, "text": text})
        if not isinstance(receipt, dict) or receipt.get("operation_id") != operation:
            raise ConversationError("integrity", "The companion returned a different test operation")
        result = receipt.get("result") or {}
        if not isinstance(result.get("turn_id"), str):
            if receipt.get("status") == "failed":
                return self.save(row, status="failed", error="The remote manager rejected the test turn.")
            raise ConversationError("uncertain", "The remote manager has yet to confirm this test turn", uncertain=True)
        return self.save(row, stage="running", status="running", turnId=result["turn_id"], error=None)

    async def observe(self, row, remote, child):
        turn_id, cid = row["turnId"], self.chats.cid(child)
        try:
            state = await remote.call("inspect_conversation", cid)
        except ConversationError:
            state = {}
        if (state.get("active_turn") or {}).get("turn_id") == turn_id:
            if row["cancelRequested"] and not row.get("cancelSent"):
                try:
                    await self.chats.call("cancel_conversation_turn", {**cid, "turn_id": turn_id,
                        "operation_id": "project-test-stop:" + row["id"]})
                except ConversationError:
                    # The turn may have finished between reading state and stopping it.
                    pass
                else:
                    return self.save(row, cancelSent=True, status="running", error=None)
            else:
                return self.save(row, status="waiting" if state.get("requests") else "running", error=None)
        artifact = await remote.call("get_conversation_result", {**cid, "turn_id": turn_id})
        operation = remote.operation_id(child["id"], "send", "project-test:" + row["id"])
        if artifact.get("turn_id") != turn_id or artifact.get("operation_id") != operation:
            raise ConversationError("integrity", "The companion returned a different test turn")
        if artifact.get("status") in ("cancelled", "canceled", "interrupted"):
            return self.save(row, status="cancelled", error=None)
        report = await self.report(row, remote, cid)
        return self.save(row, status="completed", report=report, error=None)

    async def report(self, row, remote, cid):
        cursor, results = 0, {}
        for _ in range(64):
            page = await remote.call("read_conversation_history", {**cid, "cursor": cursor, "limit": 64})
            for event in page["entries"]:
                item = (event.get("payload") or {}).get("content")
                if (event.get("turn_id") == row["turnId"] and event.get("kind") == "tool.result"
                        and isinstance(item, dict) and item.get("type") == "commandExecution"
                        and item.get("status") in ("completed", "failed")
                        and command_matches(item.get("command"), row["command"])
                        and item.get("cwd", row["cwd"]) == row["cwd"] and type(item.get("exitCode")) is int):
                    results[item["id"]] = {"command": row["command"], "exitCode": item["exitCode"],
                                           "output": str(item.get("aggregatedOutput") or "")[-12000:]}
            if not page["has_more"]:
                if len(results) == 1:
                    check, = results.values()
                    return dict(outcome="passed" if check["exitCode"] == 0 else "failed",
                                summary="The companion recorded the test command’s exit code.", checks=[check])
                break
            if page["cursor"] <= cursor:
                break
            cursor = page["cursor"]
        return dict(outcome="unconfirmed", summary="The remote chat has no single verified execution of this command.", checks=[])

    async def run(self, key):
        row = self.get(key)
        remote = self.chats.remote_store()
        try:
            if row["stage"] == "creating":
                if row["cancelRequested"]:
                    self.save(row, status="cancelled", error=None)
                    return
                row = await self.create_chat(row, remote)
                if row["cancelRequested"]:
                    self.save(row, status="cancelled", error=None)
                    return
            child = self.chats.get(row["remoteChatKey"])
            if row["stage"] == "sending":
                row = await self.send(row, remote, child)
            while row["status"] not in FINAL:
                row = await self.observe(row, remote, child)
                if row["status"] not in FINAL:
                    await asyncio.sleep(1)
                    row = self.get(key)
        except (ConversationError, ConnectError, OSError, http.client.HTTPException) as error:
            if isinstance(error, ConversationError) and (
                error.code in ("unsupported", "validation", "conflict")
                or (row["stage"] == "creating" and error.code == "device" and not error.uncertain)
            ):
                self.save(row, status="failed", error=str(error)[:500])
            else:
                self.save(row, status="uncertain", error=str(error)[:500] or "Reconnect to check this test run.")

    async def close(self):
        for task in self.tasks.values():
            task.cancel()
        await asyncio.gather(*self.tasks.values(), return_exceptions=True)
