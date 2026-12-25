from __future__ import annotations

from typing import Any

from jigga.core.config import load_teams
from jigga.core.io import ensure_dir, write_json
from jigga.core.paths import JiggaPaths
from jigga.runtime.audit import append_event, new_id
from jigga.runtime.tasks import create_task
from jigga.runtime.workflow import run_workflow
from jigga.runtime.workspaces import scaffold_workspace


# How a team run's verdict is derived from its workflow runs. Ordered: the
# first status any workflow run has, in this order, is the team's.
_TEAM_STATUS_ORDER = (
    ("failed", "failed"),
    ("blocked", "blocked"),
    ("needs_approval", "blocked"),        # v1 plan gate: nothing ran
    ("running", "in_progress"),           # waiting out a retry backoff
    ("awaiting_approval", "awaiting_approval"),
)


def team_run_status(workflow_runs: list[dict[str, Any]]) -> str:
    """`completed` only when every workflow run completed.

    trace_ac4c635ce213: the team run logged `team.run.completed` (status ok)
    and handed the chief a workflow run whose first node had failed — so the
    chief told the user the work was under way. The team's verdict is now the
    worst of its workflow runs, and an unknown status counts against it."""
    statuses = [str(run.get("status")) for run in workflow_runs]
    for workflow_status, team_status in _TEAM_STATUS_ORDER:
        if workflow_status in statuses:
            return team_status
    if any(status != "completed" for status in statuses):
        return "failed"
    return "completed"


def run_team(
    paths: JiggaPaths,
    team_id: str,
    *,
    brief: str | None = None,
    ticket_id: str | None = None,
) -> dict[str, Any]:
    """Run a team: open (or reuse) its coordination ticket, run its default
    workflows against that ticket, and report an honest verdict.

    `brief` is what was asked for; it lands on the ticket so the assignee does
    not start from a bare title. `ticket_id` reuses an existing ticket instead
    of creating one."""
    home, logs_dir, tasks_dir, teams_dir = (
        paths.home, paths.logs, paths.tasks, paths.teams,
    )
    teams = load_teams(teams_dir)
    team = teams.get(team_id)
    if team is None:
        raise ValueError(f"Team not found: {team_id}")

    # Ensure the team's shared workspace exists (idempotent) — created on first
    # use regardless of how the team was created (yaml drop, examples, ...).
    scaffold_workspace(home, team)

    run_id = new_id("team_run")
    run_dir = home / "runs" / "teams" / team_id / run_id
    ensure_dir(run_dir)
    routing = team.routing or {}
    handoffs = routing.get("handoffs") or []
    append_event(
        logs_dir,
        "team.run.started",
        team=team_id,
        run_id=run_id,
        handoff_count=len(handoffs),
    )
    if handoffs:
        # Handoffs are declarative routing rules; they execute file-first when a
        # `from` member completes its team task (see jigga.runtime.handoffs —
        # fire_handoffs, wired into the agent completion path). Here we just
        # surface what's declared on the run for auditability.
        append_event(
            logs_dir,
            "team.handoffs_declared",
            team=team_id,
            run_id=run_id,
            handoffs=handoffs,
        )

    created_tasks = []
    workflow_runs = []
    default_assignee = routing.get("default_assignee")
    ticket: str | None = None
    if ticket_id:
        from jigga.runtime.tasks import find_task

        existing = find_task(tasks_dir, ticket_id)
        if existing is None:
            raise ValueError(f"Ticket not found: {ticket_id}")
        ticket = existing.id
    elif default_assignee:
        from jigga.runtime.lanes import default_lane

        task = create_task(
            tasks_dir,
            title=(brief.strip().splitlines()[0][:120] if brief and brief.strip()
                   else f"Team {team_id} coordination task"),
            description=(f"{brief.strip()}\n\nCreated by team runtime {run_id}." if brief and brief.strip()
                         else f"Created by team runtime {run_id}."),
            assignee=default_assignee,
            lane=default_lane(team),  # land on the team's first lane (None if no board)
            metadata={
                "team_id": team_id,
                "run_id": run_id,
                "handoffs": handoffs,
            },
        )
        created_tasks.append(task.to_dict())
        ticket = task.id
        append_event(
            logs_dir,
            "team.task_created",
            team=team_id,
            run_id=run_id,
            task_id=task.id,
            assignee=default_assignee,
        )

    if not brief and not ticket_id:
        # Not fatal — a scheduled team run may legitimately have no brief — but
        # a team started from chat with nothing to work on is how the dev/test
        # pair ended up bouncing an empty ticket. Say so on the record.
        append_event(logs_dir, "team.run.without_brief", status="ask", team=team_id, run_id=run_id)

    # Each workflow gets the ticket it is working, so a workflow that declares
    # `inputs: {ticket: {required: true}}` can refuse to start without one.
    trigger = {k: v for k, v in {"ticket": ticket, "task_id": ticket, "team_id": team_id,
                                 "team_run_id": run_id, "brief": brief}.items() if v}
    for workflow_id in team.default_workflows:
        try:
            result = run_workflow(paths, workflow_id, trigger=trigger)
        except Exception as exc:  # noqa: BLE001 — recorded on the team run, then the run is failed
            from jigga.runtime.failures import build_failure

            failure = build_failure(exc, component="team.run")
            result = {"workflow_id": workflow_id, "status": "failed", "error": failure.detail,
                      "failure": failure.to_dict()}
        workflow_runs.append(result)

    status = team_run_status(workflow_runs)
    record = {
        "id": run_id,
        "team_id": team_id,
        "status": status,
        "ticket": ticket,
        "brief": brief,
        "created_tasks": created_tasks,
        "workflow_runs": workflow_runs,
        "handoffs": handoffs,
        "run_dir": str(run_dir),
    }
    problems = [
        {"workflow_id": run.get("workflow_id"), "run_id": run.get("id"), "status": run.get("status"),
         "error": run.get("error"), "next_action": (run.get("blocked") or {}).get("next_action")}
        for run in workflow_runs if run.get("status") != "completed"
    ]
    if problems:
        record["problems"] = problems
    write_json(run_dir / "run.json", record)
    if status == "completed":
        append_event(logs_dir, "team.run.completed", team=team_id, run_id=run_id, status_detail=status)
    elif status in {"failed", "blocked"}:
        append_event(logs_dir, f"team.run.{status}", status=status if status == "failed" else "blocked",
                     team=team_id, run_id=run_id, problems=problems)
    else:
        append_event(logs_dir, "team.run.incomplete", status="ask", team=team_id, run_id=run_id,
                     status_detail=status, problems=problems)
    return record
