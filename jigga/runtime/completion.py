"""Evidence-gated completion for code-change tickets.

`tickets.close` already made `done` reachable only by the lead from the close
lane. What it never asked is whether anything was actually shipped: a ticket
that reached `ready-for-pr` by a handoff-loop redirect — QA had *failed* it —
could be closed `completed` with no branch, no commit, no test run and no PR
(audit of trace_ac4c635ce213). The board said done; nothing existed.

A code-change ticket is complete only with all of:

- ``branch`` and a ``commit_sha`` (7–40 hex) that was ``pushed``;
- ``tests``: the command that ran and its result;
- ``qa``: outcome ``pass`` plus evidence (a log excerpt, a link, a report path);
- ``pr_url``: an http(s) URL;
- ``lead_acceptance`` (who accepted), or an explicit ``override`` with who and why.

Evidence lives on the ticket at ``metadata.evidence`` and is merged in by
`tickets.handoff` / `tickets.close` (``evidence: {...}``) — every merge is an
audit event, so the record of *what* was claimed and *by whom* is durable.

Which tickets this applies to: a ticket with ``metadata.kind: code_change``, or
any ticket on a team whose ``policies.completion.require_evidence`` is true.
Other tickets (a marketing brief, a chat reply) are unaffected.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from jigga.core.models import Task

_SHA = re.compile(r"^[0-9a-fA-F]{7,40}$")
_TICKET_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{2,}$")
_URL = re.compile(r"^https?://\S+$")

EVIDENCE_FIELDS = ("branch", "commit_sha", "pushed", "tests", "qa", "pr_url", "lead_acceptance", "override")
CODE_CHANGE_KINDS = frozenset({"code_change", "code-change", "code"})


class CompletionEvidenceError(ValueError):
    """A completion was attempted without the evidence the ticket requires."""

    def __init__(self, task_id: str, missing: list[str]) -> None:
        super().__init__(f"Ticket {task_id} cannot be completed; missing evidence: {', '.join(missing)}")
        self.task_id = task_id
        self.missing = missing


@dataclass
class CompletionVerdict:
    ok: bool
    required: bool
    missing: list[str] = field(default_factory=list)
    evidence: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "required": self.required, "missing": list(self.missing)}


def _team_requires_evidence(task: Task, teams_dir: Path | None) -> bool:
    team_id = (task.metadata or {}).get("team_id")
    if not team_id or teams_dir is None:
        return False
    try:
        from jigga.core.config import load_teams

        team = load_teams(teams_dir).get(team_id)
    except Exception:  # noqa: BLE001 — an unreadable team must not make evidence optional...
        return True     # ...so fail closed: require it.
    if team is None:
        return False
    completion = (team.policies or {}).get("completion") or {}
    return bool(completion.get("require_evidence"))


def evidence_required(task: Task, teams_dir: Path | None = None) -> bool:
    kind = str((task.metadata or {}).get("kind") or "").strip().lower()
    return kind in CODE_CHANGE_KINDS or _team_requires_evidence(task, teams_dir)


def _nonempty(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def validate_evidence(task_id: str | None, evidence: dict[str, Any] | None) -> list[str]:
    """Names of every missing/invalid evidence item (empty = complete)."""
    ev = evidence or {}
    missing: list[str] = []
    if not task_id or not _TICKET_ID.match(str(task_id)):
        missing.append("ticket_id")
    if not _nonempty(ev.get("branch")):
        missing.append("branch")
    if not (isinstance(ev.get("commit_sha"), str) and _SHA.match(ev["commit_sha"].strip())):
        missing.append("commit_sha")
    if ev.get("pushed") is not True:
        missing.append("pushed")
    tests = ev.get("tests")
    if not (isinstance(tests, dict) and _nonempty(tests.get("command")) and _nonempty(tests.get("result"))):
        missing.append("tests")
    qa = ev.get("qa")
    if not (isinstance(qa, dict) and str(qa.get("outcome") or "").lower() in {"pass", "passed"}
            and _nonempty(qa.get("evidence"))):
        missing.append("qa")
    if not (isinstance(ev.get("pr_url"), str) and _URL.match(ev["pr_url"].strip())):
        missing.append("pr_url")
    acceptance = ev.get("lead_acceptance")
    override = ev.get("override")
    accepted = isinstance(acceptance, dict) and _nonempty(acceptance.get("by"))
    overridden = isinstance(override, dict) and _nonempty(override.get("by")) and _nonempty(override.get("reason"))
    if not (accepted or overridden):
        missing.append("lead_acceptance")
    return missing


def check_completion(task: Task, teams_dir: Path | None = None) -> CompletionVerdict:
    """The verdict for completing `task` right now."""
    evidence = dict((task.metadata or {}).get("evidence") or {})
    if not evidence_required(task, teams_dir):
        return CompletionVerdict(ok=True, required=False, evidence=evidence)
    missing = validate_evidence(task.id, evidence)
    return CompletionVerdict(ok=not missing, required=True, missing=missing, evidence=evidence)


def merge_evidence(existing: dict[str, Any] | None, incoming: Any, *, actor: str | None) -> dict[str, Any]:
    """Merge a caller's `evidence` into the ticket's. Only known fields are kept;
    `lead_acceptance`/`override` are stamped with the actor so nobody can
    accept on someone else's behalf by writing a different name."""
    merged = dict(existing or {})
    if not isinstance(incoming, dict):
        return merged
    for key in EVIDENCE_FIELDS:
        if key not in incoming:
            continue
        value = incoming[key]
        if key in {"lead_acceptance", "override"} and isinstance(value, dict):
            value = {**value, "by": actor or value.get("by")}
        if key == "lead_acceptance" and value is True:
            value = {"by": actor}
        merged[key] = value
    return merged
