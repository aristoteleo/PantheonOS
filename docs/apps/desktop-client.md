# Desktop client (thin)

Status: released. `Pantheon` 0.4.0 (2026-12-28) replaced the earlier local
app on macOS (Apple silicon) through its update feed; 0.4.1 (2026-12-29) added
session renewal and rejoining the Fleet after a restart; 0.4.2 (2026-12-29) is
the first release for Windows (x64) and Linux, and puts Windows into the feed;
0.4.3 (2026-12-30) starts in Atrium and opens an App in a native window of
its own (4.3); 0.4.4 (2026-12-31) starts a computer that was added once by
itself, ends with its last window, and says "Computers" where it said
"Fleet" (4.7). Section 5 says what was checked and what was not.

The desktop client is a native window onto a hosted PantheonOS account. It
holds no Agent, no Python backend and no NATS server. The account's Agent runs
in the cloud as it does for the web; the client adds two things the browser
cannot: a native shell (windows, menu, deep-link sign-in, updates) and this
computer as a node of the account's Fleet.

A fully local product (no Hub, private controller and runner) is a separate
piece of work. Its building block is `pantheon local`
(`docs/os/local-app-profile.md`). It is out of scope here.

## 1. What exists

The client is already in `pantheon-ui` on `main` and has never been released.

| Part | Where | State |
|---|---|---|
| Native shell | `src-tauri/tauri.conf.json`, `src-tauri/src/client_shell.rs` | Product `Pantheon`, identifier `com.aristoteleo.pantheon`, three views: Home (`launcher.html`), Desktop (`index.html`), Atrium (`desktop.html`). No bundled backend. |
| Build | `scripts/build-client-desktop.mjs` | Forces Hub mode. The Hub URL is fixed at build time (`VITE_API_BASE_URL`). |
| Sign-in | `src/utils/oauthDesktop.ts`, Hub `api/oauth.py` | System browser, then `pantheon://oauth/callback` with the session token. The Hub already allows the client's origins. |
| This computer | `src-tauri/src/local_fleet.rs` | macOS only. Starts an installed and configured Pantheon Fleet. Never installs it and never joins it. Other systems report "unsupported". |
| Updates | `src/composables/useAppUpdater.ts` | Reads `desktop-latest/latest.json`. Only the classic chat page shows it. |
| Release | `.github/workflows/release-desktop.yml` | Still written for the old client (section 3). |

The released desktop app is the old one: `desktop-v0.3.8` (2026-08-25),
product `pantheon-desktop`, with a bundled Python backend and NATS. It shares
the identifier, the `pantheon://` scheme and the update feed with the new
client. It can no longer be built from the runtime repository.

## 2. What was checked (2026-12-27)

A local unsigned build of `pantheon-ui` `main` (8d1fb06e) for macOS arm64,
pointed at staging, under a separate identifier so it did not touch the
installed app. Size: 44 MB. The session of a staging test account on the Agent
App was placed in the client's storage for the test; the sign-in screens were
not exercised.

| Check | Result |
|---|---|
| Build and start | Pass. Home shows both views and the build label. |
| Desktop view, account on the Agent App | Pass. Shows the Agent page with the account's chats. |
| Send a message in the Desktop view | Pass. The Agent answered with the exact string asked for. |
| Atrium view | Pass. Desktop, dock and the 15 Apps load. |
| Terminal App in Atrium | Pass. Connected to the Cloud Workspace. |
| Close a view | Pass. Returns to Home. |
| "This computer" status | **Fail.** Home showed "Local Fleet started". The Fleet process left after about 2 s, and its saved membership was for a different account. |

Not checked: OAuth and password sign-in in the client, the updater, Windows,
Linux, a signed build, an account on the classic backend.

The same checks on the branch build (73573972), same Mac and account:

| Check | Result |
|---|---|
| "This computer" on Home | Pass. "This computer is not in your Fleet", with Retry. |
| "This computer" in Atrium | Pass. The notice offers "Add this computer". |
| Agent page in the Desktop view | Pass. It has the view switcher. |
| OS Mode on the Agent page | Pass. Switches to the Atrium view. |

Not checked on the branch build: a Mac with no Fleet, a node of this account
online and offline (unit tests cover the three), the first-visit check for an
account on the classic backend.

## 3. Gaps

Found by running it:

1. **The Fleet status is wrong.** "Started" means only that a process appeared
   within 10 s. The client does not look at which account the local node
   belongs to, or whether the Hub sees it online.

Found by reading the code, not yet confirmed by running:

2. **No way to add this computer from the client.** The only path is the web
   one: copy a command into Terminal. "Open Atrium / Fleet" on Home only
   switches views.
3. **The release workflow would fail.** It never sets `VITE_API_BASE_URL`, and
   the client build stops without it. It also still builds the Python backend
   that the client no longer bundles.
4. **Releasing on the present feed moves every 0.3.8 user to the thin client.**
   Same identifier, same feed. Those users would lose local mode with no
   warning.
5. **The first-visit check uses a relative address** (`src/rootSurface.ts`).
   Inside the client that address is the app's own files, not the Hub, so an
   account on the classic backend may be shown the Agent page first and
   corrected only after a reload.
6. **The Agent page has no view switcher** in the Desktop view and records
   itself as the Atrium view, so "Last used" on Home is wrong.
7. **Attaching a file on the classic chat page** copies it to a local path,
   which a hosted sandbox never sees.
8. **Updates and the build label** appear only on the classic chat page. An
   account on the Agent App never sees an update.
9. **Windows and Linux:** no Fleet companion, and no single-instance handling,
   which those systems need for the sign-in link to reach the running app.
10. **The session token is not renewed** by the client. When it ends the user
    signs in again.
11. **Links that open a new browser tab** (Recent Apps, All Apps and App pages
    from the account menu) have no tab to open in the client.

## 4. Design

### 4.1 This computer as a node

The client reports one of six states, from facts rather than from whether a
process started:

| State | How it is decided |
|---|---|
| Not installed | No Pantheon Fleet bundle (macOS) or `pantheon` binary (others). |
| Not added | Fleet is installed, but this computer holds no membership of this account's fleet (or one that no longer starts). |
| Starting | A membership of this account's fleet is saved here, its node is not online, and the client has started it. |
| Offline | The Hub lists the node of this membership, but not as online. |
| Online | The Hub lists the node of this membership as online. |
| Not supported | The system has no companion yet. |

The account's nodes come from the Hub (`GET /api/fleet/nodes`). This
computer's node ids come from the `node_id` file of each membership: the
state directory, and `fleets/<fleet id>/` for every other account. A node id
is not a secret. The client never reads `fleet-state.json`, `node.key` or
`fleet.creds`. A local node id that the Hub lists is a membership of this
account; its status is the state. Two more states cover what cannot be known:
"signed out" and "could not check" (the Hub did not answer).

**The Hub's list holds running nodes only.** A node writes its record while it
runs; when it stops, the record is deleted or lapses, and the node is gone
from the list within seconds, not listed as offline. So "not in the list"
cannot mean "never added". Until 0.4.4 the client read it that way, and asked
to add the computer again at every start after its node had stopped. The
membership saved on this computer tells the two apart: `fleets/<fleet id>/`
with a node id and saved state, or the state directory when its `runtime.json`
(node id, fleet id and server address, written by the node, no secret) names
that fleet. The client looks for the state file and never opens it.

Starting follows the state: with a membership of this account's fleet that is
not online, the client runs `up --fleet <fleet id>` at its start, without
asking, so a computer added once comes back by itself, and a computer shared
by two accounts starts the right one. The Hub is then read for up to 32 s.
Nothing is shown meanwhile in Atrium. A node that does not come back is
reported as the Hub has it: "offline" with Retry, or "not added" with **Add
this computer** when it is not listed at all, which is also what a computer
the account removed from its Fleet comes to. This is not a new permission:
joining and installing still happen only on the user's click (4.2); a start
resumes what that click set up.

### 4.2 Add this computer, from the client

One button, "Add this computer", on Home and in the Fleet App. It is always an
explicit action by the user; the client never installs or joins by itself.

1. The client shows what will happen: Fleet is installed for this user, this
   computer joins the account's Fleet, and which folders are shared (default:
   none; the user can choose folders).
2. If Fleet is not installed, the client downloads the release the Hub pins
   (`install_url`, the same version the web command uses), checks it against
   that release's `SHA256SUMS`, and on macOS also checks the code signature
   and team. It installs to the same place as `install.sh`.
3. The client asks the Hub for a join token (`POST /api/fleet/join-token`:
   single use, 15 minutes) and starts the node with it.
4. The client waits until the Hub lists the node online, then shows it.

The join token must not appear in the process list. The node gains
`--join-token-file <path>` (a 0600 file the node deletes after reading); the
client uses it. This is the only runtime change the client needs.

The node keeps its own identity and lifecycle: it is not a child of the client
and keeps running when the client quits. "Remove this computer" in the Fleet
App revokes it as today. Start at sign-in to the computer is a later option
(section 5, phase 4).

Capabilities stay the node defaults (`proc`, `net`, `display` where present,
`fs:local` only when folders are shared). The Agent then reaches this computer
through the computer picker, and Files through shared folders. Running the
Workspace Apps on the user's own computer is not part of this design.

### 4.3 Views and windows

Keep the three views. Fixes: the Agent page carries the view switcher and
records the right view; the first-visit check asks the Hub by its full
address; Home, the Agent page and Atrium all show an available update.

**The client starts in Atrium** (0.4.3). Until then it opened on Home, a
chooser between Desktop and Atrium, at every start. Home is now drawn when
someone asks for it (the Pantheon menu's Welcome screen, the Window menu),
and once at the first start after the local app, for its
note (4.6); that note read, the client goes to Atrium. The start decides in
Home's own page, before any view opens, because the first start after the
local app must first clear what that app left in the webview's storage. If
Atrium does not open, Home shows the chooser and says so.

**An App in a window of its own** (0.4.3). On the web, Open in New Tab opens
an App's page (`/app/<id>`, `docs/apps/standalone-apps.md`) in a browser tab.
The client has no tabs, and the item did nothing there. In the client it is
Open in New Window: the same App page in a native window beside the views.
The window is the system's, so it can go to another screen or be made full
screen by itself, which Atrium's own full screen (a window filling the Atrium
view) cannot do.

- The native command opens an App page (`/app/<id>` with its arguments) or
  the Agent page (`/`, `/c/<chat id>`) and nothing else: no other path, host
  or scheme.
- These windows are not views. Switching views leaves them alone; closing one
  closes only it.
- **The client ends with its last window** (0.4.4). Closing a view used to
  bring back Home, which then had to be closed too; with the start in Atrium
  that was a second window nobody asked for. A view closed while an App
  window is open is kept, out of sight, and the client goes on; the Dock icon
  (macOS) or a second start (Windows, Linux) brings Atrium back. The Fleet
  node is not part of the client and keeps running.
- The window's address is the App page's own. The client's bundle has no file
  at `/app/<id>` and answers with the root document, whose entry starts the
  App page for those paths, so a reload and the page's own handling of its
  address work as on the web.
- Links that the web opens in a new tab without being asked (an App link in a
  chat, Open Fleet in the computers menu) still open in Atrium, as a window of
  its desktop. Only the explicit item opens a native window.

### 4.4 Sign-in

OAuth through the system browser stays. Password sign-in stays inside the
client. On Windows and Linux the sign-in link starts a second process; it
hands the link to the running client and leaves (single instance).

**Renewal.** A session token lasts 24 hours, so the client asked for a new
sign-in every day. The Hub exchanges a session token that is still valid for
a new one (`POST /api/auth/renew`): the account must still be allowed to sign
in, a token narrowed by a `scope` claim is refused, and one sign-in can be
kept alive for `auth.session_max_days` (30) at most. The client renews when
less than 12 hours are left: at start, when a window gets the focus, and every
30 minutes. Its windows share one session, so one of them claims the renewal
and the others take the new token from storage. A token that has ended, or
that the Hub refuses, leaves the client signed out as before; a Hub that does
not know the endpoint leaves the token as it is.

### 4.5 After a restart of the computer

A node started by the client runs until the computer restarts. Home offers
"Rejoin when I sign in to this computer" once this computer is in the
account's Fleet; it is off until the user turns it on, and it is a setting of
one membership on one computer. Turned on, the client writes a LaunchAgent of
the user that runs, once at sign-in and without restarts, the command the
client itself runs: `fleet up --fleet <id>`. Turned off, the client removes
the file. The client starts nothing here. The setting reads as off when the
file names a Fleet bundle that is no longer the installed one; turning it on
again repairs it. A computer removed from the Fleet keeps the file until the
setting is turned off; the command then finds no membership and leaves.
macOS only: on Windows and Linux the node is started from the Fleet App's
command and this setting is not shown.

### 4.6 Release and the old client

The release workflow builds only the thin client: no backend job, the Hub URL
and release channel set. Signing and notarization use the present Apple team.

**Decided (2026-12-28): the thin client replaces the 0.3.8 app.** It keeps the
identifier (`com.aristoteleo.pantheon`), the update feed and the sign-in
scheme, is named `Pantheon`, starts at version 0.4.0, and points at the
production Hub only. No Hub change is needed.

What replacing means, and what the release must do about it:

- **Every 0.3.8 user on a platform in the feed is updated into the thin
  client** at their next update prompt. This cannot be undone for a user once
  their app updates, and the old app cannot be rebuilt.
- **A platform is added to the feed only when its thin client has been
  checked.** The 0.3.8 feed lists macOS arm64 and Windows x64. The first
  release lists macOS arm64 only, so Windows users stay on 0.3.8 until the
  Windows client is ready (phase 4). On macOS the product name changes from
  `pantheon-desktop` to `Pantheon` and the update replaces the contents of the
  installed bundle in place. On Windows and Linux the installed name stays
  `pantheon-desktop`: the Windows installer keys its install folder and its
  entry in the list of programs on the name, and the Linux package is named
  after it, so a new name would install a second app beside 0.3.8. The window
  title is `Pantheon` everywhere. The Windows installer also stops the local
  backend that 0.3.8 left running and removes its files. The release run
  installs 0.3.8 and then the new build on both systems and publishes nothing
  unless one working client is left.
- **Local chats and projects stay on disk** (`~/.pantheon`) but the app no
  longer opens them. The first start after the update says so once, on Home:
  what changed, where the local data is, and that the account's work is in
  the cloud Workspace.
- **A user who is not signed in** sees the sign-in page, as on the web.

The alternative that was not chosen: a separate identifier, feed and scheme
beside 0.3.8, which would have moved nobody.

### 4.7 Words: Computers, and Pantheon Fleet

What a user sees is called **Computers**: the App, its window, the menu
entry ("Open Computers"), and every sentence about adding, removing or
choosing one ("your computers", "this computer"). "Fleet" alone told a new
user nothing.

**Pantheon Fleet stays the name of the installed program** and of the
technology under it (owner, 2026-12-30). The installer, the app bundle, its
version line and the command (`pantheon fleet`) keep that name, and the UI
names the program only where the user has to recognise it on their disk.
Code, routes, identifiers and these documents keep "Fleet" as well: only
user-facing copy changed.

The Agent page carries its own copy of the web UI, built into the Agent App
release (`docs/agent/agent-release-delivery.md`). A wording change reaches
that page with the next Agent App release, not with a frontend deploy.

## 5. Phases

Each phase ends with checks on staging; production follows only with the
owner's approval.

1. **Correct what is there** (pantheon-ui only). Gaps 1, 5, 6, 8, 11. Checks:
   the five states of 4.1 each shown truthfully on a Mac with no Fleet, with
   another account's Fleet, and with this account's Fleet stopped and running;
   an account on the classic backend opens the chat page first.
   Written on the branch: gaps 1, 5, 6, 8 and 11. The client no longer
   starts whatever Fleet is installed: it starts only the membership of the
   signed-in account (`up --fleet <id>`), and only when the Hub lists this
   computer as offline. Not checked in a running build: that start, the update
   notice, App links opening in Atrium, an account on the classic backend.
2. **Add this computer** (pantheon-ui, plus `--join-token-file` in the
   runtime: #231). Checks: from a Mac with no Fleet, one button to a node online in
   the account's Fleet; the token is absent from the process list; a second
   account on the same Mac gets its own membership; the Agent runs a command
   on this computer; cancel at each step leaves nothing half-installed.
   Written on the branch; the runtime part is released as `fleet-v0.5.11`.
   Checked once (2026-12-28, unsigned build, staging, a home folder with no
   Fleet): the client fetched `fleet-v0.5.11`, verified checksum, signature
   and notarization, installed it, and the node came online in the account's
   Fleet with no folder shared; the process list carried the token file's
   path, not the token, and the file was gone after the start. Not checked:
   cancel in a running build (unit tests only), a second account, the Agent
   running a command on the node. Add needs a controller that announces
   `fleet-v0.5.11` or later: staging and production both do since
   2026-12-28 (before production moved, a 0.5.4 node on staging updated itself
   to 0.5.11 and came back online).
3. **Release** (workflow, signing, feed; macOS arm64 first). Checks: a signed,
   notarized build installs on a clean Mac; OAuth sign-in returns to the app;
   a 0.3.8 install updates itself into 0.4.0 and shows the one-time note; the
   feed lists only platforms that passed these checks.
   Done 2026-12-28 (pantheon-ui #42, release run 52465741068). The feed lists
   `darwin-aarch64` only; the Windows and Linux installers on the rolling
   release are still the 0.3.8 ones. Checked: the published app and DMG are
   signed and notarized; the update package verifies against the update key
   built into 0.3.8; a dry-run build of the same commit, installed on a Mac in
   place of the 0.3.7 local app, signed in to production and added the
   computer from the client. Not checked: an update from an installed 0.3.8
   through the feed; a clean Mac that never had the local app.
   On that Mac the client was signed in right after its first start. That was
   a new sign-in, not a kept session: the note of the clean-up was stored, and
   the stored token was issued 13 s after the first start. The released 0.4.0,
   started with an empty home folder that holds a 0.3.8 project file, stores
   the note and no session.
4. **Windows and Linux**, start at sign-in to the computer, session renewal.
   Done 2026-12-29: pantheon-ui #43 and #44, pantheon-hub #65 (on production,
   deploy run 52486014145). 0.4.1 went out for macOS (release run
   52487141867), 0.4.2 for macOS, Windows and Linux (run 52488354039); the
   feed lists `darwin-aarch64` and `windows-x86_64`.
   Checked after the releases: on production the endpoint renews a session of
   the test account and refuses a request without a token; both published
   update packages verify against the update key built into 0.3.8, and their
   signatures are the ones in the feed; the macOS app and DMG are signed and
   notarized; the release run's install checks passed on Windows and Linux.
   What was checked before the releases:
   Checked, renewal: on staging the endpoint gives a 24-hour token that works
   on other endpoints, and refuses a request without a token; a client built
   for staging, started with a session that had 4 hours left, held a new
   24-hour token within 20 s, and left that one alone on the next start.
   Checked, restart: a staging node killed as a restart would came back online
   through a LaunchAgent with the same command. Not checked: the setting
   turned on in a running client and followed by a real restart.
   Checked, Windows and Linux (dry run 52474440385, GitHub runners): the three
   builds pass; 0.3.8 installed and then 0.4.1 leaves one installed app of
   version 0.4.1 in the same place, without the 0.3.8 backend files; the
   `pantheon://` link opens it; it starts, shows Home, and stays up; a second
   start with a sign-in link hands over and leaves; the Windows update package
   verifies against the update key built into 0.3.8. Not checked: sign-in and
   work on a real Windows or Linux computer; an update of an installed 0.3.8
   through the feed. The Windows installer carries no publisher signature, so
   a download from the browser gets the usual Windows warning. Linux has no
   entry in the feed (nor had 0.3.8): its users install the package by hand.
   A platform enters the feed when the release is run with `platforms: all`
   and `publish`; the owner decided that for Windows on 2026-12-29.

   0.4.3 (release run 52642090195, all three platforms) went out on
   2026-12-30. Checked, in a client built for staging and started in a home
   folder of its own: signed out and signed in, the only window after the
   start is Atrium; Open in New Window from the App menu opens the Terminal,
   the Fleet App (with the account's nodes) and the Agent page (with its
   chats), each in a native window within a second; closing such a window
   leaves Atrium and the client running. Checked, Windows and Linux (GitHub
   runners): 0.3.8 then 0.4.3 leaves one installed client that starts, and
   its first window is Atrium's sign-in page. Checked, the published macOS
   package: version 0.4.3, signature valid, notarized. Not checked: the note
   after the local app in a built client (only in a browser with the client
   simulated, and in unit tests); the same item in the Dock, in Apps and in
   the Store; a reload inside an App window; an App window on Windows or
   Linux; Open Fleet and the Add a computer dialog in a built client (both in
   a browser, the former with the client simulated).

   0.4.4 (release run 52881790939, all three platforms) went out on
   2026-12-31. A first run of the release stopped before publishing: on the
   new `ubuntu-latest` image the AWS CLI picks a region by itself, and the
   staging bucket refuses any region but `auto`; the workflow now sets it.
   Checked, on the hosted web desktop the client shows (staging, then
   production signed out): the App, its window title and its menu entry say
   "Computers"; the only lines that still say "Fleet" name the installed
   program and its version; a computer's coding agents are one row of logos.
   Checked, Windows and Linux (GitHub runners): the install over 0.3.8, as
   for 0.4.3. Checked, the published macOS package: version 0.4.4, signature
   valid, notarized, and it carries the new wording. The owner had a trial
   build of the same code installed before the release. Not checked here: the
   new wording in a running client built from the release; a click on an
   agent's logo.

Gap 7 (attach on the classic chat page) is fixed in phase 1 if any account
still opens that page in the client; otherwise the page is not offered there.

## 6. Decisions (owner, 2026-12-28)

1. **Replace 0.3.8** (4.6), not side by side.
2. **The client may install Fleet and join this computer** on the user's
   click (4.2). It still never does either by itself.
3. **The released client points at the production Hub only.**
4. **First release: `Pantheon` 0.4.0.**

Later (owner, 2026-12-29):

5. **Windows enters the update feed** with 0.4.2.
6. **The client starts in Atrium**; no chooser at the start (4.3).
7. **Open in New Tab becomes a native window** in the client (4.3). Atrium's
   own full screen was not immersive enough, and a system window was asked
   for knowing it is the larger change.

Later (owner, 2026-12-30):

8. **A computer added once starts again by itself**; the dialog is for the
   first time only (4.1).
9. **Closing the last window ends the client** (4.3).
10. **The UI says Computers; the program stays Pantheon Fleet** (4.7).
