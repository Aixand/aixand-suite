"""Read-only access to the historical Suite monitor journal."""

from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import sqlite3
from uuid import NAMESPACE_URL, uuid5

from conversation_manager import ConversationError


END_OF_HISTORY = (1 << 63) - 1


class SupervisionHistory:
    def __init__(self, chats):
        self.chats = chats

    @contextmanager
    def database(self):
        configured = os.environ.get("SUITE_SUPERVISION_LEGACY_DATABASE")
        if not configured:
            yield self.chats.db
            return
        path = Path(configured)
        if not path.is_absolute() or not path.is_file():
            raise ConversationError("legacy_unavailable", "The configured historical supervision database is unavailable.")
        try:
            connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
        except sqlite3.Error as error:
            raise ConversationError("legacy_unavailable", "The historical supervision database could not be opened.") from error
        with closing(connection):
            try:
                yield connection
            except sqlite3.Error as error:
                raise ConversationError("legacy_unavailable", "The historical supervision database could not be read.") from error

    @staticmethod
    def has_table(db, name):
        return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()

    def has_history(self):
        with self.database() as db:
            return bool(self.has_table(db, "command_monitors") and db.execute("SELECT 1 FROM command_monitors LIMIT 1").fetchone())

    @staticmethod
    def monitor(db, identifier):
        if not SupervisionHistory.has_table(db, "command_monitors"):
            return None
        return db.execute("SELECT record FROM command_monitors WHERE id=?", (identifier,)).fetchone()

    def present(self, row, compact=False):
        value = {key: val for key, val in json.loads(row).items() if not key.startswith("_")}
        chat = value.get("conversationChatId") or value.get("sourceChatId") or value.get("supervisorChatId")
        value.update(legacyReadOnly=True, conversationChatId=chat)
        value["url"] = "#/chat/supervision/" + value["id"]
        if compact:
            value.update(instruction=value["instruction"][:320], memory="", evidence=[])
        return value

    def list(self, before=END_OF_HISTORY, limit=20):
        with self.database() as db:
            rows = db.execute(
                "SELECT rowid, record FROM command_monitors WHERE rowid<? ORDER BY rowid DESC LIMIT ?",
                (before, limit + 1),
            ).fetchall() if self.has_table(db, "command_monitors") else []
        return {"monitors": [self.present(row, compact=True) for _, row in rows[:limit]],
                "nextBefore": rows[limit - 1][0] if len(rows) > limit else None}

    def read(self, action, args):
        identifier = args["monitorId"]
        with self.database() as db:
            row = self.monitor(db, identifier)
            if not row:
                return None
            if action == "activity":
                limit = args.get("limit", 50)
                if "before" in args:
                    return self.recent_activity(db, identifier, before=args["before"], limit=limit)
                return self.activity(db, identifier, args.get("after", 0), limit=limit)
            if action == "evidence":
                evidence_id = str(uuid5(NAMESPACE_URL, "orchestration:command:" +
                                        json.dumps((identifier, args["evidenceId"]), sort_keys=True)))
                evidence = db.execute("SELECT body FROM command_evidence WHERE id=? AND monitor=?",
                                      (evidence_id, identifier)).fetchone()
                if not evidence:
                    raise ConversationError("not_found", "The historical evidence was not found in this monitor.")
                return self.page_text(evidence[0], args.get("offset", 0))
            if action == "action":
                saved = db.execute(
                    "SELECT id,run,state,signature,result FROM command_actions WHERE monitor=? AND id=?",
                    (identifier, args["actionId"]),
                ).fetchone()
                if not saved:
                    raise ConversationError("not_found", "The historical action was not found in this monitor.")
                action_id, execution, state, signature, result = saved
                tool, arguments = json.loads(signature)
                text = json.dumps({"id": action_id, "executionId": execution, "state": state, "tool": tool,
                                   "arguments": arguments, "result": json.loads(result) if result else None})
                return self.page_text(text, args.get("offset", 0))
            if action != "get":
                raise ConversationError("legacy_read_only", "Historical supervision is available for inspection only.")
            return self.detail(db, identifier, self.present(row[0]))

    def detail(self, db, identifier, monitor):
        watches = [json.loads(row[0]) for row in db.execute(
            "SELECT record FROM command_watches WHERE monitor=? ORDER BY rowid LIMIT 64", (identifier,)
        )]
        observed = [json.loads(row[0]) for row in db.execute(
            "SELECT e.record FROM command_events e JOIN command_wakeups w ON w.event=e.id "
            "WHERE w.monitor=? ORDER BY w.rowid DESC LIMIT 50", (identifier,)
        )]
        actions = [dict(id=identifier, executionId=run, state=state, tool=json.loads(signature)[0])
                   for identifier, run, state, signature in db.execute(
                       "SELECT id,run,state,signature FROM command_actions WHERE monitor=? ORDER BY rowid DESC LIMIT 50",
                       (identifier,),
                   )]
        activity = self.recent_activity(db, identifier)
        execution = db.execute("SELECT record FROM command_runs WHERE monitor=? AND id=?",
                               (identifier, monitor.get("currentRunId"))).fetchone()
        snapshot = json.loads(execution[0]) if execution else {}
        return dict(monitor=monitor, watches=watches, observations=observed, actions=actions,
                    execution={key: snapshot.get(key) for key in ("id", "state", "chatId", "turnId")} if snapshot else None,
                    activity=activity["entries"], nextActivityBefore=activity["nextBefore"],
                    workflowHistory=self.workflow_runs(db, identifier))

    @staticmethod
    def saved_workflow(row, *, compact):
        value = json.loads(row[0])
        fields = ("id", "title", "revision", "updatedAt") if compact else ("id", "title", "revision", "updatedAt", "workflow")
        return {**{field: value[field] for field in fields}, "legacyReadOnly": True}

    def list_workflows(self, *, workflowId=None, before=END_OF_HISTORY, limit=20):
        with self.database() as db:
            rows = db.execute(
                "SELECT record, rowid FROM command_workflows WHERE rowid < ? AND (? IS NULL OR id = ?) "
                "ORDER BY rowid DESC LIMIT ?", (before, workflowId, workflowId, limit + 1),
            ).fetchall() if self.has_table(db, "command_workflows") else []
        return {"workflows": [self.saved_workflow(row, compact=True) for row in rows[:limit]],
                "nextBefore": rows[limit - 1][1] if len(rows) > limit else None}

    def get_workflow(self, identifier, revision=None):
        with self.database() as db:
            row = None
            if self.has_table(db, "command_workflows"):
                row = db.execute("SELECT record FROM command_workflows WHERE id=?", (identifier,)).fetchone()
        if row:
            workflow = self.saved_workflow(row, compact=False)
            if revision is None or workflow["revision"] == revision:
                return workflow
        raise ConversationError("not_found", "This saved workflow revision is unavailable in the historical workspace.")

    @staticmethod
    def workflow_run(identifier, record):
        return {"key": identifier, "jobId": record.get("jobId"), "state": record.get("state")}

    def workflow_runs(self, db, identifier, *, before=END_OF_HISTORY, limit=20):
        rows = db.execute(
            "SELECT id, record, rowid FROM command_workflow_runs WHERE monitor=? AND rowid<? "
            "ORDER BY rowid DESC LIMIT ?", (identifier, before, limit + 1),
        ).fetchall() if self.has_table(db, "command_workflow_runs") else []
        return {"runs": [self.workflow_run(run, json.loads(record)) for run, record, _ in rows[:limit]],
                "nextBefore": rows[limit - 1][2] if len(rows) > limit else None}

    def workflow_run_history(self, identifier, *, before=END_OF_HISTORY, limit=20):
        with self.database() as db:
            if not self.monitor(db, identifier):
                raise ConversationError("not_found", "The historical monitor was not found.")
            return self.workflow_runs(db, identifier, before=before, limit=limit)

    def workflow_run_detail(self, identifier, key, offset=0):
        with self.database() as db:
            row = None
            if self.monitor(db, identifier) and self.has_table(db, "command_workflow_runs"):
                row = db.execute("SELECT record FROM command_workflow_runs WHERE monitor=? AND id=?",
                                 (identifier, key)).fetchone()
        if not row:
            raise ConversationError("not_found", "The archived workflow run does not belong to this monitor.")
        record = json.loads(row[0])
        submitted = record.get("submission") or {}
        result = {**self.workflow_run(key, record), "submission": {
            field: submitted[field] for field in ("key", "workflow", "inputs") if field in submitted
        }}
        return self.page_text(json.dumps(result, ensure_ascii=False, indent=2), offset)

    @staticmethod
    def activity(db, identifier, after, *, limit=50):
        rows = db.execute(
            "SELECT sequence,record FROM command_activity WHERE monitor=? AND sequence>? ORDER BY sequence LIMIT ?",
            (identifier, after, limit + 1),
        ).fetchall()
        entries = [{**json.loads(record), "sequence": sequence} for sequence, record in rows[:limit]]
        return {"entries": entries, "nextAfter": entries[-1]["sequence"] if len(rows) > limit else None}

    @staticmethod
    def recent_activity(db, identifier, *, before=END_OF_HISTORY, limit=50):
        rows = db.execute(
            "SELECT sequence,record FROM command_activity WHERE monitor=? AND sequence<? ORDER BY sequence DESC LIMIT ?",
            (identifier, before, limit + 1),
        ).fetchall()
        entries = [{**json.loads(record), "sequence": sequence} for sequence, record in reversed(rows[:limit])]
        return {"entries": entries, "nextBefore": entries[0]["sequence"] if len(rows) > limit else None}

    @staticmethod
    def page_text(text, offset):
        end = offset + 16_000
        return {"text": text[offset:end], "totalLength": len(text), "nextOffset": end if end < len(text) else None}
