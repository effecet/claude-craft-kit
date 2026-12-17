"""Tests for hooks/optional/proactive_recall.py's output contract."""

from __future__ import annotations

import importlib.util
import io
import json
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
