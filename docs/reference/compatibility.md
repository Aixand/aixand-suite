# Compatibility

The [0.1.0-beta downloads](https://github.com/Aixand/aixand-suite/releases/tag/suite/v0.1.0-beta) are for fresh installs of Suite, Client, and Server. Usage guides and screenshots describe this checkout. Check the release notes for installed capabilities.

## Platforms

Downloads: Windows x86_64, macOS ARM64, Linux x86_64.

Published full Suite, Server, Runner, and MCP payload minimums:

| Platform | Minimum |
| --- | --- |
| Windows | Build 26200 |
| macOS | 26.5.1 |
| Linux | glibc 2.35 |

Linux Suite/Client use Debian packages; Server also supports Fedora. Client needs
native WebView/TLS dependencies. Windows installers are unsigned; macOS downloads
are not notarized. See [installation](../../README.md#installation).

## Feature scope

| Feature | Limit |
| --- | --- |
| Core onboarding | Codex/OpenCode; sign-in alone does not prove model access |
| Chats/terminals | Separate lifecycles; provider capabilities gate controls |
| Prompts/MCP | Supported capture/delivery adapters required; configuration is not live readiness |
| Native skills | Managed-chat delivery still needs qualification |
| Advanced workflows | Compatible Runner, effect host, and advertised capabilities required |
| Connect | Separate network/pairing setup; see its managed-helper and Windows execution limits |
| Vox | Available as source. The beta installers omit voice runtimes. |
| Updates | The signed application feeds currently offer alpha.7. See [Install updates](../guides/updates.md). |

Suite and Server beta bundle Undercurrent and Carrier **0.1.0-beta.1**,
Agent Manager **0.1.3-beta.1**, Conversation Manager **0.1.2-beta**, and
MCP, Prompt, and Skill Managers **0.1.0-beta.1**. Runner and Orchestration
MCP are bundled at **0.1.0-alpha.2**.

Components have independent versions. IR crates remain `0.1.0-alpha.1`; document
specifications 0.1/0.2 are separate. Installed updates require a compatible plan,
not merely matching version labels.

[Component versions](components.md) · [Dependency pins](../../scripts/runtime/dependencies.lock.json) ·
[Component guides](../README.md#find-a-component)
