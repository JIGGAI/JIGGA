"""Workflow preflight: capabilities are checked before a workflow starts, and a
team run reports the worst of its workflow runs (trace_ac4c635ce213)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml

from jigga.cli import main
from jigga.commands.init import init_runtime
from jigga.core.config import load_agents, load_workflows
from jigga.core.io import read_json, read_yaml, write_yaml
from jigga.core.models import AgentConfig, WorkflowConfig
from jigga.runtime.audit import trace_context
from jigga.runtime.preflight import preflight_workflow, required_capabilities, required_inputs
from jigga.runtime.recipes import load_recipe, scaffold_team
from jigga.runtime.team import run_team, team_run_status
from jigga.runtime.validation import validate_configs
from jigga.runtime.workflow import run_workflow
from jigga.runtime.workflow_engine import load_run, resume_run

REPO = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).parent / "fixtures" / "workflow_integrity"
TEAM = "engineering-team"


def _events(paths) -> list[dict[str, Any]]:
    path = paths.logs / "events.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()] if path.exists() else []


def _types(paths) -> list[str]:
    return [e["type"] for e in _events(paths)]


def _agent(agent_id: str, *tools: str) -> AgentConfig:
    return AgentConfig(id=agent_id, name=agent_id, role="r", tools=list(tools))


def _wf(**doc: Any) -> WorkflowConfig:
    return WorkflowConfig.from_dict({"id": "wf", "name": "wf", **doc})


def _engineering_home(tmp_path: Path, recipe: str = "seven-development-team.md"):
    paths = init_runtime(tmp_path)
    scaffold_team(paths.home, load_recipe(REPO / "examples" / "recipes" / recipe), team_id=TEAM,
                  agents_dir=paths.agents, teams_dir=paths.teams, workflows_dir=paths.workflows)
    return paths


@pytest.fixture
def fake_model(monkeypatch):
    """A model that answers every typed llm node with valid JSON. Never a real call."""
    from jigga.runtime.model_router import ModelCallResult

    def _call(_home, _logs, request):
        _call.prompts.append("\n".join(item.content for item in request.items))
        body = {"summary": "changed x", "verification": "run pytest", "verdict": "PASS: 12 passed"}
        return ModelCallResult(status="ok", provider="fake", model="fake", content=json.dumps(body),
                               dry_run=False)

    _call.prompts = []
    monkeypatch.setattr("jigga.runtime.handlers.call_model", _call)
    return _call


def _strip(paths, agent_id: str, action: str) -> None:
    path = paths.agents / f"{agent_id}.yaml"
    doc = read_yaml(path)
    doc["tools"] = [tool for tool in doc.get("tools") or [] if tool != action]
    write_yaml(path, doc)


# --- unit: what a workflow needs ------------------------------------------


def test_required_capabilities_include_implied_llm_actions() -> None:
    wf = _wf(nodes=[
        {"id": "a", "type": "llm", "agent": "dev"},
        {"id": "b", "type": "tool", "agent": "dev", "action": "tickets.list"},
        {"id": "c", "type": "human_approval"},
        {"id": "d", "type": "writeback", "input": {"path": "workspaces/x"}},
    ])
    assert required_capabilities(wf) == {"dev": ["draft_with_model", "tickets.list"]}


def test_missing_grant_is_a_violation_naming_agent_step_and_action() -> None:
    wf = _wf(nodes=[{"id": "summarize", "type": "llm", "agent": "dev"}])
    verdict = preflight_workflow(wf, {"dev": _agent("dev", "filesystem.read_file")}, None)
    assert not verdict["ok"]
    [violation] = verdict["violations"]
    assert violation["code"] == "capability_missing"
    assert violation["agent"] == "dev" and violation["step"] == "summarize"
    assert violation["missing"] == ["draft_with_model"]
    assert "agents/dev.yaml" in violation["remediation"]


def test_granted_workflow_passes() -> None:
    wf = _wf(nodes=[{"id": "summarize", "type": "llm", "agent": "dev"}])
    assert preflight_workflow(wf, {"dev": _agent("dev", "draft_with_model")}, None)["ok"]


def test_optional_step_violation_is_only_a_warning() -> None:
    wf = _wf(nodes=[{"id": "nice", "type": "llm", "agent": "dev", "optional": True}])
    verdict = preflight_workflow(wf, {"dev": _agent("dev")}, None)
    assert verdict["ok"] and verdict["warnings"][0]["step"] == "nice"


def test_missing_required_agent_is_a_violation() -> None:
    wf = _wf(nodes=[{"id": "a", "type": "llm", "agent": "ghost"}])
    assert preflight_workflow(wf, {}, None)["violations"][0]["code"] == "agent_missing"


def test_required_input_must_be_supplied() -> None:
    wf = _wf(inputs={"ticket": {"required": True}, "note": {"required": False}},
             nodes=[{"id": "a", "type": "llm", "agent": "dev"}])
    agents = {"dev": _agent("dev", "draft_with_model")}
    assert required_inputs(wf) == ["ticket"]
    missing = preflight_workflow(wf, agents, None, trigger={})
    assert missing["violations"][0]["code"] == "input_missing"
    assert preflight_workflow(wf, agents, None, trigger={"ticket": "task_1"})["ok"]


def test_validate_warns_about_a_workflow_its_agents_cannot_run() -> None:
    wf = _wf(nodes=[{"id": "a", "type": "llm", "agent": "dev"}])
    problems = validate_configs({"dev": _agent("dev")}, {}, {"wf": wf})
    assert any(p.startswith("warning: workflow wf: step a:") and "draft_with_model" in p for p in problems)


# --- integration: missing draft_with_model blocks before execution ---------


def test_missing_draft_with_model_blocks_before_any_node_or_model_call(tmp_path: Path) -> None:
    paths = _engineering_home(tmp_path)
    _strip(paths, f"{TEAM}-dev", "draft_with_model")
    record = run_workflow(paths, "ship_a_change", trigger={"ticket": "task_x"})

    assert record["status"] == "blocked"
    blocked = record["blocked"]
    assert blocked["code"] == "capability_missing"
    assert blocked["agent_id"] == f"{TEAM}-dev"
    assert blocked["missing_capabilities"] == ["draft_with_model"]
    assert blocked["failed_step"] == "summarize_change"
    assert blocked["workflow_id"] == "ship_a_change" and blocked["run_id"] == record["id"]
    assert blocked["blocked_at"] and blocked["remediation"] and "workflow resume" in blocked["next_action"]
    # Nothing executed: no node started, no model call made.
    types = _types(paths)
    assert "workflow.node.started" not in types
    assert not any(t.startswith("model.call") for t in types)
    assert {s["status"] for s in record["nodes"].values()} == {"pending"}
    # Durable: the BLOCKED verdict is on disk, and the event points at it.
    assert read_json(Path(record["run_dir"]) / "run.json")["status"] == "blocked"
    [event] = [e for e in _events(paths) if e["type"] == "workflow.preflight.rejected"]
    assert event["status"] == "blocked" and event["details"]["run_id"] == record["id"]


def test_blocked_run_resumes_once_the_grant_is_added(tmp_path: Path, grant, fake_model) -> None:
    paths = _engineering_home(tmp_path)
    _strip(paths, f"{TEAM}-dev", "draft_with_model")
    record = run_workflow(paths, "ship_a_change", trigger={"ticket": "task_x"})
    still = resume_run(paths, record["id"])
    assert still["status"] == "blocked" and "workflow.resume.refused" in _types(paths)

    grant(paths, f"{TEAM}-dev", "draft_with_model")
    resumed = resume_run(paths, record["id"])
    # Both llm nodes ran on the (fake) model; the run is now parked on the
    # human approval gate — progress, not a false completion.
    assert resumed["status"] == "awaiting_approval"
    assert resumed["nodes"]["summarize_change"]["status"] == "done"
    assert resumed["resumed_from"]["code"] == "capability_missing"


def test_code_change_workflow_without_a_ticket_is_refused(tmp_path: Path) -> None:
    paths = _engineering_home(tmp_path)
    record = run_workflow(paths, "ship_a_change")
    assert record["status"] == "blocked"
    assert record["blocked"]["code"] == "input_missing"
    assert "--ticket" in record["blocked"]["remediation"]


def test_cli_workflow_run_exits_nonzero_when_blocked_and_accepts_a_ticket(tmp_path: Path, capsys,
                                                                          fake_model) -> None:
    paths = _engineering_home(tmp_path)
    assert main(["--home", str(paths.home), "workflow", "run", "ship_a_change"]) == 1
    assert '"blocked"' in capsys.readouterr().out
    assert main(["--home", str(paths.home), "workflow", "run", "ship_a_change", "--ticket", "task_1"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["status"] == "awaiting_approval" and out["trigger"]["ticket"] == "task_1"
    # The ticket reaches the model: the summarize prompt carries it.
    assert "## ticket\ntask_1" in fake_model.prompts[0]
    # …and QA sees the change it is judging, not the literal "${change_summary}".
    assert "${change_summary}" not in fake_model.prompts[1] and "changed x" in fake_model.prompts[1]


def test_shipped_ship_a_change_completes_after_approval(tmp_path: Path, fake_model) -> None:
    """On main the `record` writeback pointed outside workspaces/ and failed on
    every run, after the human had approved: the workflow could never complete."""
    from jigga.runtime.approvals import resolve
    from jigga.runtime.workflow_engine import advance_run

    paths = _engineering_home(tmp_path)
    record = run_workflow(paths, "ship_a_change", trigger={"ticket": "task_1"})
    assert record["status"] == "awaiting_approval"
    resolve(paths.approvals, record["nodes"]["approve_pr"]["approval_code"], approved=True)
    done = advance_run(paths, load_run(paths, record["id"]))
    assert done["status"] == "completed", done["nodes"]["record"]
    written = paths.home / "workspaces" / TEAM / "notes" / "last-shipped-change.md"
    assert json.loads(written.read_text())["summary"] == "changed x"


# --- team runs report honestly ----------------------------------------------


def test_team_run_status_is_the_worst_workflow_status() -> None:
    assert team_run_status([]) == "completed"
    assert team_run_status([{"status": "completed"}]) == "completed"
    assert team_run_status([{"status": "completed"}, {"status": "blocked"}]) == "blocked"
    assert team_run_status([{"status": "blocked"}, {"status": "failed"}]) == "failed"
    assert team_run_status([{"status": "running"}]) == "in_progress"
    assert team_run_status([{"status": "awaiting_approval"}]) == "awaiting_approval"
    assert team_run_status([{"status": "mystery"}]) == "failed"


def test_team_run_carries_the_brief_and_ticket_into_the_workflow(tmp_path: Path, fake_model) -> None:
    paths = _engineering_home(tmp_path)
    team_doc = read_yaml(paths.teams / f"{TEAM}.yaml")
    team_doc.setdefault("routing", {})["default_assignee"] = f"{TEAM}-lead"
    write_yaml(paths.teams / f"{TEAM}.yaml", team_doc)

    record = run_team(paths, TEAM, brief="Fix the flaky login test\nAcceptance: CI green 3x")
    [task] = record["created_tasks"]
    assert task["title"] == "Fix the flaky login test"
    assert "Acceptance: CI green 3x" in task["description"]
    [wf] = record["workflow_runs"]
    assert wf["trigger"]["ticket"] == task["id"] and wf["trigger"]["brief"].startswith("Fix the flaky")
    assert record["status"] == "awaiting_approval"
    assert "team.run.incomplete" in _types(paths) and "team.run.completed" not in _types(paths)


def test_team_run_cli_exit_codes(tmp_path: Path, capsys) -> None:
    paths = _engineering_home(tmp_path)
    _strip(paths, f"{TEAM}-dev", "draft_with_model")
    # Blocked (no ticket → input_missing; and the grant is missing too) → exit 1.
    assert main(["--home", str(paths.home), "team", "run", TEAM]) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "blocked"


# --- regression: trace_ac4c635ce213 -----------------------------------------


def test_regression_trace_ac4c635ce213(tmp_path: Path) -> None:
    """The live incident, replayed against the sanitized fixture.

    Before: the dev manifest lacked `draft_with_model`; `summarize_change`
    failed mid-run; the team run logged `team.run.completed` (ok) and returned a
    workflow run still `running`. After: BLOCKED at preflight, nothing executed,
    and the team run says `blocked` — under the same trace id, so the user-facing
    error and the durable records join up."""
    incident = json.loads((FIXTURES / "trace_ac4c635ce213.json").read_text())
    # The fixture really is the bug: a failed node inside a run reported as running,
    # and a team run that claimed completion.
    assert incident["team_run"]["workflow_runs"][0]["status"] == "running"
    assert incident["team_run"]["workflow_runs"][0]["nodes"]["summarize_change"]["status"] == "failed"
    assert [e["status"] for e in incident["events"] if e["type"] == "team.run.completed"] == ["ok"]

    paths = _engineering_home(tmp_path)
    shutil.copy(FIXTURES / "engineering-team-dev.yaml", paths.agents / f"{TEAM}-dev.yaml")
    team_doc = read_yaml(paths.teams / f"{TEAM}.yaml")
    team_doc.setdefault("routing", {})["default_assignee"] = f"{TEAM}-lead"
    write_yaml(paths.teams / f"{TEAM}.yaml", team_doc)

    with trace_context("trace_ac4c635ce213"):
        record = run_team(paths, TEAM, brief="Turn the systems-audit findings into a fix + PR")

    assert record["status"] == "blocked"
    [wf] = record["workflow_runs"]
    assert wf["status"] == "blocked" and wf["trace_id"] == "trace_ac4c635ce213"
    assert wf["blocked"]["missing_capabilities"] == ["draft_with_model"]
    assert wf["blocked"]["agent_id"] == f"{TEAM}-dev"
    assert record["problems"][0]["next_action"].startswith("Add `draft_with_model`")
    team_events = [e for e in _events(paths) if e["type"].startswith("team.run.")
                   and e["type"] != "team.run.started" and e["type"] != "team.run.without_brief"]
    assert [(e["type"], e["status"]) for e in team_events] == [("team.run.blocked", "blocked")]
    assert all(e["details"].get("trace_id") == "trace_ac4c635ce213" for e in team_events)
    assert "workflow.node.started" not in _types(paths)


# --- the shipped recipes can run what they ship -----------------------------


@pytest.mark.parametrize("recipe", sorted(p.name for p in (REPO / "examples" / "recipes").glob("*.md")))
def test_every_bundled_team_recipe_grants_what_its_workflows_need(tmp_path: Path, recipe: str) -> None:
    loaded = load_recipe(REPO / "examples" / "recipes" / recipe)
    if loaded.kind != "team":
        pytest.skip("not a team recipe")
    paths = init_runtime(tmp_path)
    scaffold_team(paths.home, loaded, team_id="t", agents_dir=paths.agents, teams_dir=paths.teams,
                  workflows_dir=paths.workflows)
    agents = load_agents(paths.agents)
    for workflow in load_workflows(paths.workflows).values():
        verdict = preflight_workflow(workflow, agents, None, check_inputs=False)
        assert verdict["ok"], (workflow.id, verdict["violations"])


def test_yaml_on_key_is_read_even_when_pyyaml_makes_it_true(tmp_path: Path) -> None:
    """`on:` unquoted is the boolean True under YAML 1.1; an error edge must
    still be an error edge."""
    from jigga.runtime.workflow_engine import _edges

    doc = yaml.safe_load("id: w\nname: w\nnodes: [{id: a, type: tool, action: x}, {id: b, type: tool, action: y}]\n"
                         "edges:\n  - {from: a, to: b, on: error}\n")
    assert True in doc["edges"][0]
    assert _edges(WorkflowConfig.from_dict(doc)) == [{"from": "a", "to": "b", "on": "error"}]


def test_error_edge_from_yaml_handles_a_runtime_failure(tmp_path: Path) -> None:
    paths = init_runtime(tmp_path, examples=True)
    (paths.workflows / "handled.yaml").write_text(
        "id: handled\nname: handled\nstatus: active\nnodes:\n"
        "  - {id: bad, type: writeback, input: {path: /etc/jigga-nope, value: x}}\n"
        "  - {id: recover, type: writeback, input: {path: workspaces/demo/recovered.txt, value: ok}}\n"
        "edges:\n  - {from: bad, to: recover, on: error}\n", encoding="utf-8")
    record = run_workflow(paths, "handled")
    assert record["nodes"]["bad"]["status"] == "failed"
    assert record["nodes"]["recover"]["status"] == "done"
    assert record["status"] == "completed"   # the failure was handled by its error edge


def test_a_failed_node_finalizes_the_run_in_the_same_pass(tmp_path: Path) -> None:
    """Skips must propagate to the end of the graph before the run is judged —
    otherwise a failed run reports `running` until later heartbeats finish it."""
    paths = init_runtime(tmp_path, examples=True)
    (paths.workflows / "chain.yaml").write_text(
        "id: chain\nname: chain\nstatus: active\nnodes:\n"
        "  - {id: a, type: writeback, input: {path: /etc/jigga-nope, value: x}}\n"
        "  - {id: b, type: writeback, input: {path: workspaces/demo/b.txt, value: b}}\n"
        "  - {id: c, type: writeback, input: {path: workspaces/demo/c.txt, value: c}}\n"
        "  - {id: d, type: writeback, input: {path: workspaces/demo/d.txt, value: d}}\n"
        "edges:\n  - {from: a, to: b}\n  - {from: b, to: c}\n  - {from: c, to: d}\n", encoding="utf-8")
    record = run_workflow(paths, "chain")
    assert record["status"] == "failed"
    assert [record["nodes"][n]["status"] for n in "abcd"] == ["failed", "skipped", "skipped", "skipped"]
    assert load_run(paths, record["id"])["status"] == "failed"
