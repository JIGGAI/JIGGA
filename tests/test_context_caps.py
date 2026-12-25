"""Configurable context-pack caps.

#86 hard-coded the caps at AGENTS/SOUL 1,500 and 9,000 total chars: an authored
chief-of-staff charter was cut at ~375 tokens, silently. The caps now default to
modern sizes, are configurable in config.yaml (and per agent), are validated by
`jigga validate`, and clipping shows up in `jigga doctor`.
"""

from __future__ import annotations

from pathlib import Path

import yaml

from jigga.commands.init import init_runtime
from jigga.core.config import load_agents, load_teams
from jigga.core.io import write_yaml
from jigga.runtime.capabilities import CapabilityRegistry
from jigga.runtime.context_pack import (
    _LAYER_LIMITS,
    _TOTAL_LIMIT,
    VOLATILE_BOUNDARY,
    assemble_agent_context,
    context_config_problems,
    preview_agent_context,
    resolve_context_limits,
)
from jigga.runtime.doctor import _check_config, _check_context_caps
from jigga.runtime.team_memory import append_team_memory
from jigga.runtime.validation import validate_agent, validate_runtime_config
from jigga.runtime.workspaces import scaffold_workspace, workspace_dir


def _setup(paths, *, agent_extra: dict | None = None):
    write_yaml(paths.teams / "mt.yaml",
               {"id": "mt", "name": "Marketing", "purpose": "Launch copy",
                "agents": [{"id": "writer", "role": "copywriter"}]})
    write_yaml(paths.agents / "writer.yaml",
               {"id": "writer", "name": "Writer", "role": "copywriter",
                "memory_scope": "task_only", "tools": [], "permissions": {},
                **(agent_extra or {})})
    scaffold_workspace(paths.home, load_teams(paths.teams)["mt"])
    return load_agents(paths.agents)["writer"]


def _write(paths, relpath: str, content: str) -> None:
    path = workspace_dir(paths.home, "mt") / relpath
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _set_config(paths, context: dict) -> None:
    config_file = paths.home / "config.yaml"
    config = yaml.safe_load(config_file.read_text(encoding="utf-8")) if config_file.exists() else {}
    config = config or {}
    config["context"] = context
    config_file.write_text(yaml.safe_dump(config), encoding="utf-8")


def _assemble(paths, agent, **kw):
    registry = CapabilityRegistry.load(user_capabilities=paths.capabilities,
                                       approvals_dir=paths.policies)
    return assemble_agent_context(paths.home, agent, "mt", registry=registry, **kw)


def _layer(stats, name):
    return next(layer for layer in stats.layers if layer.name == name)


# --- defaults ----------------------------------------------------------------


def test_defaults_are_modern_sizes(tmp_path: Path) -> None:
    paths = init_runtime(tmp_path)
    limits = resolve_context_limits(paths.home)
    assert limits.total == 60000 == _TOTAL_LIMIT
    assert limits.layer("AGENTS") == 20000
    assert limits.layer("SOUL") == 20000
    assert limits.layer("USER") == 4000
    assert limits.layer("TOOLS") == limits.layer("MEMORY") == limits.layer("TEAM") == 6000
    for name in ("inbox", "recent", "shared-context"):
        assert limits.layer(name) == 4000
    assert limits.layer("lanes") == limits.default_layer  # no specific cap → the default


def test_a_real_charter_now_fits_unclipped(tmp_path: Path) -> None:
    """The motivating case: a ~12k-char authored AGENTS.md was cut at 1.5k."""
    paths = init_runtime(tmp_path)
    agent = _setup(paths)
    charter = "# Charter\n" + "".join(f"- rule {i}: do the thing well.\n" for i in range(400))
    assert 9000 < len(charter) < 20000
    _write(paths, "roles/writer/AGENTS.md", charter)

    text, _layers, stats = _assemble(paths, agent)

    agents = _layer(stats, "AGENTS")
    assert agents.clipped is False
    assert "rule 399" in text
    assert stats.hit_total_cap is False
    assert stats.total_limit == 60000


# --- config override -----------------------------------------------------------


def test_config_yaml_overrides_layer_and_total(tmp_path: Path) -> None:
    paths = init_runtime(tmp_path)
    agent = _setup(paths)
    _set_config(paths, {"total_max_chars": 12345, "layer_max_chars": {"AGENTS": 800, "SOUL": 30000}})

    limits = resolve_context_limits(paths.home, agent)
    assert limits.total == 12345
    assert limits.layer("AGENTS") == 800
    assert limits.layer("SOUL") == 30000
    assert limits.layer("USER") == _LAYER_LIMITS["USER"]   # untouched layers keep defaults

    _write(paths, "roles/writer/AGENTS.md", "a" * 5000)
    _text, _layers, stats = _assemble(paths, agent)
    agents = _layer(stats, "AGENTS")
    assert agents.clipped is True
    assert agents.included <= 800 + 60
    assert stats.total_limit == 12345


def test_agent_yaml_overrides_config_yaml(tmp_path: Path) -> None:
    paths = init_runtime(tmp_path)
    _set_config(paths, {"layer_max_chars": {"AGENTS": 800}})
    agent = _setup(paths, agent_extra={"context": {"layer_max_chars": {"AGENTS": 9000},
                                                   "total_max_chars": 50000}})
    limits = resolve_context_limits(paths.home, agent)
    assert limits.layer("AGENTS") == 9000      # agent beats config.yaml
    assert limits.total == 50000
    # Another agent without its own block still gets config.yaml's value.
    assert resolve_context_limits(paths.home).layer("AGENTS") == 800


def test_invalid_values_are_ignored_at_runtime(tmp_path: Path) -> None:
    """A typo must not crash the supervisor tick — validate reports it instead."""
    paths = init_runtime(tmp_path)
    _set_config(paths, {"total_max_chars": "lots", "layer_max_chars": {"AGENTS": -5, "NOPE": 9000}})
    limits = resolve_context_limits(paths.home)
    assert limits.total == _TOTAL_LIMIT
    assert limits.layer("AGENTS") == _LAYER_LIMITS["AGENTS"]
    assert "NOPE" not in limits.layers


# --- per-layer clip + total cap ------------------------------------------------


def test_per_layer_clip_is_marked_and_measured(tmp_path: Path) -> None:
    paths = init_runtime(tmp_path)
    agent = _setup(paths)
    _set_config(paths, {"layer_max_chars": {"SOUL": 1000}})
    _write(paths, "roles/writer/SOUL.md", "s" * 3000)

    text, _layers, stats = _assemble(paths, agent)

    soul = _layer(stats, "SOUL")
    assert soul.clipped is True and soul.dropped is False
    assert soul.available > 3000
    assert soul.included < 1100
    assert "…(truncated)" in text
    assert soul in stats.clipped_layers()


def test_total_cap_drops_volatile_layers_last_and_keeps_boundary_order(tmp_path: Path) -> None:
    paths = init_runtime(tmp_path)
    agent = _setup(paths)
    _set_config(paths, {"total_max_chars": 2500})
    _write(paths, "roles/writer/AGENTS.md", "a" * 2000)
    _write(paths, "notes/plan.md", "p" * 2000)
    append_team_memory(paths.home, "mt", text="ICP is indie devs", type="fact")

    text, layers, stats = _assemble(paths, agent)

    assert stats.hit_total_cap is True
    assert stats.chars <= 2500
    dropped = [layer for layer in stats.layers if layer.dropped]
    assert dropped and all(layer.name not in layers for layer in dropped)
    # Budget is spent in order, so everything dropped sits AFTER everything kept:
    # the volatile tail (shared context here) loses first, the charter never does.
    first_dropped = stats.layers.index(dropped[0])
    assert all(layer.dropped for layer in stats.layers[first_dropped:])
    assert "shared-context" in {layer.name for layer in dropped}
    assert "AGENTS" in layers


def test_volatile_layers_stay_below_the_cache_boundary(tmp_path: Path) -> None:
    paths = init_runtime(tmp_path)
    agent = _setup(paths)
    _write(paths, "roles/writer/AGENTS.md", "charter " * 500)
    append_team_memory(paths.home, "mt", text="ICP is indie devs", type="fact")
    text, _layers, _stats = _assemble(paths, agent)
    stable, volatile = text.split(VOLATILE_BOUNDARY)
    assert "## Your role on the team" in stable
    assert "## What you've done recently" in volatile


def test_memory_nudge_follows_the_configured_memory_cap(tmp_path: Path) -> None:
    paths = init_runtime(tmp_path)
    agent = _setup(paths)
    _write(paths, "roles/writer/MEMORY.md", "# MEMORY\n" + "fact line\n" * 300)   # ~3k chars
    text, _layers, _stats = _assemble(paths, agent)
    assert "consolidate/prune" not in text            # 3k of the 6k default: under 80%
    _set_config(paths, {"layer_max_chars": {"MEMORY": 3000}})
    text, _layers, _stats = _assemble(paths, agent)
    assert "consolidate/prune" in text                # over 80% of a 3k cap


def test_shared_context_gives_priorities_room_next_to_a_long_plan(tmp_path: Path) -> None:
    paths = init_runtime(tmp_path)
    agent = _setup(paths)
    _write(paths, "notes/plan.md", "p" * 10000)
    _write(paths, "shared-context/priorities.md", "PRIORITY-ONE")
    text, _layers, _stats = _assemble(paths, agent)
    assert "PRIORITY-ONE" in text


# --- validate ----------------------------------------------------------------------


def test_validate_reports_bad_context_config() -> None:
    assert validate_runtime_config({}) == []
    assert validate_runtime_config({"context": {"total_max_chars": 60000,
                                                "layer_max_chars": {"AGENTS": 20000}}}) == []
    problems = validate_runtime_config({"context": {"total_max_chars": "lots",
                                                    "layer_max_chars": {"AGENTS": 10, "NOPE": 9000},
                                                    "extra": 1}})
    errors = [p for p in problems if not p.startswith("warning:")]
    warnings = [p for p in problems if p.startswith("warning:")]
    assert any("total_max_chars" in p for p in errors)
    assert any("layer_max_chars.AGENTS" in p for p in errors)
    assert any("NOPE" in p for p in warnings)
    assert any("context.extra" in p for p in warnings)
    assert context_config_problems([1, 2], where="x") == ["x: context must be a mapping, got list"]


def test_validate_reports_bad_agent_context(tmp_path: Path) -> None:
    paths = init_runtime(tmp_path)
    agent = _setup(paths, agent_extra={"context": {"layer_max_chars": "big"}})
    problems = validate_agent(agent)
    assert any("agent writer" in p and "layer_max_chars" in p for p in problems)


def test_doctor_config_check_fails_on_bad_context_config(tmp_path: Path) -> None:
    paths = init_runtime(tmp_path)
    _setup(paths)
    _set_config(paths, {"total_max_chars": 0})
    check = _check_config(paths)
    assert check.status == "fail"
    assert "total_max_chars" in check.detail


# --- doctor warning ----------------------------------------------------------------


def test_doctor_names_the_agent_and_layer_that_is_clipped(tmp_path: Path) -> None:
    paths = init_runtime(tmp_path)
    _setup(paths)
    check = _check_context_caps(paths)
    assert check.status == "ok", check.detail

    _set_config(paths, {"layer_max_chars": {"AGENTS": 500}})
    _write(paths, "roles/writer/AGENTS.md", "a" * 2000)
    check = _check_context_caps(paths)
    assert check.status == "warn"
    assert "writer:AGENTS clipped" in check.detail
    assert "cap 500" in check.detail
    assert check.hint and "jigga agents context" in check.hint


def test_doctor_skips_disabled_agents(tmp_path: Path) -> None:
    paths = init_runtime(tmp_path)
    _setup(paths)
    _set_config(paths, {"layer_max_chars": {"AGENTS": 500}})
    _write(paths, "roles/writer/AGENTS.md", "a" * 2000)
    config = yaml.safe_load((paths.home / "config.yaml").read_text(encoding="utf-8"))
    config["disabled"] = {"agents": ["writer"]}
    (paths.home / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    assert _check_context_caps(paths).status == "ok"


def test_preview_is_read_only_and_matches_a_run(tmp_path: Path) -> None:
    paths = init_runtime(tmp_path)
    agent = _setup(paths)
    before = sorted(p for p in paths.home.rglob("*"))
    text, layers, stats = preview_agent_context(paths.home, agent)
    assert sorted(p for p in paths.home.rglob("*")) == before
    expected_text, expected_layers, _ = _assemble(paths, agent)
    assert (text, layers) == (expected_text, expected_layers)
    assert stats.chars == sum(layer.included for layer in stats.layers)


def test_agents_context_cli(tmp_path: Path, capsys) -> None:
    import json

    from jigga.cli import main

    paths = init_runtime(tmp_path)
    _setup(paths)
    _set_config(paths, {"layer_max_chars": {"AGENTS": 500}})
    _write(paths, "roles/writer/AGENTS.md", "a" * 2000)
    assert main(["--home", str(paths.home), "agents", "context", "writer"]) == 0
    out = capsys.readouterr().out
    assert "AGENTS" in out and "CLIPPED" in out
    assert main(["--home", str(paths.home), "agents", "context", "writer", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["caps"]["layer_max_chars"]["AGENTS"] == 500
    assert data["caps"]["total_max_chars"] == 60000
    assert any(d["name"] == "AGENTS" and d["clipped"] for d in data["layer_detail"])
    assert main(["--home", str(paths.home), "agents", "context", "nobody"]) == 1
