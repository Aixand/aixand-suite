"""Suite-owned device registry and transfer journal. SQLite stays on the event loop."""
import asyncio
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import socket
import stat
import threading
import time
from urllib.parse import quote, urlsplit
import uuid

from .protocol import CHUNK, MAX_FILE, PORT, ConnectError, ConnectHTTPError, address, filename, identifier, request, response_json
from . import credential_crypto as crypto

ACTIVE = {"preparing", "sending", "cancelling"}
PROFILE_OPERATIONS = frozenset({"connect-profile-list", "connect-profile-create", "connect-profile-status", "connect-profile-remove"})
DEVICE_OPERATIONS = frozenset({"connect-status", "connect-configure", "connect-peers", "connect-devices", "connect-chat-devices",
                               "connect-pair", "connect-revoke", "connect-forget"})
TRANSFER_OPERATIONS = frozenset({"connect-transfers", "connect-send", "connect-check", "connect-cancel"})


def label(value):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 128 or any(ord(c) < 32 for c in value):
        raise ConnectError("Use a device name between 1 and 128 characters")
    return value.strip()


def api_url(value):
    parsed = urlsplit(value)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password
            or parsed.query or parsed.fragment or parsed.path.rstrip("/") not in ("", "/api")):
        raise ConnectError("Use an HTTPS NetBird API URL, such as https://api.netbird.io/api")
    return value.rstrip("/") + ("/api" if not parsed.path.rstrip("/") else "")


def netbird_peers(url, token):
    parsed = urlsplit(api_url(url))
    connection = http.client.HTTPSConnection(parsed.hostname, parsed.port, timeout=8)
    try:
        connection.request("GET", parsed.path + "/peers", headers={"Authorization": "Token " + token, "Accept": "application/json"})
        response = connection.getresponse()
        if response.status != 200:
            raise ConnectError(f"NetBird rejected the request ({response.status}); check the API URL and token permissions")
        result = response_json(response)
        if not isinstance(result, list) or len(result) > 10000:
            raise ConnectError("NetBird returned an invalid peer list")
        peers = []
        for peer in result:
            try:
                peers.append({"id": str(peer["id"])[:128], "name": label(peer["name"]),
                              "ip": address(peer["ip"]), "os": str(peer.get("os", ""))[:128],
                              "connected": peer.get("connected") is True})
            except (ValueError, KeyError, TypeError):
                continue
        return peers
    except (OSError, http.client.HTTPException):
        raise ConnectError("Could not reach the NetBird API") from None
    finally:
        connection.close()


class Control:
    def __init__(self):
        self.stop = threading.Event()
        self.connection = None
        self.lock = threading.Lock()

    def cancel(self):
        self.stop.set()
        with self.lock:
            connection = self.connection
            if connection and connection.sock:
                try:
                    connection.sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass


def open_source(root, source):
    """Pin every directory and the file on the Linux Suite host; reject link escapes."""
    root = Path(root).resolve(strict=True)
    path = Path(source)
    if path.is_absolute():
        try:
            path = path.relative_to(root)
        except ValueError:
            raise ConnectError("The source file must be inside this chat's project") from None
    if not path.parts or ".." in path.parts:
        raise ConnectError("The source file must be inside this chat's project")
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in path.parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd); fd = child
        file_fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        info = os.fstat(file_fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_FILE:
            os.close(file_fd)
            raise ConnectError("Select one regular file up to 20 GiB")
        return os.fdopen(file_fd, "rb"), info
    finally:
        os.close(fd)


class Connect:
    def __init__(self, db, output, get_chat, *, peers_fetch=netbird_peers, allow_loopback=False):
        self.db, self.output, self.get_chat = db, output, get_chat
        self.peers_fetch, self.allow_loopback = peers_fetch, allow_loopback
        self.tasks, self.controls = {}, {}
        self.closing = False
        self.device_lock = asyncio.Lock()
        self.peer_lock = asyncio.Lock()
        self.cached_peers = None
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS connect_settings (id INTEGER PRIMARY KEY, record TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS connect_devices (id TEXT PRIMARY KEY, record TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS connect_project_roots (id TEXT PRIMARY KEY, roots TEXT NOT NULL)")
            db.execute("CREATE TABLE IF NOT EXISTS connect_revocations (id TEXT PRIMARY KEY)")
            db.execute("CREATE TABLE IF NOT EXISTS connect_transfers (id TEXT PRIMARY KEY, chat TEXT NOT NULL, signature TEXT NOT NULL, record TEXT NOT NULL)")
            db.execute("CREATE INDEX IF NOT EXISTS connect_transfer_signature ON connect_transfers(signature)")
            db.execute("CREATE INDEX IF NOT EXISTS connect_transfer_chat ON connect_transfers(chat)")
        for (raw,) in db.execute("SELECT record FROM connect_transfers").fetchall():
            row = json.loads(raw)
            if row["status"] in ACTIVE:
                row.update(status="uncertain" if row["status"] != "preparing" else "failed",
                           error="Suite restarted. Check delivery before retrying." if row["status"] != "preparing" else "Suite restarted before sending the file.")
                self.save(row, emit=False)
        from .project_copies import ProjectCopies
        self.copies = ProjectCopies(self)

    def config(self):
        row = self.db.execute("SELECT record FROM connect_settings WHERE id=1").fetchone()
        return json.loads(row[0]) if row else None

    def settings(self):
        config = self.config()
        return {"configured": bool(config), "apiUrl": config["apiUrl"] if config else "https://api.netbird.io/api"}

    async def peers(self, *, max_age=0):
        async with self.peer_lock:
            config = self.config()
            if not config:
                return []
            saved = self.cached_peers
            if saved and saved[0] == config and time.monotonic() - saved[1] < max_age:
                return saved[2]
            peers = await asyncio.to_thread(self.peers_fetch, config["apiUrl"], config["token"])
            self.cached_peers = (config, time.monotonic(), peers)
            return peers

    def devices(self):
        return [json.loads(row[0]) for row in self.db.execute("SELECT record FROM connect_devices")]

    def device(self, key):
        row = self.db.execute("SELECT record FROM connect_devices WHERE id=?", (identifier(key),)).fetchone()
        if not row:
            raise ConnectError("Device was not found; pair it in Settings → Devices")
        return json.loads(row[0])

    def save_device(self, device):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO connect_devices VALUES (?,?)", (device["id"], json.dumps(device)))

    @staticmethod
    def public_device(device):
        return {key: device.get(key) for key in ("id", "peerId", "name", "ip", "port", "os", "receiveDir", "instanceId", "paired")}

    def chat_devices(self):
        roots = dict(self.db.execute("SELECT id, roots FROM connect_project_roots"))
        return [{"id": device["id"], "name": device["name"], "projectRoots": json.loads(roots.get(device["id"], "[]"))}
                for device in self.devices() if device.get("paired") and not device.get("revocationPending")]

    def remember_project_roots(self, key, info):
        roots = info.get("projectRoots")
        if roots is None:
            roots = []
        if isinstance(roots, list) and len(roots) <= 32 and all(
                isinstance(path, str) and 0 < len(path) <= 4096 and "\x00" not in path for path in roots):
            with self.db:
                self.db.execute("INSERT INTO connect_project_roots VALUES (?, ?) ON CONFLICT(id) DO UPDATE "
                                "SET roots=excluded.roots WHERE roots != excluded.roots", (key, json.dumps(roots)))

    def verify_info(self, device, info):
        if (not isinstance(info, dict) or info.get("protocol") != 1 or info.get("instanceId") != device.get("instanceId")
                or info.get("receiveDir") != device.get("receiveDir") or type(info.get("maxBytes")) is not int
                or info["maxBytes"] < 0):
            raise ConnectError("The companion identity or receiving folder changed. Pair this device again")

    def confirm_pair(self, device, info):
        if not isinstance(info, dict) or info.get("protocol") != 1:
            raise ConnectError("Unsupported companion protocol")
        identifier(info.get("instanceId"))
        if not isinstance(info.get("receiveDir"), str) or len(info["receiveDir"]) > 4096:
            raise ConnectError("Invalid companion receiving folder")
        paired = {**device, "instanceId": info["instanceId"], "receiveDir": info["receiveDir"],
                  "os": str(info.get("os", ""))[:128], "paired": True}
        self.verify_info(paired, info)
        key = info.get("credentialKey")
        if crypto.valid_key(key):
            paired["credentialKey"] = key
        self.save_device(paired)
        self.remember_project_roots(paired["id"], info)
        return self.public_device(paired)

    async def paired_host(self, device, *, max_age=0):
        host = address(device["ip"], loopback=self.allow_loopback)
        peer = next((row for row in await self.peers(max_age=max_age) if row["id"] == device["peerId"]), None)
        if not peer or not peer["connected"] or peer["ip"] != host:
            raise ConnectError("Reach this device at its saved NetBird address and try again")
        return host

    async def remote_request(self, key, path, body=None, *, instance_id=None, timeout=5, mutation=False, capability=None):
        device = self.device(key)
        if not device.get("paired") or device.get("revocationPending"):
            raise ConnectError("This device needs an active pairing")
        if instance_id is not None and device["instanceId"] != instance_id:
            raise ConnectError("This chat belongs to a different companion instance")
        host = await self.paired_host(device, max_age=0 if mutation else 5)
        endpoint = (host, device["port"], device["token"])
        info = await asyncio.to_thread(request, *endpoint, 'GET', '/v1/info')
        self.verify_info(device, info)
        if self.device(key) != device:
            raise ConnectError("Device pairing changed while checking the companion")
        self.remember_project_roots(key, info)
        capabilities = info.get('capabilities')
        if path.startswith('/v1/managers/sessions/') and (not isinstance(capabilities, dict) or capabilities.get('managedChat') is not True):
            raise ConnectError("Update the companion and configure a project root to use managed Chat")
        if capability and (not isinstance(capabilities, dict) or capabilities.get(capability) is not True):
            if capability == "credentialProfiles":
                raise ConnectError("Update the companion to manage Codex authorizations")
            raise ConnectError("Configure a project root on the companion before copying a project")
        if capability == "credentialProfiles" and device.get("credentialKey") and info.get("credentialKey") != device["credentialKey"]:
            raise ConnectError("This companion's credential identity changed")
        try:
            return await asyncio.to_thread(request, *endpoint, 'GET' if body is None else 'POST', path, body, timeout=timeout)
        except ConnectHTTPError:
            raise
        except ConnectError as error:
            if mutation:
                raise http.client.HTTPException("The companion could not confirm this request") from error
            raise

    async def profile_operation(self, op, args, export):
        async with self.device_lock:
            device = self.device(args["deviceId"])
            target = dict(instance_id=device.get("instanceId"), capability="credentialProfiles", timeout=50)
            if op == "connect-profile-list":
                return await self.remote_request(device["id"], "/v1/profiles", **target)
            if op == "connect-profile-create":
                key = identifier(args["key"])
                mode, lifetime = args["mode"], args["lifetime"]
                label = args.get("sourceProfile", "Device sign-in")
                body = dict(mode=mode, lifetime=lifetime, label=label)
                if mode == "copy":
                    if not device.get("credentialKey"):
                        raise ConnectError("Update and re-pair the companion before copying Server credentials")
                    if not crypto.available():
                        raise ConnectError("Install credential encryption support on the Suite Server")
                    auth = await asyncio.to_thread(export, label)
                    body["envelope"] = crypto.seal(device["credentialKey"], auth,
                                                  crypto.context(device["instanceId"], key, lifetime))
                action = "create"
            else:
                key = identifier(args["grantId"])
                action = "remove" if op == "connect-profile-remove" else "status"
                body = {}
            return await self.remote_request(device["id"], f"/v1/profiles/{key}/{action}", body,
                                             mutation=action != "status", **target)

    async def listing(self):
        inventory_error = None
        try:
            peers = {peer["id"]: peer for peer in await self.peers()}
        except ConnectError as error:
            peers, inventory_error = {}, str(error)
        semaphore = asyncio.Semaphore(4)

        async def inspect(device):
            value = self.public_device(device)
            peer = peers.get(device["peerId"])
            value.update(online=False, status="offline", error=None)
            if device.get("revocationPending"):
                value.update(status="revocation-pending", error="Revocation is unconfirmed. Retry when the companion is reachable.")
            elif not device.get("paired"):
                value.update(status="pairing-required", error="Finish pairing this device")
            elif inventory_error:
                value.update(status="unreachable", error="Device status is unavailable while NetBird inventory cannot be loaded")
            elif peer and peer["ip"] != device["ip"]:
                value.update(status="pairing-required", error="NetBird address changed; pair this device again")
            elif peer and peer["connected"]:
                async with semaphore:
                    try:
                        info = await asyncio.to_thread(request, device["ip"], device["port"], device["token"], "GET", "/v1/info")
                        self.verify_info(device, info)
                        if device == next((row for row in self.devices() if row["id"] == device["id"]), None):
                            self.remember_project_roots(device["id"], info)
                        capabilities = info.get("capabilities")
                        value.update(online=True, status="ready", capabilities={
                            key: capabilities.get(key) is True for key in ("files", "codex", "projectSnapshots", "managerDiscovery", "managedChat", "credentialProfiles")
                        } if isinstance(capabilities, dict) else {"files": True, "codex": False})
                        value["credentialCopy"] = bool(device.get("credentialKey") and crypto.available() and
                                                       info.get("credentialKey") == device["credentialKey"])
                    except ConnectHTTPError as error:
                        if error.status == 401:
                            value.update(status="pairing-required", error="The companion no longer accepts this pairing")
                        else:
                            value.update(status="unreachable", error="Companion could not report its status")
                    except ConnectError as error:
                        value.update(status="pairing-required", error=str(error))
                    except (OSError, ValueError, http.client.HTTPException):
                        value.update(status="unreachable", error="Companion unavailable. Check its process, pairing, and NetBird access policy")
            return value
        devices = self.devices()
        observed = await asyncio.gather(*(inspect(device) for device in devices))
        current = {device["id"]: device for device in self.devices()}
        return {**self.settings(), "inventoryError": inventory_error,
                "devices": [value for device, value in zip(devices, observed) if current.get(device["id"]) == device]}

    async def configure(self, args):
        url, token = api_url(args["apiUrl"]), args["token"].strip()
        if not 16 <= len(token) <= 4096 or any(ord(c) < 33 or ord(c) > 126 for c in token):
            raise ConnectError("Enter a valid NetBird API token")
        async with self.device_lock:
            if self.config() and self.config()["apiUrl"] != url and self.devices():
                raise ConnectError("Remove paired devices before switching NetBird accounts or API hosts")
            await asyncio.to_thread(self.peers_fetch, url, token)
            with self.db:
                self.db.execute("INSERT OR REPLACE INTO connect_settings VALUES (1,?)", (json.dumps({"apiUrl": url, "token": token}),))
        return self.settings()

    async def pair(self, args):
        async with self.device_lock:
            if self.transfer_slots_used():
                raise ConnectError("Wait for active transfers and project copies before pairing devices")
            peer = next((p for p in await self.peers() if p["id"] == args["peerId"]), None)
            if not peer or not peer["connected"]:
                raise ConnectError("Select an online device from your NetBird peer list")
            host = address(peer["ip"], loopback=self.allow_loopback)
            port, name, key = args.get("port", PORT), label(args["name"]), identifier(args["key"])
            if type(port) is not int or not 1 <= port <= 65535:
                raise ConnectError("Invalid companion port")
            if not re.fullmatch(r"[A-Za-z0-9_-]{43}", args["code"]):
                raise ConnectError("Enter the companion's one-time pairing code")
            devices = self.devices()
            previous = next((d for d in devices if d["peerId"] == peer["id"]), None)
            if any(d != previous and name.casefold() in (d['name'].casefold(), (d.get('pendingPair') or d)['name'].casefold()) for d in devices):
                raise ConnectError("Choose a unique device name")
            if not previous and len(devices) >= 16:
                raise ConnectError("This MVP supports up to 16 paired devices")
            if previous and previous.get("revocationPending"):
                raise ConnectError("Finish revoking the existing connection before pairing again")
            intent = {"peerId": peer["id"], "ip": host, "port": port, "name": name}
            pending = previous.get("pendingPair") if previous and previous.get("paired") else previous
            retained = next((row for row in (pending, previous) if row and row.get("pairKey") == key), None)
            if retained and any(retained.get(field) != value for field, value in intent.items()):
                raise ConnectError("This pairing attempt belongs to different device settings")
            if retained and retained.get("paired"):
                return self.public_device(retained)
            if previous and self.copies.pending(device_id=previous["id"]):
                raise ConnectError("Resolve pending project copies before changing this pairing")
            device = {**intent, "id": previous["id"] if previous else str(uuid.uuid4()), "paired": False,
                      "pairKey": key, "token": retained["token"] if retained else secrets.token_urlsafe(32)}
            self.save_device({**previous, "pendingPair": device} if previous and previous.get("paired") else device)
            try:
                info = await asyncio.to_thread(request, host, port, args["code"], "POST", "/v1/pair", {"token": device["token"]})
            except (OSError, ValueError, http.client.HTTPException) as error:
                if isinstance(error, ConnectHTTPError) and error.status == 423:
                    if previous:
                        self.save_device(previous)
                    raise ConnectError(str(error)) from None
                try:
                    # A lost pairing response must not force another credential exchange.
                    info = await asyncio.to_thread(request, host, port, device["token"], "GET", "/v1/info")
                except (OSError, ValueError, http.client.HTTPException):
                    raise ConnectError("Could not pair. Check the companion, NetBird policy, and pairing code; retry or generate a new code") from None
            return self.confirm_pair(device, info)

    async def revoke(self, key):
        key = identifier(key)
        async with self.device_lock:
            result = {"deviceId": key, "revoked": True}
            if self.db.execute("SELECT 1 FROM connect_revocations WHERE id=?", (key,)).fetchone():
                return result
            device = self.device(key)
            if not device.get("paired"):
                raise ConnectError("Finish pairing before revoking this device")
            if self.pending_for(key):
                raise ConnectError("Resolve active or uncertain transfers before revoking access")
            if self.copies.pending(device_id=key):
                raise ConnectError("Resolve pending project copies before revoking access")
            host = await self.paired_host(device)
            self.save_device({**device, "revocationPending": True})

            async def revoke_with(token):
                return await asyncio.to_thread(request, host, device["port"], token, "DELETE", "/v1/pair",
                                               {"instanceId": device["instanceId"]})
            try:
                try:
                    receipt = await revoke_with(device["token"])
                except ConnectHTTPError as error:
                    pending = device.get("pendingPair")
                    if error.status != 401 or not pending or (pending["ip"], pending["port"]) != (host, device["port"]):
                        raise
                    receipt = await revoke_with(pending["token"])
            except ConnectHTTPError as error:
                if error.status in (404, 409, 423) and not device.get("revocationPending"):
                    # Explicit rejections did not revoke this pairing.
                    self.save_device(device)
                if error.status == 404:
                    raise ConnectError("Update the companion on this device and retry revocation") from None
                if error.status == 409:
                    raise ConnectError("The companion identity changed. Revocation could not be confirmed") from None
                if error.status == 423:
                    raise ConnectError(str(error)) from None
                raise ConnectError("Revocation is unconfirmed. Check the pairing and retry") from None
            except (OSError, ValueError, http.client.HTTPException):
                raise ConnectError("Revocation is unconfirmed. Check the companion and retry") from None
            if not isinstance(receipt, dict) or receipt.get("revoked") is not True or receipt.get("instanceId") != device["instanceId"]:
                raise ConnectError("The companion did not confirm revocation for this device")
            with self.db:
                self.db.execute("INSERT INTO connect_revocations VALUES (?)", (key,))
                self.db.execute("DELETE FROM connect_devices WHERE id=?", (key,))
                self.db.execute("DELETE FROM connect_project_roots WHERE id=?", (key,))
            return result

    async def forget(self, key):
        async with self.device_lock:
            device = self.device(key)
            if device.get("paired"):
                raise ConnectError("Use Revoke access so the companion removes Suite's credential")
            if self.pending_for(device["id"]):
                raise ConnectError("Resolve active or uncertain transfers before removing this device")
            if self.copies.pending(device_id=key):
                raise ConnectError("Resolve pending project copies before removing this device")
            host = await self.paired_host(device)
            try:
                info = await asyncio.to_thread(request, host, device["port"], device["token"], "GET", "/v1/info")
            except ConnectHTTPError as error:
                if error.status != 401:
                    raise ConnectError("Check the companion before removing this pairing attempt") from None
            except (OSError, ValueError, http.client.HTTPException):
                raise ConnectError("Check the companion before removing this pairing attempt") from None
            else:
                self.confirm_pair(device, info)
                raise ConnectError("The companion accepted this pairing. Use Revoke access to remove it")
            with self.db:
                self.db.execute("DELETE FROM connect_devices WHERE id=?", (device["id"],))
                self.db.execute("DELETE FROM connect_project_roots WHERE id=?", (device["id"],))
            return {"removed": True}

    def get(self, key, chat_id=None):
        row = self.db.execute("SELECT record FROM connect_transfers WHERE id=?", (identifier(key),)).fetchone()
        value = json.loads(row[0]) if row else None
        if not value or chat_id and value["chatId"] != chat_id:
            raise ConnectError("Transfer was not found in this conversation")
        return value

    def transfers(self, chat_id=None):
        rows = self.db.execute("SELECT record FROM connect_transfers" + (" WHERE chat=?" if chat_id else "") +
                               " ORDER BY rowid DESC LIMIT 100", (chat_id,) if chat_id else ()).fetchall()
        return [json.loads(row[0]) for row in rows]

    def pending_for(self, device_id):
        # Enforcement must include old uncertain operations outside the UI's history page.
        return [row for (raw,) in self.db.execute("SELECT record FROM connect_transfers")
                if (row := json.loads(raw))["deviceId"] == device_id and row["status"] in ACTIVE | {"uncertain"}]

    def has_pending_transfers(self, chat_id):
        return any(json.loads(raw)["status"] in ACTIVE | {"uncertain"} for (raw,) in
                   self.db.execute("SELECT record FROM connect_transfers WHERE chat=?", (chat_id,)))

    def save(self, row, *, emit=True):
        row["revision"] = row.get("revision", 0) + 1
        row["updatedAt"] = time.time() * 1000
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO connect_transfers VALUES (?,?,?,?)",
                            (row["id"], row["chatId"], row["signature"], json.dumps(row)))
        if emit:
            self.output({"type": "connect-transfer-updated", "transfer": dict(row)})

    def progress(self, key, changes):
        row = self.get(key)
        if row["status"] not in ACTIVE or row["status"] == "cancelling":
            return
        row.update(changes)
        self.save(row)

    def saved_project(self, source):
        if source.get("deviceId"):
            raise ConnectError("Send files from a project on the Suite Server")
        if not source.get("projectId"):
            raise ConnectError("Open a chat in a saved project before sending a file")
        project = self.db.execute("SELECT path FROM projects WHERE id=?", (source["projectId"],)).fetchone()
        if not project or Path(project[0]).resolve() != Path(source["cwd"]).resolve():
            raise ConnectError("This chat's saved project is unavailable or has moved")
        return project[0]

    def transfer_slots_used(self):
        return len(self.tasks) + len(self.copies.tasks)

    async def send(self, source, args, turn=None, call=None):
        if self.closing:
            raise ConnectError("Aixand Connect is shutting down")
        if self.device_lock.locked():
            raise ConnectError("Wait for device pairing to finish before sending")
        project = self.saved_project(source)
        device = self.device(args["deviceId"])
        if not device.get("paired") or device.get("revocationPending"):
            raise ConnectError("This device needs an active pairing before it can receive files")
        path = args["path"]
        if not isinstance(path, str) or not 1 <= len(path) <= 4096 or "\x00" in path:
            raise ConnectError("Select a file inside the current project")
        name = filename(args.get("name") or Path(path).name)
        signature = hashlib.sha256(json.dumps([source["id"], turn or args.get("key"), device["id"], path, name]).encode()).hexdigest()
        previous = self.db.execute("SELECT record FROM connect_transfers WHERE signature=?", (signature,)).fetchone()
        if previous:
            return {**json.loads(previous[0]), "accepted": True}
        if any(row["name"] == name for row in self.pending_for(device["id"])):
            raise ConnectError("A transfer to that filename is active or unconfirmed. Inspect it before sending again")
        if self.transfer_slots_used() >= 4:
            raise ConnectError("Four transfers or project copies are active. Wait for one to finish")
        # Validate source before accepting, without hashing on the event loop.
        try:
            stream, info = open_source(project, path)
            stream.close()
        except OSError:
            raise ConnectError("Source is unavailable or contains a symbolic link; select a regular project file") from None
        now = time.time() * 1000
        row = {"id": str(uuid.uuid4()), "chatId": source["id"], "sourceTurnId": turn, "sourceCallId": call,
               "deviceId": device["id"], "device": device["name"], "source": path, "name": name,
               "status": "preparing", "bytesSent": 0, "size": info.st_size, "sha256": None,
               "destination": None, "error": None, "createdAt": now, "signature": signature}
        self.save(row)
        control = self.controls[row["id"]] = Control()
        task = asyncio.create_task(self.run(row["id"], project, device, control))
        self.tasks[row["id"]] = task
        task.add_done_callback(lambda _task: (self.tasks.pop(row["id"], None), self.controls.pop(row["id"], None)))
        return {**row, "accepted": True}

    def transfer(self, row, root, device, control, progress, *, capability="files"):
        attempted = False
        try:
            with open_source(root, row["source"])[0] as stream:
                before = os.fstat(stream.fileno())
                checksum = hashlib.sha256()
                while data := stream.read(CHUNK):
                    if control.stop.is_set():
                        return {"status": "cancelled", "error": "Cancelled before sending"}
                    checksum.update(data)
                after = os.fstat(stream.fileno())
                if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                    raise ConnectError("Source changed while preparing the transfer; retry when it is stable")
                sha256 = checksum.hexdigest()
                info = request(device["ip"], device["port"], device["token"], "GET", "/v1/info")
                self.verify_info(device, info)
                capabilities = info.get("capabilities", {"files": True})
                if not isinstance(capabilities, dict) or capabilities.get(capability) is not True:
                    raise ConnectError("This device does not accept files" if capability == "files"
                                       else "Configure a project root on the companion before copying a project")
                if before.st_size > info["maxBytes"]:
                    raise ConnectError("File exceeds this device's receiving limit")
                request(device["ip"], device["port"], device["token"], "POST", "/v1/validate",
                        {"name": row["name"], "size": before.st_size})
                if control.stop.is_set():
                    return {"status": "cancelled", "error": "Cancelled before sending"}
                progress({"status": "sending", "sha256": sha256, "size": before.st_size})
                stream.seek(0)
                connection = http.client.HTTPConnection(device["ip"], device["port"], timeout=30)
                with control.lock:
                    control.connection = connection
                try:
                    attempted = True
                    connection.putrequest("PUT", "/v1/transfers/" + row["id"])
                    for key, value in {"Authorization": "Bearer " + device["token"], "Content-Length": str(before.st_size),
                                       "X-Filename": quote(row["name"], safe=""), "X-SHA256": sha256,
                                       "Connection": "close"}.items():
                        connection.putheader(key, value)
                    connection.endheaders()
                    sent, last = 0, 0
                    while sent < before.st_size:
                        if control.stop.is_set():
                            raise ConnectError("Cancelled")
                        data = stream.read(min(CHUNK, before.st_size - sent))
                        if not data:
                            raise ConnectError("Source changed during transfer")
                        connection.send(data); sent += len(data)
                        if time.monotonic() - last >= 0.25:
                            progress({"bytesSent": sent}); last = time.monotonic()
                    receipt = response_json(connection.getresponse())
                    return self.receipt(row, receipt, sha256, before.st_size)
                finally:
                    with control.lock:
                        control.connection = None
                    connection.close()
        except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException) as error:
            if attempted:
                try:
                    receipt = request(device["ip"], device["port"], device["token"], "DELETE" if control.stop.is_set() else "GET", "/v1/transfers/" + row["id"])
                    return self.receipt(row, receipt, sha256, before.st_size)
                except (OSError, ValueError, http.client.HTTPException):
                    return {"status": "uncertain", "sha256": sha256, "size": before.st_size,
                            "error": "Connection lost. Check delivery before retrying; the destination may have received the file"}
            return {"status": "cancelled" if control.stop.is_set() else "failed",
                    "error": str(error) if isinstance(error, ConnectError) else "Device or source unavailable. Check the companion and NetBird connection"}

    @staticmethod
    def receipt(row, receipt, sha256, size):
        if not isinstance(receipt, dict) or receipt.get("id") != row["id"]:
            raise ConnectError("Invalid delivery receipt")
        if receipt.get("status") == "completed":
            if receipt.get("sha256") != sha256 or receipt.get("size") != size or receipt.get("name") != row["name"]:
                raise ConnectError("Delivery receipt does not match the source file")
            return {"status": "completed", "sha256": sha256, "size": size, "bytesSent": size,
                    "destination": receipt["destination"], "error": None}
        if receipt.get("status") in ("failed", "cancelled"):
            return {"status": receipt["status"], "sha256": sha256, "error": str(receipt.get("error") or "Transfer failed")[:300]}
        return {"status": "uncertain", "sha256": sha256, "error": "Receiver has not confirmed completion. Check delivery again before retrying"}

    async def run(self, key, root, device, control):
        loop = asyncio.get_running_loop()
        try:
            peer = next((p for p in await self.peers() if p["id"] == device["peerId"]), None)
            if not peer or not peer["connected"] or peer["ip"] != device["ip"]:
                raise ConnectError("Device is offline or its NetBird address changed; check Devices settings")
            result = await asyncio.to_thread(self.transfer, self.get(key), root, device, control,
                                           lambda changes: loop.call_soon_threadsafe(self.progress, key, changes))
        except Exception as error:
            result = {"status": "failed", "error": str(error) if isinstance(error, ConnectError) else "Transfer could not start"}
        row = self.get(key)
        row.update(result)
        self.save(row)

    async def cancel(self, key, chat_id=None):
        row = self.get(key, chat_id)
        control = self.controls.get(key)
        if control and row["status"] in ACTIVE:
            control.cancel()
            row.update(status="cancelling", error=None)
            self.save(row)
        elif row["status"] == "uncertain":
            return await self.check(key, chat_id, cancel=True)
        return row

    async def check(self, key, chat_id=None, *, cancel=False):
        row = self.get(key, chat_id)
        if row["status"] != "uncertain":
            return row
        device = self.device(row["deviceId"])
        try:
            receipt = await self.transfer_receipt(device, key, cancel=cancel)
            row = self.get(key, chat_id)
            if row["status"] == "uncertain":
                row.update(self.receipt(row, receipt, row["sha256"], row["size"]))
                self.save(row)
        except (OSError, ValueError, http.client.HTTPException):
            raise ConnectError("Delivery is still unconfirmed. Check the companion before retrying") from None
        return row

    async def transfer_receipt(self, device, key, *, cancel=False):
        host = await self.paired_host(device)
        endpoint = (host, device["port"], device["token"])
        info = await asyncio.to_thread(request, *endpoint, "GET", "/v1/info")
        self.verify_info(device, info)
        if self.device(device["id"]) != device:
            raise ConnectError("Device pairing changed while checking the companion")
        return await asyncio.to_thread(request, *endpoint, "DELETE" if cancel else "GET", "/v1/transfers/" + identifier(key))

    async def execute(self, op, args):
        if op == "connect-status":
            return self.settings()
        if op == "connect-configure":
            return await self.configure(args)
        if op == "connect-peers":
            return {"peers": await self.peers()}
        if op == "connect-devices":
            return await self.listing()
        if op == "connect-chat-devices":
            return {"devices": self.chat_devices()}
        if op == "connect-pair":
            return await self.pair(args)
        if op == "connect-revoke":
            return await self.revoke(args["deviceId"])
        if op == "connect-forget":
            return await self.forget(args["deviceId"])
        if op == "connect-transfers":
            return {"transfers": self.transfers(args.get("chatId"))}
        if op == "connect-send":
            return await self.send(self.get_chat(args["chatId"]), args)
        if op == "connect-cancel":
            return await self.cancel(args["transferId"], args.get("chatId"))
        if op == "connect-check":
            return await self.check(args["transferId"], args.get("chatId"))
        raise ConnectError("Unknown Connect action")

    async def tool(self, name, args, source, turn, call):
        if name == "list_devices":
            return await self.listing()
        if name == "send_file":
            return await self.send(source, args, turn, call)
        if name == "get_file_transfer":
            return await self.check(args["transferId"], source["id"])
        if name == "cancel_file_transfer":
            return await self.cancel(args["transferId"], source["id"])
        raise ConnectError("Unknown Connect tool")

    async def close(self):
        self.closing = True
        for control in self.controls.values():
            control.cancel()
        await asyncio.gather(*self.tasks.values(), self.copies.close(), return_exceptions=True)
