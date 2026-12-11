# minime

**Your personal knowledge layer.** minime runs on your Mac and makes your own documents, notes and working methods available to AI agents such as Claude, through MCP.

- It **indexes** folders you choose (Word, PDF, PowerPoint, Excel, Outlook mails, …) and keeps the index up to date. It keeps **no copy** of your documents: the index points at the originals, and minime reads them again when an agent opens one.
- It **searches** them by keyword and by meaning, across Dutch, English, French and German.
- It keeps **notes** that agents write and maintain for you, **skills** (reusable instructions for agents) and **agents** (subagents Claude Code can delegate to).
- Every change an agent makes is **versioned** and can be undone.

## What stays private

- **Everything runs on your machine.** Conversion, the search index and the search models are all local. After a one-time model download, search works offline.
- **Your files are read-only.** minime never changes, moves or deletes anything in the folders you index. It only writes inside its own data folder (`~/minime`).
- **No copies of your documents.** The index holds where each file is, its words and positions (for keyword search) and vectors (for search by meaning), but not its text. Text is converted in memory when it is needed: for a search snippet or when an agent opens the document. Delete a file and, after the next rescan or `minime check`, nothing of it is left in minime.
- **Nothing goes to an external service unless you switch it on.** Services such as audio transcription are off by default. When one is on, it shows in `minime status` and every call is logged.
- **Only programs on your Mac can reach it.** The server listens on `127.0.0.1`, never on the network. The search engine has no port at all: only minime talks to it.
- **Only you can read the data folder.** minime keeps `~/minime` readable by your user only.

PDF snippets use page locations and hashes in the index to read just the matching page
with PDFium. The index stores no snippet text. After updating, the next rescan converts
existing PDFs once to add these locations; until then, and when a location cannot be
verified, minime uses the regular converter.

What your AI client (e.g. Claude) does with what it reads through minime is up to that client.

---

## Install

Tested on macOS (Apple Silicon) with Python 3.11, qmd 2.9 and Node.js 26. Plan on about 3 GB of disk space for the search models.

### 1. Prerequisites

You need these tools. Check each one with the command after the arrow:

| Tool | Check | Install |
|---|---|---|
| git and a C compiler | `git --version` | `xcode-select --install` |
| uv (Python tool manager) | `uv --version` | `brew install uv`, or see [docs.astral.sh/uv](https://docs.astral.sh/uv/) |
| Node.js and npm | `npm --version` | `brew install node` |
| qmd (the search engine) | `qmd --version` | `npm install -g @tobilu/qmd@2.9` |

`uv` downloads Python 3.11 by itself if your Mac doesn't have it. Installing minime compiles llama.cpp (for search by meaning), which takes one or two minutes and needs the Xcode command-line tools.

### 2. Install minime

```sh
git clone https://github.com/J-Baert/minime.git
uv tool install ./minime
minime --version
```

If the shell says `command not found: minime`, run `uv tool update-shell` and open a new terminal.

### 3. Create your data folder

```sh
minime init
```

This creates `~/minime`. It holds your notes and skills (in a git repository), the search index and `config.yaml`. Use `--root <folder>` to put it somewhere else.

**Don't put it in a cloud-synced folder** (iCloud Drive "Desktop & Documents", OneDrive, Dropbox), or your notes and index would leave your Mac. `init` warns you when that's the case.

### 4. Download the search models (once)

```sh
minime setup-models
```

This downloads about 2 GB from Hugging Face. It is the only download minime ever makes, and it sends none of your content.

On a company network that inspects HTTPS traffic, the download can hang. minime notices this after 90 seconds and offers to let qmd trust the certificates your Mac already trusts (the System keychain). Certificate checking stays on. To say yes in advance:

```sh
minime setup-models --trust-system-certificates
```

### 5. Start minime

```sh
minime serve
```

Leave it running. It answers Claude, keeps the index fresh when files change, and rescans everything at startup and every night at 03:00. Stop it with Ctrl-C.

To **start it automatically at login**, see [Run at login](#run-at-login) below.

### 6. Connect Claude

**Claude Code**: run this once (`--scope user` makes it available in every project):

```sh
claude mcp add --scope user --transport http minime http://127.0.0.1:8765/mcp/claude
```

**Claude Desktop**: find the full path of minime with `which minime`. Then add this to `~/Library/Application Support/Claude/claude_desktop_config.json`, merging it with what is already there, and restart Claude Desktop:

```json
{
  "mcpServers": {
    "minime": {
      "command": "/Users/YOU/.local/bin/minime",
      "args": ["mcp", "--profile", "claude"]
    }
  }
}
```

Claude Desktop starts `minime mcp`, which passes everything on to the running `minime serve`. So `serve` must be running. More options are in [docs/clients.md](docs/clients.md).

### 7. Check

```sh
minime doctor
```

Every line should say `ok`. Anything else comes with the command that fixes it. (`claude code agents` only says `ok` after the optional link in [Agents](#agents-subagents).)

---

## Use it

Talk to Claude as usual. minime tells Claude which tools it has. For example:

- *"Index my folder ~/Documents/Projects in minime."* The folder is added as a source and indexed in the background.
- *"What did we agree with ACME about the migration?"* Claude searches minime and reads the matching documents and notes.
- *"Make a note of what we just decided."* Claude adds a note. Every change has an id and can be undone.
- *"Undo that."* or *"Show me what changed in my notes this week."*

### Routines

minime comes with three **routines**: step-by-step skills for keeping your knowledge in shape. `minime init` installs them in `~/minime/store/skills/`, where you can read and edit them.

| Routine | Ask Claude | What happens |
|---|---|---|
| `process-inbox` | *"Process my inbox."* | Each new document in your inbox folder becomes a note (or updates an existing one), linked to the document. Your files stay where they are. |
| `meeting-notes-to-note` | *"Write up this meeting."* | Minutes or rough notes become a note with decisions, action items and open questions. |
| `tidy-notes` | *"Tidy up my notes."* | Finds notes whose source document changed or disappeared, and likely duplicates. It proposes fixes and only applies the ones you approve. |

The inbox is a source named `inbox`. Create it with *"use ~/Inbox as my minime inbox"*, or `minime source add ~/Inbox --name inbox`.

At the end of a routine, Claude lists the change ids. *"Undo that run"* reverts all of them in one step.

### Skills and profiles

Skills are folders with a `SKILL.md` in `~/minime/store/skills/`. Write them yourself or ask Claude to create one. `profiles` in `config.yaml` decides which skills each client sees. Every client connects to its own address, `/mcp/<profile>`:

```yaml
profiles:
  claude: [all]                  # every skill
  copilot: [writing, meeting]    # skills with these names or tags
```

### Agents (subagents)

minime keeps subagent definitions in `~/minime/store/agents/`, one `<name>.md` file each, in Claude Code's own format. It comes with one: `minime-researcher`, which looks things up in minime and returns a short answer with its sources, so the searching stays out of your main conversation.

**Make them Claude Code subagents** by linking the folder once (minime never writes in `~/.claude` itself):

```sh
mkdir -p ~/.claude/agents
ln -s ~/minime/store/agents ~/.claude/agents/minime
```

Start a new Claude Code session. Then *"ask minime-researcher what we agreed with ACME"*, or let Claude delegate by itself. `/agents` lists them.

Ask Claude to *"create a minime agent that reviews contracts"* to add one; it is versioned and can be undone like a note. Other clients see them through `list_agents` and `get_agent`, filtered by `profiles` like skills. Through the link, Claude Code sees all of them.

`minime-researcher` uses the tools `mcp__minime__…`, so register the MCP server under the name `minime`.

### Undo

Every write by an agent (to notes, skills, agents or sources) is one git commit in `~/minime/store`, with a change id. Undoing a source removal adds the folder back and indexes it again.

```sh
minime history            # recent changes: id, who (agent/user), when, why
minime revert c-3f9a1b2c4d5e
```

Edits you make yourself to notes or skills, in Finder or an editor, are recorded too, as your own changes.

---

## Reference

### Commands

| Command | What it does |
|---|---|
| `minime init [--root DIR]` | Create the data folder, and install missing routines and agents. Safe to run again. |
| `minime setup-models` | Download the search models (once). |
| `minime serve` | Run minime: MCP server, file watcher, nightly rescan. |
| `minime mcp --profile NAME` | stdio bridge to `serve`, for Claude Desktop. |
| `minime doctor` | Check the installation and say what to fix. |
| `minime status` | Sources, index, models, jobs, external services (JSON). |
| `minime source add DIR [--name N]` / `list` / `remove N` | Manage the folders minime indexes (read-only). |
| `minime ingest [--source N] [--force]` | Index the sources now. `serve` does this by itself. |
| `minime check [--source N] [--prune-offline]` | Remove index entries whose original was deleted, moved or can't be read. A source whose whole folder is missing is only reported; see below. |
| `minime search "query" --collection documents\|notes\|skills [--mode keyword\|semantic\|hybrid]` | Search one collection from the terminal. Source document URIs retain `qmd://mirror/` for compatibility. |
| `minime history` / `minime revert ID` | List and undo changes to notes and skills. |

Every command takes `--root DIR` if your data folder isn't `~/minime`, and `-v` for detailed logging.

### config.yaml

`~/minime/config.yaml` is read again on every use, so edits to sources and profiles apply without a restart. Changes under `server`, `sync` and `search` need a restart of `serve`.

```yaml
sources:                          # folders minime indexes (read-only)
- name: projects
  path: /Users/you/Documents/Projects
  include: []                     # glob patterns; empty = everything supported
  exclude: ['*.tmp', 'Archive/**']
external_services:                # all OFF by default; each sends file content off your Mac
  audio_transcription: false      # audio and video, via Google speech recognition
  llm_image_description: false    # not supported yet: switching it on stops ingest
  azure_document_intelligence: false  # not supported yet: switching it on stops ingest
  youtube_transcription: false    # no effect on local files
profiles:
  claude: [all]
server:
  port: 8765                      # minime's MCP port on 127.0.0.1
sync:
  watch: true                     # react to file changes within seconds
  nightly_at: "03:00"             # full rescan, local time
  debounce_s: 2.0
search:
  embed_model: hf:ggml-org/embeddinggemma-300M-GGUF/embeddinggemma-300M-Q8_0.gguf
```

Supported files: `.pdf .docx .pptx .xlsx .xls .msg .eml .epub .ipynb .txt .md .json .csv .html` and images (by name only; no text is read from them). Audio and video are only converted when `audio_transcription` is on.

### The data folder

```
~/minime/
├── config.yaml
├── store/         git repository
│   ├── notes/     knowledge notes (markdown)
│   ├── skills/    skills and routines (SKILL.md folders)
│   ├── agents/    subagent definitions (<name>.md, Claude Code format)
│   └── sources/   a log of source changes made through minime (for undo)
└── state/         search indexes (docindex.sqlite: documents; notesindex.sqlite: notes; skillsindex.sqlite: skills; .qmd/: qmd compatibility), logs, external-calls.log
```

You can read and edit notes and skills directly. minime records your edits as your own changes.

### Broken links and offline folders

Because minime keeps no copies, an indexed file whose original is gone can't be shown any more. `minime check` (also run at startup and every night, and available to agents as `check_documents`) looks at every indexed file without opening it:

- **deleted, moved or unreadable** → its entry is removed;
- **changed** → kept, and picked up by the next rescan;
- **cloud-only** (OneDrive or iCloud "free up space") → kept; search finds it without a snippet, and opening it makes OneDrive download it;
- **the whole source folder is missing** (unplugged drive, OneDrive signed out) → nothing is removed. `minime status` shows a warning, and `minime check` exits with 1. Check the folder first; if it is gone for good, run `minime check --source NAME --prune-offline`.

---

## Run at login

minime never writes outside its data folder, so it doesn't install a login item itself. To start `minime serve` at login, create `~/Library/LaunchAgents/local.minime.plist` yourself. Replace `YOU` with your user name, and check both paths with `which minime` and `which qmd`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>local.minime</string>
  <key>ProgramArguments</key>
  <array>
    <string>/Users/YOU/.local/bin/minime</string>
    <string>serve</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardErrorPath</key><string>/Users/YOU/minime/state/logs/launchd.log</string>
</dict>
</plist>
```

The `PATH` line lets minime find `qmd`, `node` and `git`, which macOS doesn't do for login items.

```sh
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/local.minime.plist   # start now and at login
launchctl bootout gui/$(id -u)/local.minime                                   # stop
```

---

## Troubleshooting

Start with `minime doctor`. Then:

| Problem | What to do |
|---|---|
| `minime setup-models` hangs or reports a certificate problem | Your network inspects HTTPS. Answer *yes* to the certificate question, or use `--trust-system-certificates`. |
| Claude doesn't see the minime tools | Is `minime serve` running? (`minime doctor`.) For Claude Desktop, use the full path from `which minime` and restart Desktop. |
| `Port 8765 on 127.0.0.1 is already in use` | Another program, or a second `minime serve`, uses the port. Stop it, or change `server.port` (and the URL in Claude). |
| A search result says `[original missing]`, or opening a document fails | The file was deleted or moved. Run `minime check` to clean up, or `minime ingest` to pick up its new location. |
| A new file isn't found | Give the watcher a few seconds, then check `minime status`: is a job running, did conversion fail? `minime ingest` forces a rescan. |
| Search only finds exact words | The models are missing: run `minime setup-models`. |
| Something else | Look in `~/minime/state/logs/minime.log` (minime) and `~/minime/state/qmd-daemon.log` (search engine). Run the command again with `-v`. |

## Update

```sh
cd minime && git pull
uv tool install --force .
minime init          # installs new routines and agents; keeps your config, notes and edits
```

Then restart `minime serve`.

Updating from a version with a `mirror/` folder: the first `serve` or `ingest` deletes `mirror/` and the old copies inside the search index, and indexes your sources again (a folder of 136 Office files and PDFs took about a minute on an M-series Mac).

## Uninstall

```sh
launchctl bootout gui/$(id -u)/local.minime   # if you set up "Run at login"
rm ~/Library/LaunchAgents/local.minime.plist   # idem
rm ~/.claude/agents/minime                     # if you linked the agents
claude mcp remove --scope user minime          # and remove "minime" from Claude Desktop's config
uv tool uninstall minime
rm -rf ~/minime                                # your notes and skills too: back them up first
rm -rf ~/.cache/qmd/models                     # the search models
npm uninstall -g @tobilu/qmd
```

## Development

```sh
uv sync
uv run pytest -m "not slow"   # fast tests; `uv run pytest` runs everything (needs qmd)
uv run ruff format . && uv run ruff check . && uv run mypy src
```

Design, decisions and status are in [docs/PLAN.md](docs/PLAN.md). Conventions for working on the code with Claude Code are in [CLAUDE.md](CLAUDE.md).
