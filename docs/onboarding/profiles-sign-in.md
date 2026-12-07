# Create a profile and sign in

A profile names the provider environment you will select for chats, such as
`work` or `personal`.

## Codex

1. Enter a **Profile name**.
2. Choose a supported **Sign-in method**: Browser or Device code.
3. Select **Create profile and sign in**.
4. Complete the provider's instructions in its sign-in terminal/browser. Enter credentials there, not in chat.
5. When sign-in finishes, choose **Use this profile**.

![Onboarding preview with Codex profile name and sign-in controls](../assets/screenshots/onboarding/profile-sign-in.png)

## OpenCode

After installation, choose **Sign in to a provider**, then create the profile and
complete native sign-in. Alternatively, choose **Continue without signing in**
for available free models, then **Create profile without signing in**.

## Claude Code

Install the official Claude Code CLI on the workspace host. Choose **Create
profile and sign in** to configure Terminal access through Claude Code’s own
sign-in flow. To use Chat with an Anthropic API key, choose **Create profile for
Chat**, then add and assign the key to that profile. You can configure both
methods on the same profile under **Agents → Profiles**.

| In Suite | Authentication | Usage charged to |
| --- | --- | --- |
| Terminal | Native Claude Code sign-in | The account used by the CLI |
| Chat with Claude Agent | Anthropic API key assigned to the profile | The Anthropic API account associated with the key |

Chat also requires the compatible Claude Agent SDK on the workspace host.
An assigned key shows that Chat is configured. The first request verifies
model access and billing.

## GitHub Copilot

Install the official Copilot CLI on the workspace host. Create a profile and use
**Device code** for a headless Server. Complete GitHub sign-in using the link and
one-time code shown in the sign-in terminal, then choose **Use this profile**.

| In Suite | Authentication | Runtime |
| --- | --- | --- |
| Terminal | Copilot CLI sign-in for the selected profile | Official Copilot CLI |
| Chat | The same profile's Copilot sign-in and GitHub Copilot entitlement | Copilot SDK and the installed Copilot CLI |

GitHub applies the account's Copilot plan, usage limits, and organization policy.
If a saved Chat was started with another GitHub account, switch back to that
account in the original profile before resuming it.
[GitHub Copilot terms](https://docs.github.com/en/site-policy/github-terms/github-terms-for-additional-products-and-features#github-copilot)

## Antigravity

Install the official Antigravity CLI on the workspace host and choose **Connect
Antigravity**. Complete Google's sign-in using the link and one-time code shown in
the sign-in terminal. Suite uses a single connection per workspace host OS user.
It shares the account, data directory, and keyring with the native Antigravity CLI.

Terminal and Chat display separate readiness. A compatible Antigravity CLI and
a verified Google sign-in enable Chat through the official ACP server using your
Antigravity plan and quota. After a Chat worker stops, its saved messages remain
available in read-only history. [Google Antigravity terms](https://antigravity.google/terms/)

## Confirm the profile

Review the selected profile and choose **Use this profile**. Repeat for any other
selected provider, then choose **Continue** at the bottom to reach projects.

![Onboarding preview showing the profile ready for confirmation](../assets/screenshots/onboarding/confirm-profile.png)

A successful login does not guarantee model entitlement or remaining quota.
[Your first chat](finish.md) checks actual access. If sign-in fails, inspect the
existing operation and retry it rather than creating another profile.

Next: [Add projects](projects.md).

## Default instructions

Create reusable instructions in **Prompts**, then choose a saved prompt under
**Settings → Agent behavior → Global instructions**. These defaults apply to new
Codex, OpenCode, Claude, and Copilot chats using the same Suite state store.

In a profile's settings, **Profile instructions** can inherit global instructions,
append a prompt, replace global instructions, or turn these defaults off. Assignments
follow the profile when it is renamed. Prompt inputs are JSON objects. Leave the
optional pinned revision empty to use the accepted version for each new chat;
provide a managed state revision digest to keep a specific version.

At chat launch, **Prompts** shows the effective defaults and allows an explicit
replacement or **Off for this chat**. Configured defaults must render successfully
before startup. Existing chats and startup retries retain their captured content,
even after a prompt or assignment changes. Conversation information shows the
captured instruction layers and prompt revisions.

These settings apply to Suite chats. Native terminal instructions remain managed
by each provider. Turning Suite defaults off does not remove workspace instruction
files or Suite's operational tool instructions.
