"""Git + GitHub access for sandboxed `shell.run` — least privilege.

Why this exists: with `sandbox.backend: bwrap` an agent's shell command sees
the system dirs read-only and its cwd read-write, nothing else. A linked git
worktree keeps its gitdir and object store in the PARENT repo
(`<repo>/.git/worktrees/<name>`, `<repo>/.git/objects`), so `git status`
died with "not a git repository"; HOME was an empty mountpoint, so commits
had no identity and `gh` was never logged in. This module closes that gap
without handing the agent anything it does not need.

Three pieces:

1. **Repo binds** (`sandbox_git_mounts`). The repo containing cwd is found by
   reading `.git` files in Python — git is never executed on the host against
   an agent-writable tree. A linked worktree is only trusted when its gitdir
   lives in `<common>/worktrees/` AND that gitdir's own back-link points at
   this worktree, so an agent rewriting `.git` cannot redirect the bind to a
   different repository. The common dir and own gitdir are bound read-write
   (commits need objects/refs/index), then overlaid: `config`, `hooks`,
   `config.worktree` read-only (both run code in the HOST's next git command),
   and `<common>/worktrees` hidden behind a tmpfs so sibling worktrees are
   invisible. Nothing outside that repo's `.git` is exposed — no other repo,
   `~/.ssh`, `~/.aws`, `~/.jigga/secrets`, or `~/.config/gh`.

2. **Sandbox HOME** (`make_sandbox_home`). A throwaway dir with a generated
   `.gitconfig` (identity from `permissions.git.user`, `gc.auto=0`), mounted
   at `/tmp/.jigga-home` and removed after the run.

3. **Mediated push / gh** (`mediate`). Credentials NEVER enter the sandbox.
   `git push` is parsed by JIGGA, every destination ref is checked against
   `permissions.git.push_refs`, force/delete/mirror/tags/options are refused,
   the source is resolved to a commit id inside the sandbox, and JIGGA itself
   pushes `<sha>:<ref>` to the PINNED `permissions.git.remote` URL from a fresh
   bare repo whose only link to the agent's repo is an object alternate. That
   host-side git reads no global, system or repo config (so no agent-written
   hook, `core.sshCommand`, `url.insteadOf` or credential helper can run or
   redirect the token) and gets the token only as an env-scoped
   `http.<remote>.extraheader`. `gh` subcommands the agent is granted
   (`permissions.git.gh`) run the same way: host-side, empty cwd and config
   dir, `GH_TOKEN` in env, `--repo` pinned. All output is redacted.

Agents without a `permissions.git` block cannot push at all (refused by
JIGGA, whatever the shell allowlist says), and get no credential for any
command; without a `gh` grant, `gh` runs inside the sandbox unauthenticated.
"""

from __future__ import annotations

import base64
import fnmatch
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from jigga.core.models import AgentConfig

SANDBOX_HOME = "/tmp/.jigga-home"
DEFAULT_PUSH_REFS = ("refs/heads/agents/*",)
REDACTED = "***"

SandboxRunner = Callable[[list[str]], subprocess.CompletedProcess]


class GitAccessError(RuntimeError):
    """A git/gh request JIGGA refused. The message is safe to show the agent."""


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class GitPermissions:
    """`permissions.git` on an agent. Absent block → `enabled=False`.

    ```yaml
    permissions:
      git:
        remote: https://github.com/OWNER/REPO.git   # pinned push target
        remote_name: origin                         # name the agent uses for it
        push_refs: ["refs/heads/agents/*"]          # allowed destination refs
        credentials: github_token_owner_repo        # secret name (broker); opt-in
        gh: ["pr create", "pr view", "pr checks", "pr list"]  # needs credentials
        user: {name: ..., email: ...}               # commit identity
    ```
    """

    enabled: bool = False
    remote: str | None = None
    remote_name: str = "origin"
    push_refs: tuple[str, ...] = DEFAULT_PUSH_REFS
    credentials: str | None = None
    gh: tuple[str, ...] = ()
    user_name: str = "JIGGA agent"
    user_email: str = "agent@jigga.invalid"

    @classmethod
    def from_agent(cls, agent: AgentConfig) -> "GitPermissions":
        perms = agent.permissions if isinstance(agent.permissions, dict) else {}
        block = perms.get("git")
        default_user = {"name": f"JIGGA {agent.id}", "email": f"{agent.id}@jigga.invalid"}
        if not isinstance(block, dict):
            return cls(user_name=default_user["name"], user_email=default_user["email"])
        user = block.get("user") if isinstance(block.get("user"), dict) else {}
        refs = block.get("push_refs")
        gh = block.get("gh") or []
        return cls(
            enabled=True,
            remote=(str(block["remote"]) if block.get("remote") else None),
            remote_name=str(block.get("remote_name") or "origin"),
            push_refs=(tuple(str(r) for r in refs) if isinstance(refs, list) else DEFAULT_PUSH_REFS),
            credentials=(str(block["credentials"]) if block.get("credentials") else None),
            gh=tuple(" ".join(str(g).split()) for g in gh) if isinstance(gh, list) else (),
            user_name=str(user.get("name") or default_user["name"]),
            user_email=str(user.get("email") or default_user["email"]),
        )

    @property
    def repo_slug(self) -> str | None:
        """`OWNER/REPO` for a GitHub remote URL, else None."""
        if not self.remote:
            return None
        parsed = urlparse(self.remote)
        if parsed.scheme != "https" or parsed.hostname != "github.com":
            return None
        parts = [p for p in parsed.path.split("/") if p]
        if len(parts) != 2:
            return None
        owner, repo = parts
        return f"{owner}/{repo[:-4] if repo.endswith('.git') else repo}"

    def ref_allowed(self, ref: str) -> bool:
        return any(fnmatch.fnmatchcase(ref, pattern) for pattern in self.push_refs)


# --------------------------------------------------------------------------
# Repo discovery + binds
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class RepoLayout:
    toplevel: Path
    git_dir: Path
    common_dir: Path
    linked: bool


def _looks_like_gitdir(path: Path) -> bool:
    return (path / "HEAD").is_file() and (path / "objects").is_dir() and (path / "refs").is_dir()


def _read_pointer(path: Path) -> str | None:
    try:
        text = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return text or None


def discover_repo(cwd: Path) -> RepoLayout | None:
    """The git repo containing `cwd`, validated, without running git.

    Returns None for anything that does not look exactly like a normal repo or
    a linked worktree git itself created — in particular a `.git` file whose
    gitdir does not point back at this worktree (an agent can edit `.git`).
    """
    try:
        start = Path(cwd).expanduser().resolve()
    except OSError:
        return None
    for directory in (start, *start.parents):
        dotgit = directory / ".git"
        if dotgit.is_symlink():
            return None
        if dotgit.is_dir():
            if not _looks_like_gitdir(dotgit) or (dotgit / "commondir").exists():
                return None
            return RepoLayout(toplevel=directory, git_dir=dotgit, common_dir=dotgit, linked=False)
        if dotgit.is_file():
            pointer = _read_pointer(dotgit)
            if not pointer or not pointer.startswith("gitdir:"):
                return None
            git_dir = (directory / pointer[len("gitdir:"):].strip()).resolve()
            common_rel = _read_pointer(git_dir / "commondir")
            backlink = _read_pointer(git_dir / "gitdir")
            if not common_rel or not backlink:
                return None
            common = (git_dir / common_rel).resolve()
            if git_dir.parent != common / "worktrees" or not _looks_like_gitdir(common):
                return None
            if (git_dir / backlink).resolve() != dotgit.resolve():
                return None
            return RepoLayout(toplevel=directory, git_dir=git_dir, common_dir=common, linked=True)
    return None


def sandbox_git_mounts(agent: AgentConfig, cwd: Path) -> tuple[list[tuple[str, str, str]], str | None]:
    """Mount ops exposing the repo containing `cwd` to the sandbox, plus a
    reason when nothing was bound (None when binds were produced or there is
    simply no repo). Deny rules on the agent win over the implicit grant."""
    from jigga.runtime.policy import evaluate_filesystem

    layout = discover_repo(cwd)
    if layout is None:
        return [], None
    for path in (layout.toplevel, layout.common_dir, layout.git_dir):
        if evaluate_filesystem(agent, path, operation="write").status == "deny":
            return [], f"git binds skipped: {path} is denied for this agent"
    mounts: list[tuple[str, str, str]] = []
    cwd_resolved = Path(cwd).expanduser().resolve()
    if layout.toplevel != cwd_resolved:
        # cwd is a subdirectory: git needs the whole worktree, which is a wider
        # grant than cwd — only when the agent's allow list already covers it.
        if evaluate_filesystem(agent, layout.toplevel, operation="write").status != "allow":
            return [], f"git binds skipped: repo root {layout.toplevel} is outside the allow list"
        mounts.append(("bind", str(layout.toplevel), str(layout.toplevel)))
    common, git_dir = str(layout.common_dir), str(layout.git_dir)
    if layout.linked:
        mounts.append(("bind", common, common))
    worktrees = layout.common_dir / "worktrees"
    if worktrees.is_dir():
        mounts.append(("tmpfs", "", str(worktrees)))  # hide sibling worktrees
    if layout.linked:
        mounts.append(("bind", git_dir, git_dir))
    # Read-only overlays: these run code in the host's next git invocation.
    for protected in (layout.common_dir / "config", layout.common_dir / "hooks",
                      layout.git_dir / "config.worktree"):
        if protected.exists():
            mounts.append(("ro-bind", str(protected), str(protected)))
    return mounts, None


def _clean_git_env(home: Path) -> dict[str, str]:
    """Env for HOST-side git: no global/system config, no prompts, no helpers."""
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "",
        "SSH_ASKPASS": "",
    }
    return env


def make_sandbox_home(perms: GitPermissions) -> Path:
    """A throwaway HOME with a generated .gitconfig. Caller removes it."""
    home = Path(tempfile.mkdtemp(prefix="jigga-home-"))
    gitconfig = home / ".gitconfig"
    gitconfig.touch(mode=0o600)
    git = shutil.which("git")
    if git:
        env = _clean_git_env(home)
        for key, value in (("user.name", perms.user_name), ("user.email", perms.user_email),
                           ("gc.auto", "0"), ("advice.detachedHead", "false"),
                           ("init.defaultBranch", "main")):
            subprocess.run([git, "config", "--file", str(gitconfig), key, value],
                           env=env, cwd=str(home), capture_output=True, check=False, timeout=10)
    return home


# --------------------------------------------------------------------------
# Redaction
# --------------------------------------------------------------------------


def _auth_header(token: str) -> str:
    return "AUTHORIZATION: basic " + base64.b64encode(f"x-access-token:{token}".encode()).decode()


def redact(text: str, secrets: list[str]) -> str:
    """Replace each secret (and its basic-auth encodings) in `text`."""
    if not text:
        return text
    for secret in secrets:
        if not secret:
            continue
        for form in (secret, base64.b64encode(f"x-access-token:{secret}".encode()).decode()):
            text = text.replace(form, REDACTED)
    return text


# --------------------------------------------------------------------------
# Classification
# --------------------------------------------------------------------------


_GIT_GLOBAL_OPTS_WITH_VALUE = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace",
                                         "--exec-path", "--super-prefix", "--config-env"})


def git_subcommand(argv: list[str]) -> tuple[str | None, bool]:
    """(subcommand, had_global_options) for a `git ...` argv."""
    i, had_global = 1, False
    while i < len(argv):
        arg = argv[i]
        if not arg.startswith("-"):
            return arg, had_global
        had_global = True
        i += 2 if arg in _GIT_GLOBAL_OPTS_WITH_VALUE else 1
    return None, had_global


def classify(command: list[str]) -> str | None:
    """`git.push`, `gh`, or None (run normally in the sandbox)."""
    if not command:
        return None
    program = Path(command[0]).name
    if program == "git":
        sub, _ = git_subcommand(command)
        return "git.push" if sub == "push" else None
    if program == "gh":
        return "gh"
    return None


# --------------------------------------------------------------------------
# Mediated git push
# --------------------------------------------------------------------------

_PUSH_FLAGS = {"-u": "upstream", "--set-upstream": "upstream", "-q": "quiet", "--quiet": "quiet",
               "-v": "verbose", "--verbose": "verbose", "-n": "dry_run", "--dry-run": "dry_run",
               "--no-verify": "noop", "--porcelain": "noop"}


@dataclass(frozen=True)
class PushTarget:
    src: str
    sha: str
    dst: str
    local_branch: str | None


def _check_ref_format(ref: str, home: Path) -> bool:
    git = shutil.which("git")
    if git is None:
        return False
    done = subprocess.run([git, "check-ref-format", ref], env=_clean_git_env(home), cwd=str(home),
                          capture_output=True, check=False, timeout=10)
    return done.returncode == 0


def _sandbox_out(run: SandboxRunner, argv: list[str]) -> str | None:
    done = run(argv)
    return done.stdout.strip() if done.returncode == 0 and done.stdout.strip() else None


def plan_push(argv: list[str], perms: GitPermissions, run: SandboxRunner,
              scratch: Path) -> tuple[list[PushTarget], dict[str, bool], str]:
    """Validate a `git push` argv against policy; resolve sources in-sandbox.

    Returns (targets, flags, url). Raises GitAccessError on anything refused.
    """
    if not perms.enabled:
        raise GitAccessError("git push is performed by JIGGA and this agent has no "
                             "permissions.git grant — push refused.")
    if not perms.remote:
        raise GitAccessError("permissions.git.remote is not set — JIGGA only pushes to a pinned remote.")
    sub, had_global = git_subcommand(argv)
    if had_global:
        raise GitAccessError("git global options (-c, -C, --git-dir, …) are not allowed with push.")
    rest = argv[argv.index("push") + 1:]
    flags: dict[str, bool] = {}
    positionals: list[str] = []
    end_of_options = False
    for arg in rest:
        if arg == "--" and not end_of_options:
            end_of_options = True
            continue
        if arg.startswith("-") and not end_of_options:
            name = _PUSH_FLAGS.get(arg)
            if name is None:
                raise GitAccessError(f"git push option {arg!r} is refused by JIGGA "
                                     "(force, delete, mirror, tags and push options are never allowed).")
            flags[name] = True
            continue
        positionals.append(arg)
    remote = positionals[0] if positionals else perms.remote_name
    if remote not in (perms.remote_name, perms.remote):
        raise GitAccessError(f"git push to {remote!r} refused: only {perms.remote_name!r} "
                             f"({perms.remote}) is allowed.")
    refspecs = positionals[1:] or ["HEAD"]
    targets: list[PushTarget] = []
    for spec in refspecs:
        if spec.startswith("+"):
            raise GitAccessError(f"force refspec {spec!r} refused by JIGGA.")
        if any(ch in spec for ch in "*^~") or spec.count(":") > 1:
            raise GitAccessError(f"refspec {spec!r} is not supported; push one branch at a time.")
        src, _, dst = spec.partition(":")
        if not src:
            raise GitAccessError(f"deleting a remote ref ({spec!r}) is refused by JIGGA.")
        if src.startswith("-"):
            raise GitAccessError(f"invalid source {src!r}.")
        sha = _sandbox_out(run, ["git", "rev-parse", "--verify", "--quiet", f"{src}^{{commit}}"])
        if not sha or not all(c in "0123456789abcdef" for c in sha) or len(sha) not in (40, 64):
            raise GitAccessError(f"cannot resolve {src!r} to a commit in this repository.")
        full_src = _sandbox_out(run, ["git", "rev-parse", "--symbolic-full-name", src]) or ""
        local_branch = full_src[len("refs/heads/"):] if full_src.startswith("refs/heads/") else None
        if not dst:
            if local_branch:
                dst = f"refs/heads/{local_branch}"
            elif src.startswith("refs/"):
                dst = src
            else:
                raise GitAccessError(f"cannot infer a destination for {src!r}; use <src>:<branch>.")
        elif not dst.startswith("refs/"):
            dst = f"refs/heads/{dst}"
        if not _check_ref_format(dst, scratch):
            raise GitAccessError(f"invalid destination ref {dst!r}.")
        if not perms.ref_allowed(dst):
            raise GitAccessError(f"push to {dst} refused by JIGGA: allowed refs are "
                                 f"{list(perms.push_refs)}.")
        targets.append(PushTarget(src=src, sha=sha, dst=dst, local_branch=local_branch))
    return targets, flags, perms.remote


def _protocol_config(url: str) -> list[str]:
    scheme = urlparse(url).scheme
    if scheme in ("", "file") or Path(url).is_absolute():
        scheme = "file"
    return ["-c", "protocol.allow=never", "-c", f"protocol.{scheme}.allow=always"]


def execute_push(targets: list[PushTarget], flags: dict[str, bool], url: str, layout: RepoLayout,
                 token: str | None, scratch: Path, timeout: float,
                 run: SandboxRunner, perms: GitPermissions) -> subprocess.CompletedProcess:
    """Push resolved commits from a clean bare repo whose objects alternate to
    the agent's repo. No repo/global/system config, no hooks, token only in env."""
    git = shutil.which("git")
    if git is None:
        raise GitAccessError("git is not installed on the host.")
    bare = scratch / "push.git"
    env = _clean_git_env(scratch)
    subprocess.run([git, "init", "--bare", "-q", str(bare)], env=env, cwd=str(scratch),
                   capture_output=True, check=True, timeout=30)
    (bare / "objects" / "info" / "alternates").write_text(
        str(layout.common_dir / "objects") + "\n", encoding="utf-8")
    if token and urlparse(url).scheme == "https":
        env.update({"GIT_CONFIG_COUNT": "1",
                    "GIT_CONFIG_KEY_0": f"http.{url}.extraheader",
                    "GIT_CONFIG_VALUE_0": _auth_header(token)})
    argv = [git, "--git-dir", str(bare), "-c", "core.hooksPath=" + os.devnull,
            "-c", "credential.helper=", *_protocol_config(url), "push"]
    if flags.get("dry_run"):
        argv.append("--dry-run")
    if flags.get("quiet"):
        argv.append("--quiet")
    if flags.get("verbose"):
        argv.append("--verbose")
    argv += [url, *[f"{t.sha}:{t.dst}" for t in targets]]
    done = subprocess.run(argv, env=env, cwd=str(scratch), capture_output=True, text=True,
                          check=False, timeout=timeout)
    if done.returncode == 0 and not flags.get("dry_run"):
        for target in targets:
            short = target.dst[len("refs/heads/"):] if target.dst.startswith("refs/heads/") else None
            if short:
                run(["git", "update-ref", f"refs/remotes/{perms.remote_name}/{short}", target.sha])
            if flags.get("upstream") and short and target.local_branch:
                cfg = str(layout.common_dir / "config")
                for key, value in ((f"branch.{target.local_branch}.remote", perms.remote_name),
                                   (f"branch.{target.local_branch}.merge", target.dst)):
                    subprocess.run([git, "config", "--file", cfg, key, value], env=_clean_git_env(scratch),
                                   cwd=str(scratch), capture_output=True, check=False, timeout=10)
    summary = "".join(f"JIGGA pushed {t.src} ({t.sha[:12]}) -> {t.dst}\n" for t in targets) \
        if done.returncode == 0 else ""
    return subprocess.CompletedProcess(argv[:1] + ["push"], done.returncode,
                                       stdout=summary + (done.stdout or ""), stderr=done.stderr or "")


# --------------------------------------------------------------------------
# Mediated gh
# --------------------------------------------------------------------------

_GH_REFUSED = frozenset({"--web", "-w", "--body-file", "-F", "--fill", "-f", "--fill-first",
                         "--fill-verbose", "--hostname", "--editor", "-e", "--recover", "--template",
                         "-T"})
_GH_VALUE_FLAGS = frozenset({"--json", "--jq", "-q", "-t", "--title", "--body", "-b", "--base", "-B",
                             "--head", "-H", "--label", "-l", "--assignee", "-a", "--reviewer", "-r",
                             "--milestone", "-m", "--project", "-p", "--limit", "-L", "--state", "-s",
                             "--author", "-A", "--search", "-S", "--app", "--repo", "-R", "--interval",
                             "-i"})


def plan_gh(argv: list[str], perms: GitPermissions, run: SandboxRunner) -> list[str]:
    """Validated gh argv (without the program), `--repo` pinned."""
    sub = " ".join(argv[1:3])
    if sub not in perms.gh:
        raise GitAccessError(f"`gh {sub}` is not granted (permissions.git.gh: {list(perms.gh)}).")
    slug = perms.repo_slug
    if not slug:
        raise GitAccessError("permissions.git.remote must be an https://github.com/OWNER/REPO URL for gh.")
    args: list[str] = []
    rest = argv[3:]
    i, has_selector, head = 0, False, None
    while i < len(rest):
        arg = rest[i]
        name = arg.split("=", 1)[0]
        if name in _GH_REFUSED:
            raise GitAccessError(f"gh option {name!r} is refused by JIGGA (use --title/--body).")
        if name in ("--repo", "-R"):
            value = arg.split("=", 1)[1] if "=" in arg else (rest[i + 1] if i + 1 < len(rest) else "")
            if value.lower() != slug.lower():
                raise GitAccessError(f"gh --repo {value!r} refused: pinned to {slug}.")
            i += 1 if "=" in arg else 2
            continue
        if name in ("--head", "-H"):
            head = arg.split("=", 1)[1] if "=" in arg else (rest[i + 1] if i + 1 < len(rest) else "")
        if arg.startswith("-"):
            args.append(arg)
            if name in _GH_VALUE_FLAGS and "=" not in arg and i + 1 < len(rest):
                args.append(rest[i + 1])
                i += 1
        else:
            has_selector = True
            args.append(arg)
        i += 1
    branch = None
    if (sub == "pr create" and head is None) or (sub in ("pr view", "pr checks") and not has_selector):
        branch = _sandbox_out(run, ["git", "symbolic-ref", "--short", "-q", "HEAD"])
        if not branch:
            raise GitAccessError("cannot determine the current branch; pass it explicitly.")
    if sub == "pr create":
        head = head or branch
        if ":" in (head or "") or not perms.ref_allowed(f"refs/heads/{head}"):
            raise GitAccessError(f"PR head {head!r} refused: allowed refs are {list(perms.push_refs)}.")
        if not {"--head", "-H"} & {a.split("=", 1)[0] for a in args}:
            args += ["--head", head]
    elif branch:
        args.append(branch)
    return [*argv[1:3], *args, "--repo", slug]


def execute_gh(args: list[str], token: str, scratch: Path, timeout: float) -> subprocess.CompletedProcess:
    gh = shutil.which("gh")
    if gh is None:
        raise GitAccessError("gh is not installed on the host.")
    config_dir = scratch / "gh"
    config_dir.mkdir(mode=0o700, exist_ok=True)
    env = _clean_git_env(scratch)
    env.update({"GH_TOKEN": token, "GH_CONFIG_DIR": str(config_dir), "GH_PROMPT_DISABLED": "1",
                "GH_NO_UPDATE_NOTIFIER": "1", "NO_COLOR": "1", "GH_PAGER": "cat"})
    done = subprocess.run([gh, *args], env=env, cwd=str(scratch), capture_output=True, text=True,
                          check=False, timeout=timeout)
    return subprocess.CompletedProcess(["gh", *args], done.returncode, stdout=done.stdout or "",
                                       stderr=done.stderr or "")


# --------------------------------------------------------------------------
# Entry point used by safe_process
# --------------------------------------------------------------------------


def _load_token(perms: GitPermissions, home: Path | None) -> str | None:
    if not perms.credentials:
        return None
    from jigga.core.paths import resolve_home
    from jigga.runtime.secrets_broker import get_secret

    token = get_secret(resolve_home(home), perms.credentials)
    if not token:
        raise GitAccessError(f"secret {perms.credentials!r} is not set "
                             f"(`jigga secrets set {perms.credentials}`).")
    return token.strip()


def mediate(kind: str, agent: AgentConfig, command: list[str], cwd: Path, run: SandboxRunner,
            timeout: float, home: Path | None = None) -> tuple[subprocess.CompletedProcess | None,
                                                                dict[str, Any], list[str]]:
    """Handle a classified command. Returns (completed, record_details, secrets_to_redact).

    `completed is None` means "not mediated — run it in the sandbox as usual"
    (gh for an agent without a gh grant). Refusals raise GitAccessError.
    """
    perms = GitPermissions.from_agent(agent)
    if kind == "gh" and not (perms.credentials and perms.gh):
        return None, {"mediated": None, "credentials": False}, []
    scratch = Path(tempfile.mkdtemp(prefix="jigga-git-"))
    try:
        if kind == "git.push":
            layout = discover_repo(cwd)
            if layout is None:
                raise GitAccessError("git push: cwd is not inside a recognised git repository.")
            targets, flags, url = plan_push(command, perms, run, scratch)
            token = _load_token(perms, home)
            completed = execute_push(targets, flags, url, layout, token, scratch, timeout, run, perms)
            details = {"mediated": "git.push", "credentials": bool(token), "remote": url,
                       "refs": [{"src": t.src, "sha": t.sha, "dst": t.dst} for t in targets]}
            secrets = [token] if token else []
        else:
            args = plan_gh(command, perms, run)
            token = _load_token(perms, home)
            assert token is not None
            completed = execute_gh(args, token, scratch, timeout)
            details = {"mediated": "gh", "credentials": True, "argv": ["gh", *args]}
            secrets = [token]
        completed = subprocess.CompletedProcess(
            completed.args, completed.returncode,
            stdout=redact(completed.stdout, secrets), stderr=redact(completed.stderr, secrets))
        return completed, details, secrets
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
