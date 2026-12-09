# Agent Board privacy

Agent Board is a local Mac dashboard for existing Codex, ChatGPT, Claude Code and Claude chats.
It has no analytics, advertising, tracking pixels, crash-upload service or
developer-operated backend. It does not send chats, account details, usage
statistics, diagnostics or crash reports to Spacely Digital or a reporting
service. There is no Agent Board account, device registration or reporting ID.
The dashboard is served only on this Mac's loopback address, `127.0.0.1`.

## Data read and stored on this Mac

The collector reads existing provider metadata and session records to identify
chats and their activity. These include chat and project names, local project
paths, identifiers, timestamps, lifecycle events and short literal reply or
permission previews. Codex and Claude use incremental verification of complete local transcript history, with
per-poll byte/time limits and limits on retained fields and structural complexity.
Large image and tool-output strings are validated incrementally and discarded
without copying them into the board. Changed
files can require re-reading previously indexed history to verify their prefix;
malformed, overly complex or continuously changing histories may leave
completion unconfirmed. An incomplete history is never proof of completion.

The Agent Board database stores titles, paths, identifiers, status, timestamps,
short previews, review and snooze state, and your dashboard naming and
placement preferences. It also stores compact file-verification metadata such
as hashes, byte counts and a generation marker. Raw transcript records, partial
lines and parser state are not persisted in that board database. It does not
copy complete transcripts or tool output into the board. The database and local
service logs in the direct-download prototype are stored in:

```
~/Library/Application Support/Agent Board/data
```

The Store edition uses its own macOS app container. It reads only
the selected Codex and Claude Code folders and Claude Desktop’s narrower
claude-code-sessions folder through native read-only folder controls. Read-only bookmarks are kept on the same Mac and transferred
only to the bundled collector. Forget Source Folders stops the collector before
discarding those bookmarks. Unsupported account helpers and saved-credential
reads are disabled in that build, including when invoked directly.

If a read-only open of the selected Codex index fails because its folder cannot
support SQLite's sidecar files, Agent Board can read a bounded snapshot into
process memory. The snapshot can contain index metadata beyond the fields shown
on the board. It is reused only while the index and its journal state remain
unchanged, and is discarded when invalidated or the reader closes. It is not
written to a temporary file. This fallback does not copy transcripts, edit
provider files or folder permissions, or upload data. If the snapshot cannot be
verified or allocated within its limits, the source stays unavailable.

When confirmed database corruption requires a fresh board, the app preserves
the old database and matching journal files in a private local recovery folder
and displays a recovery notice. Invalid discovery metadata is backed up before
repair. These copies may contain the same board fields and are never uploaded.
A preserved damaged file is not a guarantee that its contents can be recovered.

Browser appearance, layout and sound preferences use local web storage. The Mac
app uses a nonpersistent WebKit store and saves approved display preferences in
local macOS app preferences so they survive a restart or collector port change. Native notification preferences and event
acknowledgements are stored in local macOS app preferences. Nothing in these
stores is synchronized by Agent Board.

Reviewing, renaming, moving or snoozing a card changes the local board only.
Agent Board does not edit, delete, archive or send messages in a provider chat.

## Store usage meters

The Store profile excludes the private prototype's authenticated provider and
cloud-project readers. It does not read saved sign-ins or make provider account
requests. Codex quota readings come from verified local session records. Claude usage is not available in the Store edition, and no Claude plugin or exporter is bundled with it.

Agent Board displays the original observation time and marks old or incomplete
readings stale. Reading a cached file does not confirm the active account or a
renewed allowance after a scheduled reset. Missing readings stay unavailable;
the app does not send a prompt to refresh them.

## Direct edition

This build reads local coding-session files and available local usage readings. With explicit permission it can read status controls in supported open Claude Desktop and ChatGPT windows and match them to exact conversation links. Exact conversation identities and titles from open windows can appear in the private Saved archive. Live activity expires and cannot establish a completed reply on its own. With the sidebar option enabled, Agent Board reads visible Claude project thread titles, links and explicit Working or Needs attention controls. It saves these observations to preserve acknowledgements across restarts. Live activity requires a current observation. When Claude desktop monitoring is enabled, the app also reads the weekly all-models allowance from the usage control beside the composer. Only the percentage, reset label and time of observation are passed to the local board. The separate sidebar option reads titles and exact links from the current desktop app navigation. These entries expire and stay out of the Saved archive until their windows are observed. The window and sidebar readers use the same temporary local receipt, which is cleared when monitoring stops. The shipped collector excludes the account, credential and provider-command readers used by earlier releases.

## Saved conversations in the direct edition

The direct edition keeps the title, exact conversation identifier and last observation time for recognized desktop windows. Saved on this Mac can also show earlier records that the same macOS user already has in the board database. Opening the local history does not contact the provider. Saved records cannot trigger notifications.

## Direct-download account requests in archived builds through 94

Optional account features in the direct-download edition use existing saved sign-ins from the matching provider apps. These features make network requests even though the dashboard and its database are local. They are excluded from the Store edition. Their use of provider interfaces is separate from Apple notarization and does not imply provider authorization or a supported public API.

- **Claude usage and projects:** Read-only HTTPS requests to the fixed
  `https://api.anthropic.com` origin retrieve subscription limits, project status,
  titles, thread activity and bounded reply previews. The app reads the active
  Claude desktop account and organization from its existing local cache. It
  uses the named **Claude Safe Storage** Keychain item to unlock the existing
  credential in memory, then sends that credential only in authentication
  headers to Anthropic. An exact-origin, read-only HTTPS boundary rejects other
  destinations and redirects, ignores proxy configuration, and validates TLS.
  The app does
  not save or log the credential and does not refresh it or initiate a sign-in.
- **Codex usage:** The app invokes the installed Codex local app-server with
  analytics disabled and requests only its account rate limits. Codex uses its
  existing sign-in and handles its own provider connection. Agent Board does
  not start a chat or model turn.
- **Claude chat status:** When regular Claude monitoring is enabled, the direct
  app uses the existing Claude desktop session cookie in memory for bounded,
  read-only requests to the fixed `https://claude.ai` origin. It verifies the
  signed-in account before reading conversation metadata for that organization.
  The reader retains exact conversation IDs, titles, activity and completion
  markers. Conversation bodies, settings and artifact contents are not retained.
  Redirects and proxy configuration are rejected, and TLS is validated. It does
  not read cookies from unrelated web browsers, refresh credentials or initiate a sign-in. It reads Claude Desktop’s saved session-cookie database and decrypts its existing credential in memory using the named Claude Safe Storage Keychain item.
  A private local checkpoint stores an opaque account scope and completion
  markers so restarting the app does not repeat reviewed alerts. The Store
  profile excludes this reader.
- **Claude Desktop live status:** With optional macOS Accessibility permission,
  Agent Board checks reply controls in open Claude Desktop chats and matches
  their IDs to the signed-in account. For regular chats it uses the chat ID,
  title, observation time and status. For an open project thread it checks the
  working indicator beside the thread composer and uses the channel ID, thread
  ID and observation time. It does not read thread messages through Accessibility.
- **ChatGPT reply status:** When regular ChatGPT monitoring is enabled, the
  direct app reads conversation IDs and titles from the desktop app's local
  catalog. It uses the existing Codex OAuth sign-in to make bounded HTTPS GET
  requests to `https://chatgpt.com/backend-api/conversation/<id>/stream_status`.
  It also requests the recent-conversation metadata list at the fixed
  `https://chatgpt.com/backend-api/conversations` route with expansion disabled,
  so chats created outside the desktop app can be found without reading messages.
  To verify a completed reply, it also requests the bounded latest-turn page
  at `https://chatgpt.com/backend-api/conversations/<id>?num_turns=1`.
  That response can include message content. The reader extracts only the
  current assistant reply's identifier, timestamps and completion fields,
  then discards the response. Message text is not saved or displayed by this
  reader. A private account-scoped checkpoint keeps completion markers so
  replies that finish between checks can be recognized without repeating
  reviewed alerts. Credentials remain in memory and are sent only to that
  fixed OpenAI origin. Redirects and proxy
  configuration are rejected. The reader does not refresh credentials or
  initiate a sign-in. The Store profile excludes this account reader.

Agent Board does not submit prompts, start agent work, upload local chat
transcripts, or transmit data to the developer. Provider requests necessarily
include authentication, request identifiers and normal connection information,
such as your IP address, to the relevant provider. OpenAI and Anthropic process
those requests under their own terms and privacy policies.

The interface uses system fonts and bundled scripts, styles, logos and QR assets, with no
remote tracking resources. Its content policy limits interface connections to
the local dashboard. Provider errors are sanitized, and local source-scan errors
do not record exception text that could contain chat content or credentials.

A missing or denied credential leaves the relevant feature unavailable rather
than causing Agent Board to ask for a password or send a model request.

## Apple distribution and system diagnostics

Agent Board has no diagnostic uploader or developer analytics integration.
Apple separately offers system and App Store settings that let people share
usage and crash diagnostics with app developers. Those platform services are
controlled by Apple and the Mac owner's settings, not by Agent Board. Removing
app telemetry does not disable Apple's services. No App Store submission or
TestFlight enrollment has been performed for the sandbox engineering build.

See [Apple's description of developer analytics](https://developer.apple.com/app-store-connect/analytics/).

## Permissions and local connections

The account permissions below refer to archived direct builds through 94. Build 96 uses local files and optional desktop Accessibility access.

The Mac app asks for consent before it starts monitoring. The Store profile
offers read-only source-folder selection, optional notifications and opening at
login. It does not offer saved-account access. In the private direct-download prototype, account
usage, Claude cloud projects, notifications and launch at login are off by
default. Change those choices with **Agent Board → Setup and Permissions**.
The direct Mac app lets you include regular ChatGPT and Claude chats in
**Setup and Permissions**. Both are optional. The direct app uses the account
status requests described above for regular chats, whether used in a browser
or the desktop app. It requires the corresponding account to be signed in on
this Mac. Account-based reply monitoring works without Accessibility permission
or an open provider window. When Claude’s account feed omits live status,
**Allow Claude Desktop Status** in Setup and Permissions can confirm replies
in progress in open Claude Desktop windows. These readers store board status
on this Mac.

If you choose **Allow Claude Account Access**, the app requests access to the
named existing Claude Keychain item through macOS. Background credential reads
never request a permission prompt. Notifications are optional and subject to
macOS permission. Agent Board does not require camera, microphone or screen recording. Its
collector needs read access to the existing provider files used for discovery;
macOS may restrict those files or the existing Claude Keychain item.

The packaged app uses a per-launch secret for its trusted native dashboard
and restricts accepted hosts and origins. Source development mode can use a
regular local browser with a per-process action token. Neither mode exposes
the dashboard on your local network or publishes it to the internet.

Quit Agent Board to stop monitoring. In the Store preview, choose **Agent Board →
Open Local Data Folder**, quit the app and move that data folder to Trash to
remove its board database and logs. The private direct-download prototype stores
these under `~/Library/Application Support/Agent Board`.
Display web storage and macOS app/notification preferences are separate local
stores; removing the board database does not reset those display settings.

## Links and support

Opening a coding chat switches to its provider app. Opening a regular chat uses
its exact conversation URL in the default browser. Neither submits a prompt or
creates a new chat.

The Store preview offers `mailto:Spacelydigital@gmail.com` for support. Clicking
it opens the user's email app without a prefilled message or attachments.
Nothing is sent automatically. If the user sends an email, their email address
and chosen message are shared with that support address and the email services
involved. This is separate from the app's monitoring and usage meters.

Agent Board is free. The private direct-download prototype includes an optional
`https://ko-fi.com/spacelydigital` support link. A Store build includes it only
when explicitly packaged with the `us-external` strategy and a fresh Apple
StoreKit storefront result is `USA`. Other or unavailable storefront results
keep the link and QR code hidden. The default Store strategy is `hidden`.

The Store app uses Apple's StoreKit service to check availability while its
About page is active and again before opening the link. It observes local
connection availability without making a test request to a website. It does
not save or log the storefront, add it to a user profile, or send it to the
collector or developer. A known unavailable connection or missing, changed or
slow storefront result leaves support hidden. Local connection availability
does not guarantee that the Internet is reachable.

The QR code is generated locally and bundled with Agent Board; displaying it
makes no request to Ko-fi or a QR-code service. Clicking the link or scanning
the code opens the fixed Ko-fi page without board, account, chat or usage
parameters. Ko-fi handles the visit and any optional payment under its own
terms and privacy policy. It may share a supporter's contact and transaction
details with Spacely Digital. This voluntary website handoff is separate from
app monitoring. Agent Board does not receive or verify payment results and
does not unlock features for supporters.

Claude and Codex names and logos belong to their respective owners. Agent Board
is independent and is not affiliated with Anthropic or OpenAI.

The direct edition can display an explicitly imported Codex desktop recent catalog. The importer stores remote thread IDs, titles and capture time in the private local data folder. It discards summaries, paths, host identifiers and runtime status. The board stops showing the catalog seven days after capture. Removing `remote-codex-catalog.json` from its data folder deletes it.

With a Codex host folder explicitly connected, the direct Mac app reads the fixed host status feed in that directory. A companion the owner runs on the other computer publishes its host label, chat IDs and titles, capture time, and active turn start times. The owner’s existing shared folder handles transport. The desktop app stores the selected path privately and reads the feed without connecting to the other computer. Disconnecting removes the selected path. The published file remains in the shared folder until its owner deletes it.
