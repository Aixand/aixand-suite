# Prepare and pair a receiving companion

Prepare a Python 3.11+ receiver on Windows, macOS or Linux. Suite's Devices settings support pairing, status checks, and revocation. See [implementation status](../reference/status.md) for remote Chat and transfer routing.

## Set up

1. Connect the **Suite host and receiving computers** to the same NetBird account.
   Being able to list a peer through the API does not prove that the Suite host
   can connect to it.
2. Open **Suite → Settings → Devices**. Save your NetBird HTTPS API URL and a
   service-user API token permitted to read peers. The default URL is
   `https://api.netbird.io/api`; a self-hosted HTTPS API is also supported.
3. Expand **Pair a device** and download `aixand-connect.pyz` on the receiving
   computer. Install Python 3.11+ if needed.
4. Start the companion on that computer using its **NetBird IPv4 address** and
   the folder where files should arrive:

   Linux/macOS:

   ```sh
   python3 aixand-connect.pyz --bind 100.80.1.2 --receive-dir "$HOME/Downloads/Aixand" --pair
   ```

   Windows PowerShell:

   ```powershell
   py -3 aixand-connect.pyz --bind 100.80.1.2 --receive-dir "$env:USERPROFILE\Downloads\Aixand" --pair
   ```

   Substitute the actual NetBird address. The receiving folder is created if
   absent. Keep the process running; this MVP does not install a background
   service. Restart with the same arguments **without `--pair`** to retain pairing.
5. Permit TCP **47831** from the Suite host to the receiver in NetBird's access
   policy and the device's host firewall. A different port can be selected with
   `--port` and entered in Suite's pairing form.
6. In Suite, load NetBird devices, select the receiver, choose a unique name,
   and enter the one-time pairing code displayed by the companion. The code
   expires after ten minutes and is never entered in chat.
7. Check that the device says **Connected**. For revocation, open the device
   details and select **Revoke access**. Keep the companion reachable until Suite
   confirms removal. If the confirmation is lost, retry from the same device entry.
   Generate a new pairing code on the companion when you want to reconnect it.

To change a receiving folder or regenerate pairing, stop the companion, restart
with the desired folder and `--pair`, and pair the device again in Suite. Pairing
replaces its previous Suite credential. One receiver pairs with one Suite owner.
Only one receiver process can use a state directory at a time.

## Verify your first transfer

Run this human smoke check only after Server routing is restored and qualified.

Create a small disposable text file in the chat's saved project on the Suite
host. Ask the chat to send it to the paired device. Confirm the destination
exists and its contents match. Suite should report verified delivery, not only
upload progress. If the acknowledgment is lost, use **Check delivery** to inspect
the retained receipt before attempting another send.

Stop the companion with Ctrl+C when finished. Delivered files remain on the
receiver; remove only your disposable test file when no longer needed. Keep the
same state directory and omit `--pair` when restarting an established pairing.
The companion installs no automatic login service. If persistent access is wanted,
review an OS-specific startup plan with the user before changing startup settings.

## Configure direct Codex

Install and sign in to Codex on the remote computer (`codex login`). Update its
companion download, stop the old process, and add `--project-root` when restarting.
For example, on a Homebrew Mac with Python 3.11+:

```sh
/opt/homebrew/bin/python3 "$HOME/dev/aixand-connect.pyz" \
  --bind 100.80.1.2 --receive-dir "$HOME/Downloads/Aixand" \
  --project-root "$HOME/dev"
```

Use that computer's actual NetBird address. Omit `--pair` to preserve the existing
pairing. `--project-root` must already exist and can be repeated. `--codex` selects
an explicit executable if it is not on PATH or in a standard installation location.
Keep the companion running; automatic startup at login is not installed by this MVP.

The retained UI entry is **Direct Codex · native login**. Its application route is unavailable in this checkout. See the [direct session contract](../integrations/direct-codex.md) for approval, reconnect and process ownership.

## Configure managed Codex Chat

Install and sign in to a compatible Codex CLI on the receiver. In a browser,
open **Settings → Devices → Add device → Companion setup** and select the
receiver's platform. Extract the [managed companion bundle](packaging.md#managed-companion-bundle)
and follow the launch command shown in Suite. The Linux and Apple silicon bundles
provide `bin/aixand-connect` and `bin/agent`. The Windows bundle provides
`bin\aixand-connect.cmd` and `bin\agent.cmd`.

If you manage your own Python environment, install the companion's
`managers` extra there. Connect discovers manager environments through installed
CLI scripts. You can also select the interpreter explicitly:

```sh
python3 "$HOME/dev/aixand-connect.pyz" \
  --bind 100.80.1.2 --receive-dir "$HOME/Downloads/Aixand" \
  --project-root "$HOME/dev" \
  --manager-python "$HOME/.aixand/connect/manager-env/bin/python"
```

Keep the usual bind, receive directory, project roots and state directory when
restarting. Omit `--pair` to preserve an existing pairing. Discovery is cached for
up to 30 seconds.

Open **Settings → Devices** to check manager readiness and start a remote chat.
Select **Auto** to use the receiver's profile selection policy or choose one of
its configured profiles. The receiver uses the chosen profile's local login. See
[managed ownership and selection](../integrations/managers.md).

## Manage project folders

On the receiving device, run the installed `aixand-connect` launcher with
`projects list`, `projects add DIRECTORY`, or `projects remove DIRECTORY`.
Use `aixand-connect.cmd` on Windows. Quote paths containing spaces.

Run `projects snapshot DIRECTORY` to select where new project copies land.
Choose another copy destination before removing the current one if you are
keeping other roots. Restart the companion with its usual launcher to load the
updated list and retain the pairing.

In a new Suite chat, type `@remote:` and select a paired device. Choose or enter
an approved folder on that device and send your message. The chooser uses the
Server's paired-device list. Suite contacts the companion when you send.

## Manage Codex authorizations

In **Settings → Devices**, expand a paired device and select **Manage Codex
authorizations**. Choose **Authorize on this device** and run the displayed
command there using the installed companion launcher. Finish the Codex login
and select **Check sign-in** in Suite. Choose the resulting profile explicitly
when starting a remote chat.

**Copy Server credentials** sends the selected Server profile's file-based
Codex sign-in to a dedicated profile on the device. Pair the updated companion
to register its encryption key. Choose **Save on this device** or **One chat,
up to one hour**. The one-chat authorization expires one hour after it is
created. The companion closes its managed sessions and removes expired copies.

Select **Remove authorization** and confirm to end access early or remove a
saved authorization. Keep the device reachable until it confirms removal. The
Server's sign-in stays available. Provider-side expiry or revocation still
controls credentials that were copied outside Aixand.
