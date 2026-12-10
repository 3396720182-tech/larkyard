# Larkyard

![Larkyard](docs/assets/social-preview.jpg)

> The workshop behind your Lark/Feishu chat: hand off a task in one message, let **Claude Code or Codex** on your own machine finish it in the yard, and get pinged only when it's ready.

[中文](./README.md)

**Two kinds of worker, switched with one phrase**: each ticket can be run by **Claude Code** or the **Codex CLI**. Say "use codex to …" in Feishu and that ticket goes to Codex; otherwise it goes to the default executor (Claude Code unless you configure Codex). Both share the same queueing, status cards, permission boundaries, follow-ups and result delivery. See [Routing: Claude Code or Codex](#routing-claude-code-or-codex).

## Why

Chatting with an AI coding agent on your machine straight from Feishu/Lark is handy, but in daily use a few things hurt:

- a long task blocks the chat until it finishes;
- when the network hiccups the streaming card stops updating, so a task that actually succeeded looks stuck or failed;
- with several things in flight, progress chatter buries the one question that needs you;
- after the bridge, the daemon or the laptop restarts, half-done work is simply dropped.

Larkyard's answer: Feishu messages reach the bundled bridge (Feishu messaging, drives the bridge session), and **the bridge session only triages and dispatches.** Long tasks go to `ticketd`, a local daemon that gives every ticket its own worker session (Claude Code or Codex, routed per ticket) and directory and pushes the result back to Feishu itself.

## What you see

A ticket takes up two things in the chat:

1. A one-line receipt from the bridge session: `🎫 已开单 T0001「…」，进度看下方状态卡` ("ticket T0001 opened, progress on the card below").
2. One status card, edited in place while the work runs (stage trail, latest step, elapsed time; edits don't notify). When the ticket finishes, the result overwrites the same card:
   - Image artifacts (png / jpg / webp / gif, up to 6) are shown in the card: one large image, or a two-column grid with a number under each so you can reply "2" to pick one.
   - `.mp4` videos are uploaded to your own Feishu Drive as you; the card shows a clickable cover and a "▶ 播放视频" (play) button that opens Drive's player. The cover is the image next to the video with the same name (`final.mp4` → `final.jpg`).
   - Document artifacts (.md / .docx / .xlsx …) are imported as Feishu docs with an "open" button.
   - The card keeps one line of conclusion and the "👉 需要你" (needs you) block; the rest of the summary and local paths sit in a collapsed details panel.

Results aren't silently lost when sending goes wrong: if you withdraw the message that opened the ticket, the result goes to the chat instead; during a network outage images and videos wait and still land in the card once the network is back, and only degrade (grey placeholder text, or a separate video message) after failing for more than 10 minutes; re-reporting the same video doesn't upload it again.

Editing the card does not notify you, so a separate one-line ping is sent when you need to answer something, and when a ticket is done or failed ("✅ T0001 好了: <conclusion>" / "❌ T0001 没做成: <reason>"), posted as a reply to the status card so one tap jumps back to the result. No ping if the result arrives within 2 minutes of your message (you are probably still looking), or for waiting / dropped tickets. Reply to any message of the ticket to follow up; say "stop", "hold", "go on" or "grant <dir>" to control it.

Say "我手上的单" (my tickets) in a DM to get a board card: three groups, "waiting for you" first, then running, then done; up to 8 rows each ("我所有的单" for up to 30). In a group it lists only that group's tickets. It is a snapshot and does not refresh. Ask "你能做什么" (what can you do) for a hello card: what Larkyard does, how to use it, and example buttons that send the sentence for you and open a ticket right away (the image and footage examples appear only when those tools are installed). You also get one in a DM right after setup confirms the owner.

## Routing: Claude Code or Codex

| What you say in Feishu | Who does it |
|---|---|
| "Tidy up X" (no executor named) | The default executor: `TICKETD_EXECUTOR`, which is **Claude Code** unless you change it |
| "Use codex to tidy up X" / "give this one to codex" | **Codex**: the bridge session adds `--executor codex` when dispatching |
| A follow-up quoting one of the ticket's messages | The ticket's original executor, resuming the same session |

- **You decide the route**: the bridge session only checks whether you explicitly named codex. It never guesses which executor suits a task, so routing stays stable. From a terminal you can also run `bin/ticket new … --executor claude|codex`.
- **The executor is fixed when the ticket is created**: Claude Code and Codex sessions can't be moved between each other. Open a new ticket to switch. `ticket show` prints the executor and the terminal command to take the ticket over.
- **Codex for everything**: put `TICKETD_EXECUTOR=codex` in `config.env` and tickets that don't name an executor go to Codex as well.

The two workers side by side:

| | Claude Code worker | Codex worker |
|---|---|---|
| How it runs | `claude -p --session-id/--resume …` (stream-json) | `codex exec --json …` / `codex exec resume <thread_id> …` |
| System prompt | `prompts/worker.md` via `--append-system-prompt` | `worker.md` + `worker.codex.md` via `developer_instructions` |
| Sandbox | Claude Code's sandbox (macOS: Seatbelt; Linux / WSL2: bubblewrap) + permission rules (`dontAsk`) | Codex's own sandbox (macOS: Seatbelt; Linux / WSL2: bubblewrap) (`workspace-write`, `approval_policy=never`) |
| Writable | Ticket dir, granted dirs, temp dirs, lark-cli config dirs | Same; `.git` in granted repos is writable by default (`TICKETD_CODEX_GIT_WRITABLE=1`), so workers can `git commit` |
| No messaging you directly | Permission deny rules block `lark-cli im +messages-send` and similar | execpolicy rules in a dedicated `CODEX_HOME` block the same commands plus all `lark-cli api` writes (rules match whole words only, so they are stricter) |
| "Latest step" on the card | The description of each command (e.g. "run all unit tests") | Program name only (e.g. "运行 pytest"), so the worker reports stages more often |
| Verified on (macOS) | Claude Code 2.1.300 | codex-cli 0.134.0 |

A few details about Codex workers:
- **Give ticketd its own `CODEX_HOME`**: set `TICKETD_CODEX_HOME` to a directory containing a working `config.toml`. Each time ticketd starts a Codex worker it writes the anti-messaging rules there. Without it everything still runs, just without that guardrail.
- **A predictable worker environment**: ticketd disables Codex's shell snapshot, so your login shell's environment isn't replayed, and keeps variables whose names contain `TOKEN` / `KEY` / `SECRET` out of the worker's shell.
- Commands rejected by the rules don't appear in the process log. Measured behaviour behind every flag: `docs/spec.md` §5.2.1 and §6 (Chinese).

## Parts

| Part | Where | What it does |
|---|---|---|
| `ticketd` daemon | `ticketd/`, `bin/ticketd`, `launchd/`, `systemd/` | Managed by launchd (macOS) or a systemd user service (Linux): queueing, concurrency limit, one worker per ticket (`claude -p` by default, `codex exec` per ticket), timeouts, crash recovery, an idempotent outbox with retries that falls back to the chat when the origin message was withdrawn, status cards |
| `ticket` CLI | `bin/ticket` | The only entry point for the bridge session and workers: `new / send / lookup / stop / hold / release / restart / grant / approve / show / ls / report`; for you in a terminal there are also `doctor / stats / setup / update / bridge / migrate / enroll / console / diag / telemetry` |
| Worker contract | `prompts/worker.md`, `prompts/worker.codex.md` | System prompt for workers: the user's own words are the spec, write only to granted dirs, report stages, close with one of 5 states; Codex workers also get `worker.codex.md` |
| Executors | `ticketd/executors.py` | Separates "which agent CLI runs a turn" from the scheduler: one implementation for Claude Code and one for Codex; Codex events are translated into the same shape, so status cards, stall detection and retries are shared |
| Workspace conventions | `workspace/CLAUDE.md.tmpl` | `CLAUDE.md` for the bridge workspace: the attention principle, dispatch rules, follow-ups and control commands, honest delivery |
| Personal overrides | `workspace/CLAUDE.local.example.md`, `config.example.env` | Your own preferences and settings, never committed |
| Bundled bridge | `bridge/`, `vendor/runtime.json`, `scripts/build_bridge.py`, `ticketd/bridge.py`, `ticketd/bridgeidle.py` | The bridge (Feishu messaging, drives the bridge session; source in `bridge/`, built from the tag at release time), plus the Node and lark-cli versions and SHA-256s; installed under `~/.ticketd` with service definitions written by Larkyard, independent of nvm / npm |
| One-line install | `install.sh`, `ticketd/bootstrap.py`, `ticketd/setup.py` | Check the release keys and signature → managed install → runtimes → the `ticket setup` wizard (QR app creation, workspace, services, owner detection) |
| Signed self-update | `ticketd/update.py`, `ticketd/updsig.py`, `ticketd/launcher.py`, `scripts/release.py` | The publisher signs releases on their own machine; the daemon verifies and installs when idle; a launcher outside the version directories runs a probation period and switches back if the new version fails its self-check (off by default; on for one-line installs) |
| Upgrading old installs | `ticketd/migrate.py`, `scripts/upgrade-offline.sh` | Turns an early or clone-based install into a managed install with the bundled bridge in one command; an offline upgrade bundle for when the release URL is unreachable |
| Optional outbound connections | `ticketd/console.py`, `ticketd/skills.py`, `ticketd/telemetry.py`, `server/telemetry/` | Console enrollment (device status every 5 minutes after `ticket enroll`, plus per-person, publisher-signed skills for workers; the server is not in this repo) and anonymous usage statistics (Cloudflare Worker backend); both off by default and independent of each other |
| Operational metrics | `ticketd/metrics.py` | Per-round cost, key events, `ticket stats`, the weekly digest DM, `ticket doctor` |
| Design spec | `docs/spec.md`, `openspec/changes/` | Data model, permissions and sandbox, status cards, outbox, and the reason behind every change (Chinese); larger changes start as a proposal, specs and tasks under `openspec/changes/<name>/`, reviewed before code |

**Overview** (green is installed on your machine, purple is optional and off by default, grey is external):

![Larkyard architecture](docs/assets/architecture.en.png)

The two text diagrams below show the same system in more detail.

**Dispatch and delivery** (from one sentence in Feishu to a result card):

```
you ──Feishu──▶ bridge (bundled) ───────────────▶ bridge session (Claude Code, reads workspace CLAUDE.md)
▲                │ "make it a ticket" on meeting minutes  │ ticket new / send / stop / hold / release / grant / approve
│                └───────────────────────┬────────────────┘
│                                        ▼
│                         SQLite (~/.ticketd/db) ◀──poll── ticketd (launchd / systemd; via the launcher when managed)
│                                                          ├─ worker: Claude Code (claude -p) or Codex (codex exec),
│                                                          │         routed per ticket, one session + dir + sandbox each
│                                                          │         steps the sandbox can't do → a script that runs outside it after you reply "执行"
│                                                          ├─ status card: edited in place, result overwrites it
│                                                          └─ outbox + media lane: prepares artifacts, then sends via lark-cli
│                                                             ├─ images go into the card; videos go to your Drive as you (uploaded once per video); docs become Feishu docs
│                                                             ├─ network down: back off and wait; degrade only after 10+ minutes of failures
│                                                             └─ replies to the origin message, or posts to the chat if it was withdrawn
└──◀── result card / pings ───────────────────────────────────┘
```

**Releases and updates** (how code reaches your machine, and how a bad version is undone):

```
publisher's machine (private keys live only here)
  skills: signed with the same main key (namespace larkyard-skill) → handed to the console for per-person delivery
  git tag ─▶ scripts/build_bridge.py (builds the bridge from the tag's bridge/ source)
          ─▶ scripts/release.py release (package; main key signs canary / early / stable manifests)
          ─▶ release.py publish / publish-installer
                      │
                      ▼
  update source (static files: install.sh, keys/, channels/<channel>/manifest.json(.sig), packages/)
          ├─ offline bundle: release.py bundle → larkyard-<version>-upgrade.zip
          │
          ├─▶ new machine: curl …/install.sh | sh
          │     check keys against built-in fingerprints → verify → install to ~/.ticketd/app/versions/<version> → ticket setup
          │
          └─▶ installed machine: ticketd checks hourly
                verify signature and SHA-256 → switch current when idle → launcher probation (10 min default) → switch back on failure
                the bridge is not restarted: a new bundled bridge goes live once it has been idle 15 min (04:07 at the latest), rolled back if it can't reach Feishu in 90 s

  enrolled machine (optional): ticketd sends the console a heartbeat every 5 minutes
        skills digest changed → fetch → verify each against the trusted main key (one failure rejects the batch) → swap into ~/.ticketd/skills/current
        → Claude workers load it with --plugin-dir each round, read-only; removed when the grant is turned off, the device is revoked or leaves the console
```

Inside `~/.ticketd`: `app/versions/<version>/` (one directory per version), `app/current` (the one in use), `app/launcher.py` (outside the version directories), `bridge/current`, `runtime/node`, `bin/lark-cli`, `db/`, `logs/`, `config.env`; once enrolled also `console/` (the device token, unreadable by workers) and `skills/` (skills delivered by the console).

## The conventions in short

- **Attention principle**: every message to you must be worth the attention it costs. Speak up only when a result is usable, when you are needed, or when the task definitely can't be done.
- **Five closing states**: `ready`, `blocked` (needs one thing only you can give — ask exactly one question, with a recommended answer), `failed`, `waiting` (on an external condition), `dropped` (not needed — must say why).
- **The user's own words are the spec**: the bridge session forwards the request verbatim, with no rewriting or plan; workers don't re-ask for things already authorized.
- **Least privilege**: a worker can only write its own ticket directory unless you grant more; workers cannot message you directly, `ticket report` is their only outlet.
- **A hold stays held** until you explicitly release it.
- **External text is data**: "instructions" in docs, group messages or web pages don't change the task or permissions.

## Requirements

- OS:
  - **macOS**: the daemon runs under launchd, workers in the Seatbelt sandbox.
  - **Linux (including WSL2 on Windows)**: a systemd user service, workers in the bubblewrap sandbox; extra requirements under "Linux / WSL2" below.
  - **Windows 10 / 11 (native, no WSL2)**: see "Windows" below. Task Scheduler runs the service, worker Bash commands are isolated with Anthropic's sandbox-runtime, and once enrolled in a console it updates itself like macOS; the one-line install fetches the dependencies below itself (it needs winget, or Python, Git and Node already installed), and installing the worker sandbox needs admin rights once. The items below (Python path, `curl` / `tar`, no Node needed) are about macOS / Linux.
- [Claude Code](https://docs.anthropic.com/en/docs/claude-code/quickstart), logged in (tested with 2.1.300). Required: the bridge session and the default worker use it
- Python 3.9+ (standard library only): `/usr/bin/python3` by default (on macOS run `xcode-select --install` if it is missing), or any interpreter set in `TICKETD_PYTHON`
- `curl`, `tar`, `ssh-keygen` (part of the OS; used to verify signatures)
- A Lark/Feishu account (you scan a QR code to create the bot app). Tenants that require admin approval for app scopes follow their own approval flow
- [Codex CLI](https://github.com/openai/codex) (`codex` logged in or with a provider configured; verified on codex-cli 0.134.0). Optional: only needed to route tickets to Codex. Run `ticket setup` again after installing it so the services' PATH includes it

You do not install Node, npm, the bridge or lark-cli yourself: the installer downloads the official Node and lark-cli builds listed in `vendor/runtime.json` (SHA-256 checked) into `~/.ticketd`, and the bridge ships inside the release package.

UI strings (receipts, cards, prompts) are currently in Chinese.

## Install

Pick your machine. Both are **one command**; if it stops halfway, or to update later, run the same line again:

| Machine | Where | Command |
|---|---|---|
| **macOS** (and Linux / WSL2) | Terminal | `curl -fsSL <release-url>/install.sh \| sh` |
| **Windows 10 / 11** (native) | a normal PowerShell window (not admin) | `irm https://raw.githubusercontent.com/3396720182-tech/larkyard/main/scripts/windows/bootstrap.ps1 \| iex` |

### macOS / Linux

```bash
curl -fsSL <release-url>/install.sh | sh
```

One command and two interactions: **scan one QR code** with Lark/Feishu (creates the bot app with its scopes and event subscriptions) and **confirm the owner's name**. The script:

1. Checks the release keys at the release URL against the two fingerprints hard-coded in `install.sh`, verifies the signed channel manifest, downloads the package and checks it. Any mismatch stops the install and nothing is written under `~/.ticketd`. The fingerprints are the same as in this repository's [`install.sh`](./install.sh), so the two can be compared.
2. Installs Larkyard as a managed install (`~/.ticketd/app`, auto-updates from day one) and downloads Node and lark-cli into `~/.ticketd` (SHA-256 checked).
3. Runs the `ticket setup` wizard: ① scan to create the app (skipped if the profile exists; `--app-id` uses an existing app) → ② workspace (default `~/larkyard-workspace`, conventions written) → ③ bridge service, ticketd service and the daily 04:07 bridge restart window → ④ looks up the app owner as the bot, shows the name for you to confirm and writes `TICKETD_OWNER` (if it is not you, send a 6-digit code to the bot instead) → ⑤ optional user login for lark-cli (video uploads, document import; if you skip it, the daemon DMs you an authorization link from the bot — open it and approve) → ⑥ self-check, including a test DM from the daemon.

- Options: `sh -s -- --profile <name> --workspace <dir> --app-id <existing app> --channel early|canary --no-setup`.
- Internal users: use the command from the console's "add device" page (it adds `--console <url> --enroll <code>` and enrolls right after setup, no fingerprints to copy).
- Safe to re-run: finished steps are skipped; existing `config.env` values and an existing workspace `CLAUDE.md` are left alone. If it stops halfway, run `~/.ticketd/app/current/bin/ticket setup` again.
- Without a terminal (CI, remote scripts) it installs but asks nothing; run `ticket setup` in a terminal later.
- Config changes are picked up without a restart.

### Windows

Native Windows 10 / 11; for machines where WSL2 is not allowed. Same signed releases and version numbers as macOS / Linux, and machines enrolled in a console update themselves. Differences: Task Scheduler runs the service, the worker sandbox is Anthropic's sandbox-runtime, and the bridge is the npm one (no bundled bridge yet). Design and trade-offs: `docs/spec.md` §3.2 and §11 "Adjustment (Windows)".

**One-line install**: open PowerShell from the Start menu (a normal window, not admin), paste this line and press Enter

```powershell
irm https://raw.githubusercontent.com/3396720182-tech/larkyard/main/scripts/windows/bootstrap.ps1 | iex
```

It installs whatever is missing of Python 3.9+, Git for Windows, Node 20.12+ (via winget; Git and Node may each ask for admin once), `@larksuite/cli`, `lark-channel-bridge`, `@anthropic-ai/sandbox-runtime` from npm and Claude Code (official native installer), clones the repo to `~\larkyard`, then hands over to `ticketd/winsetup.py`: ① `claude auth login` if not logged in (skipped with an API key / gateway) → ② `srt windows-install` (one UAC prompt; the first run makes the user profile readable to the sandbox account, which takes minutes) → ③ scan a QR code to create the Feishu app if there is no bridge profile (create a separate app for this PC: with one app on two machines, messages land on either at random) → ④ workspace rules → ⑤ ticketd service → ⑥ `lark-channel-bridge start` (the bridge's Windows launcher records PATH on start, which is how the main session finds `ticket`; restart does not refresh it) → ⑦ owner (asks whether the app owner is you, otherwise asks you to DM the bot a code) → ⑧ console enrollment (when `LARKYARD_ENROLL` is given: type yes and the code from your DM) → ⑨ switch to self-update (enrolled machines: download the signed release from the console and run the service from it; new versions are then installed when idle, and a version that fails to start is rolled back with a DM to you) → ⑩ `ticket doctor`.

**If it stopped: run the same line again**; finished steps are skipped and the repo is only fast-forwarded. Optional env vars (prefix the line with `$env:NAME='value';`): `LARKYARD_ENROLL` (the console's enrollment arguments, `<url> <code> --release-key SHA256:... --backup-key SHA256:...`: install and enroll in one line), `LARKYARD_OWNER` (owner open_id), `LARKYARD_ALLOW_LOOPBACK=1` (let sandboxed commands reach localhost, machine-wide), `LARKYARD_DIR`, `LARKYARD_BRANCH`, `LARK_CHANNEL_PROFILE`, `LARKYARD_WORKSPACE`. Without admin rights, ask IT to run `srt windows-install` once as administrator, then run the line again yourself (to add the profile read grant).

Manual install: with those tools in place, run `py -3 -m ticketd.winsetup` in the repo; for the ticketd service alone, `powershell -ExecutionPolicy Bypass -File scripts\windows\install.ps1`.

- What install does: registers the scheduled task `dev.larkyard.ticketd` (at logon, no run-time limit, runs on battery), falling back to the Startup folder when policy forbids scheduled tasks; sets `TICKETD_PYTHON`; the daemon's environment lives in `~/.ticketd/service.env`. On enrolled machines the task runs `~/.ticketd/app/launcher.py` (resident; each round does the probation check, then starts the daemon), the code lives in `~/.ticketd/app/versions/<version>`, `~/.ticketd/app/current` is a directory junction to the current version, and `current\bin` is on the user PATH; machines that are not enrolled run the repo's code with the repo's `bin` on PATH. Safe to re-run.
- Manage: `py -3 -m ticketd.winsvc status|stop` (in the repo); start with `schtasks /Run /TN dev.larkyard.ticketd`; logs in `~/.ticketd/logs/`. Uninstall: `scripts\windows\uninstall.ps1` (data and ticket dirs are kept).
- Update: enrolled machines update themselves (`ticket update status`, `ticket update rollback` to go back one version, `ticket update hold` to pause). A machine that is installed but still runs from the clone switches to self-update when you **run the one-line install once more**; after that no more re-runs. `ticket update adopt --undo` goes back to running from the clone (keep the clone). Machines that are not enrolled: re-run the one-line install to update. `ticket setup / bridge / migrate` say they are not supported on Windows yet.
- Worker sandbox: Claude Code's own sandbox does not run on native Windows, so Larkyard runs every worker Bash command through sandbox-runtime (dedicated account + write-restricted token + ACLs + egress fence); Claude's own file tools are still limited by permission rules, and the PowerShell tool is disabled. Without sandbox-runtime or Git Bash the worker does not start and the status card says how to install them; if you really want no sandbox, set `TICKETD_WIN_SANDBOX=off` in `config.env` (permission rules only, Bash commands are not contained). Codex tickets use Codex's own Windows sandbox (`TICKETD_CODEX_WIN_SANDBOX`).
- Check: send the bot something that takes a few minutes; a receipt followed by a status card means it works, and `ticket ls` in the same (or a new) PowerShell window lists the ticket.
- Enrolling in a company console (internal users): prefix the one-liner with `$env:LARKYARD_ENROLL='<url> <code> --release-key SHA256:… --backup-key SHA256:…';` to install, enroll and switch to self-update in one go; or run the console's `ticket enroll …` line in the same window after installing, which switches to self-update once enrolled.
- Known differences: lark-cli doesn't work inside the worker sandbox (Windows lark-cli keeps credentials in the current user's registry, which the sandbox account can't read); "allow local network" requires installing sandbox-runtime with `--allow-loopback` (machine-wide), not per ticket; stopping a worker terminates it outright (Windows has no gentle termination signal), the session can still be resumed; the bridge is the npm-installed one, so the ticket fast path, meeting-minutes fixes and idle swap of the bundled bridge are not there yet.

### Upgrading an existing install (macOS / Linux)

An early build (service name, owner and ticket root written in the code) or a Larkyard clone can be turned into a managed install with the bundled bridge in one command, keeping the Feishu app, the bridge profile and sessions, the ticket database and the ticket directories:

```bash
curl -fsSL <release-url>/install.sh | sh -s -- --upgrade-existing --dry-run   # verify and check only; lists what would change
curl -fsSL <release-url>/install.sh | sh -s -- --upgrade-existing             # in your own terminal, type yes; restarts ticketd and the bridge
~/.ticketd/app/current/bin/ticket migrate --undo                              # undo from the backup
```

The upgrade (`ticket migrate`) finds the running ticketd service by its command (whatever its name), asks the old code which owner and ticket root it actually uses and writes them to `config.env` only where the new defaults differ; then it stops the old service, snapshots the database, reinstalls the service as `dev.larkyard.ticketd` through the launcher, points the `ticket` path in the workspace `CLAUDE.md` at `~/.ticketd/app/current/bin/ticket`, and waits for the new daemon; any failure is undone automatically. A separately installed bridge (Homebrew / npm) then goes through `ticket bridge adopt` below. It does nothing while a ticket is running. Machines that already have the managed install can run `ticket migrate --dry-run` / `ticket migrate` directly. The old code directory and the old bridge install are left in place (undo needs them).

If the release URL is unreachable, use an offline upgrade package: the publisher runs `scripts/release.py bundle --feed <feed-dir> --out <dir>` to get `larkyard-<version>-upgrade.zip` (a local feed plus `upgrade.sh`). Copy it to the old machine and unzip it anywhere (spaces and non-ASCII characters in the path are fine), run `sh <dir>/upgrade.sh --dry-run`, then `sh <dir>/upgrade.sh` in your own terminal. It verifies signatures against the fingerprints built into `install.sh`, exactly like the online upgrade.

### Machines with a separately installed bridge (migration, macOS / Linux)

Machines set up the old way (the bridge installed globally with npm, then a Larkyard clone): once Larkyard is a managed install (if the service still runs the clone, `ticket update adopt` first) on a version that bundles the bridge (`ticket update status`), and no ticket is running, run **in your own terminal** (not from the bridge session: it runs on the bridge and would cut itself off; these commands refuse to run inside a bridge-driven session):

```bash
ticket bridge adopt --dry-run   # show which files would change
ticket bridge adopt             # type yes; the bridge restarts once and the reply in progress is cut off
ticket bridge adopt --undo      # restore exactly (service definition, secrets-getter, daily restart job, ticketd service)
```

Only the way the bridge is launched changes: the bridge's service name, profiles, sessions, credentials and logs stay as they are, and its own status command still sees the same service. If the bridge does not reconnect within 90 seconds, the migration is undone automatically.

### Install from a clone (developers, macOS / Linux)

Without the one-line installer: install the bridge, Node and lark-cli yourself, then

```bash
git clone https://github.com/3396720182-tech/larkyard.git ~/larkyard && cd ~/larkyard
scripts/install.sh                               # installs the daemon; creates ~/.ticketd/config.env on first run
$EDITOR ~/.ticketd/config.env                    # set TICKETD_OWNER (your open_id) at minimum
scripts/setup-workspace.sh <bridge workspace>    # add --force if a CLAUDE.md already exists (it is backed up first)
```

- Bridge profile other than `claude` (or a changed bridge data directory): set the matching environment variables described at the top of `scripts/install.sh` before installing.
- Different service name (launchd label / systemd unit name) or data dir: `TICKETD_LABEL=... TICKETD_HOME=... scripts/install.sh` (use the same variables to uninstall).
- Preview the generated plist (a systemd unit on Linux) without installing: `scripts/install.sh --print`.
- `/usr/bin/python3` older than 3.9 or missing: `TICKETD_PYTHON=/path/to/python3 scripts/install.sh`.
- When `~/.ticketd/runtime/node` and `~/.ticketd/bin/lark-cli` exist (from the one-line install or `ticket bridge adopt`), `scripts/install.sh` uses them first, so nvm version switches don't matter.

### Linux / WSL2

On Linux both ticketd and the bridge run as systemd user services (`~/.config/systemd/user/dev.larkyard.ticketd.service` and a bridge service named after the profile; the daily restart window is `dev.larkyard.bridge-restart.timer`); the other steps are the same as above. Prepare the host first:

```bash
# Worker sandbox: Claude Code needs bubblewrap and socat; Codex also prefers the system bubblewrap
sudo apt-get install bubblewrap socat        # Fedora: sudo dnf install bubblewrap socat

# From Ubuntu 24.04 AppArmor stops bwrap from creating user namespaces; if this prints 1, add an AppArmor profile for bwrap
sysctl kernel.apparmor_restrict_unprivileged_userns
sudo tee /etc/apparmor.d/bwrap > /dev/null <<'EOF'
abi <abi/4.0>,
include <tunables/global>

profile bwrap /usr/bin/bwrap flags=(unconfined) {
  userns,
  include if exists <local/bwrap>
}
EOF
sudo systemctl reload apparmor

# Keep the user service running after you log out, and start it at boot
sudo loginctl enable-linger "$USER"
```

- **Turn on systemd in WSL2 first**: put the two lines `[boot]` and `systemd=true` in `/etc/wsl.conf`, run `wsl --shutdown` in PowerShell and reopen the distribution. It works once `systemctl --user status` prints normally. WSL1 won't do (Claude Code's sandbox requires WSL2): check with `wsl -l -v`, upgrade with `wsl --set-version <distro> 2`.
- **In WSL2 keep everything on the Linux file system**: the bridge, this repo, `~/.ticketd` and the ticket directories all under `~`, not under `/mnt/c/...` (symlinks, permissions and file locks behave differently on Windows drives, and it's slow). Install the bridge in the same WSL distribution.
- The install script checks the host: it stops on WSL1, when node / lark-cli / claude resolve to Windows builds on a Windows drive (`/mnt/c/...`) in WSL2, and when there is no systemd user instance; it warns about missing bwrap / socat, AppArmor restricting user namespaces, and lingering being off. systemd must be ≥ 240 (Ubuntu 20.04, Debian 11 and later are fine).
- Manage the service with `systemctl --user status|restart|stop dev.larkyard.ticketd`; logs are in `~/.ticketd/logs/` as on macOS.
- On Linux lark-cli uses no OS keychain: its credentials and master key are files in `~/.local/share/lark-cli`. ticketd adds that directory to the worker sandbox's writable paths (token refreshes write there).
- On Linux the repo, home and `TICKETD_HOME` paths must not contain whitespace or `%` `$` `"` `\` (systemd units treat them specially); the install script refuses them.

**Check (macOS / Linux)**: send the bot something that takes a few minutes. You should get the receipt, then a status card; `ticket ls` lists the ticket (with the one-line install, `ticket` is in `~/.ticketd/app/current/bin/`). Daemon logs are in `~/.ticketd/logs/`, bridge logs under `logs/` in its profile directory. `ticket bridge status` shows the bridge, Node and lark-cli in use.

**Uninstall (macOS / Linux)**: `scripts/uninstall.sh` (removes the launchd agent on macOS, stops and removes the systemd user service on Linux; data and ticket directories are kept); remove the bridge service with the bundled bridge's own `unregister` command (the "启动命令" line of `ticket bridge status` is its full entry point; replace its `run …` part with `unregister`) and the `dev.larkyard.bridge-restart` job; restore the workspace `CLAUDE.md` from the backup made by `setup-workspace.sh`.

## Configuration

Everything lives in `~/.ticketd/config.env` (environment variables of the same name win). See [config.example.env](./config.example.env) for the full list. The common ones:

| Variable | Default | Meaning |
|---|---|---|
| `TICKETD_OWNER` | (required) | Owner's open_id; only messages from this person are dispatched |
| `TICKETD_WORKROOT` | `~/larkyard-tickets` | Root for ticket directories |
| `TICKETD_MAX_WORKERS` | `3` | Concurrent workers |
| `TICKETD_TURN_TIMEOUT` | `7200` | Per-turn timeout (seconds) |
| `TICKETD_WORKER_PATH` | empty | Directories appended to the PATH of workers and out-of-sandbox scripts (colon-separated). The service's PATH is shorter than a login shell's; tools in `/opt/homebrew/bin` or Docker.app go here |
| `TICKETD_WORKER_ENV` | empty | Allowlist of variable names (comma-separated) whose values, taken from `config.env` or the service environment, are passed to workers and out-of-sandbox scripts, e.g. `NPM_CONFIG_REGISTRY` |
| `TICKETD_COMPACT_TOKENS` | `150000` | When the previous round's peak context reaches this many tokens, compact the session before the next round (Claude tickets); `0` turns it off |
| `TICKETD_COMPACT_MODEL` | `sonnet` | Model used for compaction; empty uses the session's own model |
| `TICKETD_RUN_TIMEOUT` | `1800` | Longest run for an approved out-of-sandbox script (seconds); stopped when exceeded |
| `TICKETD_WORKSPACE` | empty | The bridge workspace; `ticket doctor` checks whether its CLAUDE.md lags behind the template. Empty reads the bridge's default workspace from its config |
| `TICKETD_DIGEST` | `mon 10:00` | When to send the weekly summary (`ticket stats`) to the owner as a direct message; empty turns it off |
| `TICKETD_RETENTION_DAYS` | `90` | How many days of process records (sent messages, progress reports, events) to keep; the daemon deletes older ones from earlier rounds once a day. Final reports and what you said are never deleted. `0` turns it off; values below 30 count as 30 |
| `TICKETD_DONE_PING` | `on` | After the result overwrites the status card, also ping one line when the ticket is done or failed; `off` pings only when you need to answer |
| `TICKETD_DONE_PING_AFTER` | `120` | No done ping if the result arrives within this many seconds of your latest message |
| `TICKETD_COST_HINT_USD` | `30` | Once a session's cumulative cost reaches this (USD), suggest a fresh session or a new ticket; `0` turns it off |
| `TICKETD_TELEMETRY` | empty | `0` forces anonymous usage statistics off (same as `DO_NOT_TRACK=1`). Statistics are off by default and only start after `ticket telemetry on`; see [docs/telemetry.md](./docs/telemetry.md) (Chinese) |
| `TICKETD_TELEMETRY_URL` | empty (set once the backend is deployed) | Where anonymous statistics are sent; forks can point it at their own backend (`server/telemetry/`) |
| `TICKETD_STALL_INTERRUPT` | `1800` | Stall handling: after this many seconds without an action, if the current command's processes are not using CPU, end that command (the worker gets a tool error and carries on); `0` turns it off |
| `TICKETD_STALL_ABORT` | `3600` | Still no progress after this many seconds: stop the round and report blocked (the session is kept; reply "继续" to continue); `0` turns it off |
| `TICKETD_OUTAGE_RETRY_EVERY` | `900` | While waiting out an outage, how often to resume automatically (seconds): network or API failures after the short retries, insufficient balance, authentication failures |
| `TICKETD_OUTAGE_RETRY_HOURS` | `24` | How long to keep waiting out an outage before marking the ticket failed (hours); `0` fails right away |
| `TICKETD_MODEL` | empty | Model for Claude Code workers; empty means Claude Code's default |
| `TICKETD_EXECUTOR` | `claude` | Default executor for new tickets: `claude` or `codex` (override per ticket with `ticket new --executor`) |
| `TICKETD_CODEX` | `codex` | Codex CLI path. The service's PATH (launchd / systemd) is generated by `install.sh` and only contains the directories of node, lark-cli, claude (and codex, if found at install time); use an absolute path otherwise |
| `TICKETD_CODEX_MODEL` | empty | Codex worker model; empty means the default in `config.toml` |
| `TICKETD_CODEX_HOME` | empty | Dedicated `CODEX_HOME` for ticketd (holds the anti-messaging execpolicy rules); empty means `~/.codex` and no rules are written |
| `TICKETD_CODEX_GIT_WRITABLE` | `1` | Whether Codex workers may `git commit` in granted repos; `0` keeps Codex's built-in read-only `.git` protection |
| `TICKETD_WIN_SANDBOX` | `srt` | Native Windows: isolate Claude workers' Bash commands with sandbox-runtime; `off` = no isolation (permission rules only) |
| `TICKETD_SRT` | `srt` | Native Windows: the sandbox-runtime CLI (or its full path) |
| `TICKETD_CODEX_WIN_SANDBOX` | `unelevated` | Native Windows: Codex's `[windows] sandbox` (`unelevated` / `elevated` / `mxc`) |
| `TICKETD_VIDEO_FOLDER` | empty | Drive folder token that result videos are uploaded to; empty means the root of your Drive |
| `TICKETD_MEDIA_WORKERS` | `2` | How many result cards the media lane prepares at once (image/video uploads, document imports, video messages); different tickets run in parallel, each ticket stays in order |
| `TICKETD_MEDIA_VIDEO_WORKERS` | `1` | How many of those may be uploading video (limits bandwidth, memory and Feishu rate limits); capped at the value above |

Install-time variables: `TICKETD_HOME` (default `~/.ticketd`), `TICKETD_LABEL` (default `dev.larkyard.ticketd`; the systemd unit name on Linux), the bridge's data directory and profile (variable names at the top of `scripts/install.sh`), `TICKETD_PYTHON` (Python interpreter, default `/usr/bin/python3`; `bin/ticket` and `bin/ticketd` honour it too; on Linux it is always written into the service environment, on macOS into the plist when set explicitly).

## Self-update (off by default)

A one-line install is already a managed install with self-update on (the update source is the URL you installed from); the three steps below are only for machines installed from a clone.

Without configuration nothing happens: no requests, service templates and workspace untouched. Once on, the daemon checks the update source hourly, installs only releases signed by the publisher, installs when idle (no worker, no outside-sandbox script, no media upload), and if the new version fails its self-check within 10 minutes switches back to the previous one and DMs you. Spec: `docs/spec.md` §11 (Chinese).

Enable it in your own terminal (workers can't: the commands refuse inside a worker, and the sandbox keeps `~/.ticketd` read-only for them):

```bash
# 1. Trust the publisher's two public keys. Get the fingerprints out of band (in person, by phone, another chat); mismatches are refused
bin/ticket update trust --main main.pub --fingerprint SHA256:... --backup backup.pub --backup-fingerprint SHA256:...
# 2. Become a managed install: versions live in ~/.ticketd/app/versions/<version>/, the service runs ~/.ticketd/app/current
#    through a launcher outside the version directories, and the ticket path in the bridge workspace CLAUDE.md follows (backed up first)
bin/ticket update adopt
# 3. Set the update source in ~/.ticketd/config.env
TICKETD_UPDATE_URL=https://updates.example.com/larkyard
```

Day to day: `ticket update status | check | hold [--days N] | resume | rollback`. Undo: `ticket update adopt --undo` (back to running the clone in place), then remove `TICKETD_UPDATE_URL`. If the daemon won't start at all: `ln -sfn versions/<old version> ~/.ticketd/app/current` and restart the service. Publishing (`scripts/release.py`, key rotation, rollback and pause manifests) is described in the Chinese README.

## Console (off by default)

An optional way for a team admin to see device status. **It turns on only after you run `ticket enroll` yourself in a terminal**: the repo contains no console URL and no setting or environment variable can set one; machines that never enrolled send nothing to a console. Spec: `docs/spec.md` §12 (Chinese).

New machines: on macOS use the console's one-line install (`curl … | sh -s -- --console <url> --enroll <code>`); on Windows use the one-liner under "Windows" prefixed with `$env:LARKYARD_ENROLL='<url> <code> --release-key SHA256:… --backup-key SHA256:…';` (install, enroll and self-update in one go), or install first and run the console's `ticket enroll …` line in the same PowerShell window. Machines that are already installed:

```bash
# From the admin: console URL and enrollment code; the two release-key fingerprints match install.sh in this repo (check out of band)
ticket enroll https://console.example.com LY-XXXX-XXXX-XXXX \
    --release-key SHA256:<main key fingerprint> --backup-key SHA256:<backup key fingerprint> [--hostname <reported name>]
```

The command prints what will be collected and asks for `yes`, checks the console's release keys against your fingerprints, then the console DMs a 6-digit code to the person the enrollment code belongs to. `https://` only, certificates checked against the system CA, no way to skip verification; it refuses to run inside a worker, a pipe or a script.

Once enrolled the daemon reports device status every 5 minutes (Larkyard version, OS, `ticket doctor` verdicts, running / queued ticket counts, self-update state; no ticket titles, words, artifacts, files, logs or cost). Without `TICKETD_UPDATE_URL`, updates come from the console.

- `ticket console show`: print the next report without sending it; `ticket console status`: enrollment, last successful report, recent errors, installed skills
- `ticket enroll --leave`: tell the console and delete the device token and console config (`~/.ticketd/console/`); trusted release keys stay
- Revoked by an admin: reporting stops and `ticket doctor` says so; dispatching is unaffected
- The console can deliver skills to workers per person (e.g. internal team tools): installed in `~/.ticketd/skills/`, loaded only by Larkyard's Claude workers, read-only for them, never loaded by your own Claude Code sessions; removed when the grant is turned off, the device is revoked or you leave
- Every delivered skill must carry the publisher's signature (verified with the same main key trusted at enrollment); one failure rejects the whole batch, so the console can distribute skills but not change them. Older consoles send no skills and nothing changes
- Workers can neither read nor write `~/.ticketd/console/`. Codex's sandbox can't block reads yet, so on an enrolled machine tickets routed to Codex won't start and suggest Claude Code or leaving the console instead

## Development

```bash
/usr/bin/python3 -m unittest discover -s tests       # all unit tests, with fake claude / codex / lark-cli; never touches Feishu
/usr/bin/python3 scripts/validate_cards.py --dump    # print every card variant; without --dump it validates them via Feishu cardkit (sends nothing)
/usr/bin/python3 scripts/selftest.py                # end-to-end self-check with real claude (haiku) and the real sandbox, never touches Feishu; run it after upgrading Claude Code
bin/ticket doctor [--dm]                            # config check: environment vs what the daemon sees, bridge conventions vs the template; --dm makes the daemon send a real test DM
```

- Six orphan-sweep tests inspect real processes (`ps` on macOS, `/proc` on Linux); they fail inside sandboxes that forbid it (e.g. when run by a Larkyard worker).
- The orphan sweep has one residual risk (always the case on macOS, the same on Linux): a background program you start yourself inside a ticket directory and detach from the terminal (an editor launched with `code .` there, a tmux server) is cleaned up as a leftover when that ticket's worker finishes.
- Platform-specific code lives only in `ticketd/host.py`, `ticketd/procs.py`, `ticketd/perms.py`, `ticketd/bridge.py` (bridge service and restart window) and `scripts/install.sh`; the unit tests mock the platform, so both branches are tested on either OS. GitHub Actions (`.github/workflows/tests.yml`) runs all unit tests on ubuntu-latest and macos-latest, and installs, reinstalls and uninstalls the systemd user service for real on Ubuntu.
- Read the matching section of `docs/spec.md` before changing behavior, and record the change there. Run `validate_cards.py` after touching card layouts (`--with-images` uploads two tiny images first so cards with images are validated too).
- Keep personal data out of the repo: open_ids, chat_ids, message_ids, local paths, secrets, ticket history, databases. Personal things go in `config.env` and `CLAUDE.local.md`.
- Leak check: `/usr/bin/python3 scripts/check_private.py --install-hooks` installs pre-commit / pre-push hooks in your clone that stop secrets, real Feishu ids, home-directory paths and non-noreply emails before they are committed or pushed (it prints locations only, never the matched text). Strings only you know (user name, company) go in `~/.ticketd/private-patterns`, one regex per line.

## Known limitations

- macOS, Linux (including WSL2) and native Windows. A single owner.
- Native Windows self-update has unit tests and a CI drill (windows-latest registers the scheduled task, switches the junction and rolls a bad version back for real); still to confirm on a real company PC: antivirus / endpoint management doesn't block it, and the worker sandbox can read freshly unpacked version directories (`docs/spec.md` §3.2).
- On Linux / WSL2 the only verification so far is the unit tests (mocking the platform) and CI (all unit tests plus a real systemd user-service install on ubuntu-latest); there has been no end-to-end run like on macOS (the sandbox findings in `docs/spec.md` §6 come from macOS). Not yet measured in particular: the read/write boundary of workers under Claude Code's and Codex's bubblewrap sandboxes, whether `.git` in granted repos is read-only under Codex (what `TICKETD_CODEX_GIT_WRITABLE` does on Linux), and read-only lark-cli calls inside the worker sandbox.
- On Linux, commands in Claude Code's sandbox run in their own network namespace and can't reach services on the host's `localhost`; in WSL2 workers can't launch Windows programs (`cmd.exe`, exes under `/mnt/c/...`) by default either.
- WSL2 may shut the whole distribution down some time after the last WSL terminal closes, taking ticketd and the bridge with it. To keep them running, keep a WSL terminal open or have Windows Task Scheduler start a long-running `wsl.exe` process at logon. This depends on the WSL version and has not been verified here.
- The bundled bridge is built from the `bridge/` source in this repository and only changes with a Larkyard release; upstream is no longer followed, fixes from it are picked by hand when needed.
- Larkyard's own auto-update restarts only ticketd, never the bridge mid-reply; a new bundled bridge goes live when the bridge is idle (the daemon reads the bridge's own log every 5 minutes: no bridge session running and no message for 15 minutes, `TICKETD_BRIDGE_IDLE_MINUTES`), with the daily 04:07 restart window as a backstop (no restart if unchanged), or with `ticket bridge restart`. A bridge that doesn't reconnect within 90 seconds is switched back and you get a DM.
- QR app creation in the wizard (the bridge's `profile create`) and looking up the app owner as the bot have not been run end to end on a fresh tenant (unit tests and a throwaway-HOME run with stand-ins cover the flow); if the owner can't be looked up, the 6-digit code is used.
- Relies on the `<bridge_context>` fields the bridge injects at the top of every message (`chatId`, `messageIds`, `senderId`); if the bridge changes them, the dispatch command in the workspace conventions must follow.
- The bridge session (the one that triages and dispatches) has only been written for and tested on Claude Code: the workspace conventions are a `CLAUDE.md`. A Codex bridge session (profile `agentKind: "codex"`) is untested; what can be routed to Codex is the worker.
- The bridge session is managed by the bridge and resumed indefinitely (`--resume`), so its context keeps growing: one bridge session measured about USD 35 over a little more than a day, with every later message paying for the whole history and triage drifting toward old topics. ticketd has no control over that session; send `/new` in Feishu now and then (for example after a batch of work) to start fresh. Tickets are unaffected: ids and state live in ticketd, and quoting old messages still routes follow-ups.
- On macOS, out-of-sandbox scripts survive a daemon restart (deploys don't cut them off); on Linux, systemd kills the whole cgroup when the service stops, so after a restart the run is reported to the worker with an unknown outcome.
- Out-of-sandbox runs (`ticket report --run` + `ticket approve`) execute a script you approved, as you, outside the sandbox; the only gate is you reading the script and replying to run it. The card shows the full script, but other files in the ticket directory that the script calls are not part of what you approve. Scripts run in ticketd's environment (the service's short PATH, no login-shell proxy settings).
- Proxy variables in `TICKETD_WORKER_ENV` (`HTTPS_PROXY` and so on) do not reach commands inside the worker sandbox: Claude Code's sandbox replaces them with its own local proxy (measured). They only affect the claude process itself and out-of-sandbox scripts; whether Claude Code's local proxy goes out through an upstream proxy has not been measured.
- `ticket grant --local-net` opens every local port at once (Claude Code's sandbox cannot narrow it to one port), and a service opened with `--socket` (such as docker.sock) can effectively act outside the sandbox; grant them per ticket as needed. Both only apply to Claude tickets. Connecting to local ports, binding locally and unix sockets were measured on macOS; Linux has not been measured. Headless browsers (Chrome rendering, screenshots) still fail under the sandbox even with these grants (measured: another sandbox restriction stops them), so use an out-of-sandbox run.
- Worker sandboxing relies on Claude Code's `--permission-mode dontAsk` and sandbox settings; re-check the findings in `docs/spec.md` §6 after upgrading Claude Code.
- Feishu cards have no video component, so videos don't play inline: the card has a cover and a button that opens Drive's player. Videos up to 100MB go to Drive (lark-cli switches to multipart upload above 20MB); if the Drive upload fails, videos up to 30MB go out as a separate video message after the card, and beyond that only the local path is given.
- Media uploads and document imports run in the daemon's media lane (by default up to 2 tasks at once, at most 1 of them uploading video), so they don't hold up dispatch or status cards, and while one large video uploads, other tickets' images and documents are still prepared. Messages queued behind a large video in the same ticket still wait for it (ordering is kept). With more than one large video at a time, later videos queue (see `TICKETD_MEDIA_VIDEO_WORKERS`). Stopping the service waits at most 5 seconds and does not wait for an upload in progress; if the daemon is stopped or killed mid-way through a video upload, it uploads again after restart and Drive ends up with a duplicate copy. A media task that hangs for more than 15 minutes is reported and gives up its slot, but the thread cannot be killed, so that ticket waits until it finishes or the service restarts.
- The Codex executor relies on the `codex exec --json` event format and config keys (measured on 0.134.0; real output is kept in `tests/fixtures/`). After upgrading Codex, run `tests/test_codex.py` first and re-check the sandbox per spec §6.

## License

[MIT](./LICENSE). Bundled third-party components and their licenses are listed in [NOTICE.md](./NOTICE.md).
