"""Workspace-owned Anthropic keys and profile assignments."""
import hashlib
import json
import os
from pathlib import Path
import stat
import uuid

from agent_manager.storage.files import atomic
from agent_manager.storage.locks import locks
from agent_manager.validation import name as validate_name
from aixand_filesystem import private_directory
from aixand_filesystem.permissions import verify_private
from conversation_manager import ConversationError


class ClaudeCredentials:
    def __init__(self, manager, runtime_home):
        scope = hashlib.sha256(json.dumps([
            str(manager.root.resolve()), str(manager.configuration_source.resolve()),
            str(Path(runtime_home).resolve()),
        ]).encode()).hexdigest()[:20]
        default = Path(os.environ.get("XDG_STATE_HOME", "~/.local/state")).expanduser() / "aixand/chats"
        base = Path(os.environ.get("AGENTS_STATE_DIR") or default).expanduser()
        self.root = base / "claude-credentials" / scope
        self.path = self.root / "keys.json"

    def read(self):
        try:
            info = self.path.lstat()
            if (not stat.S_ISREG(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
                    or any(path.is_symlink() for path in (self.root, self.root.parent))):
                raise PermissionError()
            verify_private(self.root)
            verify_private(self.path)
            return json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"credentials": {}, "profiles": {}}
        except (OSError, ValueError):
            raise ConversationError("unavailable", "Claude chat credential storage is unavailable") from None

    def write(self, state):
        atomic(self.path, json.dumps(state).encode())

    @staticmethod
    def metadata(row):
        return dict(provider="claude", **{key: row[key] for key in ("id", "name", "method", "revision")})

    def list(self):
        return [self.metadata(row) for row in sorted(self.read()["credentials"].values(), key=lambda row: row["name"])]

    def save(self, args):
        name = validate_name(args["name"])
        supplied = args.get("apiKey")
        key = supplied.strip() if isinstance(supplied, str) else ""
        if args.get("method", "api-key") != "api-key" or not key or len(key) > 16384 or any(c in key for c in "\0\r\n"):
            raise ConversationError("validation", "Enter an Anthropic API key for Claude Chat")
        private_directory(self.root.parent)
        private_directory(self.root)
        with locks(self.root, "credentials", wait=True):
            state = self.read()
            row = next((row for row in state["credentials"].values() if row["name"] == name), None)
            if args.get("expectedRevision") != (row["revision"] if row else None):
                raise ConversationError("conflict", "This credential changed. Refresh and try again.")
            identifier = row["id"] if row else str(uuid.uuid4())
            row = dict(id=identifier, name=name, method="api-key", key=key,
                       revision="sha256:" + uuid.uuid4().hex + uuid.uuid4().hex)
            state["credentials"][identifier] = row
            self.write(state)
            return self.metadata(row)

    def assign(self, profile_id, name):
        private_directory(self.root.parent)
        private_directory(self.root)
        with locks(self.root, "credentials", wait=True):
            state = self.read()
            if name is None:
                state["profiles"].pop(profile_id, None)
            else:
                row = next((row for row in state["credentials"].values() if row["name"] == name), None)
                if row is None:
                    raise ConversationError("not_found", "The selected Anthropic API credential does not exist")
                state["profiles"][profile_id] = row["id"]
            self.write(state)

    def assigned(self, profile_id):
        state = self.read()
        row = state["credentials"].get(state["profiles"].get(profile_id))
        return self.metadata(row) if row else None

    def resolve(self, identifier):
        row = self.read()["credentials"].get(identifier)
        if row:
            return row["key"]
        raise ConversationError("authentication", "The original Anthropic API credential is unavailable")
