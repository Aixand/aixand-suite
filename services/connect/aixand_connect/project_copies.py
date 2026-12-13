"""Journal verified snapshot transfers and isolated workspace publication."""

import asyncio
from contextlib import nullcontext
import http.client
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import time

from . import snapshot
from .protocol import ConnectError, ConnectHTTPError, identifier
from .service import Control


PROJECT_COPY_OPERATIONS = frozenset({"connect-project-copy", "connect-project-check", "connect-project-cancel"})
TERMINAL_STATES = ("completed", "failed", "cancelled")
PENDING = "status NOT IN (?, ?, ?)"
TRANSPORT_ERRORS = (OSError, ValueError, http.client.HTTPException)


class ProjectCopies:
    def __init__(self, connect):
        self.connect = connect
        self.db = connect.db
        self.tasks = {}
        self.controls = {}
        with self.db:
            self.db.execute("""CREATE TABLE IF NOT EXISTS connect_project_copies (
                id TEXT PRIMARY KEY, chat TEXT NOT NULL, device TEXT NOT NULL, status TEXT NOT NULL, record TEXT NOT NULL
            )""")
            self.db.execute("CREATE INDEX IF NOT EXISTS connect_project_copies_chat ON connect_project_copies(chat)")
        for (raw,) in self.db.execute("SELECT record FROM connect_project_copies WHERE status IN ('preparing','sending','staging')").fetchall():
            row = json.loads(raw)
            if row["stage"] == "preparing" and row.get("comparisonId"):
                self.save(row, emit=False, status="queued", error=None)
            elif row["stage"] == "preparing":
                self.save(row, emit=False, status="failed", error="Suite stopped before uploading the snapshot.")
            else:
                self.save(row, emit=False, status="uncertain", error="Suite restarted. Check this project copy to recover its receipt.")

    @staticmethod
    def public(row):
        return {key: value for key, value in row.items() if key not in ("archiveName", "sha256", "deviceInstanceId", "comparisonId")}

    def save(self, row, *, emit=True, **changes):
        row.update(changes, revision=row.get("revision", 0) + 1, updatedAt=time.time() * 1000)
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO connect_project_copies VALUES (?, ?, ?, ?, ?)",
                            (row["id"], row["chatId"], row["deviceId"], row["status"], json.dumps(row)))
        if emit and not row.get("comparisonId"):
            self.connect.output({"type": "connect-project-updated", "run": self.public(row)})

    def get(self, key, chat_id):
        row = self.lookup(key, chat_id)
        if row is None:
            raise ConnectError("Project copy was not found in this conversation")
        return row

    def lookup(self, key, chat_id):
        row = self.db.execute("SELECT record FROM connect_project_copies WHERE id=? AND chat=?",
                              (identifier(key), chat_id)).fetchone()
        return json.loads(row[0]) if row else None

    def history(self, chat_id):
        rows = self.db.execute(f"""SELECT record FROM connect_project_copies WHERE chat=? AND ({PENDING} OR rowid IN
            (SELECT rowid FROM connect_project_copies WHERE chat=? ORDER BY rowid DESC LIMIT 100)) ORDER BY rowid DESC""",
                               (chat_id, *TERMINAL_STATES, chat_id))
        return [self.public(row) for (raw,) in rows if not (row := json.loads(raw)).get("comparisonId")]

    def pending(self, *, chat_id=None, device_id=None):
        scope = {"chat": chat_id, "device": device_id}
        fields = {field: value for field, value in scope.items() if value is not None}
        query = " AND ".join([PENDING, *(f"{field}=?" for field in fields)])
        return self.db.execute(f"SELECT 1 FROM connect_project_copies WHERE {query} LIMIT 1",
                               (*TERMINAL_STATES, *fields.values())).fetchone() is not None

    def start(self, source, args, *, shared=None, comparison_id=None, instance_id=None):
        key = identifier(args["key"])
        chat_id = source["id"]
        project_id = source.get("projectId")
        if "projectId" in args and args["projectId"] != project_id:
            raise ConnectError("Copy the saved project for this conversation")
        existing = self.db.execute("SELECT record FROM connect_project_copies WHERE id=?", (key,)).fetchone()
        if existing:
            row = json.loads(existing[0])
            if (row["chatId"], row["deviceId"], row["projectId"], row.get("comparisonId")) != (chat_id, args["deviceId"], project_id, comparison_id):
                raise ConnectError("Project copy identity was reused with different arguments")
            if row["status"] != "queued" or shared is None:
                return self.public(row)
        if self.connect.closing or self.connect.device_lock.locked():
            raise ConnectError("Wait for device pairing or Suite shutdown to finish")
        if self.connect.transfer_slots_used() >= 4:
            raise ConnectError("Four transfers or project copies are active. Wait for one to finish")
        project = self.connect.saved_project(source) if shared is None else None
        device = self.connect.device(args["deviceId"])
        if not device.get("paired") or device.get("revocationPending"):
            raise ConnectError("This device needs an active pairing before copying a project")
        if instance_id is not None and device["instanceId"] != instance_id:
            raise ConnectError("The comparison belongs to a different companion instance")
        if not existing and self.pending(chat_id=chat_id, device_id=device["id"]):
            raise ConnectError("Check the existing project copy in this chat before starting another on this device")
        if not existing:
            row = {"id": key, "chatId": chat_id, "childChatId": None, "purpose": "copy",
               "projectId": project_id, "project": source.get("project") or Path(source["cwd"]).name,
               "deviceId": device["id"], "device": device["name"], "deviceInstanceId": device["instanceId"],
               "archiveName": f"aixand-snapshot-{key}.zip", "createdAt": time.time() * 1000,
               "status": "preparing", "stage": "preparing", "bytesSent": 0, "size": 0, "snapshotId": None,
               "cwd": None, "report": None, "error": None, "cancelRequested": False, "comparisonId": comparison_id}
        self.save(row, status="preparing")
        control = Control()
        self.controls[key] = (control, row)
        task = self.tasks[key] = asyncio.create_task(self.run(row, project, device, control, shared))
        task.add_done_callback(lambda _task: (self.tasks.pop(key, None), self.controls.pop(key, None)))
        return self.public(row)

    def progress(self, row, updates):
        if row["status"] == "sending" and "bytesSent" in updates:
            self.save(row, bytesSent=updates["bytesSent"])

    async def run(self, row, project, device, control, shared):
        loop = asyncio.get_running_loop()
        try:
            context = TemporaryDirectory(prefix="aixand-snapshot-") if shared is None else nullcontext()
            with context as cache:
                if shared is None:
                    archive = Path(cache) / row["archiveName"]
                    details = await asyncio.to_thread(snapshot.build, project, archive, control.stop)
                else:
                    archive, details = shared
                if control.stop.is_set():
                    self.save(row, status="cancelled")
                    return
                await self.connect.paired_host(device)
                self.save(row, stage="sending", status="sending", **details)
                upload = {"id": row["id"], "source": archive.name, "name": row["archiveName"]}
                result = await asyncio.to_thread(self.connect.transfer, upload, archive.parent, device, control,
                    lambda changes: loop.call_soon_threadsafe(self.progress, row, changes), capability="projectSnapshots")
            if result["status"] == "completed" and result["sha256"] == row["sha256"] and result["size"] == row["size"]:
                await self.uploaded(row)
            elif result["status"] == "completed":
                self.save(row, status="failed", error="The uploaded archive does not match the captured snapshot.")
            else:
                self.save(row, status=result["status"], error=result["error"])
        except TRANSPORT_ERRORS as error:
            if row["stage"] == "preparing":
                status, message = ("cancelled", None) if control.stop.is_set() else ("failed", self.message(error))
            else:
                status, message = "uncertain", "Check the project copy to recover its device receipt."
            self.save(row, status=status, error=message)

    @staticmethod
    def message(error):
        return str(error) if isinstance(error, ConnectError) else "Suite could not prepare the project snapshot."

    async def uploaded(self, row):
        if row["cancelRequested"]:
            self.save(row, status="cancelled")
            return
        self.save(row, stage="staging", status="staging", bytesSent=row["size"], error=None)
        await self.publish(row)

    async def publish(self, row, *, recover=False):
        path = "/v1/projects/" + row["id"]
        expected = {"transferId": row["id"], "sha256": row["sha256"], "snapshotId": row["snapshotId"]}
        options = {"instance_id": row["deviceInstanceId"], "capability": "projectSnapshots"}
        try:
            receipt = await self.connect.remote_request(row["deviceId"], path, **options) if recover else {"status": "missing"}
            if isinstance(receipt, dict) and receipt.get("status") in ("missing", "preparing", "publishing"):
                receipt = await self.connect.remote_request(row["deviceId"], path, expected, **options, timeout=45, mutation=True)
            if (not isinstance(receipt, dict) or receipt.get("id") != row["id"]
                    or any(receipt.get(field) != value for field, value in expected.items())):
                raise ConnectError("The companion returned a different project copy receipt")
            if receipt.get("status") == "failed":
                self.save(row, status="failed", error=str(receipt.get("error") or "The companion could not extract the project.")[:300])
            elif receipt.get("status") == "prepared" and isinstance(receipt.get("cwd"), str) and receipt["cwd"]:
                self.save(row, status="completed", cwd=receipt["cwd"], error=None)
            else:
                raise ConnectError("The companion has not confirmed the project folder")
        except ConnectHTTPError as error:
            if error.status == 400:
                self.save(row, status="failed", error=self.message(error))
            else:
                self.save(row, status="uncertain", error="Check the project copy to recover its workspace receipt.")
        except TRANSPORT_ERRORS:
            self.save(row, status="uncertain", error="Check the project copy to recover its workspace receipt.")

    async def inspect(self, chat_id, key, *, cancel=False, comparison_id=None):
        row = self.get(key, chat_id)
        if row.get("comparisonId") != comparison_id:
            raise ConnectError("Use the comparison to check this machine")
        task = self.controls.get(key)
        if task:
            control, row = task
        if row["status"] in TERMINAL_STATES:
            return self.public(row)
        if row["status"] == "queued":
            if cancel:
                self.save(row, status="cancelled", cancelRequested=True)
            return self.public(row)
        if cancel and row["stage"] == "staging":
            raise ConnectError("The companion may already be publishing the workspace. Check the project copy.")
        if cancel and not row["cancelRequested"]:
            self.save(row, cancelRequested=True)
        if task:
            if cancel:
                control.cancel()
            return self.public(row)
        if row["stage"] == "staging":
            await self.publish(row, recover=True)
        else:
            try:
                device = self.connect.device(row["deviceId"])
                if device["instanceId"] != row["deviceInstanceId"]:
                    raise ConnectError("This project copy belongs to a different companion instance")
                receipt = await self.connect.transfer_receipt(device, key, cancel=row["cancelRequested"])
                result = self.connect.receipt({"id": key, "name": row["archiveName"]}, receipt, row["sha256"], row["size"])
                if result["status"] == "completed":
                    await self.uploaded(row)
                else:
                    self.save(row, status=result["status"], error=result["error"])
            except (*TRANSPORT_ERRORS, KeyError, TypeError):
                self.save(row, status="uncertain", error="The companion has not confirmed the snapshot upload. Check again when it is reachable.")
        return self.public(row)

    async def close(self):
        for control, _ in self.controls.values():
            control.cancel()
        await asyncio.gather(*self.tasks.values(), return_exceptions=True)
