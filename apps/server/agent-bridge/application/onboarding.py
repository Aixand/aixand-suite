"""Suite onboarding projections and profile operations over Agent Manager's public SDK.

This module owns no provider installer, credentials or environment registry.
"""
from copy import deepcopy
import asyncio
import time

from agent_manager import Error
import conversation_manager

SUPPORTED_PROVIDERS = ("codex", "opencode", "claude", "copilot", "antigravity")
NATIVE_STATUS_PROVIDERS = ("codex", "claude", "copilot", "antigravity")
LOGIN_STATUS_MAX_AGE = 60


def claude_sdk_support():
    check = getattr(conversation_manager, "claude_sdk_support", None)
    if check is None:
        return dict(compatible=False, installedVersion=None, recommendedVersion=None,
                    reason="Update Conversation Manager on the workspace host to use Claude Chat.")
    return check()


def copilot_sdk_support():
    check = getattr(conversation_manager, "sdk_support", None)
    if check is None:
        return dict(compatible=False, installedVersion=None, recommendedVersion=None,
                    reason="Update Conversation Manager on the workspace host to use Copilot Chat.")
    return check("copilot")


def antigravity_acp_support(version):
    check = getattr(conversation_manager, "antigravity_acp_support", None)
    return check(version) if check else {"compatible": False, "reason": "Update the Suite Server to use Antigravity Chat."}


async def refresh_login(client, profile):
    """Reconcile external native sign-ins without probing on every catalog poll."""
    profile = deepcopy(profile)
    login = profile.get("login") or {}
    checked = login.get("checked_at")
    fresh = isinstance(checked, (int, float)) and 0 <= time.time() - checked < LOGIN_STATUS_MAX_AGE
    if profile.get("provider") in NATIVE_STATUS_PROVIDERS and not fresh:
        try:
            profile["login"] = await asyncio.wait_for(client.login_status(profile["profile"]), timeout=22)
        except (Error, OSError, asyncio.TimeoutError):
            # A failed probe is uncertainty, not evidence that credentials are missing.
            profile["login"] = {"state": "unknown", "verification": "unavailable"}
    return profile


async def inventory(client, clients, credentials=None):
    snapshot = deepcopy(await client.providers())
    for row in snapshot["providers"]:
        provider = row["provider"]
        if provider == "antigravity":
            row["profiles"] = [profile for profile in row.get("profiles", []) if profile.get("profile") == "default"]
        if provider in NATIVE_STATUS_PROVIDERS and provider in clients and row.get("terminalUsable", row.get("usable", False)):
            row["profiles"] = list(await asyncio.gather(*(
                refresh_login(clients[provider], profile) for profile in row.get("profiles", [])
            )))
    return inventory_view(snapshot, credentials)


def login_ready(login):
    login = login or {}
    return login.get("state") == "signed-in" or (
        login.get("state") == "unknown" and login.get("verification") == "native-command-completed"
    )


def profile_view(profile, installed=True, credentials=None, sdk=None, cli_version=None):
    profile = deepcopy(profile)
    login = profile.get("login") or {}
    ready = installed and (profile.get("provider") == "opencode" or login_ready(login))
    verification = "verified" if login.get("state") == "signed-in" else "unsupported"
    profile.update(identity=profile.get("profile_id"), auth=None, authMode="native")
    terminal = {
        "ready": ready,
        "reason": None if ready else ("Sign in to this native profile." if login.get("state") == "signed-out"
                                     else "Sign-in status needs checking.") if installed else "Install the provider CLI first.",
        "verification": verification if ready else "unchecked",
    }
    profile["readiness"] = {**profile.get("readiness", {}), **terminal, "terminal": terminal}
    if profile.get("provider") == "copilot":
        terminal.update(available=installed, signInRequired=installed and not ready)
        sdk = sdk or copilot_sdk_support()
        if not installed:
            chat = dict(ready=False, code="cli_required", reason="Install a compatible Copilot CLI on the workspace host.")
        elif not sdk["compatible"]:
            chat = dict(ready=False, code="sdk_required", reason=sdk["reason"])
        elif login.get("state") != "signed-in":
            chat = dict(ready=False, code="sign_in_required", reason="Sign in to this Copilot profile and check its status.")
        else:
            chat = dict(ready=True, verification="verified")
        profile.update(sdk_authentication="profile-login")
        profile["readiness"].update(chat=chat, backends={"copilot-sdk": chat})
    if profile.get("provider") == "antigravity":
        terminal.update(available=installed, signInRequired=installed and not ready)
        acp = antigravity_acp_support(cli_version)
        if not installed:
            chat = dict(ready=False, code="cli_required", reason="Install the official Antigravity CLI on the Server.")
        elif not acp["compatible"]:
            chat = dict(ready=False, code="upgrade_required", reason=acp["reason"])
        elif login.get("state") != "signed-in":
            chat = dict(ready=False, code="sign_in_required", reason="Connect your Google account to Antigravity on the Server.")
        else:
            chat = dict(ready=True, verification="verified")
        profile["readiness"].update(chat=chat, backends={"antigravity-acp": chat})
    if profile.get("provider") == "claude":
        terminal.update(available=installed, signInRequired=installed and not ready)
        credential = None
        storage_error = None
        if credentials and profile.get("profile_id"):
            try:
                credential = credentials.assigned(profile["profile_id"])
            except conversation_manager.ConversationError as error:
                storage_error = error.message
        sdk = sdk or claude_sdk_support()
        profile.update(sdk_credential=credential, sdk_authentication="api-key")
        chat = dict(ready=False, verification="unchecked")
        if not installed:
            chat.update(code="cli_required", reason="Install a compatible Claude Code CLI on the workspace host.")
        elif not sdk["compatible"]:
            chat.update(code="sdk_required", reason=sdk["reason"])
        elif storage_error:
            chat.update(code="credential_required", reason=storage_error)
        elif not credential:
            chat.update(code="credential_required", reason="Assign an Anthropic API key to this profile to use Chat.")
        else:
            chat.update(ready=True, verification="configured")
        profile["readiness"].update(chat=chat, backends={"claude-sdk": chat})
    return profile


def inventory_view(snapshot, credentials=None):
    snapshot = deepcopy(snapshot)
    providers = [row for row in snapshot["providers"] if row["provider"] in SUPPORTED_PROVIDERS]
    for row in providers:
        row["capability"] = {
            **row.get("capability", {}), "provider": row["provider"],
            "authMode": "native", "savedAuth": False,
        }
        row["authentication"] = {**row.get("authentication", {}), "authMode": "native", "savedAuth": False}
        installed = bool(row.get("terminalUsable", row.get("usable", False)))
        row["capability"]["installed"] = installed
        sdk = None
        if row["provider"] == "claude":
            sdk = claude_sdk_support()
            row["sdkInstallations"] = [dict(backend="claude-sdk", label="Claude Agent SDK",
                package="claude-agent-sdk", version=sdk["installedVersion"], requiredVersion=sdk["recommendedVersion"],
                required=False, installer=None, available=sdk["compatible"], error=sdk["reason"])]
        elif row["provider"] == "copilot":
            sdk = copilot_sdk_support()
            row["sdkInstallations"] = [dict(backend="copilot-sdk", label="Copilot SDK",
                package="github-copilot-sdk", version=sdk["installedVersion"], requiredVersion=sdk["recommendedVersion"],
                required=False, installer=None, available=sdk["compatible"], error=sdk["reason"])]
        row["profiles"] = [profile_view(profile, installed, credentials, sdk, row.get("version")) for profile in row.get("profiles", [])]
        row["configured"] = installed and bool(row["profiles"])
    snapshot.update(providers=providers, configured=any(row["configured"] for row in providers),
                    inventoryComplete=len(providers) == len(SUPPORTED_PROVIDERS) and all(row.get("available") for row in providers))
    return snapshot


async def get_profile(client, name, credentials=None):
    profile = await refresh_login(client, await client.get_profile(name))
    if profile.get("provider") in ("claude", "copilot", "antigravity"):
        doctor = await client.readiness(name)
        return profile_view(profile, cli_ready(doctor), credentials, cli_version=(doctor.get("installation") or {}).get("version"))
    return profile_view(profile, credentials=credentials)


def cli_ready(doctor):
    setup = doctor.get("setup") or {}
    installation = doctor.get("installation") or {}
    return bool(setup.get("enabled") and setup.get("executable") and not installation.get("error")
                and (installation.get("compatibility") or {}).get("compatible", True))


async def readiness(client, name, credentials=None):
    # Codex needs sign-in. OpenCode can use free models without sign-in.
    profile = await client.get_profile(name)
    if profile.get("provider") in NATIVE_STATUS_PROVIDERS:
        # These providers have bounded native status probes. Recheck at explicit
        # acceptance rather than treating a cached login as current evidence.
        await client.login_status(name)
    doctor = await client.readiness(name)
    result = profile_view({**profile, "login": doctor.get("login") or profile.get("login")}, cli_ready(doctor), credentials,
                          cli_version=(doctor.get("installation") or {}).get("version"))
    return {**result["readiness"], "environment_id": profile["environment_id"],
            "profile_id": profile["profile_id"], "login": doctor.get("login")}


async def create_profile(client, arguments):
    if client.manager.provider == "antigravity":
        raise Error("Antigravity uses the Server’s shared connection. Select its default profile to sign in.")
    if any(arguments.get(key) for key in ("auth", "claudeAccountId", "sdkCredential")):
        raise Error("Native profiles use their own provider login; saved-login assignments are unavailable")
    result = await client.manage_profiles(
        "create_profile", {"name": arguments["profile"], **({"model": arguments["model"]} if arguments.get("model") else {})},
        request_id=arguments.get("key"),
    )
    return {**result, "profile": profile_view(result["profile"])}


async def update_profile(client, arguments):
    changes = arguments["changes"]
    if set(changes) - {"model", "preferred", "preferIfUnset"}:
        raise Error("Native profiles own their provider login. Saved-login assignments are unavailable.")
    target = client.manager.resolve_profile(arguments["profile"])
    profile = await client.get_profile(target)
    if profile["revision"] != arguments["expectedRevision"]:
        raise Error("The profile alias changed. Refresh before retrying.")
    if changes.get("preferred") is False and profile["preferred"]:
        raise Error("Select another default profile before clearing this choice.")
    if "model" in changes and not profile["capabilities"].get("savedModels"):
        raise Error("This provider does not support a saved model selection.")
    if "model" in changes:
        await client.set_model(target, changes["model"], expected_revision=profile["environment_revision"])
    preferred = changes.get("preferred") is True
    if changes.get("preferIfUnset"):
        preferred = preferred or not any(row["preferred"] for row in await client.profiles())
    if preferred:
        await client.set_default_profile(target, expected_revision=profile["revision"])
    return {"profile": profile_view(await client.get_profile(target))}
