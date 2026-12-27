---
name: memory-recall
description: "Search this project's past sessions (memsearch-mini journals). Use BEFORE answering when the request refers to earlier work or decisions -- 'what did we decide about X', 'why did we do Y', 'have I seen this before', 'continue what we were doing' -- or when history could change the answer: a recurring bug, an approach already tried, a preference, a value or tool chosen earlier. Skip when the question is purely about the current code (use Read/Grep) or the user asked to ignore memory."
---

You are performing memory retrieval for memsearch-mini. Search past memories and return the most relevant context to the current conversation.

Memory lives in one place per project: `.memsearch-mini/memory/*.md` markdown journals, indexed into a local SQLite database. The CLI runs from the plugin checkout — always call it as `__INSTALL_DIR__/bin/memsearch-mini`, never as a bare `memsearch-mini`.

## Steps

1. **Search**: Run `__INSTALL_DIR__/bin/memsearch-mini search "<query>" -k 5 --json` to find relevant chunks. Run it from the project's directory, or name that directory with `--project <dir>`.
   - Choose a search query that captures the core intent of the user's question, in the language the journals are written in. Exact identifiers (file names, error messages, flags) work well.
   - Each result carries `content`, `source`, `heading`, `start_line`, `end_line`, `chunk_id`, `score` and `similarity`, at most one result per journaled turn.
   - A `keyword matches only` notice on stderr means the query could not be embedded: the results are literal word matches, so try synonyms too.

2. **Evaluate**: Read the content and skip what is irrelevant or too generic. Search always returns its best five, even when nothing matches: `score` only ranks them. `similarity` (cosine) can be compared between searches, but its scale depends on the embedding model, so let the content decide. If no result is about the question, search once more with different words.

3. **Expand**: For each relevant result, get the full context:
   - **Primary**: `__INSTALL_DIR__/bin/memsearch-mini expand <chunk_id> --json` returns the full markdown section.
   - **Fallback**: if that fails (sandbox restrictions, unreadable database), read the source directly — the search result carries `source`, `start_line` and `end_line`, so `sed -n '<start>,<end>p' <source>` gives the same text.

4. **Deep drill (optional)**: If an expanded chunk contains a rollout anchor (an HTML comment with session/rollout info) and the original conversation seems critical:
   - Run `__INSTALL_DIR__/bin/memsearch-mini transcript <rollout_path>` to retrieve the original conversation turns, including tool calls.
   - `transcript not found` means Codex already deleted the rollout: the journal entry is all that is left.
   - If the command reports an unrecognized format, read the referenced file directly and locate the conversation by the session identifier from the anchor.

5. **Return results**: Output a curated summary of the most relevant memories. Be concise — only include information that is genuinely useful for the user's current question.

## When search returns nothing useful

The index is derived and may be empty or still building. The markdown is the source of truth, so read it directly when search comes up short or when the question is too vague to turn into a query:

- `MDIR="${MEMSEARCH_MINI_DIR:-$(git rev-parse --show-toplevel 2>/dev/null || pwd)/.memsearch-mini}"; ls -t "$MDIR/memory/" | head -10` — recent daily logs
- `MDIR="${MEMSEARCH_MINI_DIR:-$(git rev-parse --show-toplevel 2>/dev/null || pwd)/.memsearch-mini}"; grep -h "^## " "$MDIR/memory/"*.md | sort -u | tail -40` — session headings across all days
- `MDIR="${MEMSEARCH_MINI_DIR:-$(git rev-parse --show-toplevel 2>/dev/null || pwd)/.memsearch-mini}"; cat "$MDIR/memory/<YYYY-MM-DD>.md"` — read a specific day

Once a concrete topic jumps out, go back to `memsearch-mini search` with a specific query.

## Output Format

Organize by relevance. For each memory include:
- The key information (decisions, patterns, solutions, context)
- Source reference (file name, date) for traceability

If nothing relevant is found, simply say "No relevant memories found."
