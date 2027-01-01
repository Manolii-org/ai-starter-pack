"""Specialist API prompts must state the no-tool evidence boundary.

Observed hosted failure: docs-fact-check received a skill body requiring Read,
Grep and Bash while the API runner supplied no such tools. It returned prose
instead of findings JSON, producing an api_error skip marker rather than a
bounded missing-context result or a completed review.
"""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "run_specialists_no_tool", ROOT / "scripts/run-specialists.py"
)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def test_api_system_prompt_states_no_tool_boundary():
    rendered = MODULE._api_system_prompt("# Skill body\nUse Read and Bash.")

    assert "no filesystem, Bash, MCP, or file-write tools are available" in rendered
    assert "supplied diff and PR metadata are the complete evidence" in rendered
    assert "not prerequisites for this no-tool pass" in rendered
    assert "Do not claim inspection beyond the supplied evidence" in rendered
    assert '"findings": []' in rendered
    assert '"skipped": "missing_context"' in rendered
    assert '"source" set to the calling skill name' in rendered
    assert rendered.endswith("# Skill body\nUse Read and Bash.")


def test_invoke_skill_uses_no_tool_prompt_for_api_call(monkeypatch, tmp_path):
    sent = []

    monkeypatch.setattr(
        MODULE,
        "_load_skill",
        lambda name: ({"model": "haiku", "max_tokens": 800}, "# Skill body\nUse Read and Bash."),
    )
    monkeypatch.setattr(MODULE, "_review_mode", lambda: "direct")
    monkeypatch.setattr(MODULE, "_subscription_required", lambda: False)
    monkeypatch.setattr(
        MODULE,
        "_endpoint",
        lambda direct=False, role=None: ("proxy-key", "https://proxy.example/v1/messages", False),
    )
    monkeypatch.setattr(MODULE, "require_direct_llm_admission", lambda *args, **kwargs: None)
    monkeypatch.delenv("CLIENT_AI_POLICY", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)

    def fake_call_api(system_prompt, user_message, model, max_tokens, **kwargs):
        sent.append((system_prompt, user_message, model, max_tokens, kwargs))
        return json.dumps({"source": "scope-adherence", "findings": []})

    monkeypatch.setattr(MODULE, "_call_api", fake_call_api)

    skill, error = MODULE._invoke_skill("scope-adherence", "diff --git a/x b/x\n", tmp_path)

    assert error is None
    assert skill == "scope-adherence"
    assert len(sent) == 1
    system_prompt = sent[0][0]
    assert system_prompt.startswith(MODULE.NO_TOOL_API_PREAMBLE)
    assert "# Skill body\nUse Read and Bash." in system_prompt
    assert (tmp_path / "scope-adherence.json").exists()


def test_missing_context_response_is_preserved_not_demoted_to_api_error(monkeypatch, tmp_path):
    monkeypatch.setattr(
        MODULE,
        "_load_skill",
        lambda name: ({"model": "haiku", "max_tokens": 800}, "# Skill body\nUse Read and Bash."),
    )
    monkeypatch.setattr(MODULE, "_review_mode", lambda: "direct")
    monkeypatch.setattr(MODULE, "_subscription_required", lambda: False)
    monkeypatch.setattr(
        MODULE,
        "_endpoint",
        lambda direct=False, role=None: ("proxy-key", "https://proxy.example/v1/messages", False),
    )
    monkeypatch.setattr(MODULE, "require_direct_llm_admission", lambda *args, **kwargs: None)
    monkeypatch.delenv("CLIENT_AI_POLICY", raising=False)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)

    def fake_call_api(system_prompt, user_message, model, max_tokens, **kwargs):
        return json.dumps(
            {"source": "scope-adherence", "findings": [], "skipped": "missing_context"}
        )

    monkeypatch.setattr(MODULE, "_call_api", fake_call_api)

    skill, error = MODULE._invoke_skill("scope-adherence", "diff --git a/x b/x\n", tmp_path)

    assert error is None
    assert skill == "scope-adherence"
    artifact = json.loads((tmp_path / "scope-adherence.json").read_text())
    assert artifact["source"] == "scope-adherence"
    assert artifact["findings"] == []
    assert artifact.get("skipped") == "missing_context"
    # Ensure validation did not kick the response out as api_error.
    assert artifact.get("skipped") != "api_error"
