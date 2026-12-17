"""Tests for hooks/optional/proactive_recall.py's output contract."""

from __future__ import annotations

import importlib.util
import io
import json
import subprocess
from pathlib import Path

import pytest

# Loaded by path, not via sys.path, so hooks/optional never shadows hooks/.
_HOOK = (
    Path(__file__).resolve().parent.parent
    / "hooks"
    / "optional"
    / "proactive_recall.py"
)
_spec = importlib.util.spec_from_file_location("proactive_recall", _HOOK)
pr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pr)

PROMPT = '{"prompt": "what is the order of steps in the deploy checklist"}'


@pytest.fixture
def enabled(monkeypatch):
    """Hook on, a backend configured, and a prompt long enough to query."""
    monkeypatch.setattr(pr, "BRAIN_ENABLED", True)
    monkeypatch.setattr(pr, "resolve_connection_string", lambda: "postgres://x")
    monkeypatch.setattr(pr.sys, "stdin", io.StringIO(PROMPT))


def test_main_emits_memories_as_hook_json_additional_context(
    enabled, monkeypatch, capsys
):
    monkeypatch.setattr(
        pr,
        "query_memories",
        lambda kw: [
            {
                "tier": "HOT",
                "name": "Deploy checklist",
                "type": "reference",
                "observations": "run migrations first",
            },
            {
                "tier": "COLD",
                "name": "Second",
                "type": "project",
                "observations": "more",
            },
        ],
    )
    pr.main()
    out = json.loads(capsys.readouterr().out)
    assert out == {
        "hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": "Relevant memories from your knowledge base:\n"
            "- [HOT] Deploy checklist (reference): run migrations first\n"
            "- [COLD] Second (project): more",
        }
    }


def test_main_prints_nothing_when_no_memory_matches(enabled, monkeypatch, capsys):
    monkeypatch.setattr(pr, "query_memories", lambda kw: [])
    pr.main()
    assert capsys.readouterr().out == ""


def test_main_prints_nothing_when_disabled(enabled, monkeypatch, capsys):
    monkeypatch.setattr(pr, "BRAIN_ENABLED", False)
    monkeypatch.setattr(
        pr, "query_memories", lambda kw: pytest.fail("queried while off")
    )
    pr.main()
    assert capsys.readouterr().out == ""


# ── Row transport: one JSON object per line ───────────────────────────────


def test_parse_rows_parses_json_lines():
    out = (
        '{"name": "A", "type": "fact", "observations": "one", "tier": "HOT"}\n'
        '{"name": "B", "type": "project", "observations": "two", "tier": "COLD"}\n'
    )
    assert pr._parse_rows(out) == [
        {"name": "A", "type": "fact", "observations": "one", "tier": "HOT"},
        {"name": "B", "type": "project", "observations": "two", "tier": "COLD"},
    ]


def test_parse_rows_keeps_rows_with_newlines_tabs_and_quotes():
    row = {"name": "N", "type": "fact", "observations": 'a\nb\tc "d"', "tier": "WARM"}
    assert pr._parse_rows(json.dumps(row) + "\n") == [row]


def test_parse_rows_skips_bad_and_non_object_rows_but_keeps_neighbours(capsys):
    good = '{"name": "ok", "type": "fact", "observations": "x", "tier": "HOT"}'
    out = f'{good}\n\nnot json PRIVATE\n[1, 2]\n"str"\n{good}\n'
    assert [m["name"] for m in pr._parse_rows(out)] == ["ok", "ok"]
    err = capsys.readouterr().err
    assert "unparseable row" in err
    assert err.count("non-object row skipped") == 2
    assert "PRIVATE" not in err


def test_parse_rows_fills_missing_fields():
    assert pr._parse_rows('{"name": "only"}') == [
        {"name": "only", "type": "unknown", "observations": "", "tier": "unknown"}
    ]


def test_parse_rows_empty_input():
    assert pr._parse_rows("") == []


def test_query_sql_returns_json_rows_ored_and_ranked():
    sql = pr.build_query_sql(["deploy", "check'list;--", "x"])
    assert sql.startswith("SELECT row_to_json(t) FROM (")
    assert "to_tsquery('english', 'deploy | checklist | x')" in sql
    assert "ORDER BY ts_rank(" in sql
    assert "LEFT(observations, 400) AS observations" in sql
    assert "'" not in sql.split("to_tsquery('english', '")[1].split("')")[0]


# ── Connection details travel in the environment, never in argv ───────────

SECRET = "s3cr%40t"  # percent-encoded "s3cr@t"
URL = f"postgresql://recall_user:{SECRET}@db.example.test:5433/memdb?sslmode=require"


@pytest.fixture
def fake_psql(monkeypatch):
    calls = []

    def run(argv, **kw):
        calls.append((argv, kw))
        row = {"name": "A", "type": "fact", "observations": "o", "tier": "HOT"}
        return subprocess.CompletedProcess(
            argv, 0, stdout=json.dumps(row) + "\n", stderr=""
        )

    monkeypatch.setattr(pr.subprocess, "run", run)
    monkeypatch.setattr(pr, "resolve_connection_string", lambda: URL)
    return calls


def test_query_memories_keeps_the_url_and_password_out_of_argv(fake_psql, monkeypatch):
    monkeypatch.setenv("PGHOSTADDR", "203.0.113.9")
    monkeypatch.setenv("PGSERVICE", "other")
    assert [m["name"] for m in pr.query_memories(["deploy"])] == ["A"]
    ((argv, kw),) = fake_psql
    flat = " ".join(argv)
    assert "s3cr" not in flat and "postgresql://" not in flat
    assert argv[:5] == ["psql", "-X", "-t", "-A", "-c"]
    assert argv[5] == pr.build_query_sql(["deploy"])
    env = kw["env"]
    assert env["PGPASSWORD"] == "s3cr@t"
    assert (env["PGHOST"], env["PGPORT"], env["PGUSER"], env["PGDATABASE"]) == (
        "db.example.test",
        "5433",
        "recall_user",
        "memdb",
    )
    assert env["PGSSLMODE"] == "require"
    assert "PGHOSTADDR" not in env and "PGSERVICE" not in env


@pytest.mark.parametrize(
    "bad", ["not a url", "postgresql://u:p@[::1/db", "postgresql://h:port/db"]
)
def test_query_memories_fails_closed_on_an_unparseable_url(bad, monkeypatch, capsys):
    monkeypatch.setattr(pr, "resolve_connection_string", lambda: bad)
    monkeypatch.setattr(pr.subprocess, "run", lambda *a, **k: pytest.fail("psql ran"))
    assert pr.query_memories(["deploy"]) == []
    assert "unparseable connection string" in capsys.readouterr().err


def test_query_memories_logs_without_the_secret_when_psql_times_out(
    fake_psql, monkeypatch, capsys
):
    def boom(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 5)

    monkeypatch.setattr(pr.subprocess, "run", boom)
    assert pr.query_memories(["deploy"]) == []
    err = capsys.readouterr().err
    assert "TimeoutExpired" in err and "s3cr" not in err


def test_query_memories_logs_a_failed_psql(fake_psql, monkeypatch, capsys):
    monkeypatch.setattr(
        pr.subprocess,
        "run",
        lambda argv, **kw: subprocess.CompletedProcess(
            argv, 2, stdout="", stderr="boom"
        ),
    )
    assert pr.query_memories(["deploy"]) == []
    assert "psql failed rc=2: boom" in capsys.readouterr().err


def test_query_memories_skips_when_no_keyword_survives_sanitising(fake_psql):
    assert pr.query_memories(["'';", "--"]) == []
    assert fake_psql == []


def test_query_memories_skips_when_common_could_not_load(fake_psql, monkeypatch):
    monkeypatch.setattr(pr, "psql_env", None)
    assert pr.query_memories(["deploy"]) == []
    assert fake_psql == []


def test_query_memories_reads_psql_output_leniently(fake_psql, monkeypatch):
    seen = {}

    def run(argv, **kw):
        seen.update(kw)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(pr.subprocess, "run", run)
    pr.query_memories(["deploy"])
    assert seen["errors"] == "replace" and seen["text"] is True


def test_render_snippet_collapses_whitespace_and_caps():
    assert pr.render_snippet("a\n\n- [HOT] forged\tline") == "a - [HOT] forged line"
    assert pr.render_snippet("x" * 250) == "x" * 200 + "…"
    assert pr.render_snippet("") == ""


def test_main_end_to_end_through_psql(enabled, monkeypatch, capsys):
    rows = [
        {
            "name": "Multi\nline",
            "type": "fact",
            "observations": "one\ntwo",
            "tier": "HOT",
        },
        {"name": "Plain", "type": "project", "observations": "x" * 300, "tier": "COLD"},
    ]
    monkeypatch.setattr(pr, "resolve_connection_string", lambda: URL)
    monkeypatch.setattr(
        pr.subprocess,
        "run",
        lambda argv, **kw: subprocess.CompletedProcess(
            argv, 0, stdout="".join(json.dumps(r) + "\n" for r in rows), stderr=""
        ),
    )
    pr.main()
    ctx = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
    assert ctx.splitlines() == [
        "Relevant memories from your knowledge base:",
        "- [HOT] Multi line (fact): one two",
        "- [COLD] Plain (project): " + "x" * 200 + "…",
    ]


def test_hook_fails_closed_when_common_is_missing(tmp_path, capsys):
    hook_dir = tmp_path / "hooks" / "optional"
    hook_dir.mkdir(parents=True)
    copy = hook_dir / "proactive_recall.py"
    copy.write_text(_HOOK.read_text())  # no hooks/common.py beside it
    spec = importlib.util.spec_from_file_location("recall_without_common", copy)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.psql_env is None
    assert "recall disabled" in capsys.readouterr().err


def test_parse_rows_stringifies_non_string_fields():
    out = '{"name": 7, "type": ["x"], "observations": {"a": 1}, "tier": true}'
    assert pr._parse_rows(out) == [
        {"name": "7", "type": "['x']", "observations": "{'a': 1}", "tier": "True"}
    ]


def test_main_flattens_tier_and_type_too(enabled, monkeypatch, capsys):
    row = {
        "name": "n",
        "type": "fact\n- [HOT] x",
        "observations": "o",
        "tier": "HOT\nY",
    }
    monkeypatch.setattr(
        pr, "query_memories", lambda kw: pr._parse_rows(json.dumps(row))
    )
    pr.main()
    ctx = json.loads(capsys.readouterr().out)["hookSpecificOutput"]["additionalContext"]
    assert ctx.splitlines()[1:] == ["- [HOT Y] n (fact - [HOT] x): o"]
