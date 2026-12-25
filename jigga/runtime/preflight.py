"""Workflow preflight: every capability a workflow needs, checked before it starts.

trace_ac4c635ce213: `ship_a_change` started, its first node asked for
`draft_with_model` on `engineering-team-dev`, the grant check refused it, and
the run was left half-open while the team run that launched it reported
success. The information to refuse the whole run existed before the first
node ran — the workflow names its agents and actions, and the agents' grants
are on disk. Preflight does that comparison up front and returns a structured
verdict, so a missing grant is a BLOCKED run with a remediation, not a failed
node discovered halfway through.

Only problems that make a required node certain to fail block the run:
missing grant, unregistered action, missing (non-optional) agent. Risk-level
approval gates are not preflight failures — those park the run for a human,
which is the designed behaviour.
"""

from __future__ import annotations

from typing import Any

from jigga.core.models import AgentConfig, WorkflowConfig
from jigga.runtime.capabilities import CapabilityRegistry
from jigga.runtime.policy import evaluate_tool_grant

# Node types whose action is implied (mirrors workflow_engine._NODE_TYPE_ACTIONS;
# duplicated rather than imported to keep this module import-cycle free).
_IMPLIED_ACTIONS = {"llm": "draft_with_model", "media": "media.generate_image"}
_ENGINE_INTERNAL = {"human_approval", "writeback"}


def _items(workflow: WorkflowConfig) -> list[dict[str, Any]]:
    if workflow.nodes:
        return [
            {"id": node.id, "agent": node.agent, "optional": node.optional,
             "action": node.action or _IMPLIED_ACTIONS.get(node.type, "")}
            for node in workflow.nodes if node.type not in _ENGINE_INTERNAL
        ]
    return [{"id": step.id, "agent": step.agent, "optional": step.optional, "action": step.action}
            for step in workflow.steps]


def required_capabilities(workflow: WorkflowConfig) -> dict[str, list[str]]:
    """{agent_id: [actions]} the workflow will invoke, in declaration order."""
    required: dict[str, list[str]] = {}
    for item in _items(workflow):
        if item["action"]:
            actions = required.setdefault(item["agent"] or "", [])
            if item["action"] not in actions:
                actions.append(item["action"])
    return required


def required_inputs(workflow: WorkflowConfig) -> list[str]:
    """Inputs the workflow declares `required: true` (`inputs: {ticket: {required: true}}`)."""
    names = []
    for name, spec in (workflow.inputs or {}).items():
        if isinstance(spec, dict) and spec.get("required"):
            names.append(str(name))
    return names


def preflight_workflow(
    workflow: WorkflowConfig,
    agents: dict[str, AgentConfig],
    registry: CapabilityRegistry | None,
    *,
    trigger: dict[str, Any] | None = None,
    check_inputs: bool = True,
) -> dict[str, Any]:
    """Compare what the workflow needs with what its agents are granted.

    Returns ``{"ok", "required", "violations", "warnings"}``. Each violation is
    ``{step, agent, action, code, missing, reason, remediation}``. Violations on
    optional steps are reported as warnings and do not block.
    """
    violations: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    if check_inputs:
        provided = trigger or {}
        for name in required_inputs(workflow):
            if provided.get(name) in (None, ""):
                violations.append({
                    "step": None, "agent": None, "action": None, "code": "input_missing",
                    "missing": [], "input": name,
                    "reason": f"Workflow {workflow.id!r} requires input {name!r} and none was given.",
                    "remediation": (f"Start it with the {name} it works on, e.g. "
                                    f"`jigga workflow run {workflow.id} --{name} <id>` "
                                    f"or `--input {name}=<value>`.") if name == "ticket" else
                                   f"Start it with `--input {name}=<value>`.",
                })
    for item in _items(workflow):
        action, agent_id = item["action"], item["agent"]
        agent = agents.get(agent_id or "")
        problem: dict[str, Any] | None = None
        if registry is not None and action and registry.resolve_action(action) is None:
            problem = {"code": "capability_unavailable", "missing": [action],
                       "reason": f"No capability registered for action {action!r}.",
                       "remediation": f"Install or enable a capability that provides {action!r}."}
        elif agent_id and agent is None:
            if item["optional"]:
                continue  # optional + absent agent = the node is skipped by design
            problem = {"code": "agent_missing", "missing": [],
                       "reason": f"Agent {agent_id!r} is not installed.",
                       "remediation": f"Create agents/{agent_id}.yaml or reassign step {item['id']!r}."}
        elif agent is not None and action:
            grant = evaluate_tool_grant(agent, action)
            if grant.status != "allow":
                problem = {"code": "capability_missing", "missing": [action],
                           "reason": grant.reason,
                           "remediation": f"Add `{action}` under `tools:` in agents/{agent.id}.yaml, "
                                          f"then resume the run."}
        if problem is None:
            continue
        entry = {"step": item["id"], "agent": agent_id, "action": action, **problem}
        (warnings if item["optional"] else violations).append(entry)
    return {
        "ok": not violations,
        "required": required_capabilities(workflow),
        "violations": violations,
        "warnings": warnings,
    }
