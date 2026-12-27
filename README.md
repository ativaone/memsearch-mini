# memsearch-mini

**Persistent memory for Claude Code and Codex.**

Your agent forgets everything when a session ends. memsearch-mini writes down what happened in each
turn, in plain markdown inside your project, and lets the agent search those notes later.

You ask *"what did we decide about the retry budget?"* and the agent answers from last month's session,
because this was saved at the time:

```markdown
### 14:32
- User asked how the retry budget interacts with the circuit breaker
- Claude Code read src/http/retry.py and found the budget is per-host, not per-request
```

## Contents

**Using it**
· [What it does](#what-it-does)
· [Install on Claude Code](#install-on-claude-code)
· [Install on Codex](#install-on-codex)
· [Everyday use](#everyday-use)
· [Upgrade](#upgrade)
· [Uninstall](#uninstall)

**Adjusting it**
· [Configuration](#configuration)
· [Summaries](#summaries)
· [Search and embeddings](#search-and-embeddings)
· [Environment variables](#environment-variables)
· [Commands](#commands)
· [Troubleshooting](#troubleshooting)
· [Running under a sandbox](#running-under-a-sandbox)

**Understanding it**
· [How it works](#how-it-works)
· [About this fork](#about-this-fork)
· [Migrating from upstream memsearch](#migrating-from-upstream-memsearch)
· [Development](#development)
· [License](#license)

---

## What it does

1. **It takes notes.** When a turn ends, the conversation is summarized into a few bullets and saved to
   `.memsearch-mini/memory/YYYY-MM-DD.md` in your project. These daily files are called *journals*.
2. **It gives each session a head start.** A new session begins with the most recent notes already in
   context.
3. **It remembers on demand.** When a question refers to the past, the agent runs the `memory-recall`
   skill. The skill searches the notes, opens the promising ones and, if needed, goes back to the
   original conversation. On Claude Code this happens in a separate subagent, so your main conversation
   only receives the answer.

The journals are the source of truth: you can read, edit and version them. The search index beside them
is derived from the journals and can be rebuilt at any time.

### Where your data goes

| Step | By default | If you change the settings |
|---|---|---|
| Writing a summary | The CLI you already use: `claude -p` or `codex exec` | With `[summarize] mode = "api"`, the vendor you choose |
| Indexing and searching | Nowhere: it runs on your machine (`onnx`) | With a hosted embedding provider, your notes and your searches go to that vendor |

The summarizer receives the text of the turn plus one short line per command run and file edited. It
never receives a tool's output. Anything that looks like a credential in a command line is redacted
first, on a best-effort basis.

---

## Install on Claude Code

### Before you start

| You need | Why |
|---|---|
| Linux, macOS or WSL | The hooks rely on POSIX features (`select` on a pipe, detached process groups). |
| [uv](https://docs.astral.sh/uv/) | Runs the plugin and provides Python, so no system Python is needed. It is never installed for you. |
| `git` | Finds the root of your project. |
| `claude` and/or `codex` | Besides hosting the plugin, it writes the summaries by default. |
| Disk space | About 90 MB of packages, plus several hundred MB for the local embedding model (`gpahal/bge-m3-onnx-int8`). |

*Using a sandbox (the `sandbox` block of `settings.json`, or a wrapper such as bubblewrap)? Read
[Running under a sandbox](#running-under-a-sandbox) before the first session.*

### 1. Install the plugin

Inside Claude Code:

```
/plugin marketplace add ativaone/memsearch-mini
/plugin install memsearch-mini@ativaone
```

### 2. Prepare it

Quit Claude Code and run this **from your project directory**:

```bash
"$(ls -d ~/.claude/plugins/cache/ativaone/memsearch-mini/*/ | sort -V | tail -n 1)bin/memsearch-mini" index
```

It installs the packages, downloads the embedding model (or checks your API key, for a cloud provider)
and creates an empty index. To use a provider other than the default `onnx`, write
`~/.memsearch-mini/config.toml` [first](#configuration).

<details>
<summary>Why such a long command? And what if I skip it?</summary>

**The long path.** Claude Code keeps each plugin version in its own directory, and older ones stay for a
while after an update. The `$(…)` part picks the newest, which is the copy the hooks run from (the
`installPath` shown by `claude plugin list --json`). A bare `*/` would expand to several launchers and
run the oldest one, with the others as its arguments.

**Don't use the clone under `~/.claude/plugins/marketplaces/`.** It would prepare a second environment
that the hooks never use.

**If you skip this step**, the plugin prepares itself in the background. The next session shows
`[memsearch-mini] installing runtime in the background — memory available from the next session`, and
that session is not recorded: a 90 MB download does not belong inside a hook's time limit. When the
packages are ready, the model download and the first index start by themselves.

</details>

### 3. Open Claude Code again

The first line confirms that it is working, and every turn from now on is recorded:

```
[memsearch-mini v…] embedding: onnx/gpahal/bge-m3-onnx-int8 | index: 0 chunks … | memory: <dir>
```

### 4. Suggested: keep the memory out of git

The plugin creates a `.memsearch-mini/` directory in every project you open, and it does not touch your
`.gitignore`. To ignore that directory in all your repositories at once:

```bash
mkdir -p ~/.config/git && echo '.memsearch-mini/' >> ~/.config/git/ignore
```

- If you already have a global ignore file (`git config --global core.excludesFile` prints one), add the
  line to that file instead: git reads only one of them.
- If the directory was already committed somewhere, stop tracking it with
  `git rm -r --cached .memsearch-mini`. Your notes stay on disk.

**Would you rather share the journals with your team?** Add this to the project's `.gitignore`. It
versions the notes and ignores the rest, even for someone who ran the command above:

```gitignore
!.memsearch-mini/
.memsearch-mini/*
!.memsearch-mini/memory/
```

### 5. Optional: choose which projects have memory

Installed this way, the plugin is active in **every** project on the machine. To turn it off in one of
them, run inside it:

```bash
claude plugin disable memsearch-mini@ativaone --scope local
```

Or do the opposite, and turn it on only where you want it:

```bash
claude plugin disable memsearch-mini@ativaone --scope user
claude plugin enable memsearch-mini@ativaone --scope local    # inside each chosen project
```

---

## Install on Codex

```bash
git clone https://github.com/ativaone/memsearch-mini.git
bash memsearch-mini/codex/install.sh
```

The first index needs network access to download the embedding model. After that, a read-only sandbox is
enough. Upstream's README recommended running that first session with full access
(`codex --dangerously-bypass-approvals-and-sandbox`).

**If you move or rename the clone, run the installer again**: its path is written into the Codex
configuration.

<details>
<summary>What the installer does</summary>

1. Checks that `uv` is available.
2. Prepares the runtime with `bin/memsearch-mini --sync`. Set `MEMSEARCH_MINI_SKIP_SYNC=1` to leave that
   to the first session.
3. Copies `codex/skills/memory-recall` to `~/.agents/skills/memory-recall`.
4. Adds three entries to `~/.codex/hooks.json` (SessionStart 10 s, UserPromptSubmit 5 s, Stop 30 s) and
   sets `hooks = true` under `[features]` in `~/.codex/config.toml`. If that edit would leave the file
   unparseable, it refuses and asks you to set the flag by hand.
5. Marks the scripts as executable.

Both Codex files are backed up first, as `hooks.json.bak` and `config.toml.bak`. A backup is written only
when there is none yet, so reinstalling never overwrites your original.

It is safe to run more than once. Before writing, it removes its own old entries (any `/hooks/<script>`
command ending in the ` codex` argument that all of ours carry) and upstream's
(`plugins/codex/hooks/<script>`). Other hooks are left alone.

</details>

---

## Everyday use

There is nothing to do: notes are taken in the background, and the agent searches them when a question
refers to the past. These are the things worth knowing.

**Asking about the past.** Ask naturally: *"why did we drop Redis?"*, *"have we seen this error before?"*.
To force a search, ask for the `memory-recall` skill by name.

**Reading the first line of a session.** It shows the version, the embedding model, the state of the index
and where the memory is stored. Problems appear there too, such as a missing API key or turns that could
not be summarized.

**Quitting right after an answer.** It is safe. An interrupted summary is finished the next time you open
the project. If you want to be sure, `.memsearch-mini/pending/` is empty when everything has been written;
a status line can watch it as a "still writing" sign.

**Turning it off for a moment.** Start the agent with `MEMSEARCH_MINI_DISABLE=1`.

**Sharing one memory across projects.** Point `MEMSEARCH_MINI_DIR` at a directory, and every project will
write to the same journals and use the same index.

---

## Upgrade

### Claude Code

From a terminal (or as `/plugin …` inside a session):

```bash
claude plugin marketplace update ativaone
claude plugin update memsearch-mini@ativaone
```

The next session prepares the new version in the background and later removes the old one by itself. To
have it ready beforehand, also run:

```bash
"$(ls -d ~/.claude/plugins/cache/ativaone/memsearch-mini/*/ | sort -V | tail -n 1)bin/memsearch-mini" --sync
```

<details>
<summary>I ran it from <code>~/.claude/plugins/marketplaces/ativaone/</code> by mistake</summary>

That directory is only what the marketplace tracks, not what the hooks run. Preparing it leaves an extra
environment that is never cleaned up while the clone exists. Each environment in
`~/.memsearch-mini/venvs/` has an `<id>.root` file naming the copy it was built for, so you can find and
remove the stray one:

```bash
grep -l marketplaces ~/.memsearch-mini/venvs/*.root | sed 's/\.root$//' | xargs -I{} rm -rf {} {}.root {}.log
```

</details>

### Codex

Run `git pull` in the clone. The hooks run straight from it, so nothing else is needed.

---

## Uninstall

Uninstalling leaves nothing behind except your journals, which are yours to keep or delete.

**1. Remove the plugin from the agent.**

Claude Code:

```
/plugin uninstall memsearch-mini@ativaone
/plugin marketplace remove ativaone
```

Codex:

```bash
bash /path/to/memsearch-mini/uninstall.sh
```

**2. Remove the packages, the model and your settings.**

```bash
rm -rf ~/.memsearch-mini      # or: bash /path/to/memsearch-mini/uninstall.sh --purge
```

**3. Delete the clone**, if you made one.

<details>
<summary>Everything the plugin writes, and what removes it</summary>

| Location | What | Removed by |
|---|---|---|
| The plugin's own directory | **Nothing.** It is read-only while running. | `/plugin uninstall`, or deleting the clone |
| `~/.memsearch-mini/` | Runtime environment, uv cache, downloaded Python, embedding model, `config.toml` | `uninstall.sh --purge`, or `rm -rf ~/.memsearch-mini` |
| `<project>/.memsearch-mini/memory/*.md` | Your journals, **kept** on purpose | You, by hand |
| `<project>/.memsearch-mini/index.db`, `index.lock`, `journal.lock` | Index and locks, safe to delete at any time | `rm -f <project>/.memsearch-mini/index.db* <project>/.memsearch-mini/*.lock` |
| `<project>/.memsearch-mini/pending/` | Turns still being summarized, normally empty | Itself, or `rm -rf` |
| `~/.codex/hooks.json`, `~/.agents/skills/memory-recall` | Codex integration | `uninstall.sh` |
| `~/.codex/hooks.json.bak`, `~/.codex/config.toml.bak` | Backups from before the install, **kept** on purpose | You, by hand |
| `$TMPDIR/memsearch-mini-stop.*.json` | Temporary Codex work files | Itself |

`uninstall.sh` only removes what belongs to memsearch-mini: its own entries in `~/.codex/hooks.json`, and
the `memory-recall` skill if it is really ours. It leaves `hooks = true` in `~/.codex/config.toml`,
because other tools may depend on it. It also shows how much space `~/.memsearch-mini` takes and prints
the two Claude Code commands above.

</details>

---

## Configuration

All settings live in one file, `~/.memsearch-mini/config.toml`. The first session creates it with
`provider = "onnx"`. You can edit it by hand or use the command line:

```bash
bin/memsearch-mini config list
bin/memsearch-mini config get embedding.provider
bin/memsearch-mini config set embedding.provider openai
```

> **About `bin/memsearch-mini` in the examples.** It stands for the launcher inside the plugin's directory,
> and should always be called by its full path:
>
> - **Claude Code:** `~/.claude/plugins/cache/ativaone/memsearch-mini/<version>/bin/memsearch-mini`
> - **Codex:** `<clone>/bin/memsearch-mini`

### Common changes

| I want to… | Set |
|---|---|
| Always get notes in one language | `summarize.language` to `pt-BR`, `Portuguese`, … |
| Use another Claude model for summaries | `claude.summarize_model` to `sonnet`, for example |
| Summarize through a vendor's API | see [Summaries](#summaries) |
| Search with a cloud embedding model | see [Search and embeddings](#search-and-embeddings) |
| Stop recording Claude Code turns | `claude.summarize_enabled` to `false` |
| Sync journals between two machines | `memory.filename_suffix` to `hostname`, so each one writes its own file |

### All settings and their defaults

```toml
[embedding]
provider = "onnx"     # onnx | openai | openrouter | google | voyage | jina | mistral | ollama | local
model = ""            # "" means the provider's default model
api_key = ""          # wins over the provider's environment variable when set
base_url = ""         # OpenAI-compatible endpoints only
batch_size = 0        # 0 means the provider's own default

[chunking]
max_chunk_size = 1500 # characters; larger sections are split at paragraph boundaries
overlap_lines = 2     # lines of context carried into a split chunk
min_chunk_size = 0    # > 0 merges small consecutive turns up to this size; run index --force after changing

[claude]
summarize_enabled = true    # false stops recording Claude Code turns
summarize_model = "haiku"   # passed to `claude -p --model`

[codex]
summarize_enabled = true
summarize_model = "gpt-6-luna"   # passed to `codex exec -m`

[summarize]
mode = "harness"      # harness: the agent CLI you already have; api: the vendor's API over HTTPS
provider = "openai"   # api mode only: openai | anthropic | google | openrouter
model = ""            # api mode only, and required there
api_key = ""          # wins over the provider's environment variable when set
base_url = ""         # "" means the vendor's public endpoint
language = ""         # "" follows your language; "pt-BR" fixes it

[prompts]
summarize = ""        # path to your own prompt; {{AGENT_NAME}} and {{LANGUAGE_RULE}} are replaced

[memory]
filename_suffix = ""  # "hostname" writes YYYY-MM-DD-<host>.md
```

`config set` rejects unknown keys and invalid values.

---

## Summaries

Each turn is rewritten as short third-person notes before it is saved. There are two ways to do it.

### `harness` mode (default)

Uses the CLI you already have, `claude -p` or `codex exec`, on the plan you already pay for. There is
nothing to configure.

### `api` mode

Calls a vendor directly. Example with Anthropic:

```bash
bin/memsearch-mini config set summarize.mode api
bin/memsearch-mini config set summarize.provider anthropic
bin/memsearch-mini config set summarize.model claude-haiku-5-5
bin/memsearch-mini config set summarize.api_key <key>
```

| Provider | Key variable | Endpoint |
|---|---|---|
| `openai` | `OPENAI_API_KEY` | `https://api.openai.com/v1` + `/chat/completions` |
| `anthropic` | `ANTHROPIC_API_KEY` | `https://api.anthropic.com` + `/v1/messages` |
| `google` | `GOOGLE_API_KEY` | `https://generativelanguage.googleapis.com` + `/v1beta/models/<model>:generateContent` |
| `openrouter` | `OPENROUTER_API_KEY` | `https://openrouter.ai/api/v1` + `/chat/completions` |

- **The model is required**, spelled the way that provider spells it. On OpenRouter the name carries the
  vendor, as in `anthropic/claude-haiku-5.5`.
- **The key** can come from the config file or from the variable. The file wins, so replace `api_key`
  when you change provider.
- **Avoid exporting `ANTHROPIC_API_KEY`.** Claude Code reads that variable too, and may bill your sessions
  to the key instead of your plan.
- **`summarize.base_url`** replaces the first part of the endpoint, for OpenAI-compatible gateways. For
  `openai`, `OPENAI_BASE_URL` works too.
- **The mode applies to both agents**, Claude Code and Codex.

Api mode only uses Python's standard library, so switching to it installs nothing.

### Choosing the language

By default the notes follow the language you write in. If a project mixes two, fix one with
`summarize.language`. Half of the search matches words literally, so a journal in a single language is
easier to search.

### When a summary fails

No turn is lost. It is saved as `- Memory summary unavailable: <reason>;` with a link to the original
conversation, which `memory-recall` can still open. The next session tells you: an incomplete setup shows
`WARNING: summarize.model not set — turns recorded without summaries`, and failed turns are counted with
the reason of the last one.

---

## Search and embeddings

Search combines two methods: **meaning**, through an embedding model, and **exact words**, through a
keyword index (SQLite FTS5). The provider below is responsible for the first one.

| Provider | Key variable | Default model and notes |
|---|---|---|
| `onnx` *(default)* | none | `gpahal/bge-m3-onnx-int8`, on your CPU. Downloaded once. |
| `openai` | `OPENAI_API_KEY` | `text-embedding-3-small`. `embedding.base_url` or `OPENAI_BASE_URL` reaches compatible endpoints. |
| `openrouter` | `OPENROUTER_API_KEY` | `openai/text-embedding-3-small`, through `https://openrouter.ai/api/v1` unless `embedding.base_url` is set. Model names carry the vendor. Never reads `OPENAI_API_KEY` or `OPENAI_BASE_URL`. |
| `google` | `GOOGLE_API_KEY` | `gemini-embedding-001`. Set `GOOGLE_GENAI_USE_VERTEXAI=true` to sign in through Vertex AI. |
| `voyage` | `VOYAGE_API_KEY` | `voyage-3-lite` |
| `jina` | `JINA_API_KEY` | `jina-embeddings-v4` |
| `mistral` | `MISTRAL_API_KEY` | `mistral-embed` |
| `ollama` | none | `nomic-embed-text`, on a local server. Address from `OLLAMA_HOST` (default `http://localhost:11434`). The dimension is detected. |
| `local` | none | `all-MiniLM-L6-v2` with sentence-transformers. CUDA, MPS or CPU, detected. |

`embedding.model` selects another model of the same provider. `embedding.api_key` wins over the variable.

### Switching provider or model

1. **New provider: its package is installed by itself.** The next session shows
   `installing runtime in the background`. To do it right away, run `bin/memsearch-mini --sync`; any other
   direct command also installs it first.
2. **The index is rebuilt by itself** the next time it runs, which is after the next recorded turn. To do
   it now, run `bin/memsearch-mini index`.

Until the rebuild, `search` keeps using the previous provider, with the key from that provider's
environment variable. The key and address in your config belong to the new provider and are never sent to
another one.

### When the embedding model cannot be reached

With no key, no network or a vendor outage, search still answers by exact words and says so in a warning.

---

## Environment variables

| Variable | What it does |
|---|---|
| `MEMSEARCH_MINI_DISABLE=1` | Turns every hook off. |
| `MEMSEARCH_MINI_DIR` | Memory directory to use instead of `<project>/.memsearch-mini`. Share it to have one memory for many projects. |
| `MEMSEARCH_MINI_HOME` | Moves `~/.memsearch-mini` (packages, model, settings) elsewhere. Your notes are not affected. |
| `MEMSEARCH_MINI_CONFIG` | Moves only the `config.toml` file. |
| `MEMSEARCH_MINI_MAX_FILE_MB` | Largest journal that is indexed. Default 8. |
| `MEMSEARCH_MINI_SUMMARY_MAX_CHARS` | Codex only: how much of the conversation the summarizer receives. Default 8000 characters. |
| `MEMSEARCH_MINI_NO_FTS=1` | Turns the keyword index off and searches by meaning only. |
| `MEMSEARCH_MINI_SKIP_SYNC=1` | Makes the Codex installer skip the package installation. |

The standard variables `UV_CACHE_DIR`, `UV_PYTHON_INSTALL_DIR`, `UV_PROJECT_ENVIRONMENT` and `HF_HOME` are
respected if you already export them. `UV_PROJECT_ENVIRONMENT` moves only the runtime environment, with
its log beside it as `<environment path>.log`.

---

## Commands

Call them through the launcher, as explained in [Configuration](#configuration). A bare `memsearch-mini`
could run a different version from the one the hooks use.

| Command | What it does |
|---|---|
| `search QUERY [-k N] [--json] [--project DIR]` | Searches the notes. Shows at most one result per turn. |
| `expand CHUNK_ID [--lines N] [--json] [--project DIR]` | Shows the full note a result came from. |
| `transcript PATH [--turn UUID] [--context N] [--json]` | Shows the original conversation, including tool calls. `--turn` shows one whole turn and `--context` adds N turns on each side. |
| `index [PATHS]... [--force] [--skip-if-locked]` | Updates the index, by default with this project's journals. `--force` redoes everything. `--skip-if-locked` gives up if another one is running. |
| `stats` | Shows the size of the index, its provider and model, and when it was last updated. |
| `reset --yes` | Empties this project's index. The journals are not touched. |
| `config get KEY` · `config set KEY VALUE` · `config list [--json]` | Reads and writes the settings. |
| `--sync` | Installs or updates the runtime in the foreground. |
| `--version` | Shows the version. |
| `hook …` | Internal, used by the plugin itself. Always prints one JSON object and exits with 0. |

**Reading the search results.** `score` only ranks the results of one search, so the best of five bad
matches also scores high. `similarity` measures how close a result is to the query. Its scale depends on
the embedding model: compare it between searches rather than with a fixed threshold.

**Exit codes:** `0` success, `1` error, `2` wrong usage, `3` unrecognized conversation format.

---

## Troubleshooting

### Messages on the first line of the session

| Message | What to do |
|---|---|
| `uv not found on PATH — memory disabled` | Install [uv](https://docs.astral.sh/uv/). Besides `PATH`, the hooks look in `~/.local/bin`, `~/bin`, `/usr/local/bin` and `/opt/homebrew/bin`. |
| `installing runtime in the background`, on **every** session | The installation keeps failing. Run `bin/memsearch-mini --sync` to see the error. |
| `index: not built yet — building in background`, on **every** session | Indexing keeps failing: no network for the model, a broken provider or a missing key. Run `bin/memsearch-mini index` to see the error, or read `~/.memsearch-mini/index.log`. |
| `ERROR: <VAR> not set — memory search disabled` | Provide the provider's key, or go back to the local model with `bin/memsearch-mini config set embedding.provider onnx`. |
| `ERROR: onnxruntime not installed` | The installation is incomplete. Run `bin/memsearch-mini --sync`. |
| `WARNING: N turn(s) without a summary` | The summarizer is failing, and the last reason follows. Usual causes: an expired key, a rate limit, or a model the vendor retired. |

### Other situations

| Situation | What to do |
|---|---|
| Results look old or wrong | `bin/memsearch-mini index --force` rebuilds everything. To start clean, run `bin/memsearch-mini reset --yes` (or delete `index.db`) and index again. |
| `search` says `no index at …` | The command ran outside the project where the session was started. Pass `--project <dir>`. |
| A turn is missing from the journal | Look in `<project>/.memsearch-mini/pending/`. A file there is a turn waiting to be recovered, which happens at the next session start or turn end once it is 150 s old. A `.working` suffix means it is being recovered now. |
| A journal is not indexed | It is larger than 8 MB. Split it, or raise `MEMSEARCH_MINI_MAX_FILE_MB`. The other files are indexed normally. |
| Codex summaries look cut | Raise `MEMSEARCH_MINI_SUMMARY_MAX_CHARS`. |
| `this SQLite build has no FTS5 module` | Use a Python whose `sqlite3` includes FTS5, or set `MEMSEARCH_MINI_NO_FTS=1` to search by meaning only. |
| Your home directory is short on space | Set `MEMSEARCH_MINI_HOME=/somewhere/else`. |
| Anything else | Read the installation log, `~/.memsearch-mini/venvs/<hash>.log`. Each installation adds a dated header to it. |

---

## Running under a sandbox

You can skip this section if you don't use one. Claude Code can run under two kinds at the same time, and
each needs to know about `~/.memsearch-mini`.

### Claude Code's own sandbox

This is the `sandbox` block of `settings.json`. It only restricts the Bash tool, which is what the
`memory-recall` skill uses. The hooks run outside it. Allow writes to the plugin's directory:

```json
"permissions": { "deny": ["Edit(~/.memsearch-mini/**)"] },
"sandbox": { "filesystem": { "allowWrite": ["~/.memsearch-mini/"] } }
```

- **Why writing is needed:** `uv run` refuses to start when its cache is read-only, even with
  `--frozen --no-sync`.
- **The `deny` line is optional.** It is an extra protection, since `config set` already covers what you
  would edit there.
- **Network:** none is needed with the default `onnx`, because the model is downloaded by a hook. With a
  hosted embedding provider, allow its domain, or search falls back to exact words.
- **Only if** you run `--sync` or `index` from the Bash tool before the model was downloaded, allow
  `huggingface.co` and `*.hf.co`.

### An outer wrapper (bubblewrap and similar)

- **Make `~/.memsearch-mini` writable**, and create it before the wrapper starts. Binding a directory that
  does not exist fails or is ignored.
- **Keep `~/.claude` writable**, as Claude Code itself requires. That covers the plugin and the
  summarizer's own files.

Wrappers often use `--unshare-pid` and `--die-with-parent`, which kill every background process when
Claude Code exits. The plugin is built to survive that:

| Interrupted | What happens next |
|---|---|
| The first installation | Avoid it with the [prepare step](#2-prepare-it), which runs in the foreground. With `--plugin-dir` or Codex, the command is `/path/to/memsearch-mini/bin/memsearch-mini index`. If it is interrupted in the background, sessions show `installing runtime in the background` for up to 30 minutes, until the lock left behind (`~/.memsearch-mini/venvs/<hash>.lock`) expires. Then it tries again, and the model download resumes where it stopped. |
| Indexing | The next session notices that the journals are newer than the index and updates it. |
| A summary | The next session start or turn end finishes it, in the journal of the day it happened. |

<details>
<summary>What each part writes and which network it uses</summary>

| Part | Runs | Writes to | Network |
|---|---|---|---|
| Hooks and their background processes (installation, indexing, summaries) | Outside the Bash sandbox, inside the wrapper | `~/.memsearch-mini`, `<project>/.memsearch-mini`, and `~/.claude` (the state of `claude -p`) | The summarizer (`claude -p`, or the vendor in `api` mode). The first index downloads the model from `huggingface.co`. |
| The `memory-recall` skill (`search`, `expand`, `transcript`) | Inside the Bash sandbox | `~/.memsearch-mini/uv-cache` | None with `onnx`. A hosted embedding provider is called on every search. |
| The plugin's own directory | — | Nothing, ever | — |

</details>

---

## How it works

This part is for the curious and for contributors. You don't need it to use the plugin.

```
turn ends ─▶ Stop hook ─▶ parse last turn ─▶ summarize ─▶ bullets
                                                            │
              .memsearch-mini/memory/YYYY-MM-DD.md  ◀───────┘
                            │
              index (detached) ─▶ chunk ─▶ embed ─▶ .memsearch-mini/index.db
                                                          │
  question ─▶ memory-recall skill ─▶ search (dense + FTS5, fused with RRF)
                                       └─▶ expand ─▶ transcript
```

### The three hooks

A hook is a command the agent runs at a given moment. The bash scripts in `hooks/` only check that the
plugin can run; the logic is in `src/memsearch_mini/hooks.py` and `capture.py`.

| Hook | Time limit | What it does |
|---|---|---|
| `SessionStart` | 10 s | Prints the status line. Adds a `# Recent Memory` block to the context: the two newest journals, up to 40 lines and 6000 bytes (1800 on Codex). Starts a background index if the current one is missing or older than the journals. |
| `UserPromptSubmit` | 5 s | Adds one sentence telling the model when to run `memory-recall`. Pure bash, with no Python. |
| `Stop` | 120 s in the background (Claude Code), 30 s (Codex) | Summarizes the turn, saves it to today's journal and starts a background index. |

- `Stop` prints nothing. Claude Code gives the messages of a background hook to the model, not to you, so
  failures are reported by the next `SessionStart`.
- While the packages are not installed, the hooks print `{}` and do nothing. They never install inline,
  because an installation takes minutes and a hook has seconds.
- On Codex, `Stop` has two phases. It reads the conversation at once, because Codex may delete the file,
  and leaves the summary to a background process (`hook stop-worker`).
- There is no hook for the end of a session, as nothing needs to be stopped.
- The summarizer itself runs with `MEMSEARCH_MINI_DISABLE=1`, so it does not trigger the hooks that
  started it.

### Journal format

```markdown
## Session 14:32

### 14:32
<!-- session:b1f0… turn:9f2c… transcript:/home/you/.claude/projects/…/b1f0….jsonl -->
- User asked how the retry budget interacts with the circuit breaker
- Claude Code read src/http/retry.py and found the budget is per-host, not per-request
```

- **The comment is a link to the original conversation**, which is how `memory-recall` goes back to it.
  Codex entries use `<!-- session:<id> rollout:<path> -->`, since Codex does not identify each turn.
- **The link expires.** Claude Code deletes conversations after `cleanupPeriodDays` (30 by default). From
  then on, the note is all there is.
- **The `## Session` heading** is only written with the first note of a session. The comment also tells
  the plugin that the heading already exists.
- **One note per turn and day.** When background work finishes, Claude Code ends the same turn again and a
  new summary replaces the previous one. The summarizer receives the notes it is replacing, with
  instructions to keep their facts. A failed summary never replaces a good one.

### Recovering an interrupted summary

Before summarizing, the Claude Code hook writes a small file to `.memsearch-mini/pending/` saying where
the turn is: conversation path, turn id and time, never the content. The file is deleted once the note is
saved.

A file older than 150 s belongs to a hook that died, because no hook outlives its 120 s limit. The next
`SessionStart` or `Stop` in that project starts a background `hook recover`, which finds that exact turn
in the conversation, saves it to the journal of the day it happened (unless it is already there) and
updates the index.

`SessionStart` shows `recovering N earlier turn(s) in the background`, or `N turn(s) pending, recovery at
the next turn end` when the file is still too recent. Codex does not use this directory, only its own two
phases.

### Files

The plugin writes in two places only: your project and `~/.memsearch-mini`. Its own directory is never
written to while running.

**In each project**, under `.memsearch-mini/`:

| Path | What it is |
|---|---|
| `memory/YYYY-MM-DD.md` | The journals, **the source of truth** |
| `index.db` | The index: text, embeddings and the FTS5 keyword table, in SQLite. Can be rebuilt. |
| `index.lock` | Held while indexing |
| `journal.lock` | Held for an instant while a note is written |
| `pending/` | Turns still being summarized |

**In your home**, under `~/.memsearch-mini/`:

| Path | What it is |
|---|---|
| `config.toml` | Your settings |
| `venvs/<hash>/` | The runtime environment, managed by `uv` |
| `venvs/<hash>.log` · `<hash>.lock` · `<hash>.root` | Beside each environment: installation log (restarted past 1 MB), lock, and the plugin copy it belongs to |
| `uv-cache/` | Packages downloaded by uv (`UV_CACHE_DIR`) |
| `python/` | Python downloaded by uv, if needed (`UV_PYTHON_INSTALL_DIR`) |
| `models/` | The embedding model (`HF_HOME`) |
| `index.log` | Output of the background indexing (restarted past 1 MB) |

### Runtime environments

The *runtime* is the Python environment the plugin runs in. Each copy of the plugin has its own,
identified by a hash of the copy's path. Claude Code installs every version in a new directory, so an
update creates a new environment, and a Codex clone has another one.

Old environments are removed by themselves. Claude Code deletes an old version's directory after about two
weeks, and the next `SessionStart` then deletes the environment whose `.root` file points to it.
Environments created before `.root` existed are never collected. Running `rm -rf ~/.memsearch-mini/venvs`
is always safe: what is needed is installed again.

Each embedding provider needs its own package, so the environment is installed with
`--extra onnx --extra <provider>` (OpenRouter uses the `openai` one). It remembers which extras it has, and
that is how a change of provider triggers a new installation.

---

## About this fork

memsearch-mini is a reduced fork of [zilliztech/memsearch](https://github.com/zilliztech/memsearch) (MIT),
a memory system for five agents, with a public Python API, a Milvus database and several optional
subsystems. This fork keeps one job, persistent memory for **Claude Code and Codex** on a single machine,
and removes what only existed to support the rest.

| | Upstream | This fork |
|---|---|---|
| **Agents** | Five | Two. The OpenCode, OpenClaw and DeepSeek Harness plugins are gone. |
| **Storage** | Milvus: a local file, a server or Zilliz Cloud | SQLite and numpy, one `index.db` per project. No server, no collections and no orphaned `milvus_lite` processes. |
| **Python API** | Public | None. The package only backs the plugin's own commands. |
| **Extras** | Background maintenance (`PROJECT.md` / `USER.md`), memory-to-skill distillation, LLM compaction of chunks, a cross-encoder reranker, a file watcher | None of these. |
| **How it runs** | From PyPI, with `uvx --from "memsearch[onnx]" memsearch` | From its own directory, with `uv run`, so the hooks and the commands are always the same version. |
| **Prerequisites** | Installs `uv` for you with `curl -LsSf https://astral.sh/uv/install.sh \| sh` | Installs no tools for you. |
| **After uninstalling** | `uv`, its package cache and the model in the global Hugging Face cache stay behind | Everything is in `~/.memsearch-mini`, so removing the plugin and that directory removes it all. |

What remained is upstream's work, under the same license: the journal format, the chunker, the embedding
providers and the recall skill.

### Keeping up with upstream

Upstream changes are reviewed one by one, never merged. For each issue or pull request there are two
questions: does the idea apply here, and can it be done without the machinery this fork avoids? What
applies is rewritten for this codebase, with tests. What doesn't is recorded with the reason.

- **Reviewed so far:** everything up to 2026-09-10, 248 issues and pull requests, including the whole open
  backlog at that date.
- **From then on:** each item brought over gets an issue in this repository. It links the original,
  explains why it applies and is closed by the commit that implements it.
- **Decisions** are kept in `.claude/upstream-sync/entries.jsonl`. The routine is the `upstream-sync` skill
  (`.claude/skills/upstream-sync/`), which lists what has not been judged yet, records the verdicts and
  prints a report of each run.

---

## Migrating from upstream memsearch

Nothing here runs by itself. These are steps for you to follow on your machine.

**1. Replace the plugin.**

Claude Code:

```
/plugin uninstall memsearch
/plugin marketplace remove memsearch-plugins
/plugin marketplace add ativaone/memsearch-mini
/plugin install memsearch-mini@ativaone
```

Codex:

```bash
rm -rf ~/.agents/skills/memory-config ~/.agents/skills/memory-to-skill    # skills that no longer exist
bash /path/to/memsearch-mini/codex/install.sh
```

The Codex installer replaces the `memory-recall` skill and removes upstream's hooks
(`plugins/codex/hooks/…`) from `~/.codex/hooks.json`, keeping a `.bak` of the previous file.

**2. Move your journals.** The format is the same, but the directory changed. In each project:

```bash
mkdir -p .memsearch-mini
mv .memsearch/memory .memsearch-mini/memory
```

The next session builds the index from them in the background, and everything can be searched again.
Nothing is read from Milvus. The ids of the search results change, but no file refers to them.

**3. Bring your settings, if you want.**

```bash
mv ~/.memsearch/config.toml ~/.memsearch-mini/config.toml
```

- `[embedding]`, `[chunking]` and `prompts.summarize` still work.
- `[milvus]`, `[llm]`, `[reranker]` and `[plugins.*]` are ignored, so you can leave or delete them.
- Summaries are now configured with `summarize_enabled` and `summarize_model` under `[claude]` and
  `[codex]`, instead of `[plugins.<agent>.summarize]`.
- Per-project `.memsearch.toml` files are no longer read.

**4. Clean up what is left, if you want.** None of it is used any more:

```bash
rm -f ~/.memsearch/milvus.db*  ~/.memsearch/.pypi-latest
rm -f .memsearch/.index-state.json .memsearch/.watch.pid .memsearch/.index.pid   # in each project
pkill -f milvus_lite            # leftover background processes, if any
uv tool uninstall memsearch     # the old standalone command, if you installed it
```

Upstream also left the embedding model in the shared Hugging Face cache (usually
`~/.cache/huggingface/hub/models--gpahal--bge-m3-onnx-int8`) and its package in uv's cache. This fork
downloads its own copy of the model, so keep the old one only if another tool uses it.

---

## Development

```bash
uv sync --extra onnx --group dev
uv run python -m pytest
uv run ruff check src tests
uv run ruff format --check src tests
```

To try your working copy in Claude Code, without the marketplace:

```bash
claude --plugin-dir /path/to/memsearch-mini
```

CI (`.github/workflows/test.yml`) runs the same checks on Python 3.10 and 3.12, from the lockfile, just as
a user's installation does. The `uv sync` above creates a `.venv` in the checkout. That is fine for
development; the installed plugin never does it.

**Releasing a version**

1. Bump the version in `pyproject.toml`, `.claude-plugin/plugin.json` and
   `.claude-plugin/marketplace.json` (in the latter, both `metadata.version` and the plugin entry).
   `tests/test_packaging.py` fails if they differ.
2. Run `uv lock` and the tests.
3. Commit, and tag `vX.Y.Z`. Users get it with `/plugin update`.

See [CONTRIBUTING.md](CONTRIBUTING.md) for the conventions.

---

## License

MIT, see [LICENSE](LICENSE). This is a derivative work of
[zilliztech/memsearch](https://github.com/zilliztech/memsearch), Copyright (c) 2025 Zilliz Inc.,
distributed under the same license.
