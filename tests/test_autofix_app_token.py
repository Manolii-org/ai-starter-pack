"""A configured automation App can only issue publication credentials."""

from pathlib import Path

import pytest
import yaml


WORKFLOWS = Path(__file__).resolve().parents[1] / ".github/workflows"
PIN = "actions/create-github-app-token@64ab729a6294000f5aa4a4bc0b73d1f32bc45510"
PRIVATE_KEY = "GH_AUTOMATION_APP_PRIVATE_KEY"


def workflow(name):
    return yaml.safe_load((WORKFLOWS / name).read_text())


@pytest.mark.parametrize(
    ("variant", "existing_secret", "caller"),
    [
        ("standalone", "MN_GH_AUTOMATION_TOKEN", "pr-autofix-loop.yml"),
        ("reusable", "GH_PAT", "pr-autofix-loop-reusable.yml"),
    ],
)
def test_app_mint_runs_only_for_an_admitted_repository_publication(
    variant, existing_secret, caller,
):
    execution = workflow("pr-autofix-execution-reusable.yml")
    call = execution.get("on", execution.get(True))["workflow_call"]
    assert call["secrets"][PRIVATE_KEY]["required"] is False
    publisher = execution["jobs"][f"{variant}_publisher"]
    editor = execution["jobs"][f"{variant}_editor"]
    steps = publisher["steps"]
    ids = [step.get("id") for step in steps]
    assert ids.count("github-app") == 1
    custody_index, mint_index, publish_index = map(ids.index, ("custody_publish", "github-app", "publish"))
    assert custody_index < mint_index < publish_index
    mint, publish = steps[mint_index], steps[publish_index]

    assert PIN == mint["uses"]
    admission = publish["env"]["PUBLICATION_ADMITTED"].removeprefix("${{").removesuffix("}}").strip()
    assert " ".join(mint["if"].split()) == (
        "vars.GH_AUTOMATION_APP_ID != '' && github.event.repository.name != '' "
        "&& format('{0}/{1}', github.repository_owner, github.event.repository.name) == github.repository "
        f"&& {' '.join(admission.split())}"
    )
    assert mint["with"] == {
        "app-id": "${{ vars.GH_AUTOMATION_APP_ID }}",
        "private-key": "${{ secrets.GH_AUTOMATION_APP_PRIVATE_KEY }}",
        "owner": "${{ github.repository_owner }}",
        "repositories": "${{ github.event.repository.name }}",
        "permission-contents": "write",
    }
    assert PRIVATE_KEY not in yaml.safe_dump(editor)
    assert "actions/create-github-app-token@" not in yaml.safe_dump(editor)
    assert PRIVATE_KEY not in yaml.safe_dump(publish)
    assert workflow(caller)["jobs"]["autofix"]["secrets"][PRIVATE_KEY] == (
        "${{ secrets.GH_AUTOMATION_APP_PRIVATE_KEY }}"
    )

    # A missing App token reaches the existing held-publication receipt path.
    # The original writer is eligible only when no App is configured.
    assert mint["continue-on-error"] is True
    assert publish["env"]["PUBLISH_TOKEN"] == (
        "${{ steps.github-app.outputs.token || "
        f"(vars.GH_AUTOMATION_APP_ID == '' && secrets.{existing_secret}) || '' }}}}"
    )
