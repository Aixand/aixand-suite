# Changelog

User-visible changes to Aixand Suite are recorded here. Component versions may
differ; release entries identify the affected components.

## Unreleased

- Adds application, workspace-component and installed-tool inventories to Settings > Updates,
  including independent Manager Suite tools, Runner and orchestration MCP.
- Preserves reviewed independent product selections through restart and repair;
  full application upgrades require qualification for selected tool releases.
- Adds signed product feeds, exact companion planning, stale-plan rejection,
  native product-engine installation and retained partial-failure journals.
- Separates update-feed revisions from compiled package sequences so renewing
  signed metadata does not reinstall unchanged applications.

## 0.3.0-beta.4

- Includes managed Connect installers for Linux x86-64, Apple silicon macOS,
  and Windows x86-64. The Devices setup screen offers these downloads from the
  installed Suite or Server.
- Adds device-aware routing for managed chats and encrypted Codex profile
  authorization on paired devices. Pairing and per-profile approval are
  required.
- Carries forward the provider versions and packaging fixes from Suite
  0.2.0-beta.1.

## 0.3.0-beta.3 (private candidate)

- Checks the companion's configured Codex CLI against Conversation Manager's
  supported range. Devices shows the result, and comparison setup identifies
  unsupported versions before launching a test.
- Adds a native Linux x86-64 Desktop installer.

## 0.3.0-beta.2 (private candidate)

- Recognizes PowerShell command receipts in Connect project tests and comparisons.
- Records a device's confirmed refusal to start as a failed test so the pairing
  can be changed. Tests with uncertain delivery can still be checked after reconnecting.
- Qualified the Apple silicon companion for first-time pairing, verified file
  transfer, upgrade from the portable companion with retained chat history, and
  revocation.
- Use Codex CLI 0.166.0 for managed remote chats and comparisons in this candidate.

## 0.3.0-beta.1 (private candidate)

- Pair a device from Devices settings and install its managed companion for the current user.
- Open a remote Codex chat, send a file with a checksum receipt, or copy a saved project to a paired device.
- Run one test in a verified copy or compare the same snapshot and command on two devices. Chat keeps each result, exit code, output, and remote chat link.
- The Linux x86-64 Suite build was qualified with an Arch Linux and Windows x86-64 receiver. The checks covered fresh install, upgrade with retained pairing and chat history, comparison recovery after a receiver restart, and revocation.

## 0.3.0-alpha.4 (private candidate)

- Compares one source snapshot and test command across two paired devices.
- Adds a per-user managed companion installer that keeps receiver settings and pairing across upgrades.

## 0.3.0-alpha.3 (private candidate)

- Copies a saved project into an isolated folder on a paired device.
- Runs a test in a verified copy and retains the native command output and exit code in Chat.

## 0.3.0-alpha.2 (private candidate)

- Sends a file from a saved project chat to a paired device. Chat shows transfer
  progress, cancellation, and the verified delivery receipt across reconnects.

## 0.3.0-alpha.1 (private candidate)

- Adds paired-device management and remote Codex Chat with Agent Manager
  profiles on the receiver.
- Preserves pairing, profile identity, conversation history, and pending
  approvals across a receiver restart or side-by-side Connect upgrade.
- Includes Connect 0.1.0-alpha.3 downloads for Linux x86-64, Apple silicon, and
  Windows x86-64 from Devices settings. NetBird peer discovery requires a
  service-user token. Remote file transfers and project orchestration remain
  outside this candidate's scope.

## 0.1.0-alpha.2

- Updates vulnerable JavaScript dependencies, Python build tools, and SDK
  telemetry dependencies. Updates Vox source dependencies; Vox binaries remain
  excluded from releases.
- Backports the upstream GLib string-variant iterator memory safety fix while
  retaining GTK 3 compatibility. An optimized regression covers iterator access.
- Prevents implicit PowerShell module loading during Windows command discovery.
- Checks runtime installation, repair, removal, and shared ownership in CI.
- Reuses canonical published Runner and MCP handoffs in Suite builds, rejecting
  source changes under an already published component version.
- Keeps IR at its independently released 0.1.0-alpha.1 version.
- Windows installers remain unsigned and macOS applications are not notarized.
  Automatic updates remain disabled.

## 0.1.0-alpha.1

- Organizes applications, services, SDKs, and workflow components in
  dedicated directories.
- Prepares independently versioned component builds, package registry workflows,
  native installers, composition assembly, and GitHub release delivery.
- Includes Client, Desktop, and headless Server installation paths. Vox source is
  available, but packaged voice runtimes are excluded from this release.
- Preserves independently owned shared components during application removal.
- Windows installers are unsigned; macOS applications are not notarized.
  Automatic updates remain disabled for this initial alpha.
- Settings identifies workspace reset as unavailable and directs local cleanup
  to the launcher or Server console instead of submitting an unsupported action.
- Uses the `aixand-suite-python`, `aixand-suite-runner-client`, and
  `aixand-suite-connect` Python distribution names.
