#!/usr/bin/env python3
"""
UserPromptSubmit hook — proactive memory recall (OPTIONAL example).

On each user prompt, this hook extracts keywords, queries a memory backend
for relevant memories, and surfaces the top matches as system-reminder
context. It is an OPTIONAL example you wire to your OWN memory store — for
instance a memory backend like the companion public "memory-persistor"
project, or any Postgres database holding an `entities` table with `name`,
`type`, `observations`, and `tier` columns.

Wiring:
  * Set BRAIN_ENABLED=true to turn the hook on (default: off).
  * Set DATABASE_URL to a `postgresql://` (or `postgres://`, or driver-suffixed
    `postgresql+psycopg://`) URL for your memory store. It is
    passed to psql through PG* environment variables, never argv (see
    hooks/common.py `psql_env`): one host or none, libpq query parameters
    such as `?sslmode=require` or `?host=/var/run/postgresql` honoured. A
    keyword/value conninfo string, more than one host, or a query parameter
    libpq does not know (e.g. `?ssl=true`, or a `?schema=` other than
    `public`) disables recall; `?pgbouncer=true`-style pool flags and
    `?schema=public` are ignored, and so are inherited PG* variables.
  * Optionally set CLAUDE_DIR to override the config dir (default: ~/.claude).

If BRAIN_ENABLED is false OR DATABASE_URL is unset, the hook is a clean
no-op and exits 0. It also skips short messages (<20 chars) and greetings.
Non-fatal everywhere: exits 0 on any error.
"""

import importlib.util
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

# ── Config ────────────────────────────────────────────────────────────────
MAX_RESULTS = 2
OBSERVATION_CLIP_CHARS = 400  # fetched per memory; rendering trims further
SNIPPET_MAX = 200  # characters shown per memory in the reminder
NAME_SNIPPET_MAX = 80  # characters shown of a memory's name
LABEL_SNIPPET_MAX = 40  # characters shown of its tier and type
MIN_MESSAGE_LENGTH = 20

BRAIN_ENABLED = os.environ.get("BRAIN_ENABLED", "false").lower() == "true"
CLAUDE_DIR = Path(os.environ.get("CLAUDE_DIR", str(Path.home() / ".claude")))


def resolve_connection_string() -> str | None:
    """Return the Postgres connection string for your memory store, or None.

    Read from the DATABASE_URL environment variable. There is no hardcoded
    host, project, or database name — point it at whatever backend you run.
    """
    env_url = os.environ.get("DATABASE_URL", "").strip()
    return env_url or None


def _load_psql_env() -> Callable[[str], dict[str, str] | None]:
    """Load psql_env from the kit's hooks/common.py by file path.

    By path, not via sys.path, so nothing in hooks/ can shadow another module.
    `make install` keeps the tree, so ../common.py exists installed too.
    """
    path = Path(__file__).resolve().parent.parent / "common.py"
    spec = importlib.util.spec_from_file_location("_craft_kit_common", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.psql_env


try:
    psql_env = _load_psql_env()
except Exception as e:  # deliberately broad: missing, truncated or broken
    # Fail CLOSED: with no way to keep the URL out of argv, query nothing.
    psql_env = None
    print(f"[recall] common.psql_env unavailable, recall disabled: {type(e).__name__}", file=sys.stderr)


def _parse_rows(stdout: str) -> list[dict]:
    """Parse one JSON object per line into memory dicts.

    Unparseable or non-object lines are reported on stderr and skipped, so one
    bad row never discards the batch and never vanishes silently.
    """
    memories = []
    for line in stdout.strip().splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as e:
            # Error and length only: the row itself is memory content.
            print(f"[recall] unparseable row ({len(line)} chars): {e.msg}", file=sys.stderr)
            continue
        if not isinstance(row, dict):
            print(f"[recall] non-object row skipped ({type(row).__name__})", file=sys.stderr)
            continue
        # str(): a non-string JSON value must not break rendering later.
        memories.append({
            "name": str(row.get("name") or ""),
            "type": str(row.get("type") or "unknown"),
            "observations": str(row.get("observations") or ""),
            "tier": str(row.get("tier") or "unknown"),
        })
    return memories

STOPWORDS = frozenset({
    "a", "an", "the", "is", "are", "was", "were", "be", "been", "being",
    "have", "has", "had", "do", "does", "did", "will", "would", "could",
    "should", "may", "might", "shall", "can", "need", "must",
    "i", "me", "my", "we", "our", "you", "your", "he", "she", "it",
    "they", "them", "their", "this", "that", "these", "those",
    "and", "but", "or", "nor", "not", "so", "if", "then", "than",
    "to", "of", "in", "on", "at", "by", "for", "with", "from",
    "up", "out", "about", "into", "over", "after", "before",
    "what", "which", "who", "whom", "how", "when", "where", "why",
    "all", "each", "every", "both", "few", "more", "most", "some",
    "any", "no", "just", "also", "very", "too", "quite", "rather",
    "hello", "hi", "hey", "thanks", "thank", "please", "yes", "ok", "okay", "sure", "right", "well", "let", "lets", "want",
    "like", "make", "use", "get", "go", "see", "look", "check",
    "know", "think", "try", "give", "take", "come", "say", "tell",
})

GREETING_PATTERN = re.compile(
    r"^\s*(hi|hello|hey|good morning|good afternoon|good evening|"
    r"goodbye|bye)\s*[!.?]*\s*$",
    re.IGNORECASE,
)


def extract_keywords(text: str) -> list[str]:
    """Extract meaningful keywords from user message."""
    cleaned = re.sub(r"[^\w\s-]", " ", text.lower())
    words = cleaned.split()
    keywords = [w for w in words if w not in STOPWORDS and len(w) > 2]
    return keywords[:8]


def sanitize_keyword(keyword: str) -> str:
    """Strip anything non-alphanumeric to prevent SQL injection."""
    return re.sub(r"[^a-z0-9]", "", keyword)


def _sanitized(keywords: list[str]) -> list[str]:
    """Keywords safe to interpolate into the tsquery, empties dropped."""
    return [k for k in (sanitize_keyword(w) for w in keywords) if k]


def render_snippet(text: str, max_chars: int = SNIPPET_MAX) -> str:
    """Collapse a memory field to one line for the context reminder.

    JSON rows carry newlines intact; left in, one memory would spread over
    several lines of the reminder, and could even mimic another bullet.
    """
    flat = " ".join((text or "").split())
    return flat if len(flat) <= max_chars else flat[:max_chars] + "…"


def build_query_sql(keywords: list[str]) -> str:
    """Build the recall SQL, returning one JSON object per row.

    row_to_json keeps field content (newlines, tabs, quotes) from breaking the
    record boundary; a tab-separated row with a newline in its observations
    split into fragments that no longer parsed as rows. Keywords are ORed:
    requiring every term in one memory matches almost nothing on a real prompt,
    and ts_rank picks the best of the wider candidate set.

    Precondition: at least one keyword survives `_sanitized` (callers check).
    """
    tsquery = " | ".join(_sanitized(keywords))
    tv = "to_tsvector('english', COALESCE(name, '') || ' ' || COALESCE(observations, ''))"
    tq = f"to_tsquery('english', '{tsquery}')"
    return (
        "SELECT row_to_json(t) FROM ("
        f"SELECT name, type, LEFT(observations, {OBSERVATION_CLIP_CHARS}) AS observations, tier "
        f"FROM entities WHERE {tv} @@ {tq} "
        f"ORDER BY ts_rank({tv}, {tq}) DESC "
        f"LIMIT {MAX_RESULTS}"
        ") t;"
    )


def query_memories(keywords: list[str]) -> list[dict]:
    """Query the configured memory store for relevant memories.

    Uses `psql` against DATABASE_URL, with the connection details passed in
    the environment, never in argv. Returns [] when no backend is configured,
    the URL can't be parsed, or the query fails — the hook is best-effort.
    """
    if not _sanitized(keywords):
        return []

    conn = resolve_connection_string()
    if not conn or psql_env is None:
        return []
    env = psql_env(conn)
    if env is None:
        # Fail closed: never fall back to putting the URL in argv.
        print("[recall] skipped: unusable connection string", file=sys.stderr)
        return []

    try:
        # -X skips ~/.psqlrc, whose settings could add lines to stdout.
        result = subprocess.run(
            ["psql", "-X", "-t", "-A", "-c", build_query_sql(keywords)],
            capture_output=True, text=True, errors="replace", timeout=5, env=env,
        )
        if result.returncode == 0:
            return _parse_rows(result.stdout)
        # stderr can echo the host but never the password (it is in
        # PGPASSWORD, not argv), so it is safe and useful to surface.
        print(
            f"[recall] psql failed rc={result.returncode}: {result.stderr.strip()[:200]}",
            file=sys.stderr,
        )
    except Exception as e:
        print(f"[recall] psql raised: {type(e).__name__}", file=sys.stderr)
    return []


def main() -> None:
    # Default OFF — clean no-op unless explicitly enabled with a backend.
    if not BRAIN_ENABLED or not resolve_connection_string():
        return

    hook_data = {}
    try:
        raw = sys.stdin.read()
        if raw.strip():
            hook_data = json.loads(raw)
    except Exception:
        return

    prompt = hook_data.get("prompt", "")

    if len(prompt.strip()) < MIN_MESSAGE_LENGTH:
        return
    if GREETING_PATTERN.match(prompt):
        return

    keywords = extract_keywords(prompt)
    if not keywords:
        return

    memories = query_memories(keywords)
    if not memories:
        return

    lines = ["Relevant memories from your knowledge base:"]
    for m in memories:
        lines.append(
            f"- [{render_snippet(m['tier'], LABEL_SNIPPET_MAX)}] "
            f"{render_snippet(m['name'], NAME_SNIPPET_MAX)} "
            f"({render_snippet(m['type'], LABEL_SNIPPET_MAX)}): "
            f"{render_snippet(m['observations'])}"
        )

    # JSON rather than plain stdout: the model gets the same text either way,
    # and tools that read hook JSON (such as Claude Code mods) can show it too.
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "UserPromptSubmit",
        "additionalContext": "\n".join(lines),
    }}))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.exit(0)
