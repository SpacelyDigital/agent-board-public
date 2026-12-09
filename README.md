# Agent Board

Agent Board shows which coding chats are working, waiting for input or ready to review. Open returns to the original chat. Reviewed keeps a local history and leaves the source chat intact.

## Automatically monitor a remote Codex host

The direct Mac edition can monitor **one** other computer through a private folder already synced or mounted on both devices. The free-standing companion, `codex_host_presence.py`, uses Python 3.9 or later and the standard library. Download the companion from the same Agent Board source release on the computer that runs Codex. Start it there with the host-side path of a dedicated shared folder. For example, on Windows:

```powershell
py -3 codex_host_presence.py --shared-folder "D:\Private Sync\Agent Board" --host-label Workstation
```

On the Mac, choose **Agent Board > Connect a Codex Host Folder…** and select the Mac's copy of that folder. Leave the companion running. It polls every five seconds by default and publishes new root chats automatically. Starting the command via your normal login or Task Scheduler workflow keeps the companion available across restarts. Opening that same menu and choosing **Disconnect** stops the Mac reading the feed.

A healthy host with Codex's paginated turn index can show recent, explicitly active turns under **Cooking**. The remaining identities appear under **Chats in app catalogs**, with the host name and latest reading time. The publisher sends a heartbeat at least every 20 seconds. After 60 seconds without an update the Mac clears remote Cooking. After seven days it drops the stale reading entirely. There are no remote completion notifications or direct links. Shared-folder transport is supplied by your own storage or sync service. Timing depends on that service.

Only use a folder accessible to people who should see your chat titles. The fixed file `agent-board-codex-host-v1.json` contains a host label, capture time, IDs, titles and confirmed active-turn start times. The companion opens the Codex index using SQLite read-only mode. It never reads prompts, replies, transcript files, credentials, or provider account services. The publisher traverses up to 4,096 eligible root chats per stable SQLite snapshot, excluding archived and child threads; larger inventories report the explicit limit. A missing or unsupported turn projection can still supply titles from a healthy thread index. The Store edition does not include this feature.

## Remote Codex chats in the direct edition

**Chats in app catalogs** can also display a recent remote Codex inventory captured by the Codex desktop app. To refresh it from a Codex desktop task, use the desktop `list_threads` action with `mode: recent` and `limit: 50`. Import the returned version 4 JSON object with its original capture time. The importer accepts the object on standard input and writes only remote Codex thread IDs, titles, and the capture time to the current user’s private Agent Board data directory. A later capture replaces the earlier one. The recent list covers up to 50 entries across providers and hosts, plus pinned chats.

```sh
python3 remote_codex_catalog.py --captured-at <unix-seconds-at-capture> < desktop-recent.json
```

The board picks up the local import on its next refresh and drops it after seven days. Imported names stay out of Cooking, Needs your attention, history, and notifications. Open the original host in Codex to check progress. Remove `~/Library/Application Support/Agent Board/data/remote-codex-catalog.json` to clear the catalog immediately. Agent Board does not connect to a remote computer or refresh this export on its own.

## Editions

The direct Mac edition monitors local Codex and Claude Code sessions. With Accessibility access, it also reads status from supported Claude and ChatGPT desktop windows and can display Claude’s weekly all-models allowance beside Codex usage. Enable **List chats from the selected apps’ sidebars** in Setup and Permissions to see discovered chats. An open Claude project’s Threads list can confirm which threads are Working or Waiting on you. Choose **Agent Board > Watch Claude Projects…** to open separate Claude windows for verified projects from the sidebar. Leave their Threads lists open while working elsewhere. Closing a window stops observing its index. Run the action again to include projects you add later. Previously observed project threads are available under **Saved on this Mac**.

The coding-only edition uses read-only grants for the selected coding-session folders. Both editions run on Apple silicon with macOS 13 or later. For the separate downloads, see [Direct build 110](https://github.com/SpacelyDigital/agent-board-public/releases/tag/full-0.2.5-build110-candidate) and [Coding-only preview 111](https://github.com/SpacelyDigital/agent-board-public/releases/tag/coding-only-0.2.5-build111-preview).

## Rebuilding the public source

Run `python3 prepare_source.py --verify .` to verify the checked-in source inventory. On an Apple silicon Mac, run `python3 bootstrap_build.py`, then run each build script with `.local/build-venv/bin/python`. Choose a fresh build number. `build_release.py --version 0.2.5 --build-number <n>` creates a direct preview. `build_store.py --preview --version 0.2.5 --bundle-id com.spacelydigital.agentboard --build-number <n> --support-strategy hidden --output build/store-preview-<n>` creates the coding-only preview.

The release receipts record the public Git revision, its source manifest and the SHA-256 of each downloadable artifact. The archived direct build 96 and Store preview 97 used an earlier source freeze. Their separate checksums and original manifest hash are recorded in [the earlier artifact provenance](SIGNED-ARTIFACT-PROVENANCE.json).

## Historical shipping candidate, November 6, 2026

This shipping-status snapshot ends on November 6, 2026 at 06:17 UTC.

The shipping preparation at that checkpoint was **0.2.5 build 27**, using the registered App
ID `com.spacelydigital.agentboard` and explicit US-only optional support. Both
application and installer signing completed, and the builder’s exact-package
checks passed. Independent verification of the exact signed app and installer
also passed. On macOS 26, Installer reported success and normal launch reached
initial Setup and the Codex read-only picker without a Gatekeeper override.
No source grant or provider workflow has been exercised yet. On macOS 13, the separate ad-hoc preview 27 passed bounded
no-source dashboard, local Privacy navigation, Light-mode Quit/reopen persistence,
Sample-board review/return and closed-window reopen checks. No connected-provider,
complete minimum-OS or signed-distribution pass follows from those checks.

The App Store Connect record now exists as **Agent Board: AI Reply Alerts**.
Draft version 0.2.5, the support URL and manual release were saved and verified
after reload; the subtitle and Developer Tools category were also saved and
verified. On November 6, Transporter Verify succeeded with warning 90889 and
Deliver completed at 01:07 local time. Build 27 was later selectable and its
attachment to version 0.2.5 was saved and reloaded, with status Missing Compliance.
The encryption question was canceled unanswered. This profile-free package is
not TestFlight-eligible; no overall processing/compliance, App Review or release
acceptance is claimed.
Submission readiness remains false. See
[packaging status](APP_STORE_PACKAGING.md) and
[remaining release gates](APP_STORE_READINESS.md). The following build 25
results remain historical evidence for that earlier preview.

## Preserved build 25 checkpoint

The preserved checkpoint is **0.2.5 build 25**, an Apple-silicon App Sandbox
engineering preview. Its tested app was ad-hoc signed and its installer unsigned.
At that checkpoint it was **not ready for App Store submission**. macOS 13 was
the deployment target; its actual minimum-OS installation/launch had not been
verified. Later preview 27 checks are scoped above; Intel support is not claimed.

All **412 source tests** passed. Independent package inspection and **54 checks**
under a derivative native sandbox parent are supporting evidence, separate from
actual user workflows. Build 25 fixes the installed build 24 startup-profile
rejection and recipient-inaccessible license folders.

The actual existing-grant upgrade resumed real monitoring with both sources
connected. Recipient license folders and Quick Look text were readable.
About/local Privacy/back, normal optional support handoff and presentation
persistence after Quit/reopen passed. Storefront country was not independently
read; negative non-US/offline conditions and payment were not tested.

A later build 25 run submitted two real provider prompts, one each in Claude
and Codex. Matching Ready cards, exact-chat handoff and Review/Restore were
observed. Codex also showed one Cooking card, completed while the board window
was closed, and its current notification opened the matching chat. Reviewed
state persisted after normal Quit and manual reopen. Claude Cooking and live
quota parity were not established; five-hour usage remained unavailable.

A separate recovery run used no new provider prompt. In-app Forget Source
Folders removed source connections from attention; reselecting the same three
previously approved roots restored monitoring and the existing Reviewed state.
This is app bookmark recovery, not macOS TCC revocation or a clean first-grant
test. About/Privacy/back links worked with Tab and Return. Final normal Quit and
orderly test-system shutdown were visually observed. Complete keyboard,
VoiceOver and process/network cleanup proof remain separate.

This source includes later shipping changes alongside the preserved build 25
history. The separate public build 25 snapshot and its verified local/private
backups remain unchanged; a final build 27 source/artifact backup is not claimed
here. Private repository ancestry, user data and raw validation evidence remain
excluded from clean source distribution. See
[APP_STORE_READINESS.md](APP_STORE_READINESS.md) for scope and release gates.

## Using the board

- **Cooking** means the source reports ongoing work.
- **Needs you** means an input or permission request is waiting.
- **Ready** means a reply is available, not that the project succeeded.
- **Disconnected** means current work cannot be confirmed. Last known replies
  can stay visible for review without entering the attention count.
- **Reviewed** moves the displayed event into history. Restore returns it.

Opening a chat does not mark it reviewed. New activity brings a reviewed chat
back. Review and Snooze use the displayed event revision so a stale card cannot
silence newer work. Cooking shows a local Claude project session while a verified assistant
or tool step is recent, or its running process reports it is busy. If several sessions
are active, **Show sessions** opens them in Background. When a visible project thread
and a local session are both working, Cooking shows the thread and a **Show sessions**
control. Claude does not identify which project thread owns a local session.
Finishing an internal session does not trigger a reply alert.
Names, placement, review state and appearance persist locally.

Appearance provides five layouts with Ledger as the default, and fifteen themes
with light and dark modes. View offers bounded text zoom, Keep on Top and Full
Screen. Effects respect Reduce motion and pause when web content is hidden;
background effects have no sound. Appearance offers ten original local alert
sounds and a Preview button. Sound on uses your selection for new Ready or
Needs you events. Native notifications require separate opt-in. VoiceOver,
actual sound output and minimized/closed-window energy use remain release gates.
If macOS rejects a notification request, Agent Board retries briefly while the
same event is still eligible. Accepted requests are not repeated. Reviewed or
changed events, disabled notifications and expired retries are discarded.

Close the window to keep monitoring from the menu bar. Quit stops the owned
collector. Setup and Permissions controls source folders, notifications and
opening at login. Retry Monitoring remains available after a collector failure.

Codex usage comes from the local source when a verified reading is available.

## Privacy and optional support

Agent Board has no developer-operated reporting endpoint, analytics SDK,
advertising tracker or crash uploader. It does not automatically send chats,
account details, usage statistics or diagnostics to Spacely Digital. Board data,
source-folder bookmarks, preferences and logs stay on the recipient’s Mac.
The Store package excludes the direct edition’s saved-credential, cloud-project and
provider-command helpers. It reads selected local folders and authenticated
loopback traffic. The bounded Codex index fallback uses a verified in-memory
snapshot without temporary disk writes; see [PRIVACY.md](PRIVACY.md).

Agent Board is free. The default Store support setting is hidden. The explicit
US-only setting permits a bundled QR and fixed Ko-fi link only after the native
About page receives an eligible Apple StoreKit storefront result. Unknown,
non-US or unavailable results keep support hidden, and clicking rechecks
eligibility. The app does not persist or report the storefront. The QR is local.
It does not unlock features or verify donations. Normal support display and fixed-URL handoff were observed once. Independent
country readback and non-US/offline conditions remain unverified.

If you choose to email **Spacelydigital@gmail.com**, the mail app opens without
sending or attaching anything automatically. If you choose to visit or donate
through Ko-fi, that service may share your chosen contact and transaction details
with Spacely Digital. These voluntary flows are separate from board monitoring.
Apple’s system services and the provider apps operate under their own policies.

[Support](https://spacelydigital.github.io/agent-board-support/) and
[Privacy](https://spacelydigital.github.io/agent-board-support/privacy.html)
are live. Four website files returned HTTP 200 with the reviewed bytes;
independent source readback and actual desktop/narrow browser navigation passed.
The public privacy page includes StoreKit eligibility, voluntary support and
GitHub hosting-IP disclosures. The website contains no app source or account data.

## Development and distribution

Use disposable source roots for development and keep account readers off:

```sh
python3 server.py --port 8870 --data-dir .local/dev \
  --codex-root .local/fixtures/codex --claude-root .local/fixtures/claude \
  --no-usage --no-projects
python3 -m unittest discover -s tests
```

Prepare those fixture directories first. The port and state folder should differ
from the installed app. [APP_STORE_PACKAGING.md](APP_STORE_PACKAGING.md) describes
explicit local packaging inputs; the build tool does not install or upload.
[DISTRIBUTION.md](DISTRIBUTION.md) and [APP_STORE_READINESS.md](APP_STORE_READINESS.md)
separate source, fixture, native and actual-provider evidence. All prior private
checkpoints remain preserved. The November 6 record shows build 27 attached to
version 0.2.5 with Missing Compliance. Later build and upload receipts establish
their own status; uploading alone does not submit the app for review or release it.

Agent Board is independent of OpenAI and Anthropic. Their names belong to their
owners; provider compatibility and distribution authorization remain release
review items. Optional account readers belong to the direct-download edition
and are excluded from the Store edition. Engineering validation and Apple
notarization do not establish provider endorsement or a supported public API.

## License status

No open-source license has been selected for Agent Board's own code or artwork.
The notices in [THIRD_PARTY.md](THIRD_PARTY.md) and `licenses/` apply to their named
third-party components. They do not license Agent Board's code, name, artwork
or provider logos. This snapshot adds no license grant.
