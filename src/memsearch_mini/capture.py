"""Capture one conversation turn, summarize it, append it to the journal.

Port of the upstream bash hooks (``parse-transcript.sh``, ``parse-rollout.sh``,
both ``stop.sh``): the on-disk journal format and the summarizer command lines are
byte-for-byte identical to the upstream ones. Two things go further than upstream:
the summarizer also sees which commands ran and which files were edited, and a turn
that ends more than once keeps a single journal entry.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import shutil
import socket
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from . import config
from .transcript import NOT_A_PROMPT, render_tool_input, slash_command, strip_harness_tags

# What the upstream parsers print instead of a transcript. Never summarized.
SENTINELS = frozenset({"(empty transcript)", "(empty rollout)", "(no user message found)", "(empty turn)"})
MAX_CONTENT_CHARS = 8000  # env override: MEMSEARCH_MINI_SUMMARY_MAX_CHARS
LAST_MESSAGE_CHARS = 4000
MECHANICAL_CHARS = 800
USER_QUESTION_CHARS = 200
AGENT_NAMES = {"claude": "Claude Code", "codex": "Codex"}
_HEADER = "=== Transcript of a conversation between User and {} ==="
_FINAL_HEADER = "=== Final exchange, authoritative for outcome ==="
_EXTRA_HEADER = "=== Additional conversation context ==="
NOTES_HEADER = "=== Notes already written about this turn; your bullet points replace them ==="
_BULLET_LINE = re.compile(r"^\s*[-*\u2022]\s", re.MULTILINE)
# The summarizer's budget per host, in seconds, shared by the CLI path and the api path: Claude's
# Stop hook is capped at 120 s in hooks.json, so 110 still leaves time to write the journal.
_TIMEOUTS = {"claude": 110, "codex": 30}
LANGUAGE_PLACEHOLDER = "{{LANGUAGE_RULE}}"
LANGUAGE_RULE_FOLLOW_USER = (
    "Mandatory language rule: write every bullet in the same primary language as the [User] text. "
    "If User mixes languages, use the dominant user-facing language."
)
LANGUAGE_RULE_FIXED = (
    "Mandatory language rule: write every bullet in {language}, even when the transcript is in "
    "another language. Keep file names, commands, code identifiers and technical terms exactly "
    "as they appear."
)
FALLBACK_PROMPT = (
    "You are a third-person note-taker. Summarize the transcript as 2-15 bullet points: what User "
    "wanted, the outcome, decisions and their reasons, what is still pending. Keep file paths, "
    "commands and error messages exactly as written. NEVER copy a password, key or token. "
    "When notes already written about this turn follow the transcript, keep every fact in them. "
    "Write in third person. {{LANGUAGE_RULE}} "
    "Do NOT answer User's question. Output ONLY bullet points."
)
UNAVAILABLE_PREFIX = "- Memory summary unavailable: "

# Tool calls, one short line each, never their output: the prompt asks for the files and commands
# that mattered, and the conversation text alone rarely names them.
TOOL_LINE_CHARS = 200
_TOOL_BUDGET = {"claude": 6000, "codex": 2000}  # characters of tool lines per turn
_EDIT_TOOLS = frozenset({"Edit", "MultiEdit", "Write", "NotebookEdit"})
_SHELL_TOOLS = frozenset({"Bash", "PowerShell"})
_QUIET_TOOLS = frozenset({"Read", "Grep", "Glob", "LS", "LSP", "TodoWrite", "ToolSearch"})
# Best effort: a command line can carry a credential, and these lines may go to a vendor API.
_SECRETS = (
    (re.compile(r"\b(?:sk|pk|rk)-[\w-]{12,}|\bgh[opsur]_\w{16,}|\bgithub_pat_\w{16,}|\bxox[a-z]-[\w-]{10,}"
                r"|\bAKIA[0-9A-Z]{12,}|\bAIza[\w-]{20,}|\beyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]*"), "[redacted]"),
    (re.compile(r"(://)[^/\s:@]*:[^/\s@]+@"), r"\1[redacted]@"),
    (re.compile(r"(?i)\b(bearer|basic)\s+[\w.~+/=-]{8,}"), r"\1 [redacted]"),
    (re.compile(r"(?i)((?:api[_-]?key|token|secret|passw(?:or)?d)[\w-]*[\"']?\s*[=:\s]\s*)"
                r"(\"[^\"]*\"|'[^']*'|[^\s\"']+)"), r"\1[redacted]"),
)  # fmt: skip


@dataclass
class ParsedTurn:
    """The last turn of a conversation, ready to be summarized."""

    text: str = ""
    session_id: str = ""
    turn_uuid: str = ""
    transcript_path: str = ""
    user_question: str = ""
    last_message: str = ""

    @property
    def usable(self) -> bool:
        stripped = self.text.strip()
        return bool(stripped) and stripped not in SENTINELS


def _loads(raw: str) -> dict | None:
    try:
        obj = json.loads(raw)
    except Exception:
        return None
    return obj if isinstance(obj, dict) else None


def _read_lines(path: Path | None) -> list[str]:
    if path is None:
        return []
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.readlines()
    except OSError:
        return []


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _truncate(text: str, limit: int, marker: str) -> str:
    return f"{text[:limit]}{marker}" if len(text) > limit else text


def _claude_texts(obj: dict, *, plain: bool) -> list[str]:
    """Non-empty text of a Claude entry; tool_use/tool_result/thinking are skipped."""
    message = obj.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    clean = strip_harness_tags if plain else str.strip  # user entries carry harness-injected blocks
    if isinstance(content, str):
        return [clean(content)] if clean(content) else []  # *plain* picks the cleaner, not the branch
    if not isinstance(content, list):
        return []
    blocks = [b.get("text") or "" for b in content if isinstance(b, dict) and b.get("type") == "text"]
    return [text for text in (clean(block) for block in blocks) if text]


def _tool_blocks(obj: dict) -> list[dict]:
    message = obj.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    blocks = content if isinstance(content, list) else []
    return [b for b in blocks if isinstance(b, dict) and b.get("type") in ("tool_use", "tool_result")]


def _next_message(lines: list[str], index: int) -> dict:
    """The user or assistant entry that follows *index*; other entry types are bookkeeping."""
    for position in range(index + 1, len(lines)):
        obj = _loads(lines[position])
        if obj and obj.get("type") in ("user", "assistant"):
            return obj
    return {}


def _user_words(lines: list[str], index: int) -> str:
    """What the user typed in entry *index*, or ``""`` when that entry does not start a turn."""
    obj = _loads(lines[index])
    if not obj or obj.get("type") != "user":
        return ""
    if obj.get("isMeta") or obj.get("isSidechain") or obj.get("isCompactSummary"):
        return ""
    text = "\n".join(_claude_texts(obj, plain=True))
    if text.startswith(NOT_A_PROMPT):
        return ""
    raw = "\n".join(_claude_texts(obj, plain=False))
    command = slash_command(raw)
    if not command:
        return text
    # A command the harness answers by itself (/model, /clear) is followed by its output, not by
    # the agent; one that reaches the agent is followed by the skill body it expanded to.
    following = _next_message(lines, index)
    if "<local-command-std" in raw + "\n".join(_claude_texts(following, plain=False)):
        return ""
    return text or (command if following.get("isMeta") else "")


def redact(text: str) -> str:
    """*text* without the credential shapes that turn up in command lines (best effort)."""
    for pattern, replacement in _SECRETS:
        text = pattern.sub(replacement, text)
    return text


def _tool_line(agent: str, name: str, tool_input) -> str:
    """One line for a tool call the summary may want to name, or ``""`` for the rest."""
    data = tool_input if isinstance(tool_input, dict) else {}
    if name in _QUIET_TOOLS:
        return ""
    if name in _EDIT_TOOLS:
        verb, detail = "edited", str(data.get("file_path") or data.get("notebook_path") or "")
    elif name in _SHELL_TOOLS or agent == "Codex":
        purpose = data.get("description")
        verb, detail = "ran", (f"{purpose} — " if purpose else "") + render_tool_input(tool_input)
    else:  # arguments of other tools (MCP servers, agents) are free-form: the name is enough
        verb, detail = "used", f"{name} {data.get('skill') or data.get('description') or ''}"
    # Cut before the patterns run: a command can carry a whole file in a heredoc.
    detail = redact(" ".join(detail.split())[: 10 * TOOL_LINE_CHARS])
    return f"[{agent} {verb}]: {_truncate(detail, TOOL_LINE_CHARS, '...')}" if detail else ""


def _fit_tools(out: list[tuple[bool, str]], budget: int) -> list[str]:
    """The lines of *out*, dropping tool lines from the middle of the turn once past *budget*."""
    tools = [index for index, (is_tool, _) in enumerate(out) if is_tool]
    kept: set[int] = set()
    low, high = 0, len(tools) - 1
    while low <= high:  # the last calls matter most, then the first ones
        index = tools[high] if len(kept) % 2 == 0 else tools[low]
        budget -= len(out[index][1]) + 1
        if budget < 0:
            break
        kept.add(index)
        low, high = (low, high - 1) if index == tools[high] else (low + 1, high)
    lines: list[str] = []
    noted = False
    for index, (is_tool, line) in enumerate(out):
        if not is_tool or index in kept:
            lines.append(line)
        elif not noted:
            lines.append(f"[... {len(tools) - len(kept)} tool calls omitted ...]")
            noted = True
    return lines


def _claude_turn(lines: list[str], session_id: str, path: Path | None, turn_uuid: str = "") -> ParsedTurn:
    """The last turn, or — when ``turn_uuid`` is given — the turn that user entry starts.

    A recovered turn may no longer be the last one (the session was resumed), so it is cut at
    the next user message instead of at the end of the file.
    """
    turn = ParsedTurn(session_id=session_id, transcript_path=str(path) if path is not None else "")
    if not lines:
        turn.text = "(empty transcript)"
        return turn
    start = end = None
    if turn_uuid:
        for index, raw in enumerate(lines):
            if start is None:
                if turn_uuid in raw and str((_loads(raw) or {}).get("uuid") or "") == turn_uuid:
                    start = index if _user_words(lines, index) else None
            elif _user_words(lines, index):
                end = index
                break
    else:
        for index in range(len(lines) - 1, -1, -1):
            if _user_words(lines, index):
                start = index
                break
    if start is None:
        turn.text = "(no user message found)"
        return turn
    turn.turn_uuid = str((_loads(lines[start]) or {}).get("uuid") or "")
    out = [(False, _HEADER.format("Claude Code")), (False, f"[User]: {_user_words(lines, start)}")]
    calls: dict[str, int] = {}  # tool_use id -> position in *out*, to mark the ones that failed
    for raw in lines[start + 1 : end]:
        obj = _loads(raw)
        if obj is None or obj.get("type") not in ("user", "assistant"):
            continue
        # The harness writes skill bodies (isMeta), subagent traffic (isSidechain) and the recap of
        # a compaction (isCompactSummary) as ``type: "user"`` too. None is the user speaking, so
        # all of them are dropped entirely.
        if obj.get("isMeta") or obj.get("isSidechain") or obj.get("isCompactSummary"):
            continue
        is_user = obj.get("type") == "user"
        label = "User" if is_user else "Claude Code"
        out.extend((False, f"[{label}]: {text}") for text in _claude_texts(obj, plain=is_user))
        for block in _tool_blocks(obj):
            if block["type"] == "tool_use":
                line = _tool_line("Claude Code", str(block.get("name") or ""), block.get("input"))
                # The same file edited five times is one fact; the same command run twice is two.
                if line and (" ran]: " in line or (True, line) not in out):
                    calls[str(block.get("id") or "")] = len(out)
                    out.append((True, line))
            elif block.get("is_error"):
                position = calls.pop(str(block.get("tool_use_id") or ""), None)
                if position is not None:
                    out[position] = (True, f"{out[position][1]} (failed)")
    formatted = "\n".join(_fit_tools(out, _TOOL_BUDGET["claude"]))
    turn.text = formatted if formatted.strip() else "(empty turn)"
    return turn


def _codex_event(obj: dict, kind: str) -> str:
    if obj.get("type") != "event_msg":
        return ""
    payload = obj.get("payload") or {}
    if not isinstance(payload, dict) or payload.get("type") != kind:
        return ""
    message = payload.get("message")
    return message.strip() if isinstance(message, str) else ""


def _codex_tool_line(obj: dict) -> str:
    payload = obj.get("payload")
    if obj.get("type") != "response_item" or not isinstance(payload, dict) or payload.get("type") != "function_call":
        return ""
    arguments = payload.get("arguments")
    parsed = _loads(arguments) if isinstance(arguments, str) else arguments
    return _tool_line("Codex", str(payload.get("name") or ""), parsed) if isinstance(parsed, dict) else ""


def _parse_codex(lines: list[str]) -> tuple[str, str]:
    """Return (formatted last turn or sentinel, last user question of the rollout)."""
    question = ""
    for raw in lines:
        obj = _loads(raw)
        question = (obj and _codex_event(obj, "user_message")) or question
    question = question.split("\n")[0][:USER_QUESTION_CHARS] if question else ""
    if not lines:
        return "(empty rollout)", question
    start = fallback = None  # last task_started; last user_message as fallback
    for index in range(len(lines) - 1, -1, -1):
        obj = _loads(lines[index]) or {}
        payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
        if obj.get("type") == "event_msg" and payload.get("type") == "task_started":
            start = index
            break
        if fallback is None and _codex_event(obj, "user_message"):
            fallback = index
    start = start if start is not None else fallback
    if start is None:
        return "(no user message found)", question
    out = [(False, _HEADER.format("Codex CLI"))]
    for raw in lines[start:]:
        obj = _loads(raw)
        if obj is None:
            continue
        user, agent = _codex_event(obj, "user_message"), _codex_event(obj, "agent_message")
        if user:
            out.append((False, f"[User]: {user}"))
        elif agent:
            out.append((False, f"[Codex]: {agent}"))
        elif line := _codex_tool_line(obj):
            out.append((True, line))
    formatted = "\n".join(_fit_tools(out, _TOOL_BUDGET["codex"]))
    return (formatted if formatted.strip() else "(empty turn)"), question


def _history_question(session_id: str) -> str:
    """Fallback for rollouts with no user_message event: Codex's own history.jsonl."""
    if not session_id:
        return ""
    history = Path(os.environ.get("CODEX_HOME") or "~/.codex").expanduser() / "history.jsonl"
    latest = ""
    for raw in _read_lines(history):
        obj = _loads(raw)
        if obj and obj.get("session_id") == session_id and isinstance(obj.get("text"), str):
            latest = obj["text"].strip() or latest
    return latest


def _codex_turn(path: Path | None, session_id: str, last_message: str) -> ParsedTurn:
    lines = _read_lines(path)
    parsed, question = _parse_codex(lines) if lines else ("", "")
    question = question or _history_question(session_id)
    extra = f"\n\n{_EXTRA_HEADER}\n{parsed}" if parsed and parsed not in SENTINELS else ""
    if last_message and question:
        content = f"{_FINAL_HEADER}\n[User]: {question}\n[Codex final]: {last_message}{extra}"
    elif last_message:
        content = f"{_FINAL_HEADER}\n[Codex final]: {last_message}{extra}"
    elif extra:
        content = parsed
    elif question:
        content = f"[User]: {question}"
    else:
        content = ""
    raw_limit = os.environ.get("MEMSEARCH_MINI_SUMMARY_MAX_CHARS") or ""
    limit = int(raw_limit) if raw_limit.isdigit() else MAX_CONTENT_CHARS
    return ParsedTurn(
        text=_truncate(content, limit, "...(truncated)"),
        session_id=session_id,
        transcript_path=str(path) if path is not None else "",
        user_question=question,
        last_message=last_message,
    )


def extract_last_turn(
    transcript_path: str | os.PathLike[str],
    platform: str,
    *,
    session_id: str = "",
    last_assistant_message: str = "",
    turn_uuid: str = "",
) -> ParsedTurn:
    """Parse the last turn of a Claude Code transcript or of a Codex rollout.

    ``turn_uuid`` (Claude only) selects one specific turn instead of the last: the recovery
    path uses it for a turn whose Stop hook died before the journal was written.
    """
    path = Path(transcript_path) if transcript_path else None
    stem = path.stem if path is not None else ""
    if platform == "codex":
        default_id = stem[len("rollout-") :] if stem.startswith("rollout-") else stem
        last_message = _truncate(last_assistant_message, LAST_MESSAGE_CHARS, "...(truncated)")
        return _codex_turn(path, session_id or default_id, last_message)
    return _claude_turn(_read_lines(path), session_id or stem, path, turn_uuid)


_SAFE_MODE: bool | None = None


def _claude_safe_mode() -> bool:
    """``claude --help`` is probed once per process: the flag is version-dependent."""
    global _SAFE_MODE
    if _SAFE_MODE is None:
        try:
            probe = subprocess.run(["claude", "--help"], capture_output=True, timeout=10)
            _SAFE_MODE = b"--safe-mode" in probe.stdout
        except Exception:
            _SAFE_MODE = False
    return _SAFE_MODE


def _summarizer_command(platform: str, model: str, prompt: str, text: str) -> tuple[list[str], bytes, dict[str, str]]:
    if platform == "codex":
        # The inner double quotes of the -c value are literal: it is a TOML value.
        argv = ["codex", "exec", "--ephemeral", "--skip-git-repo-check", "-s", "read-only"]
        argv += ["-c", "features.hooks=false", "-c", 'model_reasoning_effort="low"', "-m", model]
        argv.append(f"{prompt}\n\nHere is the transcript:\n\n{text}")
        return argv, b"", {"MEMSEARCH_MINI_DISABLE": "1", "MEMSEARCH_MINI_IN_STOP_WORKER": "1"}
    argv = ["claude", "-p"]
    if _claude_safe_mode():
        argv.append("--safe-mode")
    argv += ["--strict-mcp-config", "--tools", "", "--model", model, "--no-session-persistence", "--no-chrome"]
    # The prompt travels on stdin so transcript size never reaches argv limits.
    return argv, f"{prompt}\n\nTranscript:\n{text}".encode(), {"MEMSEARCH_MINI_DISABLE": "1", "CLAUDECODE": ""}


def summarize_timeout(platform: str) -> float:
    """Seconds the summarizer gets, whichever path runs it."""
    return _TIMEOUTS.get(platform, _TIMEOUTS["claude"])


def output_problem(summary: str) -> str:
    """Reason a summarizer's output cannot be journaled, or "" when it carries bullets.

    The prompt contracts bullet points only. A rate-limit notice or a refusal can come back as
    plain prose with a perfectly successful exit; that must never be written down as a summary.
    """
    if not summary:
        return "summarizer returned empty output"
    if not _BULLET_LINE.search(summary):
        return "summarizer returned no bullet points"
    return ""


def summarize(
    text: str,
    *,
    platform: str,
    model: str,
    prompt: str,
    cwd: str | os.PathLike[str] | None = None,
    timeout: float | None = None,
) -> tuple[str, str]:
    """Return ``(summary, failure_reason)``; exactly one is non-empty. Never raises."""
    argv, payload, extra_env = _summarizer_command(platform, model, prompt, text)
    if timeout is None:
        timeout = summarize_timeout(platform)
    try:
        proc = subprocess.run(
            argv,
            input=payload,
            capture_output=True,
            env={**os.environ, **extra_env},
            cwd=str(cwd) if cwd else None,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return "", "summarizer timed out"
    except Exception:
        return "", "summarizer unavailable"
    if proc.returncode != 0:
        return "", f"summarizer exited with status {proc.returncode}"
    summary = proc.stdout.decode("utf-8", errors="replace").strip()
    problem = output_problem(summary)
    return ("", problem) if problem else (summary, "")


def summarize_turn(
    cfg,
    platform: str,
    text: str,
    *,
    prompt: str,
    cwd: str | os.PathLike[str] | None = None,
) -> tuple[str, str]:
    """Summarize one turn through whatever ``[summarize] mode`` selects. Never raises.

    ``harness`` runs the host CLI exactly as it always has; ``api`` posts to the vendor over
    HTTPS. A misconfigured api setup is just another failure reason, so the turn still reaches
    the journal with its transcript anchor instead of being dropped.
    """
    if cfg.summarize.mode != "api":
        return summarize(
            text,
            platform=platform,
            model=cfg.agent(platform).summarize_model,
            prompt=prompt,
            cwd=cwd,
        )
    problem = config.summarize_problem(cfg)
    if problem:
        return "", problem
    # Imported here so the hooks that never summarize anything do not pay for urllib.
    from .summarizer_api import summarize_via_api

    api_key, base_url = config.resolved_summarize_api(cfg)
    return summarize_via_api(
        text,
        prompt=prompt,
        provider=cfg.summarize.provider.strip(),
        model=cfg.summarize.model.strip(),
        api_key=api_key,
        base_url=base_url,
        timeout=summarize_timeout(platform),
    )


def mechanical_summary(user_question: str, last_message: str, content: str) -> str:
    """Summary of last resort: the final exchange, verbatim and truncated."""
    if not last_message:
        return content
    truncated = _truncate(last_message, MECHANICAL_CHARS, "...")
    if user_question:
        return f"- User asked: {user_question}\n- Codex: {truncated}"
    return f"- Codex: {truncated}"


def unavailable_line(reason: str) -> str:
    return (
        f"{UNAVAILABLE_PREFIX}{reason}; transcript content was omitted. "
        "Use the transcript anchor for progressive disclosure."
    )


def language_rule(cfg) -> str:
    """The sentence ``{{LANGUAGE_RULE}}`` stands for: follow the user, or the pinned language."""
    language = (cfg.summarize.language or "").strip()
    return LANGUAGE_RULE_FIXED.format(language=language) if language else LANGUAGE_RULE_FOLLOW_USER


def load_prompt(cfg, platform: str, project_dir: str | os.PathLike[str] | None = None) -> str:
    """Custom template (config) > ``$MEMSEARCH_MINI_PLUGIN_ROOT/prompts/summarize.txt`` > built-in.

    ``{{AGENT_NAME}}`` and ``{{LANGUAGE_RULE}}`` are substituted; a custom template that carries
    neither placeholder is used exactly as written.
    """
    text = ""
    custom = (getattr(cfg.prompts, "summarize", "") or "").strip()
    if custom:
        path = Path(custom).expanduser()
        if not path.is_absolute() and project_dir:
            path = Path(project_dir) / path
        text = _read_text(path)
    root = os.environ.get("MEMSEARCH_MINI_PLUGIN_ROOT", "")
    if not text and root:
        text = _read_text(Path(root) / "prompts" / "summarize.txt")
    template = (text or FALLBACK_PROMPT).rstrip().replace("{{AGENT_NAME}}", AGENT_NAMES.get(platform, platform))
    return template.replace(LANGUAGE_PLACEHOLDER, language_rule(cfg))


def journal_suffix(cfg) -> str:
    """Per-writer filename suffix: "" (default) or "-<short hostname>" when configured.

    Two machines appending to one synced memory folder would otherwise overwrite each other's
    daily file; a suffix gives each writer its own journal while search still sees them all.
    """
    if getattr(cfg.memory, "filename_suffix", "") != "hostname":
        return ""
    host = re.sub(r"[^A-Za-z0-9_-]", "-", socket.gethostname().split(".")[0]).strip("-")
    return f"-{host}" if host else ""


@contextlib.contextmanager
def _journal_lock(memory: Path) -> Iterator[None]:
    """Serialize journal writers: replacing an entry rewrites the file, and an append landing
    in between would be lost. Without a lock file (read-only parent) the write still happens."""
    try:
        handle = open(memory.parent / "journal.lock", "a")  # noqa: SIM115 - closed by the with below
    except OSError:
        yield
        return
    with handle:  # closing it releases the lock
        with contextlib.suppress(OSError):
            fcntl.flock(handle, fcntl.LOCK_EX)
        yield


_BLOCK_START = re.compile(r"^(?:### \d\d:\d\d|## Session \d\d:\d\d)$", re.MULTILINE)
_EMPTY_SESSION = re.compile(r"\n?^## Session \d\d:\d\d\n\n\Z", re.MULTILINE)


def has_turn(text: str, session_id: str, turn_uuid: str) -> bool:
    return bool(session_id and turn_uuid) and f"<!-- session:{session_id} turn:{turn_uuid} " in text


def _take_turn(text: str, session_id: str, turn_uuid: str) -> tuple[str, str, str] | None:
    """Split *text* around the turn's entry: ``(before, entry, after)``, or ``None`` without one."""
    anchor = re.escape(f"<!-- session:{session_id} turn:{turn_uuid} ")
    match = re.search(rf"^### \d\d:\d\d\n{anchor}", text, re.MULTILINE)
    if match is None:
        return None
    following = _BLOCK_START.search(text, match.end())
    end = following.start() if following else len(text)
    if following and following[0].startswith("## ") and text[end - 1] == "\n":
        end -= 1  # the blank line above a session heading belongs to that heading
    return text[: match.start()], text[match.start() : end], text[end:]


def journaled_notes(memory_dir: str | os.PathLike[str], turn: ParsedTurn, now: datetime | None, suffix: str) -> str:
    """The bullets an earlier Stop of this *turn* left in the journal of *now*'s day, or ``""``.

    A summary written later is shorter on what came first, so whoever replaces the entry has to
    see it: the journal is the only copy once the host deletes the transcript.
    """
    path = Path(memory_dir) / f"{now or datetime.now():%Y-%m-%d}{suffix}.md"
    text = _read_text(path) if turn.turn_uuid else ""
    parts = _take_turn(text, turn.session_id, turn.turn_uuid) if text else None
    if parts is None or UNAVAILABLE_PREFIX in parts[1]:
        return ""
    return parts[1].split("-->\n", 1)[-1].strip()


def _replace_file(path: Path, text: str) -> None:
    """Swap the journal's content in one step: a reader sees the old file or the new one."""
    target = path.resolve()  # a symlinked journal stays a symlink
    temporary = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        temporary.write_bytes(text.encode("utf-8", errors="surrogateescape"))
        shutil.copymode(target, temporary)
        os.replace(temporary, target)
    finally:
        with contextlib.suppress(OSError):
            temporary.unlink()


def append_to_journal(
    memory_dir: str | os.PathLike[str],
    *,
    session_id: str,
    turn_uuid: str,
    transcript_path: str,
    summary: str,
    anchor_kind: str = "transcript",
    now: datetime | None = None,
    suffix: str = "",
) -> Path:
    """Write one entry to ``<memory_dir>/YYYY-MM-DD<suffix>.md``.

    A turn can end several times: every background task that reports back wakes the agent up and
    fires another Stop for the same prompt, and each summary is written over the whole turn and
    the notes before it (:func:`journaled_notes`). So the newest summary of a turn replaces the older one of that day instead of piling up
    next to it — unless it is only the notice that no summary could be produced.
    """
    stamp = now or datetime.now()
    directory = Path(memory_dir)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{stamp:%Y-%m-%d}{suffix}.md"
    clock = f"{stamp:%H:%M}"
    with _journal_lock(directory):
        try:
            text = path.read_bytes().decode("utf-8", errors="surrogateescape")
        except OSError:
            text = ""
        replaced = False
        while has_turn(text, session_id, turn_uuid) and (parts := _take_turn(text, session_id, turn_uuid)):
            before, entry, after = parts
            if summary.startswith(UNAVAILABLE_PREFIX) and UNAVAILABLE_PREFIX not in entry:
                return path  # an earlier summary beats none at all
            if after.lstrip("\n").startswith("## "):  # never leave a session heading without entries
                before = _EMPTY_SESSION.sub("", before)
            text, replaced = before + after, True
        # The anchor comment doubles as the "session heading already written" marker.
        lazy = not session_id or f"session:{session_id}" not in text
        if replaced and _EMPTY_SESSION.search(text):
            lazy = False  # the entry just taken out was the only one under this heading: reuse it
        block = f"\n## Session {clock}\n\n" if lazy else ""
        block += f"### {clock}\n"
        if session_id:
            anchor = (
                f"session:{session_id} rollout:{transcript_path}"
                if anchor_kind == "rollout"
                else f"session:{session_id} turn:{turn_uuid} transcript:{transcript_path}"
            )
            block += f"<!-- {anchor} -->\n"
        block += f"{summary}\n\n"
        if replaced:
            _replace_file(path, text + block)
        else:
            with open(path, "a", encoding="utf-8") as handle:
                handle.write(block)
    return path
