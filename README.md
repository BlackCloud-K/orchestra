<p align="center">
  <img src="brand/png/lockup-horizontal.png" alt="Orchestra" width="320">
</p>

<p align="center">
  <b>English</b> | <a href="README.zh-CN.md">简体中文</a>
</p>

<p align="center">
  <img alt="License: Apache-2.0" src="https://img.shields.io/badge/license-Apache--2.0-blue">
  <img alt="Python 3.12" src="https://img.shields.io/badge/python-3.12-blue">
  <img alt="Platform: Windows" src="https://img.shields.io/badge/platform-Windows-lightgrey">
  <img alt="Status: beta" src="https://img.shields.io/badge/status-beta-orange">
</p>

Orchestra lets Claude Code, Codex and Antigravity (`agy`) call each other from inside their own
native sessions, the way they already call their own subagents.

You are working in one of them and want a second opinion, a different specialty, or simply more
quota. You tell it to ask another one. The other vendor does the work with its own tools and its
own harness, and the answer comes back to the session you started from.

Everyday use needs no project, no Git repository and no Console. The Console is an optional
browser chat where you can talk to several models at once.

> **Note:** the interface (CLI messages, errors and the Console) is in Chinese for now. An English
> interface is planned. The models themselves answer in whatever language you write to them.

![A group chat in the Orchestra Console](docs/images/console-chat.png)

## What you get

- **Cross-vendor delegation.** Any of the three CLIs can ask any other. The one that receives the
  request works with its own native tools. Orchestra does not wrap them or replace their planning.
- **Long jobs without blocking.** A request can return an id right away. Pick up the result
  later, or cancel it. Files the other side already wrote are kept.
- **Continue a conversation.** A follow-up can resume the same native session of the other
  vendor, so it keeps its context.
- **Model and quota awareness.** See which models you can ask, set a default per vendor, and see
  each vendor's quota windows. When a quota runs out, the reset time is shown when the vendor
  reports one.
- **Console group chat (optional).** Add members from the three vendors to a conversation. Choose
  who answers and in what order. Quote earlier messages, stop a running turn, and add a message
  while a member is still working. Members can delegate to each other, and the delegations show up
  next to the chat.
- **A local, single-user service.** One background service on your machine does the work. It
  listens on loopback only.

![A member delegating to another vendor, shown beside the chat](docs/images/console-delegation.png)

![Models and quota in the Console](docs/images/console-models.png)

## Requirements

- Windows 11. This is the platform Orchestra is built and tested on. Other platforms are not
  supported yet.
- Python 3.12 (3.13 is not supported yet).
- [uv](https://docs.astral.sh/uv/).
- At least one of these official CLIs, installed and logged in: Claude Code, Codex, `agy`.
  Orchestra only talks to CLIs that you have already signed in to. To delegate across vendors you
  need at least two.

## Install

From a release (recommended): download the wheel from the
[Releases page](https://github.com/BlackCloud-K/orchestra/releases), then install it as a tool.

```powershell
uv tool install .\orchestra_agents-0.1.0b1-py3-none-any.whl
orchestra --version
```

The package is named `orchestra-agents`. The command it installs is `orchestra`.

From source: the Console frontend is built separately and needs Node.js and npm.

```powershell
git clone https://github.com/BlackCloud-K/orchestra
cd orchestra
uv sync
./scripts/build-console.ps1
uv run orchestra --version
```

## Quick start

**1. Install the personal entry into your CLIs.** `orchestra setup` registers an `orchestra` MCP
server at user level in Claude Code, Codex and `agy`. Without `--apply` it only shows what it
would do.

```powershell
orchestra setup            # preview only, nothing is written
orchestra setup --apply    # do it
```

Useful options: `--vendor claude|codex|agy` (repeatable) to limit it to some vendors,
`--autostart` to start the service at login, `--skill` to also install a short skill, and
`--notify-hooks` to install result-notification hooks for Codex and `agy`.

**2. Start the personal service.** Orchestra does not start it for you when a CLI asks. Start it
once, or use `--autostart` in step 1 so it starts at login.

```powershell
orchestra service start
orchestra service status
```

**3. Ask for help from inside any CLI.** Start a new session in Claude Code, Codex or `agy` and
say something like this.

> Ask Codex to review the change I just made and tell me what it finds.

> Have Claude Code write the migration script while you keep working on the API. Check back when
> it is done.

> Ask all three of them which approach to the cache they would pick, then summarize the answers.

You can do the same by hand from a terminal:

```powershell
orchestra models                              # which models you can ask
orchestra ask --to codex "Review src/app.py"  # ask and wait for the answer
orchestra ask --to codex --wait 0 "..."       # return a request id at once
orchestra ask get Q-...                       # fetch or wait for a result
orchestra ask cancel Q-...                    # stop a request
orchestra quota --refresh                     # quota windows of each vendor
```

**4. Open the Console (optional).**

```powershell
orchestra chat
```

This starts the service if needed and opens the Console in your browser. You are signed in
automatically.

If something looks wrong, `orchestra doctor --personal` checks the personal entry and the service.

## Privacy and safety

- The service listens on `127.0.0.1` only, for one user. Requests must carry a local access
  token, and the Console uses a login cookie that is limited to this origin.
- Orchestra calls only the official CLIs that you have already signed in to. It does not read
  or copy your credentials, does not proxy them, and does not rotate accounts.
- Any program that runs under your Windows account and has shell access can use the same CLIs and
  the same local service. It can therefore read your personal Orchestra records. This is a
  single-user, local trust model. It is not a sandbox against other programs of the same user.
- A vendor that receives a request works with the permissions Orchestra grants it for that
  session: normal file work in the working directory, development commands and network access.
  High-impact actions such as pushing, publishing or changing global configuration are not
  pre-authorized. Each vendor's own sandbox and your existing deny rules still apply. The exact
  trade-offs are in [docs/design.md](docs/design.md), section 0.2 (Chinese).
- `orchestra setup` shows a preview before it changes anything, copies each file it will edit to a
  backup folder first, and writes through each vendor's own `mcp add` command. It does not edit
  your project files.
- To name a new Console conversation, Orchestra sends the first 200 characters of its first
  message to Gemini (through agy) or, if that fails, to Claude. This happens whichever models
  are in the conversation, as long as that CLI is installed and signed in. The call runs with
  no tools. Codex is never used for titles.
- Data lives under `%LOCALAPPDATA%\Orchestra`. The personal service keeps its token, event log
  and Console records in the `personal` folder there. Message bodies and attachments are stored
  as files in that folder, not in the event log.

## Upgrade and uninstall

Upgrade by installing the newer wheel over the old one.

```powershell
orchestra service stop
uv tool install --force .\orchestra_agents-<new-version>-py3-none-any.whl
orchestra service start
```

Uninstall:

```powershell
orchestra service stop
orchestra setup --uninstall           # preview what would be removed
orchestra setup --uninstall --apply   # remove what setup wrote, including login autostart
uv tool uninstall orchestra-agents
```

Uninstalling leaves your data in place. To delete it as well, remove `%LOCALAPPDATA%\Orchestra`.

## Status and known limits

Orchestra is in beta (`0.1.0b1`). Some things are not fully verified yet.

- Windows 11 only for now.
- The interface is in Chinese for now; English is planned.
- Behavior depends on the official CLIs. A new CLI version can change how a vendor reports
  results, quota or permissions.
- Not every combination of vendor, CLI version and entry point has been tested on real
  installations. Expect rough edges and report them.
- Permission behavior differs by vendor. For example, `agy` can only deny listed paths, and
  Codex keeps `.git` read-only in its sandbox, so the requester does the Git commit.
- The Console is a browser page served by your local service. There is no terminal group chat.
- The repository also contains an older project and mission workflow (work orders, approvals,
  unattended plans). It is off by default and kept for maintenance only. Day-to-day use does not
  need it.

## Documentation

The design documents are in Chinese.

| Document | Content |
|---|---|
| [docs/design.md](docs/design.md) | Design decisions and why |
| [docs/requirements.md](docs/requirements.md) | Requirements and acceptance criteria |
| [docs/architecture.md](docs/architecture.md) | Technical design |
| [docs/console-design.md](docs/console-design.md) | Console design |
| [CHANGELOG.md](CHANGELOG.md) | Release notes |

## Contributing

Issues and pull requests are welcome. Set up a development environment like this.

```powershell
uv sync
./scripts/check.ps1          # format, lint, type check and tests
```

For the Console frontend:

```powershell
cd frontend/console
npm ci
npm test
```

`./scripts/build-console.ps1` builds the frontend into the Python package.

## License

[Apache-2.0](LICENSE)
