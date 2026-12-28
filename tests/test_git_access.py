"""Sandbox git/GitHub access (git_access): repo binds, sandbox HOME, and the
JIGGA-mediated push / gh path. Every remote here is a LOCAL bare repo; no test
talks to GitHub. `gh` is a fake script that echoes what it received."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from jigga.commands.init import init_runtime
from jigga.core.io import write_yaml
from jigga.core.models import AgentConfig
from jigga.runtime import git_access
from jigga.runtime.git_access import (
    GitAccessError,
    GitPermissions,
    classify,
    discover_repo,
    plan_gh,
    plan_push,
    redact,
    sandbox_git_mounts,
)
from jigga.runtime.secrets_broker import set_secret
from jigga.tools.safe_process import ProcessPolicyError, run_safe_process

TOKEN = "github_pat_TESTTOKEN_0123456789abcdefSECRET"

_ENV = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t"}


def _git(*args: str, cwd: Path) -> str:
    env = {**os.environ, **_ENV}
    done = subprocess.run(["git", *args], cwd=str(cwd), env=env, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> dict[str, Path]:
    """remote.git (bare) ← main repo (main branch) + linked worktree on agents/eng."""
    remote = tmp_path / "remote.git"
    _git("init", "--bare", "-q", "-b", "main", str(remote), cwd=tmp_path)
    main = tmp_path / "main"
    _git("init", "-q", "-b", "main", str(main), cwd=tmp_path)
    (main / "README.md").write_text("hi\n")
    _git("add", "README.md", cwd=main)
    _git("commit", "-q", "-m", "init", cwd=main)
    _git("remote", "add", "origin", str(remote), cwd=main)
    _git("push", "-q", "origin", "main", cwd=main)
    work = tmp_path / "Projects" / "wt"
    work.parent.mkdir()
    _git("worktree", "add", "-q", "-b", "agents/eng", str(work), "main", cwd=main)
    other = tmp_path / "other"
    _git("worktree", "add", "-q", "-b", "agents/other", str(other), "main", cwd=main)
    return {"remote": remote, "main": main, "work": work, "other": other, "root": tmp_path}


def _agent(work: Path, git: dict | None = None, extra: dict | None = None) -> AgentConfig:
    perms: dict = {"shell": {"mode": "allow"}, "filesystem": {"allow": [str(work)]}}
    if git is not None:
        perms["git"] = git
    perms.update(extra or {})
    return AgentConfig(id="engineering-team-dev", name="Dev", role="dev", permissions=perms)


def _home(root: Path, backend: str = "none"):
    paths = init_runtime(root / "jhome", examples=False)
    write_yaml(paths.config, {"sandbox": {"backend": backend}})
    return paths


def _run(agent, command, cwd, paths):
    return run_safe_process(agent, command, cwd, paths.home / "artifacts", apply=True,
                            home=paths.home, timeout_seconds=60)


def _out(record) -> str:
    return Path(record["stdout"]).read_text() + Path(record["stderr"]).read_text()


def _all_text(root: Path) -> str:
    chunks = []
    for path in root.rglob("*"):
        if path.is_file() and "secrets" not in path.parts:
            try:
                chunks.append(path.read_text(encoding="utf-8", errors="ignore"))
            except OSError:
                pass
    return "\n".join(chunks)


# ---------------------------------------------------------------- config


def test_permissions_default_disabled_and_parsed() -> None:
    off = GitPermissions.from_agent(AgentConfig(id="x", name="X", role="r"))
    assert not off.enabled and off.credentials is None and off.gh == ()
    assert off.user_name == "JIGGA x"
    on = GitPermissions.from_agent(AgentConfig(id="x", name="X", role="r", permissions={"git": {
        "remote": "https://github.com/JIGGAI/JIGGA.git", "credentials": "tok",
        "gh": ["pr  create"], "user": {"name": "N", "email": "e@x"}}}))
    assert on.enabled and on.push_refs == ("refs/heads/agents/*",) and on.gh == ("pr create",)
    assert on.repo_slug == "JIGGAI/JIGGA" and on.user_email == "e@x"
    assert on.ref_allowed("refs/heads/agents/eng") and not on.ref_allowed("refs/heads/main")
    assert GitPermissions(remote="/tmp/x.git").repo_slug is None
    assert GitPermissions(remote="https://github.com/a/b/c").repo_slug is None


def test_classify() -> None:
    assert classify(["git", "push", "origin", "x"]) == "git.push"
    assert classify(["/usr/bin/git", "-c", "a=b", "push"]) == "git.push"
    assert classify(["git", "status"]) is None
    assert classify(["gh", "pr", "list"]) == "gh"
    assert classify(["echo", "push"]) is None and classify([]) is None


def test_redact_covers_raw_and_basic_auth_forms() -> None:
    import base64

    enc = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
    text = redact(f"a {TOKEN} b {enc}", [TOKEN])
    assert TOKEN not in text and enc not in text and text.count("***") == 2
    assert redact("", [TOKEN]) == "" and redact("x", [""]) == "x"


# ---------------------------------------------------------------- discovery/binds


def test_discover_linked_worktree_and_main(repo) -> None:
    layout = discover_repo(repo["work"])
    assert layout and layout.linked
    assert layout.common_dir == (repo["main"] / ".git").resolve()
    assert layout.git_dir.parent == layout.common_dir / "worktrees"
    sub = repo["work"] / "pkg"
    sub.mkdir()
    assert discover_repo(sub).toplevel == repo["work"].resolve()
    main = discover_repo(repo["main"])
    assert main and not main.linked and main.git_dir == main.common_dir
    assert discover_repo(repo["root"] / "nowhere") is None


def test_discover_refuses_redirected_dotgit(repo, tmp_path: Path) -> None:
    """An agent rewriting its .git file to point at a sibling worktree's gitdir
    (whose back-link points elsewhere) gets no binds at all."""
    other_gitdir = discover_repo(repo["other"]).git_dir
    (repo["work"] / ".git").write_text(f"gitdir: {other_gitdir}\n")
    assert discover_repo(repo["work"]) is None
    (repo["work"] / ".git").write_text("gitdir: /etc\n")
    assert discover_repo(repo["work"]) is None
    (repo["work"] / ".git").write_text("garbage")
    assert discover_repo(repo["work"]) is None
    link = tmp_path / "sym"
    link.mkdir()
    (link / ".git").symlink_to(repo["main"] / ".git")
    assert discover_repo(link) is None


def test_mounts_scope_and_overlays(repo) -> None:
    agent = _agent(repo["work"])
    mounts, skipped = sandbox_git_mounts(agent, repo["work"])
    assert skipped is None
    layout = discover_repo(repo["work"])
    common, gd = str(layout.common_dir), str(layout.git_dir)
    ops = [(op, dest) for op, _src, dest in mounts]
    assert ("bind", common) in ops and ("bind", gd) in ops
    # sibling worktrees hidden, then own gitdir re-exposed on top
    assert ops.index(("tmpfs", f"{common}/worktrees")) < ops.index(("bind", gd))
    assert ("ro-bind", f"{common}/config") in ops and ("ro-bind", f"{common}/hooks") in ops
    # nothing outside the repo's .git (and no home secrets) is exposed
    for _op, src, dest in mounts:
        assert dest.startswith(common) or dest.startswith(str(repo["work"].resolve()))
        assert ".ssh" not in dest and ".config/gh" not in dest


def test_mounts_respect_deny_and_subdir_allow(repo) -> None:
    denied = _agent(repo["work"], extra={"filesystem": {"allow": [str(repo["work"])],
                                                        "deny": [str(repo["main"])]}})
    mounts, skipped = sandbox_git_mounts(denied, repo["work"])
    assert mounts == [] and "denied" in skipped
    sub = repo["work"] / "pkg"
    sub.mkdir()
    narrow = _agent(sub)
    mounts, skipped = sandbox_git_mounts(narrow, sub)
    assert mounts == [] and "outside the allow list" in skipped
    wide = _agent(repo["work"])
    mounts, _ = sandbox_git_mounts(wide, sub)
    assert mounts[0] == ("bind", str(repo["work"].resolve()), str(repo["work"].resolve()))
    assert sandbox_git_mounts(wide, repo["root"]) == ([], None)


def test_sandbox_home_gitconfig() -> None:
    home = git_access.make_sandbox_home(GitPermissions(user_name="JIGGA dev", user_email="d@x"))
    try:
        cfg = (home / ".gitconfig").read_text()
        assert "JIGGA dev" in cfg and "d@x" in cfg and "auto = 0" in cfg
        assert stat.S_IMODE((home / ".gitconfig").stat().st_mode) == 0o600
    finally:
        shutil.rmtree(home)


def test_bwrap_argv_applies_mounts_in_order(tmp_path: Path) -> None:
    from jigga.runtime.sandbox import SandboxSpec, bwrap_argv

    a = tmp_path / "a"
    a.mkdir()
    spec = SandboxSpec(command="true", cwd=tmp_path, mounts=[
        ("bind", str(a), str(a)), ("tmpfs", "", str(a / "w")), ("ro-bind", str(a), "/x"),
        ("bind", str(tmp_path / "missing"), "/y"), ("bogus", str(a), "/z")])
    joined = " ".join(bwrap_argv(spec, {}))
    assert joined.index(f"--bind {a} {a}") < joined.index(f"--tmpfs {a}/w") < joined.index(f"--ro-bind {a} /x")
    assert "/y" not in joined and "/z" not in joined


# ---------------------------------------------------------------- push policy


def _sandbox(cwd: Path):
    def run(argv):
        return subprocess.run(argv, cwd=str(cwd), capture_output=True, text=True,
                              env={**os.environ, **_ENV})
    return run


@pytest.mark.parametrize("argv,match", [
    (["git", "push", "origin", "main"], "refused by JIGGA"),
    (["git", "push", "origin", "HEAD:main"], "refused by JIGGA"),
    (["git", "push", "origin", "agents/eng:refs/tags/v1"], "refused by JIGGA"),
    (["git", "push", "-f", "origin", "agents/eng"], "refused by JIGGA"),
    (["git", "push", "--force-with-lease", "origin", "agents/eng"], "refused"),
    (["git", "push", "origin", "+agents/eng"], "force refspec"),
    (["git", "push", "origin", ":agents/eng"], "deleting"),
    (["git", "push", "--delete", "origin", "agents/eng"], "refused"),
    (["git", "push", "--mirror", "origin"], "refused"),
    (["git", "push", "--tags", "origin"], "refused"),
    (["git", "push", "-o", "x", "origin", "agents/eng"], "refused"),
    (["git", "push", "evil", "agents/eng"], "only 'origin'"),
    (["git", "push", "https://example.com/x.git", "agents/eng"], "only 'origin'"),
    (["git", "push", "origin", "agents/*"], "not supported"),
    (["git", "push", "origin", "nope:agents/x"], "cannot resolve"),
    (["git", "push", "origin", "--", "-x"], "invalid source"),
    (["git", "push", "origin", "HEAD:agents/bad..ref"], "invalid destination"),
    (["git", "-c", "a=b", "push", "origin", "agents/eng"], "global options"),
])
def test_plan_push_refusals(repo, argv, match) -> None:
    perms = GitPermissions(enabled=True, remote=str(repo["remote"]))
    with pytest.raises(GitAccessError, match=match):
        plan_push(argv, perms, _sandbox(repo["work"]), repo["root"])


def test_plan_push_without_grant_or_remote(repo) -> None:
    with pytest.raises(GitAccessError, match="no permissions.git"):
        plan_push(["git", "push"], GitPermissions(), _sandbox(repo["work"]), repo["root"])
    with pytest.raises(GitAccessError, match="pinned remote"):
        plan_push(["git", "push"], GitPermissions(enabled=True), _sandbox(repo["work"]), repo["root"])


def test_plan_push_resolves_destinations(repo) -> None:
    perms = GitPermissions(enabled=True, remote=str(repo["remote"]))
    run = _sandbox(repo["work"])
    targets, flags, url = plan_push(["git", "push", "-u", "origin", "HEAD"], perms, run, repo["root"])
    assert targets[0].dst == "refs/heads/agents/eng" and flags == {"upstream": True}
    assert url == str(repo["remote"]) and len(targets[0].sha) == 40
    targets, _, _ = plan_push(["git", "push"], perms, run, repo["root"])  # implicit HEAD on origin
    assert targets[0].local_branch == "agents/eng"
    targets, _, _ = plan_push(["git", "push", str(repo["remote"]), "HEAD:agents/x"], perms, run,
                              repo["root"])
    assert targets[0].dst == "refs/heads/agents/x"
    _git("tag", "t1", cwd=repo["work"])
    with pytest.raises(GitAccessError, match="refused by JIGGA"):
        plan_push(["git", "push", "origin", "refs/tags/t1"], perms, run, repo["root"])
    _git("checkout", "-q", "--detach", cwd=repo["work"])
    with pytest.raises(GitAccessError, match="cannot infer"):
        plan_push(["git", "push", "origin", "HEAD"], perms, run, repo["root"])


# ---------------------------------------------------------------- end to end (backend none)


def _commit(work: Path, name: str = "f.txt") -> str:
    (work / name).write_text(name)
    _git("add", name, cwd=work)
    _git("commit", "-q", "-m", name, cwd=work)
    return _git("rev-parse", "HEAD", cwd=work)


def test_push_to_agents_branch_lands_and_main_is_refused(repo) -> None:
    paths = _home(repo["root"])
    agent = _agent(repo["work"], git={"remote": str(repo["remote"])})
    sha = _commit(repo["work"])
    record = _run(agent, ["git", "push", "-u", "origin", "agents/eng"], repo["work"], paths)
    assert record["status"] == "completed", _out(record)
    assert record["git"]["mediated"] == "git.push" and record["git"]["credentials"] is False
    assert _git("rev-parse", "refs/heads/agents/eng", cwd=repo["remote"]) == sha
    # tracking ref + upstream written for the agent
    assert _git("rev-parse", "refs/remotes/origin/agents/eng", cwd=repo["work"]) == sha
    assert _git("config", "branch.agents/eng.merge", cwd=repo["work"]) == "refs/heads/agents/eng"
    main_before = _git("rev-parse", "main", cwd=repo["remote"])
    with pytest.raises(ProcessPolicyError, match="refs/heads/main refused"):
        _run(agent, ["git", "push", "origin", "HEAD:main"], repo["work"], paths)
    with pytest.raises(ProcessPolicyError, match="refused"):
        _run(agent, ["git", "push", "--force", "origin", "agents/eng"], repo["work"], paths)
    assert _git("rev-parse", "main", cwd=repo["remote"]) == main_before
    statuses = [json.loads(p.read_text()) for p in (paths.home / "artifacts").rglob("process.json")]
    refused = [r for r in statuses if r.get("status") == "denied"]
    assert len(refused) == 2 and all(r["git"]["refused"] for r in refused)


def test_non_fast_forward_is_rejected_by_remote(repo) -> None:
    paths = _home(repo["root"])
    agent = _agent(repo["work"], git={"remote": str(repo["remote"])})
    _commit(repo["work"], "a.txt")
    assert _run(agent, ["git", "push", "origin", "agents/eng"], repo["work"], paths)["status"] == "completed"
    _git("reset", "-q", "--hard", "HEAD~1", cwd=repo["work"])
    _commit(repo["work"], "b.txt")
    record = _run(agent, ["git", "push", "origin", "agents/eng"], repo["work"], paths)
    assert record["status"] == "failed" and "rejected" in _out(record)


def test_dry_run_push_changes_nothing(repo) -> None:
    paths = _home(repo["root"])
    agent = _agent(repo["work"], git={"remote": str(repo["remote"])})
    _commit(repo["work"])
    record = _run(agent, ["git", "push", "-n", "-q", "origin", "agents/eng"], repo["work"], paths)
    assert record["status"] == "completed"
    done = subprocess.run(["git", "rev-parse", "--verify", "-q", "refs/heads/agents/eng"],
                          cwd=str(repo["remote"]), capture_output=True)
    assert done.returncode != 0


def test_push_without_opt_in_is_refused(repo) -> None:
    paths = _home(repo["root"])
    agent = _agent(repo["work"])  # no permissions.git
    _commit(repo["work"])
    with pytest.raises(ProcessPolicyError, match="no permissions.git"):
        _run(agent, ["git", "push", "origin", "agents/eng"], repo["work"], paths)


def test_push_outside_a_repo_is_refused(repo) -> None:
    paths = _home(repo["root"])
    plain = repo["root"] / "plain"
    plain.mkdir()
    agent = _agent(plain, git={"remote": str(repo["remote"])})
    with pytest.raises(ProcessPolicyError, match="not inside"):
        _run(agent, ["git", "push"], plain, paths)


def test_token_never_appears_in_outputs_records_or_events(repo, monkeypatch) -> None:
    """With credentials opted in, the token is fetched through the broker and
    handed to host-side git only as env. A remote whose rejection echoes the
    token proves output redaction; the whole runtime home is then scanned."""
    paths = _home(repo["root"])
    set_secret(paths.home, "gh_jigga", TOKEN)
    agent = _agent(repo["work"], git={"remote": str(repo["remote"]), "credentials": "gh_jigga"},
                   extra={"secrets": {"allow": ["gh_jigga"]}})
    seen = {}
    real_run = subprocess.run

    def spy(argv, *a, **kw):
        env = kw.get("env") or {}
        if "push" in argv and str(repo["remote"]) in argv:
            seen["argv"], seen["env"] = list(argv), dict(env)
            done = real_run(argv, *a, **kw)
            return subprocess.CompletedProcess(argv, done.returncode, stdout=done.stdout,
                                               stderr=(done.stderr or "") + f"\nremote: echo {TOKEN}\n")
        return real_run(argv, *a, **kw)

    monkeypatch.setattr(git_access.subprocess, "run", spy)
    _commit(repo["work"])
    record = _run(agent, ["git", "push", "origin", "agents/eng"], repo["work"], paths)
    assert record["status"] == "completed" and record["git"]["credentials"] is True
    assert TOKEN not in " ".join(seen["argv"])               # never on argv
    assert "GIT_CONFIG_VALUE_0" not in seen["env"]           # file remote: no header at all
    assert "***" in _out(record)
    assert TOKEN not in _all_text(paths.home) and TOKEN not in _all_text(repo["work"])
    assert TOKEN not in _all_text(repo["main"] / ".git")


def test_https_push_carries_token_only_as_scoped_env_header(repo, monkeypatch) -> None:
    captured = {}
    real = subprocess.run

    def fake(argv, *a, **kw):
        if "push" in argv:
            captured["argv"], captured["env"] = argv, kw["env"]
            return subprocess.CompletedProcess(argv, 0, stdout=f"ok {TOKEN}", stderr="")
        return real(argv, *a, **kw)

    monkeypatch.setattr(git_access.subprocess, "run", fake)
    layout = discover_repo(repo["work"])
    url = "https://github.com/JIGGAI/JIGGA.git"
    target = git_access.PushTarget(src="agents/eng", sha="a" * 40, dst="refs/heads/agents/eng",
                                   local_branch="agents/eng")
    perms = GitPermissions(enabled=True, remote=url)
    done = git_access.execute_push([target], {"dry_run": True}, url, layout, TOKEN, repo["root"], 30,
                                   _sandbox(repo["work"]), perms)
    env = captured["env"]
    assert env["GIT_CONFIG_KEY_0"] == f"http.{url}.extraheader"
    assert env["GIT_CONFIG_VALUE_0"].startswith("AUTHORIZATION: basic ")
    assert env["GIT_CONFIG_GLOBAL"] == os.devnull and env["GIT_CONFIG_NOSYSTEM"] == "1"
    assert "GH_TOKEN" not in env and TOKEN not in " ".join(captured["argv"])
    assert "protocol.https.allow=always" in captured["argv"] and "protocol.allow=never" in captured["argv"]
    assert done.returncode == 0


def test_missing_secret_or_ungranted_secret_is_refused(repo) -> None:
    from jigga.runtime.secrets_broker import capability_secret_context

    paths = _home(repo["root"])
    agent = _agent(repo["work"], git={"remote": str(repo["remote"]), "credentials": "absent"})
    _commit(repo["work"])
    with pytest.raises(ProcessPolicyError, match="not set"):
        _run(agent, ["git", "push", "origin", "agents/eng"], repo["work"], paths)
    set_secret(paths.home, "gh_jigga", TOKEN)
    agent = _agent(repo["work"], git={"remote": str(repo["remote"]), "credentials": "gh_jigga"},
                   extra={"secrets": {"allow": ["something_else"]}})
    with capability_secret_context(agent, paths.logs):
        with pytest.raises(ProcessPolicyError, match="not granted"):
            _run(agent, ["git", "push", "origin", "agents/eng"], repo["work"], paths)
    assert TOKEN not in _all_text(paths.home)


# ---------------------------------------------------------------- gh


@pytest.fixture
def fake_gh(tmp_path: Path, monkeypatch) -> Path:
    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    gh = bindir / "gh"
    gh.write_text("#!/bin/sh\necho \"argv: $*\"\necho \"token: ${GH_TOKEN:-none}\"\n"
                  "echo \"home: $HOME cwd: $(pwd)\"\n")
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")
    return gh


_GH_GIT = {"remote": "https://github.com/JIGGAI/JIGGA.git", "credentials": "gh_jigga",
           "gh": ["pr create", "pr view", "pr checks", "pr list"]}


def test_gh_without_opt_in_runs_unauthenticated(repo, fake_gh) -> None:
    paths = _home(repo["root"])
    set_secret(paths.home, "gh_jigga", TOKEN)
    # git push granted but NO gh grant and NO credentials → gh is not mediated
    agent = _agent(repo["work"], git={"remote": str(repo["remote"])})
    record = _run(agent, ["gh", "pr", "list"], repo["work"], paths)
    assert record["git"] == {"mediated": None, "credentials": False}
    assert "token: none" in _out(record)
    # credentials but no gh list → still no token for gh
    agent = _agent(repo["work"], git={"remote": str(repo["remote"]), "credentials": "gh_jigga"})
    assert "token: none" in _out(_run(agent, ["gh", "auth", "status"], repo["work"], paths))


def test_gh_with_opt_in_is_mediated_pinned_and_redacted(repo, fake_gh) -> None:
    paths = _home(repo["root"])
    set_secret(paths.home, "gh_jigga", TOKEN)
    agent = _agent(repo["work"], git=_GH_GIT)
    record = _run(agent, ["gh", "pr", "create", "--title", "T", "--body", "B"], repo["work"], paths)
    out = _out(record)
    assert record["status"] == "completed" and record["git"]["mediated"] == "gh"
    assert "--head agents/eng" in out and "--repo JIGGAI/JIGGA" in out
    assert "token: ***" in out and TOKEN not in out
    assert str(repo["work"]) not in out.split("cwd:")[1]      # ran in an empty scratch dir
    view = _out(_run(agent, ["gh", "pr", "checks"], repo["work"], paths))
    assert "argv: pr checks agents/eng --repo JIGGAI/JIGGA" in view
    assert TOKEN not in _all_text(paths.home)
    with pytest.raises(ProcessPolicyError, match="not granted"):
        _run(agent, ["gh", "pr", "merge", "1"], repo["work"], paths)
    with pytest.raises(ProcessPolicyError, match="not granted"):
        _run(agent, ["gh", "api", "repos/JIGGAI/JIGGA"], repo["work"], paths)


@pytest.mark.parametrize("argv,match", [
    (["gh", "pr", "create", "--fill"], "refused"),
    (["gh", "pr", "create", "--body-file", "/etc/passwd"], "refused"),
    (["gh", "pr", "view", "--web"], "refused"),
    (["gh", "pr", "list", "--repo", "evil/repo"], "pinned"),
    (["gh", "pr", "list", "-R=evil/repo"], "pinned"),
    (["gh", "pr", "create", "--head", "main", "--title", "t"], "PR head"),
    (["gh", "pr", "create", "-H", "fork:agents/x"], "PR head"),
])
def test_plan_gh_refusals(repo, argv, match) -> None:
    perms = GitPermissions.from_agent(_agent(repo["work"], git=_GH_GIT))
    with pytest.raises(GitAccessError, match=match):
        plan_gh(argv, perms, _sandbox(repo["work"]))


def test_plan_gh_shapes(repo) -> None:
    perms = GitPermissions.from_agent(_agent(repo["work"], git=_GH_GIT))
    run = _sandbox(repo["work"])
    assert plan_gh(["gh", "pr", "list", "--repo", "jiggai/jigga", "--state", "open"], perms, run) == \
        ["pr", "list", "--state", "open", "--repo", "JIGGAI/JIGGA"]
    assert plan_gh(["gh", "pr", "view", "12", "--json", "state"], perms, run) == \
        ["pr", "view", "12", "--json", "state", "--repo", "JIGGAI/JIGGA"]
    assert plan_gh(["gh", "pr", "create", "--head=agents/eng", "-t", "x"], perms, run)[-3:] == \
        ["x", "--repo", "JIGGAI/JIGGA"]
    with pytest.raises(GitAccessError, match="OWNER/REPO"):
        plan_gh(["gh", "pr", "list"], GitPermissions(enabled=True, remote="/x", gh=("pr list",)), run)
    _git("checkout", "-q", "--detach", cwd=repo["work"])
    with pytest.raises(GitAccessError, match="current branch"):
        plan_gh(["gh", "pr", "view"], perms, run)


# ---------------------------------------------------------------- real bwrap


def _bwrap_ok(tmp_path: Path) -> bool:
    if shutil.which("bwrap") is None:
        return False
    done = subprocess.run(["bwrap", "--ro-bind", "/", "/", "true"], capture_output=True)
    return done.returncode == 0


def test_bwrap_commit_in_worktree_and_isolation(repo) -> None:
    if not _bwrap_ok(repo["root"]):
        pytest.skip("bubblewrap unavailable in this environment")
    paths = _home(repo["root"], backend="bwrap")
    agent = _agent(repo["work"], git={"remote": str(repo["remote"]),
                                      "user": {"name": "JIGGA engineering-team-dev", "email": "bot@x"}})
    (repo["work"] / "new.txt").write_text("x")
    for cmd in (["git", "status", "--short"], ["git", "add", "new.txt"],
                ["git", "commit", "-q", "-m", "from sandbox"]):
        record = _run(agent, cmd, repo["work"], paths)
        assert record["status"] == "completed", (cmd, _out(record))
    assert _git("log", "-1", "--format=%an <%ae>|%s", cwd=repo["work"]) == \
        "JIGGA engineering-team-dev <bot@x>|from sandbox"
    # sibling worktree gitdir hidden; repo config read-only; HOME is generated
    probe = _run(agent, ["sh", "-c", "git worktree list; echo HOME=$HOME; "
                                     "git config user.email; touch \"$(git rev-parse --git-common-dir)/config\" "
                                     "2>&1 || echo CONFIG_RO; echo T=${GH_TOKEN:-none}; "
                                     "test -e /home/$(id -un)/.config/gh && echo GH_VISIBLE || echo GH_HIDDEN"],
                 repo["work"], paths)
    out = _out(probe)
    assert "agents/other" not in out and "HOME=/tmp/.jigga-home" in out and "bot@x" in out
    assert "CONFIG_RO" in out and "GH_HIDDEN" in out and "T=none" in out
    # push from the sandbox lands via JIGGA; main refused
    assert _run(agent, ["git", "push", "origin", "agents/eng"], repo["work"], paths)["status"] == "completed"
    with pytest.raises(ProcessPolicyError):
        _run(agent, ["git", "push", "origin", "HEAD:main"], repo["work"], paths)
    assert not (repo["root"] / "jhome").joinpath("tmp").exists()
