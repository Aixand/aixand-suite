"""Companion-owned Codex authorizations and their removal receipts."""
from contextlib import contextmanager
import json
import threading
import time

from . import credential_crypto as crypto
from .credential_profiles import grant_id, profile_name
from .protocol import ConnectError, identifier

CHAT_LIFETIME = 60 * 60


class Grants:
    def __init__(self, receiver):
        self.receiver = receiver
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.worker = None
        with receiver.db:
            receiver.db.execute("CREATE TABLE IF NOT EXISTS credential_grants (id TEXT PRIMARY KEY, record TEXT NOT NULL)")
            receiver.db.execute("CREATE TABLE IF NOT EXISTS credential_chats (chat TEXT PRIMARY KEY, grantId TEXT NOT NULL)")
        self.private = None
        if crypto.available():
            saved = receiver.config("credential_private_key")
            self.private = crypto.decode(saved, 32) if saved else crypto.generate()
            if not saved:
                receiver.set_config("credential_private_key", crypto.encode(self.private))

    def public_key(self):
        return crypto.public_key(self.private) if self.private else None

    def rows(self):
        with self.receiver.lock:
            return [json.loads(row[0]) for row in self.receiver.db.execute("SELECT record FROM credential_grants")]

    def active(self):
        return any(row["state"] != "removed" for row in self.rows())

    def start_expiry(self):
        self.worker = threading.Thread(target=self.expire, daemon=True)
        self.worker.start()

    def close(self):
        self.stop.set()
        if self.worker:
            self.worker.join()

    def expire(self):
        while not self.stop.wait(15):
            for row in self.rows():
                if self.stop.is_set():
                    return
                if row["state"] != "removed" and self.expired(row):
                    try:
                        self.remove(row["id"])
                    except (ValueError, OSError):
                        continue

    @staticmethod
    def expired(row):
        return row["expiresAt"] is not None and row["expiresAt"] <= time.time() * 1000

    def get(self, key):
        identifier(key)
        with self.receiver.lock:
            result = self.receiver.db.execute("SELECT record FROM credential_grants WHERE id=?", (key,)).fetchone()
        return json.loads(result[0]) if result else None

    def save(self, row):
        with self.receiver.lock, self.receiver.db:
            self.receiver.db.execute("INSERT OR REPLACE INTO credential_grants VALUES (?, ?)", (row["id"], json.dumps(row)))

    def request(self, token, method, key, body):
        with self.lock:
            if not self.receiver.authorized(token):
                raise ConnectError("The device pairing changed")
            if method == "list":
                return {"grants": [row for row in self.rows() if row["state"] != "removed"]}
            if method == "create":
                return self.create(key, token, body)
            if method == "remove":
                return self.remove(key)
            row = self.get(key)
            if not row or row["state"] == "removed":
                raise ConnectError("This Codex authorization was removed")
            if self.expired(row) or row["state"] == "removing":
                raise ConnectError("Remove this expired or pending authorization")
            self.update_status(row)
            return row

    def update_status(self, row):
        status = self.receiver.managers.profile_operation(row["id"], "profile-status", mode=row["mode"])
        row["state"] = "ready" if status["signedIn"] else "pending"
        self.save(row)

    def create(self, key, token, body):
        if (not isinstance(body, dict) or set(body) - {"mode", "lifetime", "label", "envelope"}
                or body.get("mode") not in ("device", "copy")
                or body.get("lifetime") not in ("persistent", "chat")
                or not isinstance(body.get("label"), str) or not 1 <= len(body["label"]) <= 128):
            raise ConnectError("Choose a supported Codex credential and lifetime")
        mode, lifetime = body["mode"], body["lifetime"]
        if (mode == "copy") != ("envelope" in body) or (mode == "device" and lifetime != "persistent"):
            raise ConnectError("Choose a supported Codex credential and lifetime")
        previous = self.get(key)
        if previous:
            if any(previous[field] != body[field] for field in ("mode", "label", "lifetime")):
                raise ConnectError("An authorization already uses this request ID")
            if previous["state"] in ("removed", "removing", "ready") or self.expired(previous):
                return previous
        auth = None
        if mode == "copy":
            if self.private is None:
                raise ConnectError("Install credential encryption support on this companion")
            associated = crypto.context(self.receiver.instance, key, lifetime)
            auth = crypto.unseal(self.private, body["envelope"], associated)
        with self.receiver.lock:
            if not self.receiver.authorized(token):
                raise ConnectError("The device pairing changed")
            if not previous and sum(row["state"] != "removed" for row in self.rows()) >= 16:
                raise ConnectError("Remove an existing Codex authorization before adding another")
            row = previous or {"id": key, "profile": profile_name(key), "label": body["label"], "mode": mode,
                               "lifetime": lifetime, "chatId": None, "state": "pending",
                               "expiresAt": int((time.time() + CHAT_LIFETIME) * 1000) if lifetime == "chat" else None}
            self.save(row)
        result = self.receiver.managers.profile_operation(key, "profile-create", auth=crypto.encode(auth) if auth else None)
        row["provisioned"] = True
        row["state"] = "ready" if result["signedIn"] else "pending"
        self.save(row)
        return row

    def remove(self, key):
        with self.lock:
            row = self.get(key)
            if not row:
                raise ConnectError("This companion does not have that authorization")
            if row["state"] != "removed":
                row["state"] = "removing"
                self.save(row)
                result = self.receiver.managers.profile_operation(key, "profile-remove",
                                                                  mode=row["mode"], provisioned=row.get("provisioned", False))
                if result != {"removed": True}:
                    raise ConnectError("The companion could not confirm credential removal")
                row["state"] = "removed"
                self.save(row)
            return row

    @contextmanager
    def session(self, chat, method, args):
        selection = args.get("profileSelection", {}) if method == "create" else {}
        profile = selection.get("profile", args.get("profile", "")) if isinstance(selection, dict) else ""
        grant = grant_id(profile)
        with self.receiver.lock:
            bound = self.receiver.db.execute("SELECT grantId FROM credential_chats WHERE chat=?", (chat,)).fetchone()
        if grant and bound and grant != bound[0]:
            raise ConnectError("This chat already uses another Codex authorization")
        grant = grant or (bound[0] if bound else None)
        if not grant or method not in ("create", "send", "command", "respond", "set_config"):
            yield
            return
        with self.lock:
            row = self.get(grant)
            if not row or row["state"] != "ready" or self.expired(row):
                raise ConnectError("This Codex authorization has expired or was removed. Choose another profile.")
            if method == "create":
                with self.receiver.lock, self.receiver.db:
                    if row["lifetime"] == "chat" and row["chatId"] not in (None, chat):
                        raise ConnectError("This Codex authorization already belongs to another chat")
                    if row["lifetime"] == "chat":
                        row["chatId"] = chat
                        self.save(row)
                    self.receiver.db.execute("INSERT OR IGNORE INTO credential_chats VALUES (?, ?)", (chat, grant))
            yield
