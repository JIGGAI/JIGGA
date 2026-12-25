"""Capability handlers — the functions the dispatcher invokes per action.

Each handler has the signature `(step, capability, resolved_input,
memory_context, runtime) -> Any`. The registry that maps capability handler
keys to these functions, and the single `dispatch_action` invocation path, live
in `dispatcher.py`; this module is just the handler bodies so the dispatch spine
stays small. Memory/workspace deps are imported lazily inside the functions that
use them to avoid import cycles.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from jigga.core.models import AgentConfig, Task, WorkflowStep, now_iso
from jigga.runtime.audit import append_event
from jigga.runtime.capabilities import CapabilityManifest
from jigga.runtime.channels import ADAPTERS, owner_conversation
from jigga.runtime.mcp_client import call_mcp_tool
from jigga.runtime.model_router import (
    ModelCallItem,
    ModelCallRequest,
    call_model,
    resolve_agent_model,
    resolve_agent_model_profile,
)
from jigga.runtime.notifications import (
    NotificationRequest,
    delivery_mode,
    send_notification,
)
from jigga.runtime.runtime_context import RuntimeContext
from jigga.runtime.sandbox import SandboxSpec, build_restricted_env
from jigga.runtime.subagents import spawn_subagent

def _team_insight_handler(
    step: WorkflowStep,
    _capability: CapabilityManifest,
    resolved_input: Any,
    _memory_context: dict[str, Any],
    runtime: RuntimeContext,
) -> Any:
    """Read-only cross-team visibility for an orchestrator (chief of staff):
    `team.list` (every team + members + lead) and `team.status` (a team's
    lead-curated plan/priorities, recent status, recent outputs, and handoff
    decision log). File-first reads — no mutation."""
    from jigga.core.config import load_teams
    from jigga.runtime.handoffs import read_decision_log
    from jigga.runtime.workspaces import read_file, team_lead, members

    home = runtime.home
    teams = load_teams(home / "teams")
    if step.action == "team.list":
        return {"teams": [
            {"id": t.id, "name": t.name, "purpose": t.purpose,
             "lead": team_lead(t), "members": members(t)}
            for t in teams.values()
        ]}
    # team.status — one team if given, else a compact roll-up of all
    payload = resolved_input if isinstance(resolved_input, dict) else {}
    target = payload.get("team_id") or payload.get("team")
    ids = [target] if target else list(teams.keys())

    def _status(team_id: str) -> dict[str, Any]:
        decisions = read_decision_log(home, team_id)
        return {
            "team": team_id,
            "plan": read_file(home, team_id, "notes/plan.md"),
            "priorities": read_file(home, team_id, "shared-context/priorities.md"),
            "status": read_file(home, team_id, "notes/status.md"),
            "recent_handoffs": decisions[-10:],
        }

    statuses = [_status(tid) for tid in ids if tid in teams]
    return {"statuses": statuses}


# Every top-level key task.assign understands. Anything else is reported.
_TASK_ASSIGN_FIELDS = {"assignee", "agent", "title", "description", "context", "team_id"}



def _refuse_assign_that_should_be_a_handoff(runtime: RuntimeContext, assignee: str) -> None:
    """Stop an agent passing along the ticket it holds by filing a new one.

    A lead holding a ticket called task.assign twice in a row to give the work
    to its dev. Each call put a second ticket on the board and left the original
    to bounce until it blocked. Instruction alone did not fix it: the rule was
    in the role string, the workspace plan and the assembled prompt, and the
    model still reached for the familiar verb.

    Narrow on purpose. It refuses only the case that is always wrong — you are
    holding a lane-managed ticket and you are handing work to someone on that
    same board. Filing genuinely new work, assigning outside the team, and every
    non-board team are all untouched, because task.assign is still how new work
    gets created.
    """
    from jigga.runtime.lanes import LaneError, is_lifecycle_managed, team_for_task
    from jigga.runtime.tasks import find_task

    if runtime.agent is None or not runtime.task_id:
        return
    held = find_task(runtime.home / "tasks", runtime.task_id)
    if held is None or held.lane is None:
        return
    try:
        _team_id, team = team_for_task(runtime.home / "teams", held)
    except (LaneError, ValueError):
        return
    if team is None or not is_lifecycle_managed(team):
        return
    teammates = {str(a.get("id")) for a in (team.agents or [])
                 if isinstance(a, dict) and a.get("id")}
    if assignee not in teammates:
        return

    from jigga.runtime.audit import append_event
    append_event(runtime.logs_dir, "task.assign.refused", status="deny",
                 agent=runtime.agent.id, task_id=held.id, to=assignee,
                 reason="use tickets.handoff to pass along a ticket you hold")
    raise ValueError(
        f"You are holding ticket {held.id} ({held.title!r}) and {assignee} is on that board. "
        f"task.assign would create a SECOND ticket for the same work and leave yours behind. "
        f"Use tickets.handoff(ticket=\"{held.id}\", assignee=\"{assignee}\", comment=...) instead. "
        f"task.assign is only for work that has no ticket yet."
    )


def _team_orchestration_handler(
    step: WorkflowStep,
    _capability: CapabilityManifest,
    resolved_input: Any,
    _memory_context: dict[str, Any],
    runtime: RuntimeContext,
) -> Any:
    """Dispatch work as an orchestrator: `team.run` (run a team) and
    `task.assign` (create a task for any agent). The created tasks / team run go
    through the normal task queue + audit log, so the chief's commands stay
    file-first and auditable."""
    from jigga.core.paths import get_paths
    from jigga.runtime.tasks import create_task

    home = runtime.home
    payload = resolved_input if isinstance(resolved_input, dict) else {}
    if step.action == "team.run":
        from jigga.runtime.team import run_team
        team_id = payload.get("team_id") or payload.get("team")
        if not team_id:
            raise ValueError("team.run requires a 'team_id'")
        # The request itself. It used to be dropped here — `team.run` read only
        # the team id, so the chief's brief (the whole point of the call) never
        # reached the ticket and the team worked an empty coordination task.
        brief = payload.get("brief") or payload.get("description") or payload.get("request")
        ticket = payload.get("ticket") or payload.get("task_id")
        return run_team(get_paths(home), str(team_id),
                        brief=str(brief) if brief else None,
                        ticket_id=str(ticket) if ticket else None)
    if step.action == "task.assign":
        assignee = payload.get("assignee") or payload.get("agent")
        title = payload.get("title")
        if not assignee or not title:
            raise ValueError("task.assign requires 'assignee' and 'title'")
        _refuse_assign_that_should_be_a_handoff(runtime, str(assignee))
        meta = {"assigned_by": runtime.agent.id if runtime.agent else None}
        if payload.get("team_id"):
            meta["team_id"] = payload["team_id"]
        # The delegating agent's structured handoff. Previously ignored, so
        # everything a lead worked out — requirements, acceptance check, who
        # picks the ticket up next — died at this boundary and the assignee
        # started from a bare title.
        context = payload.get("context")
        if isinstance(context, dict) and context:
            meta["context"] = context
        description = payload.get("description")
        task = create_task(home / "tasks", title=str(title),
                           description=str(description) if description else None,
                           assignee=str(assignee), metadata=meta)
        # Anything we did not read is a handoff the assignee will never see.
        # Say so rather than dropping it silently — that silence is what made
        # the original loss invisible.
        unread = sorted(set(payload) - _TASK_ASSIGN_FIELDS)
        if unread:
            from jigga.runtime.audit import append_event
            append_event(runtime.logs_dir, "capability.input.ignored", status="ask",
                         agent=runtime.agent.id if runtime.agent else None,
                         action="task.assign", task_id=task.id, fields=unread)
        if not description:
            from jigga.runtime.audit import append_event
            append_event(runtime.logs_dir, "task.assigned_without_brief", status="ask",
                         agent=runtime.agent.id if runtime.agent else None,
                         action="task.assign", task_id=task.id, title=str(title))
        return {"assigned": task.id, "assignee": assignee, "title": title,
                "description_set": bool(description), "context_stored": "context" in meta,
                "ignored_fields": unread}
    raise ValueError(f"Unsupported orchestration action: {step.action}")


def _calendar_handler(
    step: WorkflowStep,
    _capability: CapabilityManifest,
    resolved_input: Any,
    _memory_context: dict[str, Any],
    _runtime: RuntimeContext,
) -> Any:
    if step.action == "calendar.list_events":
        return [
            {"time": "09:30", "title": "Planning block", "source": "capability.dry_run"},
            {"time": "14:00", "title": "Project review", "source": "capability.dry_run"},
        ]
    if step.action == "calendar.get_event":
        return {"title": "Project review", "time": "14:00", "source": "capability.dry_run", "input": resolved_input}
    return _generic_handler(step, _capability, resolved_input, _memory_context, _runtime)


def _email_handler(
    _step: WorkflowStep,
    _capability: CapabilityManifest,
    resolved_input: Any,
    _memory_context: dict[str, Any],
    _runtime: RuntimeContext,
) -> Any:
    return [{"from": "client@example.com", "subject": "Launch follow-up", "source": "capability.dry_run", "input": resolved_input}]


def _notifications_dry_run_handler(
    _step: WorkflowStep,
    _capability: CapabilityManifest,
    resolved_input: Any,
    _memory_context: dict[str, Any],
    _runtime: RuntimeContext,
) -> Any:
    return {"dry_run": True, "delivered": False, "source": "capability.dry_run", "input": resolved_input}


def _coerce_notification_body(value: Any) -> str:
    """Render whatever a workflow upstream produced into a single string suitable
    for `display notification` / `notify-send`. Prefer a `summary` key when the
    upstream output is a dict (matches the shape `summarize_day` produces),
    fall back to JSON for other dicts, stringify scalars."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        if isinstance(value.get("summary"), str):
            return value["summary"]
        if isinstance(value.get("content"), str):
            return value["content"]
        return json.dumps(value, indent=2)
    if isinstance(value, list):
        return "\n".join(str(item) for item in value)
    return str(value)


def _notification_channel_delivery(
    runtime: RuntimeContext, *, title: str, body: str, is_dry_run: bool
) -> dict[str, Any] | None:
    """Deliver a notification to the user's channel (Telegram etc.) per the
    agent's `notifications.channel` preference: "default" (the user's default
    connected channel) when unset, a specific channel name, or "desktop" to
    opt out of channel delivery.

    Delivery goes out via the channel adapter directly (the bot's own token,
    like the listener's failure-notify path), so a recipe that declares
    `notifications.send` reaches the user the moment a channel is connected —
    no per-agent channel tools or network grants. The destination conversation
    is resolved from config only (`owner_conversation`), never from model
    output, so an agent can notify the owner but can't redirect delivery.

    Returns a result dict, or None when channel delivery doesn't apply
    (preference "desktop", or no usable channel)."""
    preference = "default"
    if runtime.agent is not None:
        preference = str((runtime.agent.notifications or {}).get("channel") or "default").lower()
    if preference == "desktop":
        return None
    target = owner_conversation(runtime.home, None if preference == "default" else preference)
    if target is None:
        return None
    channel, conversation_id = target
    text = body if title in ("", "JIGGA") else f"{title}\n\n{body}"
    if is_dry_run:
        return {"channel": channel, "delivered": False, "dry_run": True}
    try:
        ADAPTERS[channel].send(runtime.home, conversation_id=conversation_id, text=text)
    except Exception as exc:  # noqa: BLE001 — channel delivery is best-effort; desktop still ran
        append_event(runtime.logs_dir, "notification.channel_failed", status="error",
                     channel=channel, title=title, error=str(exc))
        return {"channel": channel, "delivered": False, "error": str(exc)}
    append_event(runtime.logs_dir, "notification.channel_delivered", channel=channel, title=title)
    return {"channel": channel, "delivered": True}


def _notifications_handler(
    _step: WorkflowStep,
    _capability: CapabilityManifest,
    resolved_input: Any,
    _memory_context: dict[str, Any],
    runtime: RuntimeContext,
) -> Any:
    """Real notification delivery via `runtime.notifications` + the user's
    connected channel.

    Accepts either a structured `{title, body|content, urgency}` input from
    the workflow step, or a bare scalar that becomes the body. Looks up the
    runtime's delivery_mode (real / dry_run) and routes accordingly: a desktop
    notification, plus the user's default channel (Telegram etc.) when one is
    connected — so a headless box still reaches the user. Every invocation
    emits a `notification.delivered` or `notification.failed` audit event so
    the user can tell whether anything saw it.
    """
    if isinstance(resolved_input, dict):
        title = str(resolved_input.get("title") or "JIGGA")
        body = _coerce_notification_body(
            resolved_input.get("body") if resolved_input.get("body") is not None else resolved_input.get("content")
        )
        urgency = str(resolved_input.get("urgency") or "normal").lower()
    else:
        title = "JIGGA"
        body = _coerce_notification_body(resolved_input)
        urgency = "normal"

    mode = delivery_mode(runtime.home)
    is_dry_run = mode == "dry_run"
    request = NotificationRequest(title=title, body=body, urgency=urgency)
    result = send_notification(request, dry_run=is_dry_run)
    channel_result = _notification_channel_delivery(runtime, title=title, body=body, is_dry_run=is_dry_run)
    delivered = result.delivered or bool(channel_result and channel_result.get("delivered"))
    append_event(
        runtime.logs_dir,
        "notification.delivered" if delivered else "notification.failed",
        status="ok" if delivered else "error",
        backend=result.backend,
        desktop_delivered=result.delivered,
        channel=channel_result.get("channel") if channel_result else None,
        channel_delivered=bool(channel_result and channel_result.get("delivered")),
        dry_run=is_dry_run,
        urgency=urgency,
        title=title,
        error=result.error,
    )
    return {
        "source": "capability.notifications",
        "delivered": delivered,
        "backend": result.backend,
        "desktop_delivered": result.delivered,
        "channel": channel_result,
        "title": title,
        "body": body,
        "urgency": urgency,
        "dry_run": is_dry_run,
        "error": result.error,
    }



def _mailbox_handler(
    _step: WorkflowStep,
    _capability: CapabilityManifest,
    resolved_input: Any,
    _memory_context: dict[str, Any],
    runtime: RuntimeContext,
) -> Any:
    """`mailbox.send` — append a durable message file to a teammate's inbox
    (W6/#62). Delivery goes to the RECIPIENT's home workspace (their team, or
    their own solo workspace), so cross-team sends land where the recipient
    actually wakes. The recipient sees unread messages in its context pack on
    the next run; the runtime marks them read after a successful run."""
    from jigga.runtime.mailbox import send_message
    from jigga.runtime.workspaces import find_agent_teams

    payload = resolved_input if isinstance(resolved_input, dict) else {}
    to = str(payload.get("to") or "").strip()
    body = str(payload.get("body") or payload.get("message") or "").strip()
    subject = payload.get("subject")
    sender = runtime.agent.id if runtime.agent else "system"
    recipient_teams = find_agent_teams(runtime.home / "teams", to) if to else []
    recipient_ws = recipient_teams[0].id if recipient_teams else to
    message = send_message(runtime.home, recipient_ws, to, body,
                           sender=sender, subject=subject)
    append_event(runtime.logs_dir, "mailbox.sent", sender=sender, to=to,
                 workspace=recipient_ws, message_id=message["id"],
                 subject=message.get("subject"))
    return {"source": "capability.mailbox", "sent": message, "workspace": recipient_ws}


def _tickets_handler(
    _step: WorkflowStep,
    _capability: CapabilityManifest,
    resolved_input: Any,
    _memory_context: dict[str, Any],
    runtime: RuntimeContext,
) -> Any:
    """`tickets.move` / `tickets.list` (W3). A ticket is a team task; lanes are
    the team's declared board vocabulary. The acting agent IS the actor, so a
    lane's `gate` is enforced against the moving agent's id/role. File-first:
    every move is appended to the team's tickets.jsonl and the audit log."""
    from jigga.core.config import load_teams
    from jigga.runtime.lanes import move_task_lane, team_tickets, team_lanes
    from jigga.runtime.workspaces import find_agent_teams

    payload = resolved_input if isinstance(resolved_input, dict) else {}
    action = str(payload.get("action") or "move").strip()
    actor = runtime.agent.id if runtime.agent else None
    tasks_dir = runtime.home / "tasks"
    teams_dir = runtime.home / "teams"

    if action == "list":
        team_id = str(payload.get("team") or "").strip()
        if not team_id and actor:
            teams = find_agent_teams(teams_dir, actor)
            team_id = teams[0].id if teams else ""
        if not team_id:
            raise ValueError("tickets.list needs a 'team' (or an agent that belongs to one).")
        team = load_teams(teams_dir).get(team_id)
        lanes = [lane.id for lane in team_lanes(team)] if team else []
        tickets = [{"id": t.id, "title": t.title, "lane": t.lane, "state": t.state,
                    "assignee": t.assignee} for t in team_tickets(tasks_dir, team_id)]
        return {"source": "capability.tickets", "team": team_id, "lanes": lanes, "tickets": tickets}

    # `action` is the payload's explicit "action" field (see tickets.list above),
    # defaulted to "move" for the untagged legacy call shape. A tool call routed
    # through the dispatcher instead carries the real action on the step itself
    # (`tickets.handoff`), with no "action" key in its arguments — so handoff
    # routing also accepts that shape rather than requiring both.
    if action == "handoff" or (_step is not None and _step.action == "tickets.handoff"):
        from jigga.runtime.lanes import derive_lane, team_for_task
        from jigga.runtime.tasks import find_task, update_task

        task_id = str(payload.get("ticket") or payload.get("task") or "").strip()
        assignee = str(payload.get("assignee") or "").strip()
        # `comment` is declared to the model in capabilities.py and the role
        # instructions ask every agent for one. Reading it nowhere would repeat
        # the shipped bug where a declared field was silently discarded — the
        # model is told to write it, so it has to land somewhere. Until
        # Task.comments exists (a later stage), the audit event is where.
        comment = str(payload.get("comment") or "").strip() or None
        if not task_id or not assignee:
            raise ValueError("tickets.handoff needs a 'ticket' id and an 'assignee'.")
        task = find_task(tasks_dir, task_id)
        if task is None:
            raise ValueError(f"Ticket not found: {task_id}")

        _team_id, team = team_for_task(teams_dir, task)

        from jigga.runtime.completion import merge_evidence
        from jigga.runtime.decompose import _lead_of
        from jigga.runtime.handoff_loop import (
            evaluate_handoff_loop,
            handoff_idempotency_key,
            handoff_limits,
            pair_key,
        )

        lead = _lead_of(team)
        metadata = dict(task.metadata or {})

        # A ticket the loop guard blocked stays blocked until its owner (the
        # lead) or a person moves it. Letting either looping agent hand it on
        # again would unblock it by the very loop that blocked it.
        open_escalation = metadata.get("escalation") or {}
        if (task.state == "blocked" and open_escalation.get("open")
                and open_escalation.get("status") == "blocked"
                and actor is not None and actor != open_escalation.get("owner")):
            append_event(runtime.logs_dir, "ticket.handoff.refused", status="deny", agent=actor,
                         task_id=task.id, to=assignee, reason="ticket blocked by the handoff loop guard")
            raise ValueError(
                f"Ticket {task.id} is blocked by the handoff loop guard "
                f"({open_escalation.get('reason')}). Only {open_escalation.get('owner') or 'a person'} "
                f"can hand it on now.")

        # Idempotency: the same handoff delivered twice (a retried tool call, a
        # replayed event) is one handoff. Counting it twice spends the loop
        # budget on a duplicate, and logging it twice makes the board history
        # say the ticket moved when it did not.
        idem_key = handoff_idempotency_key(task.id, actor, assignee, comment,
                                           explicit=payload.get("idempotency_key"))
        seen_keys = list(metadata.get("handoff_keys") or [])
        if idem_key in seen_keys and task.assignee == assignee:
            append_event(runtime.logs_dir, "team.ticket.handoff.duplicate", status="ask", agent=actor,
                         task_id=task.id, to=assignee, idempotency_key=idem_key)
            return {"source": "capability.tickets", "ticket": task.id, "assignee": task.assignee,
                    "lane": task.lane, "deduplicated": True, "idempotency_key": idem_key}

        # Evidence rides on the handoff (branch, SHA, test run, QA verdict).
        # Acceptance and overrides are the lead's to give; from anyone else
        # they are dropped, not trusted.
        incoming = payload.get("evidence")
        if isinstance(incoming, dict) and actor != lead:
            incoming = {k: v for k, v in incoming.items() if k not in {"lead_acceptance", "override"}}
        if incoming:
            metadata["evidence"] = merge_evidence(metadata.get("evidence"), incoming, actor=actor)
            append_event(runtime.logs_dir, "ticket.evidence.recorded", agent=actor, task_id=task.id,
                         fields=sorted(incoming) if isinstance(incoming, dict) else [])

        # Before deriving anything, ask whether this handoff is the next lap of a
        # loop. `bounces` cannot answer that — every handoff resets it (below) —
        # so pairs are counted separately. See handoff_loop for what this costs
        # when it is missing.
        pair_limit, total_limit = handoff_limits(runtime.home, team)
        loop_counts = dict(metadata.get("handoff_pairs") or {})
        escalated = list(metadata.get("handoff_escalations") or [])
        total = int(metadata.get("handoff_count") or 0) + 1
        verdict = evaluate_handoff_loop(loop_counts, escalated, actor, assignee,
                                        lead=lead, limit=pair_limit, total=total, total_limit=total_limit)
        key = pair_key(actor, assignee)
        loop_counts[key] = int(loop_counts.get(key) or 0) + 1
        metadata["handoff_pairs"] = loop_counts
        metadata["handoff_count"] = total
        metadata["handoff_keys"] = [*seen_keys, idem_key][-50:]

        def _escalation(status: str, owner: str | None, reason: str) -> dict[str, Any]:
            return {
                "open": True, "status": status, "owner": owner, "reason": reason,
                "pair": key, "handoffs": total, "from": actor, "requested_to": assignee,
                "last_evidence": metadata.get("evidence") or None, "last_comment": comment,
                "at": now_iso(),
                "next_action": (f"{owner} decides: hand the ticket to one agent with a clear "
                                f"instruction, or close it with an override." if status == "escalated"
                                else "A person must unblock this ticket: fix what the agents could not "
                                     "agree on, then hand it on with `tickets.handoff`."),
            }

        if verdict.block:
            metadata["escalation"] = _escalation("blocked", lead, verdict.reason or "handoff loop")
            blocked = update_task(tasks_dir, task_id, state="blocked", metadata=metadata)
            append_event(runtime.logs_dir, "ticket.handoff.loop", status="error",
                         agent=actor, task_id=task.id, to=assignee, reason=verdict.reason)
            append_event(runtime.logs_dir, "ticket.qa_loop.blocked", status="error", agent=actor,
                         task_id=task.id, owner=lead, handoffs=total, pair=key,
                         next_action=metadata["escalation"]["next_action"])
            return {"source": "capability.tickets", "ticket": task.id,
                    "assignee": blocked.assignee, "lane": blocked.lane,
                    "blocked": True, "reason": verdict.reason,
                    "escalation": metadata["escalation"]}

        escalating = bool(verdict.redirect_to)
        if escalating:
            append_event(runtime.logs_dir, "ticket.handoff.loop", status="ask",
                         agent=actor, task_id=task.id, to=assignee,
                         redirected_to=verdict.redirect_to, reason=verdict.reason)
            escalated.append(key)
            assignee = verdict.redirect_to
            comment = f"{comment}\n\n{verdict.reason}" if comment else verdict.reason
            metadata["escalation"] = _escalation("escalated", assignee, verdict.reason or "handoff loop")
            append_event(runtime.logs_dir, "ticket.qa_loop.escalated", status="ask", agent=actor,
                         task_id=task.id, owner=assignee, handoffs=total, pair=key,
                         next_action=metadata["escalation"]["next_action"])
        elif (metadata.get("escalation") or {}).get("open") and actor == (metadata["escalation"].get("owner")):
            # The owner of an open escalation handing the ticket on IS the ruling.
            metadata["escalation"] = {**metadata["escalation"], "open": False,
                                      "resolved_by": actor, "resolved_at": now_iso(),
                                      "resolution": f"handed to {assignee}"}

        # An escalation is not a transition rule. Deriving a lane for "loop
        # redirected to the lead" matched the test→lead rule and dropped a ticket
        # QA had just FAILED into the QA-passed lane, one `tickets.close` away
        # from `completed`. An escalated ticket keeps its lane.
        lane = None if escalating else derive_lane(team, actor, assignee)
        if lane is None and not escalating:
            # No rule covers this transition. Leave the lane where it is and say
            # so — guessing a destination would put the board somewhere nobody
            # asked for, and silence is what made earlier losses invisible.
            append_event(runtime.logs_dir, "ticket.lane.underived", status="ask",
                         agent=actor, task_id=task.id, to=assignee, lane=task.lane)
        # `bounces` counts a ticket looping back to the lead unowned, and at
        # MAX_BOUNCES the ticket is blocked for good. Left unreset it was a
        # LIFETIME budget: a ticket that bounced three times across its whole
        # history stayed permanently one non-handoff run away from blocked,
        # recoverable only by hand-editing its JSON. A ticket that just found an
        # owner is not looping, so the count starts over.
        metadata["bounces"] = 0
        if escalated:
            metadata["handoff_escalations"] = escalated
        updated = update_task(tasks_dir, task_id, assignee=assignee, state="pending",
                              metadata=metadata, **({"lane": lane} if lane else {}))
        append_event(runtime.logs_dir, "team.ticket.handoff", agent=actor, task_id=task.id,
                     to=assignee, lane=updated.lane, comment=comment, escalated=escalating,
                     handoff_count=total, idempotency_key=idem_key)
        result = {"source": "capability.tickets", "ticket": task.id, "assignee": assignee,
                  "lane": updated.lane, "lane_derived": lane is not None, "comment": comment,
                  "idempotency_key": idem_key}
        if escalating:
            result["escalation"] = metadata["escalation"]
        return result

    # Same dispatch trap as tickets.handoff above: a dispatcher-routed call
    # carries "tickets.close" on the step, not in the payload's "action" field.
    if action == "close" or (_step is not None and _step.action == "tickets.close"):
        from jigga.runtime.lanes import (
            DEFAULT_CLOSE_LANE,
            close_lane,
            role_of,
            team_for_task,
        )
        from jigga.runtime.tasks import find_task, update_task

        task_id = str(payload.get("ticket") or payload.get("task") or "").strip()
        comment = str(payload.get("comment") or "").strip() or None   # see tickets.handoff
        if not task_id:
            raise ValueError("tickets.close needs a 'ticket' id.")
        task = find_task(tasks_dir, task_id)
        if task is None:
            raise ValueError(f"Ticket not found: {task_id}")
        _team_id, team = team_for_task(teams_dir, task)

        # Idempotent: closing a closed ticket is a no-op, not an error that
        # makes the caller retry, and not a second `closed` event.
        if task.lane == "done" and task.state == "completed":
            append_event(runtime.logs_dir, "team.ticket.close.duplicate", status="ask", agent=actor,
                         task_id=task.id)
            return {"source": "capability.tickets", "ticket": task.id, "lane": "done",
                    "state": "completed", "already_closed": True}

        # Closing is what makes a ticket complete, so it is the one action that
        # must not be reachable by accident: the lead owns it, and only from the
        # lane that means QA has passed.
        if role_of(team, actor or "") != "lead":
            append_event(runtime.logs_dir, "ticket.close.refused", status="deny", agent=actor,
                         task_id=task.id, reason="not the team lead")
            raise PermissionError("Only the team lead closes a ticket.")
        # `ready-for-pr` is engineering-team's name for "QA passed", not a
        # universal one — derive it from the team's own transition table (the
        # lane a `-> lead` rule targets) so a board that renames it does not
        # lose its only exit, and fall back only when nothing is derivable.
        expected = close_lane(team) or DEFAULT_CLOSE_LANE
        if task.lane != expected:
            append_event(runtime.logs_dir, "ticket.close.refused", status="deny", agent=actor,
                         task_id=task.id, reason=f"lane={task.lane!r}, expected {expected!r}")
            raise ValueError(f"A ticket closes from {expected!r}, not {task.lane!r}.")

        # Evidence gate. Merge what the lead supplies, stamp the lead's own
        # acceptance (closing IS accepting), and validate. Anything missing
        # leaves the ticket where it is, records the verdict on it, and
        # refuses — INCOMPLETE, never COMPLETE.
        from jigga.runtime.completion import CompletionEvidenceError, check_completion, merge_evidence

        metadata = dict(task.metadata or {})
        escalation = metadata.get("escalation") or {}
        override = (payload.get("evidence") or {}).get("override") if isinstance(payload.get("evidence"), dict) else None
        if escalation.get("open") and not override:
            append_event(runtime.logs_dir, "ticket.close.refused", status="deny", agent=actor,
                         task_id=task.id, reason="open escalation")
            raise ValueError(
                f"Ticket {task.id} has an open {escalation.get('status')} escalation "
                f"({escalation.get('reason')}). Resolve it with tickets.handoff, or close with "
                f"evidence.override {{reason: ...}}.")
        evidence = merge_evidence(metadata.get("evidence"), payload.get("evidence"), actor=actor)
        if not isinstance(evidence.get("lead_acceptance"), dict):
            evidence["lead_acceptance"] = {"by": actor, "at": now_iso()}
        metadata["evidence"] = evidence
        probe = Task.from_dict({**task.to_dict(), "metadata": metadata})
        verdict = check_completion(probe, teams_dir)
        metadata["completion"] = {"status": "complete" if verdict.ok else "incomplete",
                                  "missing": verdict.missing, "checked_at": now_iso(),
                                  "checked_by": actor, "required": verdict.required}
        if not verdict.ok:
            update_task(tasks_dir, task_id, metadata=metadata)   # persist the verdict first
            append_event(runtime.logs_dir, "ticket.evidence.rejected", status="deny", agent=actor,
                         task_id=task.id, missing=verdict.missing)
            raise CompletionEvidenceError(task.id, verdict.missing)

        updated = update_task(tasks_dir, task_id, lane="done", state="completed", metadata=metadata)
        append_event(runtime.logs_dir, "team.ticket.closed", agent=actor, task_id=task.id,
                     comment=comment, evidence_required=verdict.required,
                     pr_url=evidence.get("pr_url"), commit_sha=evidence.get("commit_sha"))
        # This action is a THIRD writer of a terminal state, outside any run's
        # outcome hook — which only ever sees the run's own ticket. A story
        # closed here left its epic asleep unless the closed child happened to
        # sit in that run's pending snapshot. Every writer releases.
        try:
            from jigga.runtime.decompose import release_parent_if_ready

            released = release_parent_if_ready(tasks_dir, teams_dir, task.id)
            if released:
                append_event(runtime.logs_dir, "ticket.epic.released", agent=actor,
                             task_id=released["epic"], child=task.id,
                             child_state="completed", reason=released["reason"])
        except Exception as exc:  # noqa: BLE001 — the close already happened and stands
            # Waking the parent is a follow-on, not part of closing. Raising
            # here would fail an action that has already written `done` to
            # disk, so the caller would retry a close that cannot be redone.
            append_event(runtime.logs_dir, "ticket.epic.release_failed", status="ask",
                         agent=actor, task_id=task.id, reason=str(exc))
        return {"source": "capability.tickets", "ticket": updated.id, "lane": "done",
                "state": "completed", "comment": comment}

    # Same dispatch trap as tickets.handoff and tickets.close above: a
    # dispatcher-routed call carries "tickets.decompose" on the step, not in
    # the payload's "action" field.
    if action == "decompose" or (_step is not None and _step.action == "tickets.decompose"):
        from jigga.runtime.decompose import DecomposeError, decompose

        ticket_id = str(payload.get("ticket") or payload.get("task") or "").strip()
        stories = payload.get("stories")
        if not ticket_id or not isinstance(stories, list):
            raise ValueError("tickets.decompose needs a 'ticket' id and a 'stories' list.")
        try:
            result = decompose(tasks_dir, teams_dir, ticket_id=ticket_id, actor=actor,
                               summary=str(payload.get("summary") or ""),
                               plan=str(payload.get("plan") or ""), stories=stories)
        except DecomposeError as exc:
            append_event(runtime.logs_dir, "ticket.decompose.refused", status="deny",
                         agent=actor, task_id=ticket_id, reason=str(exc))
            raise
        append_event(runtime.logs_dir, "ticket.decomposed", agent=actor, task_id=ticket_id,
                     stories=result["stories"], lane=result["lane"])
        return {"source": "capability.tickets", **result}

    task_id = str(payload.get("task") or payload.get("ticket") or "").strip()
    to_lane = str(payload.get("lane") or payload.get("to") or "").strip()
    if not task_id or not to_lane:
        raise ValueError("tickets.move needs a 'task' id and a destination 'lane'.")
    task = move_task_lane(runtime.home, tasks_dir, runtime.logs_dir, teams_dir,
                          task_id, to_lane, actor=actor)
    return {"source": "capability.tickets", "moved": {"id": task.id, "lane": task.lane}, "actor": actor}


def _summarization_handler(
    step: WorkflowStep,
    _capability: CapabilityManifest,
    resolved_input: Any,
    memory_context: dict[str, Any],
    _runtime: RuntimeContext,
) -> Any:
    return {
        "summary": f"MVP summary for {step.id}",
        "source": "capability.dry_run",
        "input": resolved_input,
        "memory_context": memory_context,
    }


def _spawn_subagent_handler(
    _step: WorkflowStep,
    _capability: CapabilityManifest,
    resolved_input: Any,
    _memory_context: dict[str, Any],
    runtime: RuntimeContext,
) -> Any:
    if runtime.agent is None:
        raise ValueError("spawn_subagent requires an executing agent")
    payload = resolved_input if isinstance(resolved_input, dict) else {}
    session = spawn_subagent(runtime.home, runtime.logs_dir, runtime.sessions_dir, runtime.agent, payload)
    return session.to_dict()


def _generic_handler(
    step: WorkflowStep,
    capability: CapabilityManifest,
    resolved_input: Any,
    _memory_context: dict[str, Any],
    _runtime: RuntimeContext,
) -> Any:
    return {
        "dry_run": True,
        "source": "capability.dry_run",
        "capability": capability.name,
        "action": step.action,
        "input": resolved_input,
    }


def _agent_team_id(runtime: RuntimeContext) -> str | None:
    """The workspace id whose memory this agent should see — its (first) team, or
    its own id when team-less. Read-only (no scaffolding)."""
    from jigga.runtime.workspaces import find_agent_teams

    if runtime.agent is None:
        return None
    teams = find_agent_teams(runtime.home / "teams", runtime.agent.id)
    return teams[0].id if teams else runtime.agent.id


def _search_memory_handler(
    _step: WorkflowStep,
    _capability: CapabilityManifest,
    resolved_input: Any,
    _memory_context: dict[str, Any],
    runtime: RuntimeContext,
) -> Any:
    """Keyword search over the agent's memory (`memory.search`). Input is a query
    string, or `{query, scope?, limit?}`. With an explicit `scope`, searches that
    memory scope; otherwise searches global memory + the agent's own team memory."""
    from jigga.runtime.memory_router import search as search_memory_all

    if isinstance(resolved_input, dict):
        query = str(resolved_input.get("query") or resolved_input.get("q") or "")
        scope = resolved_input.get("scope")
        limit = int(resolved_input.get("limit") or 10)
    else:
        query, scope, limit = str(resolved_input or ""), None, 10
    team = None if scope else _agent_team_id(runtime)
    results, notes = search_memory_all(runtime.home, query, scope=scope, team=team, limit=limit)
    payload = {"source": "capability.memory_search", "query": query, "scope": scope,
               "team": team, "results": results}
    if notes:
        # A backend that silently dropped out would have the agent read
        # keyword-only results believing its graph answered.
        payload["degraded"] = notes
        append_event(runtime.logs_dir, "memory.search.degraded", status="warn",
                     agent=getattr(runtime.agent, "id", None), notes=notes)
    return payload


def _remember_handler(
    _step: WorkflowStep,
    _capability: CapabilityManifest,
    resolved_input: Any,
    _memory_context: dict[str, Any],
    runtime: RuntimeContext,
) -> Any:
    """Persist a durable fact to the agent's team memory (`memory.remember`).
    Input is text, or `{text, type?, tags?}`."""
    from jigga.runtime.team_memory import append_team_memory
    from jigga.runtime.workspaces import ensure_agent_workspace

    if runtime.agent is None:
        raise ValueError("memory.remember requires an executing agent")
    if isinstance(resolved_input, dict):
        text = str(resolved_input.get("text") or resolved_input.get("content") or "")
        mem_type = str(resolved_input.get("type") or "fact")
        tags = list(resolved_input.get("tags") or [])
    else:
        text, mem_type, tags = str(resolved_input or ""), "fact", []
    if not text.strip():
        raise ValueError("memory.remember needs `text` to remember")
    team_id = ensure_agent_workspace(runtime.home, runtime.home / "teams", runtime.agent)
    # D4: when approval is required, sensitive types are parked for review instead
    # of written silently. Opt-in via `memory.require_approval` (off by default).
    from jigga.runtime.memory_proposals import propose, sensitive_requires_approval
    if sensitive_requires_approval(runtime.home, mem_type):
        prop = propose(runtime.home, team_id, text=text, type=mem_type, tags=tags,
                       source={"agent": runtime.agent.id})
        append_event(runtime.logs_dir, "memory.proposed", status="ask", agent=runtime.agent.id,
                     team=team_id, proposal=prop["id"], memory_type=mem_type)
        return {"source": "capability.memory_remember", "team": team_id, "proposed": prop["id"],
                "status": "pending_approval", "text": text}
    entry = append_team_memory(runtime.home, team_id, text=text, type=mem_type, tags=tags,
                               source={"agent": runtime.agent.id})
    return {"source": "capability.memory_remember", "team": team_id, "remembered": entry["id"], "text": text}


def _draft_prompt(agent: AgentConfig, resolved_input: Any) -> tuple[str, str]:
    """Build (system, user) prompt text for a draft_with_model step.

    The agent's name/role is the system prompt. The step input is the brief:
    a bare string is used as-is; a dict's `prompt`/`brief`/`instructions` becomes
    the ask and every other key (typically prior step outputs wired in via
    `input:`) is appended as a labelled context section.
    """
    system = f"You are {agent.name}. Role: {agent.role}".strip()
    if isinstance(resolved_input, str):
        return system, resolved_input
    if isinstance(resolved_input, dict):
        data = dict(resolved_input)
        ask = data.pop("prompt", None) or data.pop("brief", None) or data.pop("instructions", None) or ""
        parts = [str(ask)] if ask else []
        for key, value in data.items():
            rendered = value if isinstance(value, str) else json.dumps(value, indent=2, default=str)
            parts.append(f"## {key}\n{rendered}")
        return system, "\n\n".join(parts) if parts else json.dumps(resolved_input, indent=2, default=str)
    return system, json.dumps(resolved_input, indent=2, default=str)


class OutputContractError(ValueError):
    """A model-backed step declared `output_fields` and the reply didn't match."""


def _field_names(output_fields: list[dict[str, Any]]) -> list[str]:
    names: list[str] = []
    for spec in output_fields or []:
        name = str((spec or {}).get("name") or "").strip()
        if name and name not in names:
            names.append(name)
    return names


def _contract_instruction(output_fields: list[dict[str, Any]]) -> str:
    """Append the declared shape to the prompt as an explicit JSON contract."""
    lines = ["Reply with a single JSON object and nothing else — no prose before or after,",
             "no code fence. It must contain exactly these keys:"]
    for spec in output_fields:
        name = str(spec.get("name", "")).strip()
        kind = str(spec.get("type", "text")).strip() or "text"
        note = str(spec.get("description", "")).strip()
        lines.append(f"- {name} ({kind}){f' — {note}' if note else ''}")
    return "\n".join(lines)


def _parse_contract(raw: str, names: list[str], step_id: str) -> dict[str, Any]:
    """Parse and validate a contracted reply. Raises `OutputContractError` with
    the model's actual reply attached, because the failure people hit is "it
    returned something else" and the reply is the only useful evidence."""
    text = (raw or "").strip()
    if text.startswith("```"):   # tolerate a fenced block; nothing else
        text = text.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
    try:
        parsed = json.loads(text)
    except ValueError as exc:
        raise OutputContractError(
            f"step {step_id!r} declares output_fields but the model did not return JSON "
            f"({exc}). Reply began: {text[:200]!r}"
        ) from exc
    if not isinstance(parsed, dict):
        raise OutputContractError(
            f"step {step_id!r} declares output_fields but the model returned "
            f"{type(parsed).__name__}, not an object. Reply began: {text[:200]!r}"
        )
    missing = [name for name in names if name not in parsed]
    if missing:
        raise OutputContractError(
            f"step {step_id!r} reply is missing declared field(s) {', '.join(missing)} "
            f"(got: {', '.join(sorted(parsed)) or 'nothing'})"
        )
    return parsed


def _draft_with_model_handler(
    step: WorkflowStep,
    _capability: CapabilityManifest,
    resolved_input: Any,
    _memory_context: dict[str, Any],
    runtime: RuntimeContext,
) -> Any:
    """Make a workflow step *think*: route its brief through the agent's model.

    **Untyped (no `output_fields`)** returns the model's text directly so it
    chains cleanly — a downstream `input: {context: "${this_step}"}` receives the
    prose, and a `.md`/`.txt` `output:` writes it verbatim.

    **Typed** asks for JSON matching the declared fields and validates the reply.
    One declared field returns that field's value, so chaining is unchanged; more
    than one returns the dict, with each field additionally addressable as
    `${<output>.<field>}`.

    The typed form exists because the untyped one is luck-dependent. On the
    precursor stack an untyped node ran correctly for months on one machine and
    corrupted a file on another, purely because that model happened to reply with
    raw text rather than JSON — a class of bug that passes every test you write
    and fails on a model upgrade (FIELD_LESSONS §3.1).
    """
    if runtime.agent is None:
        raise ValueError("draft_with_model requires an executing agent")
    names = _field_names(getattr(step, "output_fields", None) or [])
    system, brief = _draft_prompt(runtime.agent, resolved_input)
    if names:
        system = f"{system}\n\n{_contract_instruction(step.output_fields)}"
    task = {"id": f"draft_{step.id}", "title": step.action, "description": brief}
    items = [
        ModelCallItem(id=f"draft_system:{step.id}", role="system", content=system),
        ModelCallItem(id=f"step:{step.id}", role="user", content=brief),
    ]
    request = ModelCallRequest(
        agent_id=runtime.agent.id,
        role=runtime.agent.role,
        task=task,
        items=items,
        model=resolve_agent_model(runtime.agent),
        model_profile=resolve_agent_model_profile(runtime.agent),
        dry_run=False,
    )
    result = call_model(runtime.home, runtime.logs_dir, request)
    if result.status != "ok":
        # Typed, not RuntimeError: the workflow engine classifies on the
        # category (rate_limit → retry with backoff; auth → stop) and reads the
        # provider's Retry-After off the exception.
        from jigga.runtime.model_router import error_from_result

        raise error_from_result(result, context=f"draft_with_model step {step.id!r} failed")
    if not names:
        return result.content
    parsed = _parse_contract(result.content, names, step.id)
    return parsed[names[0]] if len(names) == 1 else {name: parsed[name] for name in names}


def _skill_pack_handler(
    step: WorkflowStep,
    capability: CapabilityManifest,
    resolved_input: Any,
    memory_context: dict[str, Any],
    runtime: RuntimeContext,
) -> Any:
    """Dispatch a skill_pack capability.

    Loads the capability's `instructions` file from the pack directory, puts it
    in the system role of a model call, and feeds the resolved step input as
    the user role. The memory_context rides along so a scoped agent can ground
    the response in its memory.
    """
    if not capability.source or capability.source == "builtin":
        raise ValueError(
            f"skill_pack capability {capability.name!r} requires a file-backed source "
            "(bundled skill packs are not supported)."
        )
    pack_dir = Path(capability.source).parent
    instructions_path = pack_dir / capability.instructions
    if not instructions_path.exists():
        raise ValueError(
            f"skill_pack {capability.name!r} missing instructions at {instructions_path}"
        )
    instructions = instructions_path.read_text(encoding="utf-8")

    if runtime.agent is None:
        raise ValueError("skill_pack invocation requires an executing agent")

    rendered_input = (
        json.dumps(resolved_input, indent=2)
        if not isinstance(resolved_input, str)
        else resolved_input
    )
    task = {"id": f"skill_{step.id}", "title": step.action, "description": rendered_input}
    items = [
        ModelCallItem(
            id="skill_instructions",
            role="system",
            content=f"You are the {capability.name!r} skill.\n\n{instructions}",
        ),
        ModelCallItem(
            id=f"step:{step.id}",
            role="user",
            content=f"Action: {step.action}\nInput:\n{rendered_input}",
        ),
    ]
    request = ModelCallRequest(
        agent_id=runtime.agent.id,
        role=runtime.agent.role,
        task=task,
        items=items,
        model=resolve_agent_model(runtime.agent),
        model_profile=resolve_agent_model_profile(runtime.agent),
        dry_run=False,
    )
    result = call_model(runtime.home, runtime.logs_dir, request)
    return {
        "source": "capability.skill_pack",
        "skill": capability.name,
        "action": step.action,
        "model_provider": result.provider,
        "model": result.model,
        "content": result.content,
        "memory_context": memory_context,
    }


def _capability_secrets_required(capability: CapabilityManifest) -> list[str]:
    secrets = (
        capability.permissions.get("secrets")
        if isinstance(capability.permissions, dict)
        else None
    )
    if isinstance(secrets, dict):
        return [str(item) for item in (secrets.get("required") or [])]
    return []


def _mcp_restricted_env(capability: CapabilityManifest) -> dict[str, str]:
    """Thin wrapper that delegates to runtime.sandbox. Kept for backwards-compat
    in case callers want the env dict without spawning a process."""
    return build_restricted_env(_capability_secrets_required(capability))


def _mcp_server_handler(
    step: WorkflowStep,
    capability: CapabilityManifest,
    resolved_input: Any,
    _memory_context: dict[str, Any],
    runtime: RuntimeContext,
) -> Any:
    """Dispatch an mcp_server capability.

    Spawns the declared command + args as a subprocess and exchanges JSON-RPC
    over stdio per the MCP spec. The subprocess runs in the pack directory so
    relative args (e.g. `server.py`) resolve correctly; env is restricted to
    PATH/HOME/etc. plus any secrets the manifest explicitly requested.
    """
    if not capability.command:
        raise ValueError(
            f"mcp_server capability {capability.name!r} has no command declared"
        )
    if runtime.agent is None:
        raise ValueError("mcp_server invocation requires an executing agent")

    if capability.source and capability.source != "builtin":
        cwd: Path = Path(capability.source).parent
    else:
        cwd = runtime.home

    arguments = (
        resolved_input
        if isinstance(resolved_input, dict)
        else {"input": resolved_input}
    )
    # E3a: an MCP server's egress is bounded to its manifest's declared
    # network allowlist via the per-invocation proxy. A manifest with no
    # network block gets zero egress hosts (deny-all proxy); one declaring
    # broad access must say so explicitly (allow: ["*"]), which the approval
    # flow surfaces to the user.
    net = (capability.permissions or {}).get("network")
    if isinstance(net, dict):
        egress = [str(t) for t in (net.get("allow") or ([net["target"]] if net.get("target") else []))]
    else:
        egress = []
    spec = SandboxSpec(
        command=capability.command,
        args=list(capability.args),
        cwd=cwd,
        secrets_required=_capability_secrets_required(capability),
        timeout_seconds=float(
            capability.requires.get("timeout_seconds", 30)
            if isinstance(capability.requires, dict)
            else 30
        ),
        egress_allow=egress,
        logs_dir=runtime.logs_dir,
        label=f"mcp:{capability.name}",
    )
    result = call_mcp_tool(spec, tool_name=step.action, arguments=arguments)
    return {
        "source": "capability.mcp_server",
        "capability": capability.name,
        "action": step.action,
        "result": result,
    }
