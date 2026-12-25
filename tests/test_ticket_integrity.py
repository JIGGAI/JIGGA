"""Evidence-gated completion, QA-loop escalation that never lands in the
QA-passed lane, and idempotent handoffs/closes."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from jigga.commands.init import init_runtime
from jigga.core.io import write_yaml
from jigga.core.models import AgentConfig, Task, WorkflowStep
from jigga.runtime.capabilities import bundled_capabilities
from jigga.runtime.completion import (
    CompletionEvidenceError,
    check_completion,
    evidence_required,
    merge_evidence,
    validate_evidence,
)
from jigga.runtime.handlers import _tickets_handler
from jigga.runtime.handoff_loop import handoff_idempotency_key, handoff_limits
from jigga.runtime.runtime_context import RuntimeContext
from jigga.runtime.tasks import create_task, find_task, set_task_state, update_task

PIPELINE_TRANSITIONS = {
    "rules": [
        {"from": "lead", "to": "dev", "lane": "in-progress"},
        {"from": "dev", "to": "test", "lane": "testing"},
        {"from": "test", "to": "dev", "lane": "in-progress"},
        {"from": "test", "to": "lead", "lane": "ready-for-pr"},
    ],
    "bounce_lane": "backlog",
}

GOOD_EVIDENCE = {
    "branch": "fix/login-flake",
    "commit_sha": "3f2a9c1d0b7e",
    "pushed": True,
    "tests": {"command": "pytest -q", "result": "212 passed"},
    "qa": {"outcome": "pass", "evidence": "re-ran pytest -q on 3f2a9c1: 212 passed"},
    "pr_url": "https://github.com/example/repo/pull/7",
}


def _setup(tmp_path: Path, *, require_evidence: bool = True, tickets_policy: dict | None = None):
    paths = init_runtime(tmp_path)
    policies: dict[str, Any] = {}
    if require_evidence:
        policies["completion"] = {"require_evidence": True}
    if tickets_policy:
        policies["tickets"] = tickets_policy
    write_yaml(paths.home / "teams" / "eng.yaml", {
        "id": "eng", "name": "Eng",
        "agents": [{"id": "eng-lead", "role": "lead"}, {"id": "eng-dev", "role": "dev"},
                   {"id": "eng-test", "role": "test"}],
        "lanes": [{"id": "backlog"}, {"id": "in-progress"}, {"id": "testing"},
                  {"id": "ready-for-pr"}, {"id": "done"}],
        "lane_transitions": PIPELINE_TRANSITIONS,
        "policies": policies,
    })
    return paths


def _ticket(paths, *, lane: str = "ready-for-pr", assignee: str = "eng-lead", **meta: Any) -> Task:
    return create_task(paths.tasks, title="Fix login flake", assignee=assignee, lane=lane,
                       metadata={"team_id": "eng", **meta})


def _call(paths, actor: str, action: str, payload: dict[str, Any]):
    cap = next(c for c in bundled_capabilities() if action in c.actions)
    agent = AgentConfig(id=actor, name=actor, role="r", memory_scope="task_only", tools=[action], permissions={})
    runtime = RuntimeContext(agent=agent, home=paths.home, logs_dir=paths.logs, sessions_dir=paths.home / "sessions")
    return _tickets_handler(WorkflowStep(id="s", action=action, input={}), cap, payload, {}, runtime)


def _events(paths, kind: str | None = None) -> list[dict]:
    path = paths.logs / "events.jsonl"
    rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()] if path.exists() else []
    return [r for r in rows if kind is None or r["type"] == kind]


# --- the validator --------------------------------------------------------------


def test_complete_evidence_validates() -> None:
    assert validate_evidence("task_abc123", {**GOOD_EVIDENCE, "lead_acceptance": {"by": "eng-lead"}}) == []


@pytest.mark.parametrize("mutate,missing", [
    (lambda e: e.pop("branch"), "branch"),
    (lambda e: e.update(commit_sha="not-a-sha"), "commit_sha"),
    (lambda e: e.update(pushed=False), "pushed"),
    (lambda e: e.update(tests={"command": "pytest"}), "tests"),
    (lambda e: e.update(qa={"outcome": "fail", "evidence": "2 failed"}), "qa"),
    (lambda e: e.update(qa={"outcome": "pass"}), "qa"),
    (lambda e: e.update(pr_url="see slack"), "pr_url"),
    (lambda e: e.pop("lead_acceptance"), "lead_acceptance"),
])
def test_each_missing_item_is_named(mutate, missing: str) -> None:
    evidence = json.loads(json.dumps({**GOOD_EVIDENCE, "lead_acceptance": {"by": "eng-lead"}}))
    mutate(evidence)
    assert missing in validate_evidence("task_abc123", evidence)


def test_override_needs_a_reason() -> None:
    base = dict(GOOD_EVIDENCE)
    assert "lead_acceptance" in validate_evidence("task_abc", {**base, "override": {"by": "lead"}})
    assert validate_evidence("task_abc", {**base, "override": {"by": "lead", "reason": "hotfix"}}) == []


def test_invalid_ticket_id_is_missing_evidence() -> None:
    assert "ticket_id" in validate_evidence("", GOOD_EVIDENCE)


def test_merge_stamps_acceptance_with_the_actor() -> None:
    merged = merge_evidence({}, {"lead_acceptance": {"by": "someone-else"}, "junk": 1}, actor="eng-lead")
    assert merged == {"lead_acceptance": {"by": "eng-lead"}}


def test_which_tickets_need_evidence(tmp_path: Path) -> None:
    paths = _setup(tmp_path, require_evidence=False)
    plain = create_task(paths.tasks, title="chat reply")
    coded = create_task(paths.tasks, title="x", metadata={"kind": "code_change"})
    board = create_task(paths.tasks, title="y", metadata={"team_id": "eng"})
    assert not evidence_required(plain, paths.home / "teams")
    assert evidence_required(coded, paths.home / "teams")
    assert not evidence_required(board, paths.home / "teams")
    paths = _setup(tmp_path, require_evidence=True)
    assert evidence_required(board, paths.home / "teams")


# --- close is gated, atomic, idempotent -----------------------------------------


def test_close_without_evidence_is_incomplete_never_complete(tmp_path: Path) -> None:
    paths = _setup(tmp_path)
    ticket = _ticket(paths)
    with pytest.raises(CompletionEvidenceError) as caught:
        _call(paths, "eng-lead", "tickets.close", {"ticket": ticket.id})
    assert set(caught.value.missing) >= {"branch", "commit_sha", "pushed", "tests", "qa", "pr_url"}
    after = find_task(paths.tasks, ticket.id)
    assert after.state != "completed" and after.lane == "ready-for-pr"
    # The verdict is durable on the ticket and in the audit log.
    assert after.metadata["completion"]["status"] == "incomplete"
    assert "pr_url" in after.metadata["completion"]["missing"]
    [event] = _events(paths, "ticket.evidence.rejected")
    assert event["status"] == "deny" and "pr_url" in event["details"]["missing"]
    assert not _events(paths, "team.ticket.closed")


def test_close_with_partial_evidence_names_exactly_what_is_missing(tmp_path: Path) -> None:
    paths = _setup(tmp_path)
    ticket = _ticket(paths)
    partial = {k: v for k, v in GOOD_EVIDENCE.items() if k != "pr_url"}
    with pytest.raises(CompletionEvidenceError) as caught:
        _call(paths, "eng-lead", "tickets.close", {"ticket": ticket.id, "evidence": partial})
    assert caught.value.missing == ["pr_url"]


def test_close_with_valid_evidence_completes(tmp_path: Path) -> None:
    paths = _setup(tmp_path)
    ticket = _ticket(paths)
    result = _call(paths, "eng-lead", "tickets.close", {"ticket": ticket.id, "evidence": GOOD_EVIDENCE})
    assert result["state"] == "completed"
    after = find_task(paths.tasks, ticket.id)
    assert after.state == "completed" and after.lane == "done"
    assert after.metadata["evidence"]["lead_acceptance"]["by"] == "eng-lead"
    assert after.metadata["completion"]["status"] == "complete"
    [closed] = _events(paths, "team.ticket.closed")
    assert closed["details"]["pr_url"] == GOOD_EVIDENCE["pr_url"]


def test_evidence_can_arrive_on_handoffs_before_the_close(tmp_path: Path) -> None:
    paths = _setup(tmp_path)
    ticket = _ticket(paths, lane="in-progress", assignee="eng-dev")
    dev_part = {k: GOOD_EVIDENCE[k] for k in ("branch", "commit_sha", "pushed", "tests", "pr_url")}
    _call(paths, "eng-dev", "tickets.handoff",
          {"ticket": ticket.id, "assignee": "eng-test", "evidence": {**dev_part,
                                                                    "lead_acceptance": {"by": "x"}}})
    assert "lead_acceptance" not in find_task(paths.tasks, ticket.id).metadata["evidence"]   # not dev's to give
    _call(paths, "eng-test", "tickets.handoff",
          {"ticket": ticket.id, "assignee": "eng-lead", "evidence": {"qa": GOOD_EVIDENCE["qa"]}})
    assert find_task(paths.tasks, ticket.id).lane == "ready-for-pr"
    assert _call(paths, "eng-lead", "tickets.close", {"ticket": ticket.id})["state"] == "completed"


def test_close_is_idempotent(tmp_path: Path) -> None:
    paths = _setup(tmp_path)
    ticket = _ticket(paths)
    _call(paths, "eng-lead", "tickets.close", {"ticket": ticket.id, "evidence": GOOD_EVIDENCE})
    again = _call(paths, "eng-lead", "tickets.close", {"ticket": ticket.id})
    assert again["already_closed"] is True
    assert len(_events(paths, "team.ticket.closed")) == 1


def test_a_team_without_the_policy_closes_as_before(tmp_path: Path) -> None:
    paths = _setup(tmp_path, require_evidence=False)
    ticket = _ticket(paths)
    assert _call(paths, "eng-lead", "tickets.close", {"ticket": ticket.id})["state"] == "completed"


def test_task_store_refuses_to_complete_a_code_change_without_evidence(tmp_path: Path) -> None:
    paths = init_runtime(tmp_path)
    task = create_task(paths.tasks, title="x", metadata={"kind": "code_change"})
    with pytest.raises(CompletionEvidenceError):
        set_task_state(paths.tasks, task.id, "completed")
    with pytest.raises(CompletionEvidenceError):
        update_task(paths.tasks, task.id, state="completed")
    assert find_task(paths.tasks, task.id).state == "pending"
    update_task(paths.tasks, task.id, state="completed",
                metadata={"kind": "code_change",
                          "evidence": {**GOOD_EVIDENCE, "lead_acceptance": {"by": "rj"}}})
    assert find_task(paths.tasks, task.id).state == "completed"


def test_check_completion_reports_not_required_for_plain_tasks(tmp_path: Path) -> None:
    paths = init_runtime(tmp_path)
    verdict = check_completion(create_task(paths.tasks, title="hi"), paths.home / "teams")
    assert verdict.ok and not verdict.required


# --- QA loop protection ------------------------------------------------------------


def _bounce(paths, ticket_id: str, legs: int) -> list[dict]:
    out = []
    for i in range(legs):
        actor, other = ("eng-dev", "eng-test") if i % 2 == 0 else ("eng-test", "eng-dev")
        out.append(_call(paths, actor, "tickets.handoff",
                         {"ticket": ticket_id, "assignee": other, "comment": f"leg {i}"}))
    return out


def test_qa_loop_escalates_to_the_lead_without_entering_the_qa_passed_lane(tmp_path: Path) -> None:
    """The audit's root cause: the loop guard's redirect to the lead derived the
    test→lead lane, dropping a ticket QA had FAILED into `ready-for-pr`."""
    paths = _setup(tmp_path, tickets_policy={"max_pair_handoffs": 4})
    ticket = _ticket(paths, lane="in-progress", assignee="eng-dev")
    results = _bounce(paths, ticket.id, 4)
    escalated = results[-1]
    assert escalated["assignee"] == "eng-lead"
    after = find_task(paths.tasks, ticket.id)
    assert after.lane != "ready-for-pr"
    assert after.lane == "testing" or after.lane == "in-progress"
    escalation = after.metadata["escalation"]
    assert escalation["open"] and escalation["status"] == "escalated" and escalation["owner"] == "eng-lead"
    assert escalation["next_action"] and escalation["handoffs"] == 4
    [event] = _events(paths, "ticket.qa_loop.escalated")
    assert event["details"]["owner"] == "eng-lead"
    # And it cannot be closed out from under the escalation — not from where it
    # is, and not even if something later puts it in the close lane.
    with pytest.raises(ValueError):
        _call(paths, "eng-lead", "tickets.close", {"ticket": ticket.id, "evidence": GOOD_EVIDENCE})
    update_task(paths.tasks, ticket.id, lane="ready-for-pr")
    with pytest.raises(ValueError, match="open escalated escalation"):
        _call(paths, "eng-lead", "tickets.close", {"ticket": ticket.id, "evidence": GOOD_EVIDENCE})
    assert find_task(paths.tasks, ticket.id).state != "completed"


def test_the_leads_handoff_resolves_the_escalation(tmp_path: Path) -> None:
    paths = _setup(tmp_path, tickets_policy={"max_pair_handoffs": 4})
    ticket = _ticket(paths, lane="in-progress", assignee="eng-dev")
    _bounce(paths, ticket.id, 4)
    _call(paths, "eng-lead", "tickets.handoff", {"ticket": ticket.id, "assignee": "eng-dev",
                                                 "comment": "Use the staging DB fixture; QA re-run after."})
    escalation = find_task(paths.tasks, ticket.id).metadata["escalation"]
    assert not escalation["open"] and escalation["resolved_by"] == "eng-lead"


def test_the_loop_blocks_if_the_pair_loops_again_after_the_ruling(tmp_path: Path) -> None:
    paths = _setup(tmp_path, tickets_policy={"max_pair_handoffs": 3})
    ticket = _ticket(paths, lane="in-progress", assignee="eng-dev")
    _bounce(paths, ticket.id, 3)                       # → escalated to lead
    _call(paths, "eng-lead", "tickets.handoff", {"ticket": ticket.id, "assignee": "eng-dev"})
    [result] = _bounce(paths, ticket.id, 1)            # the ruled pair loops again → blocked
    assert result["blocked"] is True
    after = find_task(paths.tasks, ticket.id)
    assert after.state == "blocked"
    assert after.metadata["escalation"]["status"] == "blocked"
    assert after.metadata["escalation"]["next_action"]
    assert _events(paths, "ticket.qa_loop.blocked")
    # The looping agents cannot unblock it by handing it on again…
    with pytest.raises(ValueError, match="blocked by the handoff loop guard"):
        _call(paths, "eng-test", "tickets.handoff", {"ticket": ticket.id, "assignee": "eng-dev"})
    assert find_task(paths.tasks, ticket.id).state == "blocked"
    # …but its owner can, and that resolves the escalation.
    _call(paths, "eng-lead", "tickets.handoff", {"ticket": ticket.id, "assignee": "eng-dev", "comment": "x"})
    after = find_task(paths.tasks, ticket.id)
    assert after.state == "pending" and not after.metadata["escalation"]["open"]


def test_total_handoff_ceiling_catches_a_three_agent_cycle(tmp_path: Path) -> None:
    paths = _setup(tmp_path, tickets_policy={"max_pair_handoffs": 100, "max_handoffs": 5})
    ticket = _ticket(paths, lane="in-progress", assignee="eng-dev")
    cycle = [("eng-dev", "eng-test"), ("eng-test", "eng-lead"), ("eng-lead", "eng-dev")]
    results = [_call(paths, a, "tickets.handoff", {"ticket": ticket.id, "assignee": b, "comment": str(i)})
               for i, (a, b) in enumerate(cycle * 2)]
    assert results[-1].get("blocked") is True
    assert find_task(paths.tasks, ticket.id).state == "blocked"


def test_handoff_limits_resolve_team_then_config_then_default(tmp_path: Path) -> None:
    paths = _setup(tmp_path)
    write_yaml(paths.home / "config.yaml", {"tickets": {"max_pair_handoffs": 8, "max_handoffs": "x"}})
    from jigga.core.config import load_teams

    team = load_teams(paths.home / "teams")["eng"]
    assert handoff_limits(paths.home, team) == (8, 24)
    team.policies["tickets"] = {"max_pair_handoffs": 3}
    assert handoff_limits(paths.home, team) == (3, 24)


def test_a_duplicate_handoff_is_counted_once(tmp_path: Path) -> None:
    paths = _setup(tmp_path)
    ticket = _ticket(paths, lane="in-progress", assignee="eng-dev")
    payload = {"ticket": ticket.id, "assignee": "eng-test", "comment": "ready: pytest -q green"}
    first = _call(paths, "eng-dev", "tickets.handoff", payload)
    second = _call(paths, "eng-dev", "tickets.handoff", payload)
    assert second["deduplicated"] is True and second["idempotency_key"] == first["idempotency_key"]
    meta = find_task(paths.tasks, ticket.id).metadata
    assert meta["handoff_count"] == 1 and sum(meta["handoff_pairs"].values()) == 1
    assert len(_events(paths, "team.ticket.handoff")) == 1
    assert len(_events(paths, "team.ticket.handoff.duplicate")) == 1


def test_explicit_idempotency_key_wins() -> None:
    assert handoff_idempotency_key("t", "a", "b", "c", explicit="abc") == "key:abc"
    auto = handoff_idempotency_key("t", "a", "b", "c")
    assert auto.startswith("auto:") and auto != handoff_idempotency_key("t", "a", "b", "different")
