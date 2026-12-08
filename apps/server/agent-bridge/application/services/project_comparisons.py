"""Capture one project snapshot and track its copy and test on two devices."""

import asyncio
import json
from pathlib import Path
import subprocess
import threading
import time
import uuid

from aixand_connect import snapshot
from aixand_connect.protocol import ConnectError, identifier
from .project_tests import FINAL, managed_profile, test_command


class ProjectComparisons:
    def __init__(self, chats, devices, tests):
        self.chats, self.devices, self.tests, self.db = chats, devices, tests, chats.db
        self.root = chats.state.path.with_suffix(".connect-snapshots")
        self.tasks, self.checks, self.capture_stops = {}, {}, {}
        with self.db:
            self.db.execute("""CREATE TABLE IF NOT EXISTS connect_project_comparisons (
                id TEXT PRIMARY KEY, chat TEXT NOT NULL, status TEXT NOT NULL, record TEXT NOT NULL)""")
            self.db.execute("CREATE INDEX IF NOT EXISTS connect_project_comparisons_chat ON connect_project_comparisons(chat)")

    def get(self, key):
        row = self.db.execute("SELECT record FROM connect_project_comparisons WHERE id=?", (identifier(key),)).fetchone()
        return json.loads(row[0]) if row else None

    @staticmethod
    def public(row):
        public = {name: value for name, value in row.items() if name not in ("source", "snapshot", "targets")}
        public["targets"] = [{name: value for name, value in target.items()
            if name not in ("instanceId", "copyId", "testId")} for target in row["targets"]]
        return public

    def save(self, row, **changes):
        current = self.get(row["id"])
        if current is not None and all(current.get(name) == value for name, value in changes.items()):
            return current
        row = current or row
        row.update(changes, revision=row.get("revision", 0) + 1, updatedAt=time.time() * 1000)
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO connect_project_comparisons VALUES (?, ?, ?, ?)",
                            (row["id"], row["chatId"], row["status"], json.dumps(row)))
        self.chats.output({"type": "connect-project-updated", "run": self.public(row)})
        return row

    def pending(self, *, chat_id=None, device_id=None):
        rows = self.db.execute("SELECT record FROM connect_project_comparisons WHERE status NOT IN ('completed','failed','cancelled')")
        for (raw,) in rows:
            row = json.loads(raw)
            if row["chatId"] == chat_id or any(target["deviceId"] == device_id and target["status"] not in FINAL
                                               for target in row["targets"]):
                return True
        return False

    def start(self, chat, args):
        key = identifier(args["key"])
        ids = args["deviceIds"]
        if len(ids) != 2 or len(set(ids)) != 2:
            raise ConnectError("Choose two different paired devices")
        overrides = args.get("targetProfiles", [])
        profiles = {entry["deviceId"]: managed_profile(entry["profileSelection"]) for entry in overrides}
        if len(profiles) != len(overrides) or not profiles.keys() <= set(ids):
            raise ConnectError("Choose one profile per selected device")
        profiles = {device: profiles.get(device, {"mode": "auto"}) for device in ids}
        command = test_command(args["command"])
        existing = self.get(key)
        if existing:
            saved = {target["deviceId"]: target["profileSelection"] for target in existing["targets"]}
            if existing["chatId"] != chat["id"] or saved != profiles or existing["command"] != command:
                raise ConnectError("Comparison identity was reused with different arguments")
            return self.public(existing)
        if self.tests.get(key) or self.db.execute("SELECT 1 FROM connect_project_copies WHERE id=?", (key,)).fetchone():
            raise ConnectError("This operation identity belongs to a copy or test")
        if self.chats.closing or self.devices.device_lock.locked():
            raise ConnectError("Wait for Suite or device pairing to finish")
        if self.pending(chat_id=chat["id"]):
            raise ConnectError("Resolve the existing comparison in this chat first")
        if len(self.tasks) >= 2:
            raise ConnectError("Two comparisons are active. Wait for one to finish.")
        source = self.devices.saved_project(chat)
        row = dict(id=key, chatId=chat["id"], projectId=chat["projectId"], project=chat.get("project") or Path(source).name,
                   source=source, command=command, purpose="matrix", childChatId=None, deviceId=None, device="",
                   status="queued", stage="preparing", createdAt=time.time() * 1000, snapshotId=None, cwd=None,
                   cancelRequested=False, size=0, bytesSent=0, report=None, error=None, targets=[])
        for device_id, selection in profiles.items():
            device = self.devices.device(device_id)
            if not device.get("paired") or device.get("revocationPending"):
                raise ConnectError("Both devices need active pairings")
            row["targets"].append(dict(id=str(uuid.uuid4()), copyId=str(uuid.uuid4()), testId=str(uuid.uuid4()),
                chatId=row["chatId"], deviceId=device_id, device=device["name"], os=device.get("os"), instanceId=device["instanceId"],
                projectId=row["projectId"], project=row["project"], profileSelection=selection, purpose="test", status="queued",
                stage="preparing", size=0, bytesSent=0, childChatId=None, cwd=None, snapshotId=None, report=None,
                cancelRequested=False, error=None, createdAt=row["createdAt"], updatedAt=row["createdAt"], revision=1))
        row = self.save(row)
        self.watch(row)
        return self.public(row)

    def watch(self, row):
        key = row["id"]
        current = self.tasks.get(key)
        if (current is None or current.done()) and len(self.tasks) < 2 and row["status"] not in FINAL and not self.chats.closing:
            task = self.tasks[key] = asyncio.create_task(self.run(key))
            task.add_done_callback(lambda finished: self.tasks.pop(key, None) if self.tasks.get(key) is finished else None)

    def history(self, chat_id):
        rows = [json.loads(raw) for (raw,) in self.db.execute("""SELECT record FROM connect_project_comparisons WHERE chat=?
            AND (status NOT IN ('completed','failed','cancelled') OR rowid IN
            (SELECT rowid FROM connect_project_comparisons WHERE chat=? ORDER BY rowid DESC LIMIT 100))""", (chat_id, chat_id))]
        for row in rows:
            if row["status"] != "uncertain":
                self.watch(row)
        return [self.public(row) for row in rows]

    def inspect(self, chat_id, key, target_id=None, *, cancel=False):
        row = self.get(key)
        if row is None:
            return None
        targets = [target for target in row["targets"] if target_id is None or target["id"] == target_id]
        if row["chatId"] != chat_id or not targets:
            raise ConnectError("Comparison or machine was not found in this conversation")
        if row["status"] not in FINAL:
            selected = {target["id"] for target in targets if target["status"] not in FINAL}
            if cancel:
                updated = [dict(target, cancelRequested=True) if target["id"] in selected else target for target in row["targets"]]
                row = self.save(row, targets=updated,
                    cancelRequested=all(target["cancelRequested"] or target["status"] in FINAL for target in updated))
                if row["cancelRequested"] and key in self.capture_stops:
                    self.capture_stops[key].set()
            self.checks.setdefault(key, set()).update(selected)
            self.watch(row)
        return self.public(row)

    def archive(self, key):
        return self.root / identifier(key) / "project.zip"

    def clean_archive(self, key):
        archive = self.archive(key)
        if self.root.is_symlink() or archive.parent.is_symlink():
            return
        archive.unlink(missing_ok=True)
        if archive.parent.is_dir():
            archive.parent.rmdir()

    async def capture(self, row):
        key = row["id"]
        archive = self.archive(key)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.root.is_symlink():
            raise ConnectError("Suite needs a real directory for comparison snapshots")
        archive.parent.mkdir(mode=0o700)
        self.save(row, status="preparing")
        stop = self.capture_stops[key] = threading.Event()
        task = asyncio.create_task(asyncio.to_thread(snapshot.build, row["source"], archive, stop))
        try:
            details = await asyncio.shield(task)
        except asyncio.CancelledError:
            stop.set()
            await asyncio.gather(task, return_exceptions=True)
            raise
        finally:
            self.capture_stops.pop(key, None)
        return self.save(row, snapshot=details, snapshotId=details["snapshotId"], fileCount=details["fileCount"],
                         sourceBytes=details["sourceBytes"], size=details["size"], status="running", stage="testing")

    async def advance_target(self, row, target, check):
        if target["status"] in FINAL:
            return {}
        key, chat_id = row["id"], row["chatId"]
        cancel = target["cancelRequested"]
        try:
            test = self.tests.get(target["testId"])
            if test:
                if test["status"] not in FINAL and (test["status"] != "uncertain" or check):
                    self.tests.inspect(chat_id, test["id"], cancel=cancel, comparison_id=key)
                if test["status"] == "uncertain" and test["id"] in self.tests.tasks:
                    return {**self.project_target(test), "status": "checking", "error": None}
                return self.project_target(test)

            copy = self.devices.copies.lookup(target["copyId"], chat_id)
            if copy is None or copy["status"] == "queued":
                if cancel and copy is None:
                    return {"status": "cancelled", "error": None}
                if cancel:
                    copy = await self.devices.copies.inspect(chat_id, copy["id"], cancel=True, comparison_id=key)
                elif self.devices.transfer_slots_used() < 4 and not self.devices.device_lock.locked():
                    source = dict(id=chat_id, projectId=row["projectId"], project=row["project"], cwd=row["source"])
                    copy = self.devices.copies.start(source, {"key": target["copyId"], "deviceId": target["deviceId"]},
                        shared=(self.archive(key), row["snapshot"]), comparison_id=key, instance_id=target["instanceId"])
                return self.project_target(copy) if copy else {}

            if copy["status"] == "completed":
                if cancel:
                    return {"status": "cancelled", "cwd": copy["cwd"], "error": None}
                if copy["snapshotId"] != row["snapshotId"]:
                    raise ConnectError("The device copy does not match the shared snapshot")
                if len(self.tests.tasks) >= 4 or self.devices.device_lock.locked():
                    return {"status": "queued", "cwd": copy["cwd"], "error": None}
                test = self.tests.start({"id": chat_id}, dict(key=target["testId"], copyId=copy["id"],
                    command=row["command"], profileSelection=target["profileSelection"]), comparison_id=key)
                return self.project_target(test)

            if copy["status"] not in FINAL:
                stop_upload = cancel and copy["stage"] != "staging" and not copy["cancelRequested"]
                if stop_upload or check and copy["status"] == "uncertain":
                    copy = await self.devices.copies.inspect(chat_id, copy["id"], cancel=stop_upload, comparison_id=key)
            return self.project_target(copy)
        except (ConnectError, OSError) as error:
            return {"status": "failed", "error": str(error)[:300]}

    @staticmethod
    def project_target(row):
        return {name: row.get(name) for name in ("status", "stage", "cwd", "report", "error", "snapshotId",
                 "childChatId", "selectedProfile", "profileDecision", "size", "bytesSent")}

    async def run(self, key):
        row = self.get(key)
        try:
            if not row.get("snapshot") and not row["cancelRequested"]:
                if row["status"] != "queued":
                    raise ConnectError("Suite stopped during snapshot capture. Start a new comparison.")
                row = await self.capture(row)
        except (ConnectError, OSError, subprocess.SubprocessError) as error:
            row = self.get(key)
            cancelled = row["cancelRequested"]
            status, message = ("cancelled", None) if cancelled else ("failed", str(error)[:300])
            self.save(row, status=status, error=message,
                      targets=[dict(target, status=status, error=message) for target in row["targets"]])
            self.clean_archive(key)
            return

        try:
            while True:
                row = self.get(key)
                checks = self.checks.pop(key, set())
                updates = await asyncio.gather(*(self.advance_target(row, target, target["id"] in checks)
                                                 for target in row["targets"]))
                row = self.get(key)
                targets = [dict(target, **update) for target, update in zip(row["targets"], updates)]
                if all(target["status"] in FINAL for target in targets):
                    status = "cancelled" if all(target["status"] == "cancelled" for target in targets) else "completed"
                    self.save(row, targets=targets, status=status)
                    self.clean_archive(key)
                    return
                if all(target["status"] in (*FINAL, "uncertain") for target in targets) and not self.checks.get(key):
                    self.save(row, targets=targets, status="uncertain")
                    self.clean_archive(key)
                    return
                self.save(row, targets=targets, status="running")
                await asyncio.sleep(.5)
        finally:
            self.checks.pop(key, None)

    async def close(self):
        for task in self.tasks.values():
            task.cancel()
        await asyncio.gather(*self.tasks.values(), return_exceptions=True)
