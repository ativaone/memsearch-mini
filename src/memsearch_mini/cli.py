"""The ``memsearch-mini`` command line.

Module scope stays light (click, stdlib, and the dependency-free ``config`` and
``hooks``); numpy, the store and the embedding backends load inside the commands
that use them.  Exit codes: 0 ok · 1 error · 2 usage · 3 unknown transcript format.
"""

from __future__ import annotations

import fcntl
import json
import re
import sys
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import datetime
from pathlib import Path
from typing import Any, NoReturn

import click

from . import config, hooks

# Journal anchors: Claude Code writes turn: and transcript:, Codex only rollout:.
_ANCHOR = re.compile(r"<!--\s*session:(?P<session>\S+)(?:\s+turn:(?P<turn>\S+))?"
                     r"\s+(?P<kind>transcript|rollout):(?P<path>\S+)\s*-->")  # fmt: skip
_TURN_HEADING = re.compile(r"^\d\d:\d\d$")  # a journal entry: "### HH:MM"
_EMBED_TIMEOUT = 30.0  # seconds a search waits for the query's embedding before going on without it
_project_option = click.option("--project", default="", metavar="DIR",
                               help="Project whose memory to use, instead of the current directory's.")  # fmt: skip


def _configure_cli_streams() -> None:
    """Configure CLI output streams for reliable Unicode output."""
    for stream in (sys.stdout, sys.stderr):
        with suppress(AttributeError, OSError):
            stream.reconfigure(encoding="utf-8", errors="replace")


class _MemSearchMiniGroup(click.Group):
    """Configure CLI streams before Click parses arguments or exits eagerly."""

    def main(self, *args, **kwargs):
        _configure_cli_streams()
        return super().main(*args, **kwargs)


def _fail(message: str) -> NoReturn:
    click.echo(message, err=True)
    raise SystemExit(1)


def _locations(project: str = "") -> tuple[Path, Path]:
    """``(.memsearch-mini directory, index database)`` for *project*, or for the current one."""
    mdir = hooks.memsearch_mini_dir(hooks.resolve_project_dir({}, explicit=project))
    return mdir, mdir / "index.db"


def _embedder_for(cfg: config.Config, provider: str = "", model: str = "") -> Any:
    """Build the embedder — the single seam between the CLI and a real model.
    *provider*/*model* come from the index's identity, so search survives a config change.
    The configured key and endpoint belong to the configured provider: while the index is still
    another vendor's they stay out of it, and that vendor's environment variable is used."""
    from .embeddings import get_provider

    configured = not provider or provider == cfg.embedding.provider
    return get_provider(
        provider or cfg.embedding.provider,
        model=(model or cfg.embedding.model) or None,
        batch_size=cfg.embedding.batch_size,
        base_url=(configured and cfg.embedding.base_url) or None,
        api_key=(configured and cfg.embedding.api_key) or None,
    )


def _query_vector(cfg: config.Config, store: Any, query: str) -> list[float]:
    """The query's embedding, or ``[]`` with the reason on stderr.

    The keyword half of the index needs no model, key or network, so a provider that cannot be
    reached costs the search its semantic half and not the whole answer.
    """
    import asyncio

    try:
        embedder = _embedder_for(cfg, provider=store.provider, model=store.model)
        return asyncio.run(asyncio.wait_for(embedder.embed([query]), _EMBED_TIMEOUT))[0]
    except Exception as exc:
        # Only messages this package words itself are shown: a vendor's may echo the key.
        detail = f": {exc}" if isinstance(exc, (ImportError, ValueError)) else ""
        problem = f"{store.provider} could not embed the query ({type(exc).__name__}{detail})"
        if not store.fts_enabled:
            _fail(f"Error: {problem}")
        click.echo(f"[memsearch-mini] {problem}; keyword matches only", err=True)
        return []


def _one_per_turn(hits: list[Any]) -> list[Any]:
    """Keep the best hit of each journaled turn; ``expand`` shows the rest of it anyway.

    A long entry is several chunks, and journals written before entries were replaced in place
    hold the same turn many times over: either way one turn could fill every result.
    """
    from .scanner import read_utf8_text_replace

    files: dict[str, list[str]] = {}
    seen: set[str] = set()
    kept: list[Any] = []
    for hit in hits:
        key = hit.chunk_id
        # Chunks merged by chunking.min_chunk_size span several turns and stand for themselves.
        if hit.heading_level == 3 and _TURN_HEADING.match(hit.heading) and len(_ANCHOR.findall(hit.content)) < 2:
            if hit.source not in files:
                try:
                    files[hit.source] = read_utf8_text_replace(hit.source).splitlines()
                except OSError:
                    files[hit.source] = []
            lines = files[hit.source]
            start = min(hit.start_line, len(lines)) - 1
            while start >= 0 and lines[start] != f"### {hit.heading}":
                start -= 1
            if start >= 0:
                anchor = _ANCHOR.search("\n".join(lines[start : start + 2]))
                key = (anchor and anchor["turn"]) or f"{hit.source}:{start}"
        if key not in seen:
            seen.add(key)
            kept.append(hit)
    return kept


@contextmanager
def _index_lock(mdir: Path, skip_if_locked: bool) -> Iterator[bool]:
    """Hold the project's index lock; yields False when another indexer has it."""
    mdir.mkdir(parents=True, exist_ok=True)
    with open(mdir / "index.lock", "a") as handle:  # closing it releases the lock
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            if skip_if_locked:
                yield False
                return
            click.echo("[memsearch-mini] another indexer is running; waiting for it", err=True)
            fcntl.flock(handle, fcntl.LOCK_EX)
        yield True


@click.group(cls=_MemSearchMiniGroup)
@click.version_option(package_name="memsearch-mini")
def cli() -> None:
    """memsearch-mini — persistent memory for Claude Code and Codex."""


@cli.command()
@click.argument("paths", nargs=-1, type=click.Path(exists=True))
@click.option("--force", is_flag=True, help="Re-embed every chunk, not just the new ones.")
@click.option("--skip-if-locked", is_flag=True, help="Exit quietly when another indexer holds the lock.")
def index(paths: tuple[str, ...], force: bool, skip_if_locked: bool) -> None:
    """Index PATHS, defaulting to this project's memory directory."""
    import asyncio

    from .store import Store, StoreError, index_paths

    mdir, db = _locations()
    if not paths:
        (mdir / "memory").mkdir(parents=True, exist_ok=True)
    targets: list[str | Path] = list(paths) or [mdir / "memory"]
    cfg = config.load()
    with _index_lock(mdir, skip_if_locked) as acquired:
        if not acquired:
            return  # another indexer is already doing this work
        try:
            embedder = _embedder_for(cfg)
            with Store.open(db, provider=cfg.embedding.provider, model=embedder.model_name,
                            dimension=embedder.dimension, allow_rebuild=True) as store:  # fmt: skip
                result = asyncio.run(index_paths(store, embedder, targets, force=force,
                                                 max_chunk_size=cfg.chunking.max_chunk_size,
                                                 overlap_lines=cfg.chunking.overlap_lines,
                                                 min_chunk_size=cfg.chunking.min_chunk_size))  # fmt: skip
        except (StoreError, ImportError, ValueError) as exc:
            _fail(f"Error: {exc}")
    failed = result.failed_files
    click.echo(f"Indexed {result.indexed_chunks} chunks from {result.total_files} files"
               + (f" ({len(failed)} files failed)" if failed else ""))  # fmt: skip
    click.echo("".join(f"  {source}: {reason}\n" for source, reason in failed), nl=False, err=True)
    if failed and len(failed) == result.total_files:
        raise SystemExit(1)  # nothing at all could be indexed


@cli.command()
@click.argument("query")
@click.option("--top-k", "-k", default=5, type=int, help="Number of results.")
@click.option("--json", "json_output", is_flag=True, help="Output as JSON.")
@_project_option
def search(query: str, top_k: int, json_output: bool, project: str) -> None:
    """Search the index for QUERY."""
    from .store import Store, StoreError

    _mdir, db = _locations(project)
    cfg = config.load()
    empty = "[]" if json_output else "No results (index is empty)"
    if not db.is_file():  # opening it would create one, and an empty answer would look like "no memories"
        click.echo(f"[memsearch-mini] no index at {db}: is this the project the session was started in?", err=True)
        click.echo(empty)
        return
    try:
        with Store.open(db) as store:
            if store.count() == 0:
                click.echo(empty)
                return
            # Several hits can belong to one turn, so ask for more than will be shown.
            hits = store.search(_query_vector(cfg, store, query), query, top_k=4 * top_k)
        hits = _one_per_turn(hits)[: max(top_k, 0)]
    except StoreError as exc:
        _fail(f"Error: {exc}")
    if json_output:
        click.echo(json.dumps([hit.to_dict() for hit in hits], indent=2, ensure_ascii=False))
        return
    if not hits:
        click.echo("No results found.")
    for position, hit in enumerate(hits, 1):
        body = hit.content
        if len(body) > 500:  # a long chunk is shown in full by 'expand'
            body = f"{body[:500]}\n  ... [truncated, run 'memsearch-mini expand {hit.chunk_id}' for full content]"
        heading = f"Heading: {hit.heading}\n" if hit.heading else ""
        measure = f"score: {hit.score:.4f}" + ("" if hit.similarity is None else f", similarity: {hit.similarity:.2f}")
        click.echo(f"\n--- Result {position} ({measure}) ---\nSource: {hit.source}\n{heading}{body}")


@cli.command()
@click.argument("chunk_id")
@click.option("--lines", "-n", default=None, type=int, help="Show N lines around the chunk instead of its section.")
@click.option("--json", "json_output", is_flag=True, help="Output as JSON.")
@_project_option
def expand(chunk_id: str, lines: int | None, json_output: bool, project: str) -> None:
    """Show the full journal section around CHUNK_ID."""
    from .scanner import read_utf8_text_replace
    from .store import Store, StoreError

    _mdir, db = _locations(project)
    if not db.is_file():
        _fail(f"Error: no index at {db}")
    try:
        with Store.open(db) as store:
            hit = store.get_by_chunk_id(chunk_id)
    except StoreError as exc:
        _fail(f"Error: {exc}")
    if hit is None:
        _fail(f"Chunk not found: {chunk_id}")
    try:
        all_lines = read_utf8_text_replace(hit.source).splitlines()
    except OSError as exc:
        _fail(f"Error: {exc}")
    if lines is None:
        content, first, last = _extract_section(all_lines, hit.start_line, hit.heading_level)
    else:
        top, bottom = max(0, hit.start_line - 1 - lines), min(len(all_lines), hit.end_line + lines)
        content, first, last = "\n".join(all_lines[top:bottom]), top + 1, bottom
    # The chunk's own lines first: a widened section may open with a sibling turn's anchor.
    match = _ANCHOR.search("\n".join(all_lines[hit.start_line - 1 : hit.end_line])) or _ANCHOR.search(content)
    anchor = ({"session": match["session"], "turn": match["turn"] or "", "kind": match["kind"],
               "transcript": match["path"]} if match else None)  # fmt: skip
    if json_output:
        click.echo(json.dumps({"chunk_id": chunk_id, "source": hit.source, "heading": hit.heading,
                               "start_line": first, "end_line": last, "content": content,
                               "anchor": anchor}, indent=2, ensure_ascii=False))  # fmt: skip
        return
    heading = f"Heading: {hit.heading}\n" if hit.heading else ""
    turn = f" turn:{anchor['turn']}" if anchor and anchor["turn"] else ""
    label = f"Anchor: session:{anchor['session']}{turn} {anchor['kind']}:{anchor['transcript']}\n" if anchor else ""
    click.echo(f"Source: {hit.source} (lines {first}-{last})\n{heading}{label}\n{content}")


def _extract_section(all_lines: list[str], start_line: int, heading_level: int) -> tuple[str, int, int]:
    """The chunk's whole section as ``(text, first line, last line)``: back to its
    own heading, forward to the next heading of equal or higher level."""

    # A sub-chunk of a split section can start inside a fenced block, where `# ...` is
    # shell, not a heading; scanning out of one would bound the section on that line.
    # Only *paired* fences count: mechanical_summary truncates the last message at a
    # fixed size, so a journal can carry an opening ``` with no closer, and treating
    # that as a fence to EOF would hide every real heading after it.
    fenced: set[int] = set()
    opener = -1
    for i, line in enumerate(all_lines):
        if line.lstrip().startswith(("```", "~~~")):
            if opener < 0:
                opener = i
            else:
                fenced.update(range(opener, i + 1))  # the fence lines themselves count as inside
                opener = -1

    def bound(indices: range, fallback: int) -> int:
        for i in indices:
            line = all_lines[i]
            if i in fenced:
                continue
            if line.startswith("#") and len(line) - len(line.lstrip("#")) <= heading_level:
                return i
        return fallback

    # With heading_level 0 no line ever satisfies bound(), so both fall back.  The backward
    # scan starts on the chunk's own first line: a chunk that opens with its heading stops
    # there instead of swallowing the previous sibling section.
    start = bound(range(start_line - 1, -1, -1), start_line - 1)  # 0-indexed
    end = bound(range(start_line, len(all_lines)), len(all_lines))
    return "\n".join(all_lines[start:end]), start + 1, end


@cli.command("transcript")
@click.argument("path", type=click.Path())
@click.option("--turn", "-t", default=None, help="Target turn id (prefix match); shows surrounding context.")
@click.option("--context", "-c", default=0, type=int, help="Whole turns to show before and after --turn.")
@click.option("--json", "json_output", is_flag=True, help="Output as JSON.")
def transcript_cmd(path: str, turn: str | None, context: int, json_output: bool) -> None:
    """Show the original conversation turns, with tool calls, from a transcript.
    L3 of recall: pass the path from a journal anchor to recover exact commands."""
    from . import transcript as transcript_mod

    try:
        turns = transcript_mod.parse_transcript(path)
    except transcript_mod.UnknownTranscriptFormat:
        click.echo("Unrecognized transcript format. Read the file directly to locate the relevant turns.", err=True)
        raise SystemExit(3) from None
    except OSError as exc:
        _fail(f"Error: {exc}")
    if turn and not any(t.uuid.startswith(turn) for t in turns):
        click.echo(f"[memsearch-mini] turn {turn} is not in this transcript; showing all of it", err=True)
    turns = transcript_mod.select_turns(turns, turn, max(context, 0))
    if not json_output:
        click.echo(transcript_mod.format_turns(turns))
        return
    payload = [{"role": t.role, "uuid": t.uuid, "text": t.text,
                "tools": [{"name": c.name, "command": c.command, "output": c.output} for c in t.tools]}
               for t in turns]  # fmt: skip
    click.echo(json.dumps(payload, indent=2, ensure_ascii=False))


def _render(value: Any) -> str:  # TOML-ish scalars: booleans lowercase, the rest as text
    return ("false", "true")[value] if isinstance(value, bool) else str(value)


@cli.group("config")
def config_group() -> None:
    """Read and write ~/.memsearch-mini/config.toml."""


@config_group.command("get")
@click.argument("key")
def config_get(key: str) -> None:
    """Print the effective value of KEY, for example embedding.provider."""
    try:
        click.echo(_render(config.get_value(key)))
    except (KeyError, ValueError) as exc:
        _fail(f"Error: {exc.args[0] if exc.args else exc}")


@config_group.command("set")
@click.argument("key")
@click.argument("value")
def config_set(key: str, value: str) -> None:
    """Store VALUE under KEY."""
    try:
        stored = config.set_value(key, value)
    except (KeyError, ValueError, OSError) as exc:
        _fail(f"Error: {exc.args[0] if exc.args else exc}")
    click.echo(f"{key} = {_render(stored)}")


@config_group.command("list")
@click.option("--json", "json_output", is_flag=True, help="Output as JSON.")
def config_list(json_output: bool) -> None:
    """Print the effective configuration."""
    data = config.to_dict(config.load())
    if json_output:
        click.echo(json.dumps(data, indent=2, ensure_ascii=False))
        return
    click.echo("\n".join(f"{section}.{key} = {_render(value)}"
                         for section, values in data.items() for key, value in values.items()))  # fmt: skip


@cli.command()
def stats() -> None:
    """Show what the local index holds."""
    from .store import Store, StoreError

    mdir, db = _locations()
    cfg = config.load()
    count, sources, last, provider, model, dimension = 0, 0, None, "", "", 0
    try:
        if db.is_file():
            with Store.open(db) as store:
                count, sources, last = store.count(), len(store.sources()), store.last_index_at()
                provider, model, dimension = store.provider, store.model, store.dimension
    except StoreError as exc:
        _fail(f"Error: {exc}")
    embedding = f"{provider or cfg.embedding.provider}/{model or cfg.effective_model()} (dimension {dimension})"
    stamp = datetime.fromtimestamp(last).isoformat(timespec="seconds") if last else "never"
    click.echo(f"Index: {db}\nChunks: {count}\nSources: {sources}\nEmbedding: {embedding}\n"
               f"Last indexed: {stamp}\nMemory dir: {mdir / 'memory'}")  # fmt: skip


@cli.command()
@click.confirmation_option("--yes", prompt="Delete every chunk from the index?")
def reset() -> None:
    """Empty the index. The markdown journals are untouched."""
    from .store import Store, StoreError

    _mdir, db = _locations()
    try:
        if db.is_file():
            with Store.open(db) as store:
                store.reset()
    except StoreError as exc:
        _fail(f"Error: {exc}")
    click.echo("Index cleared")


cli.add_command(hooks.hook)
