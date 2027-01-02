"""Pack-only guards over `plugin/manolii-framework/` — never shipped.

`plugin/**` is a build artifact that copier.yml `_exclude`s from every rendered
instance, so assertions about it can only hold in this repository. This module
is excluded too, which is what makes those assertions safe to state
unconditionally.

It exists because the alternative did not work. Keeping these checks in the
shipped test modules meant guessing at runtime whether the checkout was the
source pack or a consumer, and every filename-based signal tried was defeated by
a legitimate consumer shape:

  * `copier.yml` present      — a destination that is itself a Copier template
                                has its own; `_exclude` only stops OURS being
                                copied.
  * `.copier-answers.yml` absent — the prebuilt release zip ships without one by
                                design: README-STARTER-PACK.md.jinja:353
                                ("Copier updates for zip-based installs"),
                                :355 "The prebuilt release zip intentionally
                                ships **without** `.copier-answers.yml`".
  * `pack.manifest.yml` present — rendered consumers are told by their own
                                shipped README that feature flags live in a file
                                of exactly that name
                                (README-STARTER-PACK.md.jinja:30).
  * all three together        — a Copier-template repo that adopted the pack via
                                the zip flow has precisely that shape.

Cite the `.jinja`, not the 4-line `README-STARTER-PACK.md` beside it. The
basename means two different things depending on where you are standing, which
is what makes it easy to cite wrongly:

  * in THIS repo, `README-STARTER-PACK.md` is a 4-line License stub, and
    `README-STARTER-PACK.md.jinja` is the template (real Jinja — line 3 holds
    `{{ATTRIBUTION_LINE}}`);
  * in a consumer, the `.jinja` is absent and `README-STARTER-PACK.md` is what
    Copier rendered FROM it.

So the template is the authoritative source for the README a consumer receives
— not a file they get — and it is the only place the quoted text exists.

A false positive there is not cosmetic: it drops a CONSUMER into the pack-only
branch and fails their suite over `plugin/` paths they were never meant to have.
Excluding the file removes the question instead of answering it — the assertions
are simply absent from a consumer's checkout, so no marker can misfire.

The shipped modules keep every consumer-relevant assertion (`tests/
test_deprecated_agent_routing.py` for the `.claude/` routing surface, `tests/
test_run_judge_review_lookup.py` for the pagination and author-authentication
regressions on the `scripts/run-judge.py` they actually run).
"""
from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_ROOT = ROOT / "plugin" / "manolii-framework"


def test_plugin_routing_copy_does_not_route_the_deleted_review_agent() -> None:
    """The task keyword ``review`` may remain, but it must not be an agent id."""
    path = PLUGIN_ROOT / "data" / "model-routing.json"
    assert path.is_file(), f"pack-owned routing surface missing: {path}"

    routing = json.loads(path.read_text(encoding="utf-8"))
    assert "review" not in routing["agent_routing"], path
    assert "review" not in routing["dispatch_restricted_agents"], path
    assert "review" in routing["overrides"]["escalate_to_standard"], path


def test_plugin_agents_dispatch_reviews_to_the_supported_agent() -> None:
    """The plugin agent surface must direct reviews to the supported agent."""
    agents_dir = PLUGIN_ROOT / "agents"
    assert agents_dir.is_dir(), f"pack-owned agent surface missing: {agents_dir}"
    assert not (agents_dir / "review.md").exists(), agents_dir

    generate = (agents_dir / "generate.md").read_text(encoding="utf-8")
    assert "route to `review-internal` agent" in generate, agents_dir
    assert "route to `review` agent" not in generate, agents_dir


def test_plugin_judge_copy_is_in_sync() -> None:
    """The pack ships two copies of run-judge.py; fixing one only is a silent regression.

    Fail-closed on absence: both copies are committed here, so a deleted or
    renamed one is the regression this guard exists to catch — not a reason to
    skip.
    """
    plugin_copy = PLUGIN_ROOT / "scripts" / "run-judge.py"
    assert plugin_copy.is_file(), f"pack-owned judge copy missing: {plugin_copy}"

    assert (ROOT / "scripts" / "run-judge.py").read_text() == plugin_copy.read_text(), (
        "scripts/run-judge.py and the plugin copy have drifted"
    )


def test_component_map_distribution_has_no_drift() -> None:
    for prefix in ("plugin/manolii-framework", "registry/platform/framework"):
        assert (ROOT / prefix / "scripts/ci/component_map.py").read_bytes() == (
            ROOT / "scripts/ci/component_map.py"
        ).read_bytes()
        assert (ROOT / prefix / "schemas/component-map.v1.schema.json").read_bytes() == (
            ROOT / "schemas/component-map.v1.schema.json"
        ).read_bytes()
        assert (ROOT / prefix / ".github/actions/component-impact/action.yml").read_bytes() == (
            ROOT / ".github/actions/component-impact/action.yml"
        ).read_bytes()


def test_review_evidence_and_companion_ship_without_drift():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    for prefix in ("plugin/manolii-framework", "registry/platform/framework"):
        assert (root / prefix / "scripts/ci/review_evidence.py").read_bytes() == (root / "scripts/ci/review_evidence.py").read_bytes()
        assert (root / prefix / "skills/autonomy-follow-through/review-evidence.md").read_bytes() == (root / ".claude/skills/autonomy-follow-through/review-evidence.md").read_bytes()
        assert (root / prefix / "skills/autonomy-follow-through/SKILL.md").read_bytes() == (root / ".claude/skills/autonomy-follow-through/SKILL.md").read_bytes()


def test_exact_release_subject_and_contract_are_present_in_each_distribution():
    for prefix in ("plugin/manolii-framework", "registry/platform/framework"):
        runtime = ROOT / prefix / "scripts/lib/release_subject.py"
        contract = ROOT / prefix / "docs/agent-release-experience.md"
        assert runtime.is_file() and contract.is_file()
        assert runtime.read_bytes() == (ROOT / "scripts/lib/release_subject.py").read_bytes()
        assert contract.read_bytes() == (ROOT / "docs/agent-release-experience.md").read_bytes()
        assert 'SCHEMA = "agent-release-subject/v1"' in runtime.read_text()
        assert '"execution_authorized": False' in runtime.read_text()
        assert "Shipping the helper alone is preparation" in contract.read_text()


def test_plugin_ships_the_gha_secrets_guard_as_its_own_pre_tool_hook() -> None:
    """The contract guard is a separate hook entry and module, bundled with its checker."""
    hooks = json.loads((PLUGIN_ROOT / "hooks" / "hooks.json").read_text())["hooks"]["PreToolUse"]
    entries = [
        g for g in hooks
        if any("scripts/gha_secrets_guard.py" in h["command"] for h in g["hooks"])
    ]
    assert len(entries) == 1 and entries[0]["matcher"] == "Bash|mcp__.*"
    # The existing routing/path guard entry is untouched and still runs the original hook.
    assert any("scripts/pre-tool-use.py" in h["command"] for g in hooks for h in g["hooks"])
    for name in ("gha_secrets_guard.py", "check_gha_secret_contract.py"):
        assert (PLUGIN_ROOT / "scripts" / name).read_text() == (ROOT / "scripts" / name).read_text()
    assert (PLUGIN_ROOT / "schemas" / "gha-secrets.schema.json").is_file()


def test_gha_secrets_guard_is_wired_without_touching_the_existing_pre_tool_hook() -> None:
    """Canonical settings template: its own entry, the original hook command unchanged."""
    jinja = (ROOT / ".claude" / "settings.json.jinja").read_text()
    assert "python3 scripts/gha_secrets_guard.py" in jinja
    assert "python3 scripts/pre-tool-use.py" in jinja
    assert "gha_secrets_guard" not in (ROOT / "scripts" / "pre-tool-use.py").read_text()


def test_reviewed_merge_upgrade_reaches_both_marketplace_names() -> None:
    """A source update alone leaves an installed 2.1.0 plugin in the cache."""
    marketplace = json.loads((ROOT / ".claude-plugin/marketplace.json").read_text(encoding="utf-8"))
    entries = {item["name"]: item for item in marketplace["plugins"]}
    versions = set()
    for name in ("framework", "manolii-framework"):
        entry = entries[name]
        source = ROOT / entry["source"]
        manifest = json.loads((source / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))
        assert manifest["name"] == name
        versions.add(manifest["version"])
        assert (source / "scripts/agent-merge.py").read_bytes() == (ROOT / "scripts/agent-merge.py").read_bytes()
        watch = (source / "commands/watch-pr.md").read_text(encoding="utf-8")
        assert "GitHub-confirmed merge or closure" in watch
    assert len(versions) == 1
    # v2.13.0 was released from code that advertises 2.1.0, so its number is taken.
    assert tuple(map(int, versions.pop().split("."))) > (2, 13, 0)


def test_new_projects_ask_for_the_framework_version_the_registry_ships() -> None:
    """A stale version here makes the first resolve fail closed in every new project."""
    shipped = json.loads(
        (ROOT / "registry/platform/framework/.claude-plugin/plugin.json").read_text()
    )["version"]
    for source in ("ai-manifest.yaml.jinja", "ai-manifest.yaml", "docs/registry.md"):
        asked = re.findall(
            r'^\s*- plugin: platform/framework\n\s*ref: "([^"]+)"', (ROOT / source).read_text(), re.M
        )
        assert asked == [shipped], source
