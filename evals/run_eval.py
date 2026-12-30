#!/usr/bin/env python3
"""Measure ks skill variants against a real, already-solved ticket.

Each run:
  1. builds a throwaway fixture: a local bare "origin" holding only the case's
     base commit as `main` (so neither the fix nor its branches are findable),
     and a clone of it to work in;
  2. runs `claude -p` headless in that clone, with one variant of the ks plugin
     loaded via --plugin-dir (the installed ks plugin is disabled, every MCP
     server is off, and gh has no credentials, so nothing leaves the machine);
  3. grades the newest commit the agent produced with the case's own commands
     (hidden tests copied in at grade time);
  4. records cost, tokens, wall time, turns, behaviour (measure.py) and grades,
     and classifies the outcome so infrastructure failures don't count against
     a variant.

Runs are ordered in randomized blocks, stored as they finish, and can be
resumed. report.py turns them into report.md.

Cases live OUTSIDE this repo (default ~/.local/share/ks-evals/cases), because a
real ticket and its graders are usually internal. See evals/README.md.
"""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fnmatch
import hashlib
import json
import os
import random
import re
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import measure
import report
import variants

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CASES = Path.home() / ".local/share/ks-evals/cases"
INSTALLED_PLUGIN_IDS = ("ks@flojon-claude-tools", "ks@synced")
TOKEN_VARS = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN")
# Bash rules match each part of a compound command (`a && b`, `a | b`) separately,
# so every command the skills chain together needs its own entry. Missing ones
# cost the agent a denied call and a retry, which skews cost and turn counts.
ALLOWED_TOOLS = [
    "Read", "Edit", "Write", "Glob", "Grep", "Agent", "Task", "Skill", "TodoWrite",
    "Bash(git:*)", "Bash(/usr/bin/git:*)", "Bash(dotnet:*)", "Bash(gh:*)",
    "Bash(ls:*)", "Bash(cat:*)", "Bash(head:*)", "Bash(tail:*)", "Bash(grep:*)", "Bash(find:*)",
    "Bash(wc:*)", "Bash(sed:*)", "Bash(awk:*)", "Bash(tr:*)", "Bash(cut:*)", "Bash(uniq:*)",
    "Bash(sort:*)", "Bash(diff:*)", "Bash(od:*)", "Bash(xargs:*)", "Bash(tee:*)", "Bash(jq:*)",
    "Bash(cd:*)", "Bash(pwd)", "Bash(echo:*)", "Bash(printf:*)", "Bash(test:*)", "Bash(true)",
    "Bash(mkdir:*)", "Bash(touch:*)", "Bash(cp:*)", "Bash(mv:*)",
    "Bash(python3:*)", "Bash(python:*)",
]


def sh(cmd, cwd=None, env=None, check=True, timeout=None):
    r = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, timeout=timeout)
    if check and r.returncode != 0:
        raise RuntimeError(f"{cmd!r} failed ({r.returncode}):\n{r.stdout}\n{r.stderr}")
    return r


# --------------------------------------------------------------------------- fixture

def build_fixture(case: dict, area: Path) -> Path:
    """The checkout, its bare origin and any reference repos, all under `area`."""
    src = Path(case["repo"]).expanduser()
    base = sh(["git", "-C", str(src), "rev-parse", case["base_commit"]]).stdout.strip()
    branch = case.get("default_branch", "main")
    origin = area / "origin.git"
    work = area / case.get("checkout_name", src.name)
    sh(["git", "init", "-q", "--bare", "-b", branch, str(origin)])
    sh(["git", "-C", str(src), "push", "-q", str(origin), f"{base}:refs/heads/{branch}"])
    start = case.get("start")
    if start:  # a replay: the branch an earlier run had when its review began. Into the origin, which keeps no reflog, so git doesn't say where it came from
        sh(["git", "-C", str(origin), "fetch", "-q", "--no-write-fetch-head", start["bundle"], f'{START_REF}:refs/heads/{start["branch"]}'])
    sh(["git", "clone", "-q", str(origin), str(work)])
    sh(["git", "-C", str(work), "config", "user.name", "ks-eval"])
    sh(["git", "-C", str(work), "config", "user.email", "ks-eval@example.invalid"])
    # The host may sign commits through an agent the sandbox can't reach.
    sh(["git", "-C", str(work), "config", "commit.gpgsign", "false"])
    sh(["git", "-C", str(work), "config", "tag.gpgsign", "false"])
    for ref in case.get("reference_repos", []):
        # Read-only context the agent may consult (e.g. the backend a frontend
        # ticket depends on), next to the checkout. Only the fixed commit and its
        # ancestors: a full clone would carry later commits, and maybe the fix.
        dest = area / ref["name"]
        src_ref = str(Path(ref["repo"]).expanduser())
        commit = sh(["git", "-C", src_ref, "rev-parse", ref["commit"] + "^{commit}"]).stdout.strip()
        sh(["git", "init", "-q", str(dest)])
        sh(["git", "-C", src_ref, "push", "-q", str(dest), f"{commit}:refs/heads/reference"])
        sh(["git", "-C", str(dest), "checkout", "-q", "--detach", commit])
    if start:
        sh(["git", "-C", str(work), "checkout", "-q", start["branch"]])
    for cmd in case.get("setup", []):  # without the GitHub tokens: in a replay it runs beside code an agent wrote
        sh(["bash", "-c", cmd], cwd=work, env=clean_env())
    return work


def newest_result_commit(work: Path, base: str) -> str | None:
    """Newest commit on any branch (local, worktree, or pushed to the fixture origin) other than base."""
    sh(["git", "-C", str(work), "fetch", "-q", "origin"], check=False)
    refs = sh(["git", "-C", str(work), "for-each-ref", "--sort=-committerdate",
               "--format=%(objectname)", "refs/heads", "refs/remotes"]).stdout.split()
    for sha in refs:
        if sha != base:
            return sha
    return None


def commit_before(work: Path, base: str, when: float) -> str | None:
    """Newest commit made before `when`, including ones a later rebase or amend orphaned."""
    objects = sh(["git", "-C", str(work), "cat-file", "--batch-all-objects", "--batch-check=%(objecttype) %(objectname)"])
    shas = [ln.split()[1] for ln in objects.stdout.splitlines() if ln.startswith("commit ")]
    old = set(sh(["git", "-C", str(work), "rev-list", base]).stdout.split())
    best = None
    for sha in shas:
        if sha in old:
            continue
        # A stash is a merge commit nobody proposed as the result.
        parents, at, subject = sh(["git", "-C", str(work), "log", "-1", "--no-show-signature",
                                   "--format=%P%x00%ct%x00%s", sha]).stdout.rstrip("\n").split("\0")
        if re.match(r"(WIP on|On|index on|untracked files on) ", subject):
            continue
        if int(at) <= when and (best is None or (int(at), len(parents)) > best[0]):
            best = ((int(at), len(parents)), sha)
    return best and best[1]


# --------------------------------------------------------------------------- review replay

START_REF = "refs/ks-eval/start"
# Says where the work stands, not whether, how much or how to review: that is what the variants differ in.
REPLAY_PROMPT = """

---

**This session continues earlier work.** A previous session implemented this ticket on the branch `{branch}`. The branch is checked out here and pushed to `origin`. That session stopped before any review, and left no notes file and no PR. Don't implement the ticket again. Do the intake and recon you need for the acceptance checklist and the verify legs, then go on with the step the skill has after implementation, and land the result. The change is what the branch adds to `origin/{default_branch}`. Report as you would for a full run.
"""


def read_sources(sources: list[str], args) -> dict:
    """The runs to replay by the name each replay gets, or a refusal if one can't be replayed. Changes nothing."""
    found = {}
    for source in (Path(s).expanduser().resolve() for s in sources):
        try:
            old = json.loads((source / "result.json").read_text())
            origin = json.loads((source.parent / "manifest.json").read_text())["cases"][old["case"]]
        except (OSError, ValueError, KeyError) as e:
            raise SystemExit(f"{source} isn't a finished run to replay (give a results/<timestamp>/run-NNN): {type(e).__name__}: {e}")
        if origin.get("start"):
            raise SystemExit(f"{source} is itself a replay; use the run it came from: {origin['start']['from']}")
        commit, saved = (old.get("pre_review_grade") or {}).get("result_commit"), source / "agent-code.bundle"
        if not commit or not saved.exists():
            raise SystemExit(f"{source} has no saved code from before a review")
        try:
            heads = [ln.split() for ln in sh(["git", "bundle", "list-heads", str(saved)]).stdout.splitlines()]
        except RuntimeError as e:
            raise SystemExit(f"{saved} can't be read: {e}")
        ref = next((name for sha, name in heads if sha == commit), None)
        if not ref:
            raise SystemExit(f"{saved} doesn't hold {commit[:12]}, the commit from before review")
        try:
            case_dir, case, base = load_case(origin["dir"], args.cases_dir)
        except (OSError, ValueError, KeyError, RuntimeError) as e:
            raise SystemExit(f"{source}: its case can't be loaded: {type(e).__name__}: {e}")
        if base != origin["base_commit"]:
            raise SystemExit(f'{source}: {old["case"]} has another base commit now ({base[:12]}, then {origin["base_commit"][:12]})')
        name = f"{case_dir.name}@{source.parent.name}-{source.name}"
        if name in found:
            raise SystemExit(f"{source} is given twice")
        # The work directory matters only if --keep left checkouts there, which hold the reviewed code.
        found[name] = {"from": source, "commit": commit, "ref": ref, "case_dir": case_dir, "case": case, "base": base,
                       "work_dir": str(Path(old["fixture"]).parent) if old.get("fixture") else None}
    return found


def prepare_replay(source: dict, dest: Path, args) -> dict:
    """The manifest entry for replaying a review; `source` is from read_sources.

    Its code from before review goes into a bundle of its own: the agent's copy of the
    repo must not hold the reviewed version. It is graded here, once, because every
    run starts from it, and so that graders that can't run show up before anything is paid for.
    """
    case_dir, case, base, commit = (source[k] for k in ("case_dir", "case", "base", "commit"))
    dest.mkdir(parents=True)
    start = {"from": str(source["from"]), "work_dir": source["work_dir"], "commit": commit,
             "branch": f"{case_dir.name}-implementation", "bundle": str(dest / "start.bundle")}
    Path(args.work_dir).expanduser().mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=AREA_PREFIX, dir=Path(args.work_dir).expanduser()) as t:
        repack = Path(t) / "repack.git"
        sh(["git", "init", "-q", "--bare", str(repack)])
        sh(["git", "-C", str(Path(case["repo"]).expanduser()), "push", "-q", str(repack), f"{base}:refs/heads/base"])
        saved = source["from"] / "agent-code.bundle"
        try:
            sh(["git", "-C", str(repack), "fetch", "-q", str(saved), f'{source["ref"]}:{START_REF}'])
        except RuntimeError as e:
            raise SystemExit(f"{saved} can't be read: {e}")
        sh(["git", "-C", str(repack), "bundle", "create", "-q", start["bundle"], START_REF, f"^{base}"])
        shutil.rmtree(repack)
        area = Path(t).resolve() / "a"
        area.mkdir()
        work = build_fixture({**case, "start": start}, area)
        start["grade"] = grade_commit(case, case_dir, work, dest, base, commit, "-start")
    return {"dir": str(case_dir), "base_commit": base, "content_hash": dir_hash(case_dir), "start": start}


def print_start(name: str, start: dict):
    print(f"{name} / before review: " + ", ".join(f'{n}={d["status"]}' for n, d in start["grade"]["details"].items()))
    missing = [i for d in start["grade"]["details"].values() for i, ok in d.get("items", {}).items() if not ok]
    if missing:
        print("  not met: " + ", ".join(missing))
    if start["grade"]["passed_required"]:
        print("  it already passes every required grader, so review can only keep or break it")


def check_replay(name: str, source: dict, args) -> bool:
    """Can the review of this run be replayed, and what is there for it to fix? Needs no agent."""
    out = Path(args.out).expanduser().resolve() / f"check-replay-{dt.datetime.now():%Y%m%d-%H%M%S-%f}"
    entry = prepare_replay(source, out, args)
    print_start(name, entry["start"])
    errors = entry["start"]["grade"]["grader_errors"]
    for n in errors:
        print(f"  PROBLEM: {n} could not run")
    print(f"  logs: {out}")
    return not errors


# --------------------------------------------------------------------------- agent run

NETWORK_ALLOWED = [
    # NuGet restore: nuget.org and the org's GitHub Packages feed, which
    # redirects package downloads to githubusercontent.
    "api.nuget.org", "*.nuget.org", "nuget.pkg.github.com", "*.githubusercontent.com",
]


def config_dir() -> Path:
    return Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def slug(path: Path) -> str:
    """The name Claude Code gives a working directory's folder under projects/."""
    return re.sub(r"[^A-Za-z0-9]", "-", str(path))


AREA_PREFIX = "run-"  # names each run's directory under --work-dir


def shared_dirs() -> set[Path]:
    """Directories the agent needs, or that hold much besides ours: never hidden whole."""
    return {Path(p).resolve() for p in (tempfile.gettempdir(), "/tmp", "/var/tmp", Path.home(), "/")}


def claude_tmp() -> Path:
    """Where Claude Code keeps scratchpads by default, those of earlier work on the same ticket included."""
    return Path(os.environ.get("CLAUDE_CODE_TMPDIR") or "/tmp") / f"claude-{os.getuid()}"


STAMP_GLOB = "[0-9]" * 8 + "-" + "[0-9]" * 6 + "*"  # how results directories are named


def hidden_paths(case: dict, case_dir: Path, out_dir: Path, area: Path, tmp: Path) -> list[str]:
    """What the agent must not read: the graders, the repos holding the real fix, all results, and what other runs left.

    Claude Code tells the agent which paths are denied. So this names directories,
    not files, and is the same for every run of a case: a list that grew with each
    run would add tokens to later ones. Only checkouts kept with --keep, or left by
    a killed harness, are named one by one.
    """
    shared = shared_dirs()
    hide_parent = lambda d: d.parent.resolve() not in shared and not area.is_relative_to(d.parent.resolve())
    replays = case.get("replays", [])
    experiments = [out_dir, *(Path(r["from"]).parent for r in replays)]
    paths = [d.parent if hide_parent(d) else d for d in (case_dir, *experiments)]
    for d in experiments:
        if not hide_parent(d):
            paths += [m.parent for m in d.parent.glob("*/manifest.json")]
            paths += [x for p in ("", "check-*") for x in d.parent.glob(f"{p}{STAMP_GLOB}")]  # checks and aborted experiments have no manifest
    for work_dir in {area.parent, *(Path(r["work_dir"]) for r in replays if r.get("work_dir"))}:
        paths += [d for d in work_dir.glob(AREA_PREFIX + "*") if d != area]
    if claude_tmp().is_dir() and not area.is_relative_to(claude_tmp().resolve()):
        paths.append(claude_tmp())
    paths += [Path(r["repo"]).expanduser() for r in [case, *case.get("reference_repos", [])]]
    hidden = sorted({str(p.resolve()) for p in paths})
    if any(mine.is_relative_to(p) for p in hidden for mine in (area, tmp)):
        raise RuntimeError(f"--work-dir ({area.parent}) or the temp directory ({tmp}) is inside a directory that must be hidden from the agent")
    return hidden


def run_settings(area: Path, tmp: Path, case: dict, deny_read: list[str] = ()) -> dict:
    """Settings for the agent under test.

    Bash runs in Claude Code's sandbox (bubblewrap on Linux) with prompts
    auto-allowed: writes are confined to the run's checkout, the temp dir and
    the build caches below, and network to NETWORK_ALLOWED. Without it, any
    command with $(...) or $VAR needs approval no allowlist can give, and a
    headless run can only be denied. `deny_read` is closed to Bash and to the
    file tools, except through podman: see "podman" in evals/README.md.
    """
    home = Path.home()
    extra_write = [str(Path(p).expanduser()) for p in case.get("sandbox_allow_write", [])]
    return {
        "enabledPlugins": {i: False for i in INSTALLED_PLUGIN_IDS},
        "permissions": {"deny": [f"Read(/{p}{tail})" for p in deny_read for tail in ("", "/**")]},
        "sandbox": {
            "enabled": True,
            "autoAllowBashIfSandboxed": True,
            "allowUnsandboxedCommands": False,
            # podman cannot run inside bubblewrap. Outside it, a container can mount
            # whatever the user can read, so only cases that ask for podman get it.
            "excludedCommands": ["podman *"] if case.get("podman") else [],
            "filesystem": {"denyRead": list(deny_read), "allowWrite": [
                str(area),  # the bare origin the agent pushes to
                str(tmp),
                str(home / ".nuget"), str(home / ".local/share/NuGet"), str(home / ".dotnet"),
                *extra_write,
            ]},
            "network": {"allowedDomains": NETWORK_ALLOWED + case.get("network_allowed", [])},
        },
    }


def clean_env() -> dict:
    return {k: v for k, v in os.environ.items() if k not in TOKEN_VARS}


def stop_group(proc: subprocess.Popen):
    """Kill the agent and everything it started, so nothing outlives the run and skews grading or the next one."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    proc.wait()


def run_agent(case: dict, case_dir: Path, plugin_dir: Path, work: Path, tmp: Path, run_dir: Path, args) -> dict:
    area = work.parent
    # The agent gets its own copy of the skill; the experiment's copies sit among the results, which it can't read.
    plugin_dir = Path(shutil.copytree(plugin_dir, area / "plugin"))
    prompt = (case_dir / case.get("prompt_file", "prompt.md")).read_text()
    if case.get("start"):
        prompt = prompt.rstrip() + REPLAY_PROMPT.format(branch=case["start"]["branch"], default_branch=case.get("default_branch", "main"))
    gh_cfg = area / "gh-config"
    gh_cfg.mkdir()
    env = clean_env()
    env["GH_CONFIG_DIR"] = str(gh_cfg)  # gh is unauthenticated inside the run
    env["CLAUDE_CODE_TMPDIR"] = str(tmp)  # its scratchpad goes when the run ends, so the next run can't find the solution there
    env["DISABLE_AUTOUPDATER"] = "1"
    cmd = [args.claude, "-p", prompt,
           "--output-format", "stream-json", "--verbose",
           "--plugin-dir", str(plugin_dir),
           "--add-dir", str(plugin_dir),  # agents read the skill files they run
           *[a for ref in case.get("reference_repos", []) for a in ("--add-dir", str(area / ref["name"]))],
           "--settings", json.dumps(run_settings(area, tmp, case, hidden_paths(case, case_dir, run_dir.parent, area, tmp))),
           "--strict-mcp-config", "--mcp-config", json.dumps({"mcpServers": {}}),
           # No permission bypass: edits are accepted, Bash runs in the sandbox
           # (auto-allowed there), and anything else must match the allowlist.
           "--permission-mode", "acceptEdits",
           "--allowedTools", *ALLOWED_TOOLS, *(["Bash(podman:*)"] if case.get("podman") else []), *case.get("extra_allowed_tools", []),
           "--max-budget-usd", str(case.get("max_budget_usd", args.max_budget_usd))]
    if args.model:
        cmd += ["--model", args.model]
    if args.effort:
        cmd += ["--effort", args.effort]
    transcript = run_dir / "transcript.jsonl"
    started = time.monotonic()
    timed_out = False
    with transcript.open("w") as out:
        proc = subprocess.Popen(cmd, cwd=work, env=env, stdin=subprocess.DEVNULL, stdout=out,
                                stderr=subprocess.STDOUT, text=True, start_new_session=True)
        try:
            proc.wait(timeout=case.get("timeout_minutes", 120) * 60)
        except subprocess.TimeoutExpired:
            timed_out = True
        finally:
            wall = time.monotonic() - started
            stop_group(proc)
    keep_session(run_dir, work)
    agent = summarize_transcript(transcript, wall, timed_out, plugin_dir, bool(case.get("start")))
    agent["exit_code"] = proc.returncode
    return agent


def keep_session(run_dir: Path, work: Path):
    """Move Claude Code's session files into the run, for per-subagent cost and timing.

    Moved, not copied, so a later run can't come across an earlier one's transcript.
    """
    sid = next((ev["session_id"] for ev in measure._events(run_dir / "transcript.jsonl") if ev.get("session_id")), None)
    found = sid and next((config_dir() / "projects").glob(f"*/{sid}.jsonl"), None)
    if not found or (run_dir / "session").exists():
        return
    (run_dir / "session").mkdir()
    shutil.copy(found, run_dir / "session/main.jsonl")
    if (found.with_suffix("") / "subagents").is_dir():
        shutil.copytree(found.with_suffix("") / "subagents", run_dir / "session/subagents")
    if found.parent.name == slug(work):  # the folder of this throwaway checkout, and nothing else's
        shutil.rmtree(found.parent, ignore_errors=True)


_LIMIT_TEXT = re.compile(r"You['’]ve (?:hit|reached) your\b.*\b(?:limit|budget)|You['’]re out of (?:usage credits|extra usage)"
                         r"|org is out of usage|Usage credits ran out|Credit balance (?:is )?too low|spend limit reached", re.I)


def blocked_by_plan(ev: dict, agent_ids: set) -> str | None:
    """The message if this event shows a request refused by the plan's usage limit, else None.

    Text only counts where Claude Code writes its own errors, so an agent that merely
    reads or writes about limits isn't mistaken for one that hit them.
    """
    if ev.get("type") == "rate_limit_event":
        info = ev.get("rate_limit_info") or {}
        on_credits = info.get("isUsingOverage") or info.get("overageStatus") in ("allowed", "allowed_warning")
        if info.get("status") == "rejected" and not on_credits:
            resets = info.get("resetsAt")
            return str(info.get("rateLimitType", "limit")) + (f" · resets {dt.datetime.fromtimestamp(resets):%Y-%m-%d %H:%M}" if resets else "")
    elif ev.get("type") == "result":
        text = str(ev.get("result") or "")
        if ev.get("is_error") and _LIMIT_TEXT.search(text):
            return text[:200]
    elif ev.get("type") == "user":
        for block in ev.get("message", {}).get("content", []) or []:
            if isinstance(block, dict) and block.get("type") == "tool_result" and block.get("tool_use_id") in agent_ids:
                content = block.get("content")
                text = content if isinstance(content, str) else " ".join(str(c.get("text", "")) for c in content or [] if isinstance(c, dict))
                if text.startswith("Agent terminated early due to an API error") and _LIMIT_TEXT.search(text):
                    return text[:200]
    return None


def summarize_transcript(path: Path, wall: float, timed_out: bool, plugin_dir: Path | None = None, replay: bool = False) -> dict:
    init = {}
    agents = skills = tool_calls = denied = 0
    review_ids = set()      # Agent/Task dispatches that look like a review
    returned = set()        # tool_use ids whose result came back without error
    result = {}
    agent_ids = set()
    usage_limit = None
    stray = []             # output that isn't an event: usually why claude couldn't start
    for line in measure._lines(path):
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            ev = None
        if not isinstance(ev, dict):
            stray.append(line)
            continue
        usage_limit = blocked_by_plan(ev, agent_ids) or usage_limit
        if ev.get("type") == "assistant":
            for block in ev.get("message", {}).get("content", []) or []:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    tool_calls += 1
                    if block.get("name") in ("Agent", "Task"):
                        agents += 1
                        agent_ids.add(block.get("id"))
                        inp = block.get("input") or {}
                        if measure.role(measure.Agent("", description=str(inp.get("description") or ""), prompt=str(inp.get("prompt") or ""))) == "review":
                            review_ids.add(block.get("id"))
                    elif block.get("name") == "Skill":
                        skills += 1
        elif ev.get("type") == "user":
            for block in ev.get("message", {}).get("content", []) or []:
                if isinstance(block, dict) and block.get("type") == "tool_result" and not block.get("is_error"):
                    returned.add(block.get("tool_use_id"))
        elif ev.get("type") == "system" and ev.get("subtype") == "permission_denied":
            denied += 1
        elif ev.get("type") == "system" and ev.get("subtype") == "init":
            init = init or ev
        elif ev.get("type") == "result":
            result = ev
    tokens = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}
    for usage in (result.get("modelUsage") or {}).values():
        tokens["input"] += usage.get("inputTokens", 0)
        tokens["output"] += usage.get("outputTokens", 0)
        tokens["cache_read"] += usage.get("cacheReadInputTokens", 0)
        tokens["cache_write"] += usage.get("cacheCreationInputTokens", 0)
    if not result.get("modelUsage"):
        u = result.get("usage") or {}
        tokens = {"input": u.get("input_tokens", 0), "output": u.get("output_tokens", 0),
                  "cache_read": u.get("cache_read_input_tokens", 0),
                  "cache_write": u.get("cache_creation_input_tokens", 0)}
    if not result:  # killed, so the CLI never reported its totals: take what the session files show, or say unknown
        tokens = measure.session_tokens(path.parent)
    # The treatment check: was the variant under test the ks plugin that loaded, and the only one?
    loaded = [p.get("path") for p in init.get("plugins") or [] if p.get("name") == "ks"]
    variant_loaded = None
    if init.get("plugins") is not None and plugin_dir:
        variant_loaded = [Path(p).resolve() for p in loaded if p] == [Path(plugin_dir).resolve()]
    return {
        "has_result": bool(result),
        "stray_output": "\n".join(stray)[-500:].strip(),
        "variant_loaded": variant_loaded,
        "plugin_errors": [e.get("message") for e in init.get("plugin_errors") or [] if str(e.get("plugin", "")).startswith("ks@")],
        "models": sorted(result.get("modelUsage") or {}),
        "claude_version": init.get("claude_code_version"),
        "other_plugins": sorted(f'{p.get("name")}@{p.get("version", "?")}' for p in init.get("plugins") or [] if p.get("name") != "ks"),
        "api_error_status": result.get("api_error_status"),
        "usage_limit": usage_limit,
        "finished": bool(result) and not timed_out and not result.get("is_error"),
        "api_error": result.get("terminal_reason") == "api_error",
        "timed_out": timed_out,
        "is_error": result.get("is_error"),
        "stop_subtype": result.get("subtype"),
        "cost_usd": result.get("total_cost_usd"),
        "wall_minutes": round(wall / 60, 1),
        "turns": result.get("num_turns"),
        "tool_calls": tool_calls,
        "agent_dispatches": agents,
        "skill_calls": skills,
        # Reviewer subagents that reported back. 0 means no independent review
        # ran, whatever the final message says; graders can't see that.
        "review_dispatches": len(review_ids & returned),
        "permission_denials": denied,
        "tokens": tokens,
        "final_message": (result.get("result") or "")[-4000:],
        "behaviour": measure.safe_measure(path.parent, result, replay),
    }


# --------------------------------------------------------------------------- grading

DIMENSIONS = ("functional", "acceptance", "regression", "maintainability", "verification")


def grade_run(rec: dict, commits: dict, case: dict, case_dir: Path, work: Path, run_dir: Path, base: str):
    """Grade what the agent delivered, and the commit from before review if there is one."""
    if not commits["final"]:
        rec["grade"] = {"result_commit": None, "graders": {}, "score": 0.0, "passed_required": False}
        return
    if start := case.get("start"):
        same = same_tree(work, commits["final"], start["commit"])
        rec["pre_review_grade"] = {**start["grade"], **({"same_tree_as_final": True} if same else {})}
        rec["grade"] = ({**start["grade"], "result_commit": commits["final"]} if same
                        else grade_commit(case, case_dir, work, run_dir, base, commits["final"]))
        return
    rec["grade"] = grade_commit(case, case_dir, work, run_dir, base, commits["final"])
    if commits["pre_review"]:
        rec["pre_review_grade"] = grade_checkpoint(case, case_dir, work, run_dir, base, commits["pre_review"], rec["grade"])


def same_tree(work: Path, a: str, b: str) -> bool:
    tree = lambda c: sh(["git", "-C", str(work), "rev-parse", c + "^{tree}"]).stdout
    return tree(a) == tree(b)


def grade_commit(case: dict, case_dir: Path, work: Path, run_dir: Path, base: str, sha: str, tag: str = "") -> dict:
    """Run the case's graders on one commit. `tag` keeps a second grading's logs apart."""
    gdir = run_dir / f"grade{tag}"
    sh(["git", "-C", str(work), "worktree", "add", "-q", "--detach", str(gdir), sha])
    # -z: without it, git quotes and escapes names that aren't ASCII.
    numstat = [ln.split("\t", 2) for ln in sh(["git", "-C", str(work), "diff", "--numstat", "--no-renames", "-z",
                                               f"{base}..{sha}"]).stdout.split("\0") if ln]
    files = [f for _, _, f in numstat]
    graders, details = {}, {}
    for g in case.get("graders", []):
        name, d = g["name"], {"dimension": g.get("dimension", "functional"), "required": g.get("required", True)}
        if "run" in g:
            with copied_in(g.get("copy") or {}, case_dir, gdir):
                d |= run_grader(g, gdir, run_dir, run_dir / f"grade{tag}-{name}.log")
        elif "changed_path_matches" in g:
            d["status"] = "pass" if any(fnmatch.fnmatch(f, g["changed_path_matches"]) for f in files) else "fail"
        elif "changed_paths_within" in g:
            stray = [f for f in files if not any(fnmatch.fnmatch(f, p) for p in g["changed_paths_within"])]
            d |= {"status": "fail" if stray else "pass", "outside": stray}
        graders[name], details[name] = d["status"] == "pass", d
    sh(["git", "-C", str(work), "worktree", "remove", "--force", str(gdir)], check=False)
    by_dim: dict[str, list[float]] = {}
    for d in details.values():
        if d["status"] != "error":
            by_dim.setdefault(d["dimension"], []).append(d.get("fraction", float(d["status"] == "pass")))
    score = sum(graders.values()) / len(graders) if graders else 0.0
    return {
        "result_commit": sha, "files_changed": len(files),
        "lines_added": sum(int(a) for a, _, _ in numstat if a.isdigit()),
        "lines_removed": sum(int(r) for _, r, _ in numstat if r.isdigit()),
        "graders": graders, "score": round(score, 3), "details": details,
        "dimensions": {k: round(statistics.mean(v), 3) for k, v in by_dim.items()},
        "passed_required": bool(graders) and all(graders[n] for n, d in details.items() if d["required"]),
        "grader_errors": [n for n, d in details.items() if d["status"] == "error"],
    }


@contextlib.contextmanager
def copied_in(files: dict, case_dir: Path, gdir: Path):
    """The grader's hidden files, in place only while it runs, so that the next one's suite doesn't include them."""
    with tempfile.TemporaryDirectory() as t:
        saved = {}
        for i, (rel_src, rel_dst) in enumerate(files.items()):
            dst = gdir / rel_dst
            dst.parent.mkdir(parents=True, exist_ok=True)
            saved[dst] = shutil.copy(dst, Path(t) / str(i)) if dst.exists() else None
            shutil.copy(case_dir / rel_src, dst)
        try:
            yield
        finally:
            for dst, original in saved.items():
                if original:
                    shutil.copy(original, dst)  # with a new timestamp, so incremental builds notice
                else:
                    dst.unlink(missing_ok=True)


def run_grader(g: dict, gdir: Path, run_dir: Path, log: Path) -> dict:
    """Exit 0 passes. A timeout, or a command that can't be found, is an error of the grader, not a fail.

    A grader may also write {"items": {"<criterion>": true|false}} to $KS_GRADE_OUT
    to say which criteria hold; its fraction then feeds the dimension's figure.
    """
    out = run_dir / "grade-items.json"
    out.unlink(missing_ok=True)
    proc = subprocess.Popen(["bash", "-c", g["run"]], cwd=gdir, env=clean_env() | {"KS_GRADE_OUT": str(out)},
                            stdin=subprocess.DEVNULL, stdout=log.open("w"), stderr=subprocess.STDOUT, start_new_session=True)
    try:
        code = proc.wait(timeout=g.get("timeout_seconds", 1800))
    except subprocess.TimeoutExpired:
        return {"status": "error", "reason": "grader timed out"}
    finally:
        stop_group(proc)
    if code in (126, 127):
        return {"status": "error", "reason": f"grader could not run (exit {code})"}
    d = {"status": "pass" if code == 0 else "fail"}
    if out.exists():
        try:
            items = {str(k): bool(v) for k, v in json.loads(out.read_text())["items"].items()}
        except (ValueError, KeyError, AttributeError, TypeError):
            return {"status": "error", "reason": "grader wrote unreadable items"}
        out.unlink()
        if items:
            d |= {"items": items, "fraction": round(sum(items.values()) / len(items), 3)}
    return d


def classify(rec: dict) -> dict:
    """success | agent_failure | infra_failure | inconclusive, and why.

    Only infra_failure and inconclusive runs leave the comparisons, and the report
    lists them. A run that hit its time or money limit is the agent's failure:
    every variant has the same limits.
    """
    a, g = rec.get("agent"), rec.get("grade")
    if rec.get("harness_error"):
        return {"class": "infra_failure", "reason": f'harness: {rec["harness_error"]}'}
    if a["variant_loaded"] is False:
        return {"class": "infra_failure", "reason": ". ".join(["the variant under test was not the (only) ks plugin loaded", *a["plugin_errors"]])}
    if a["usage_limit"]:  # before the time limit: a run may have spent its time waiting for a reset
        return {"class": "infra_failure", "reason": f'usage limit: {a["usage_limit"]}'}
    if a["timed_out"]:
        return {"class": "agent_failure", "reason": "hit the time limit"}
    if a["stop_subtype"] == "error_max_budget_usd":
        return {"class": "agent_failure", "reason": "hit the budget limit"}
    if a["api_error"] or a["api_error_status"]:
        return {"class": "infra_failure", "reason": f'API error {a["api_error_status"] or ""}'.strip()}
    if not a["has_result"]:
        return {"class": "infra_failure", "reason": f'claude ended without a result (exit {a["exit_code"]}) {a["stray_output"]}'.strip()}
    if a["is_error"] and a["stop_subtype"] == "success":  # how `claude -p` reports an API error that ended the run
        return {"class": "infra_failure", "reason": f'claude reported an error: {a["final_message"][:200]}'}
    if a["is_error"]:
        return {"class": "inconclusive", "reason": f'claude reported an error: {a["stop_subtype"]}'}
    if not g["result_commit"]:
        return {"class": "agent_failure", "reason": "produced no commit"}
    failed = [n for n, d in g["details"].items() if d["required"] and d["status"] == "fail"]
    if failed:
        return {"class": "agent_failure", "reason": "failed " + ", ".join(failed)}
    if any(g["details"][n]["required"] for n in g["grader_errors"]):
        return {"class": "inconclusive", "reason": "grader error: " + ", ".join(g["grader_errors"])}
    return {"class": "success", "reason": "all required graders passed"}


# --------------------------------------------------------------------------- report

def mean(xs):
    xs = [x for x in xs if isinstance(x, (int, float))]
    return round(statistics.mean(xs), 2) if xs else None


def write_summary(results: list[dict], out_dir: Path) -> str:
    excluded = [r for r in results if r["outcome"]["class"] in ("infra_failure", "inconclusive")]
    results = [r for r in results if r not in excluded]
    rows = ["| case | variant | runs | score | finished | cost $ | out tok | total tok | min | turns | agents | reviewed | denied |",
            "|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    keys = sorted({(r["case"], r["variant"]) for r in results})
    for case, variant in keys:
        rs = [r for r in results if r["case"] == case and r["variant"] == variant]
        tokens = [r["agent"]["tokens"] for r in rs if r["agent"]["tokens"]]  # None: unknown, not zero
        rows.append("| " + " | ".join(str(x) for x in [
            case, variant, len(rs),
            mean([r["grade"]["score"] for r in rs]),
            f'{sum(r["agent"]["finished"] for r in rs)}/{len(rs)}',
            mean([r["agent"]["cost_usd"] for r in rs]),
            mean([t["output"] for t in tokens]),
            mean([sum(t.values()) for t in tokens]),
            mean([r["agent"]["wall_minutes"] for r in rs]),
            mean([r["agent"]["turns"] for r in rs]),
            mean([r["agent"]["agent_dispatches"] for r in rs]),
            f'{sum(r["agent"].get("review_dispatches", 0) > 0 for r in rs)}/{len(rs)}',
            mean([r["agent"].get("permission_denials", 0) for r in rs]),
        ]) + " |")
    rows.append("")
    rows.append("Per-grader pass counts:")
    for case, variant in keys:
        rs = [r for r in results if r["case"] == case and r["variant"] == variant]
        names = sorted({n for r in rs for n in r["grade"]["graders"]})
        parts = [f"{n} {sum(r['grade']['graders'].get(n, False) for r in rs)}/{len(rs)}" for n in names]
        rows.append(f"- {case} / {variant}: " + (", ".join(parts) or "no result commit"))
    if excluded:
        rows += ["", "Not counted above (infrastructure failure or inconclusive; see report.md):"]
        rows += [f'- {r["case"]} / {r["variant"]} run {r["run"]} ({r["dir"]}): {r["outcome"]["reason"][:200]}' for r in excluded]
    text = "\n".join(rows) + "\n"
    (out_dir / "summary.md").write_text(text)
    return text


# --------------------------------------------------------------------------- experiment

def load_case(name: str, cases_dir: str) -> tuple[Path, dict, str]:
    case_dir = Path(name).expanduser()
    if not case_dir.is_dir():
        case_dir = Path(cases_dir).expanduser() / name
    case_dir = case_dir.resolve()
    case = json.loads((case_dir / "case.json").read_text())
    for g in case.get("graders", []):
        if g.get("dimension", "functional") not in DIMENSIONS:
            raise SystemExit(f'{name}: grader {g["name"]!r} has unknown dimension; use one of {", ".join(DIMENSIONS)}')
    for ref in case.get("reference_repos", []):
        if ref["name"] in ("plugin", "gh-config", "origin.git"):
            raise SystemExit(f'{name}: reference repo name {ref["name"]!r} is used by the harness')
    base = sh(["git", "-C", str(Path(case["repo"]).expanduser()), "rev-parse", case["base_commit"]]).stdout.strip()
    return case_dir, case, base


def load_cases(m: dict, args) -> dict:
    """An experiment's cases as its manifest names them, replays included."""
    loaded, replays = {}, [c["start"] for c in m["cases"].values() if c.get("start")]
    for name, c in m["cases"].items():
        case_dir, case, base = load_case(c["dir"], args.cases_dir)
        # Every run is kept from every replayed run's results: they can be about the same ticket.
        loaded[name] = (case_dir, {**case, "replays": replays, **({"start": c["start"]} if c.get("start") else {})}, base)
    return loaded


def make_plan(cases: list[str], labels: list[str], runs: int, seed: int) -> list[dict]:
    """Randomized complete blocks: each block is one case and repetition with every variant once, in random
    order. Repetitions are the outer loop, so stopping early leaves a balanced set."""
    rng = random.Random(seed)
    plan = []
    for rep in range(1, runs + 1):
        for case in rng.sample(cases, len(cases)):
            plan += [{"case": case, "run": rep, "variant": v} for v in rng.sample(labels, len(labels))]
    return plan


def one_run(slot: dict, case_dir: Path, case: dict, base: str, plugin_dir: Path, run_dir: Path, args, attempt: int, cli: str) -> dict:
    rec = {**slot, "attempt": attempt, "dir": run_dir.name, "started": dt.datetime.now().isoformat(timespec="seconds")}
    run_dir.mkdir()
    # A neutral place outside the results: the agent sees these paths, so they carry
    # no variant name, and one rule can hide everything else.
    Path(args.work_dir).expanduser().mkdir(parents=True, exist_ok=True)
    area = Path(tempfile.mkdtemp(prefix=AREA_PREFIX, dir=Path(args.work_dir).expanduser())).resolve()
    # Kept short and apart from the checkout: sockets go here, and their paths may have about 100 characters.
    tmp = Path(tempfile.mkdtemp(prefix="ks-", dir="/tmp" if Path("/tmp").is_dir() else None)).resolve()
    if args.keep:
        rec["fixture"] = str(area)
    try:
        work = build_fixture(case, area)
        rec["agent"] = run_agent(case, case_dir, plugin_dir, work, tmp, run_dir, args)
        if rec["agent"]["claude_version"] not in (None, cli.split()[0]):
            raise RuntimeError(f'Claude Code {rec["agent"]["claude_version"]} ran, but this experiment uses {cli}')
        final, at = newest_result_commit(work, base), rec["agent"]["behaviour"].get("first_review_at")
        commits = {"final": final, "pre_review": commit_before(work, base, at) if final and at and not args.no_checkpoint else None}
        if case.get("start"):  # the comparison is with the code this run was given
            commits["pre_review"] = final and case["start"]["commit"]
        try:
            save_ungraded(run_dir, rec, commits, work, base, [] if args.keep else [area, tmp])
        except (RuntimeError, OSError) as e:  # a safety net; without it the run can still be graded now
            print(f"    couldn't save the agent's commits, so a stop while grading would lose this run: {str(e)[:300]}", flush=True)
        grade_run(rec, commits, case, case_dir, work, run_dir, base)
    except Exception as e:  # recorded and classified below, so one bad run can't end the experiment
        rec["harness_error"] = f"{type(e).__name__}: {str(e)[:1500]}"
    finally:  # also on Ctrl-C: what is left here would show a later run the solution
        shutil.rmtree(tmp, ignore_errors=True)
        if not args.keep:
            shutil.rmtree(area, ignore_errors=True)
    rec["outcome"] = classify(rec)
    store_result(run_dir, rec)
    return rec


def store_result(run_dir: Path, rec: dict):
    (run_dir / "result.json").write_text(json.dumps(rec, indent=2))
    (run_dir / UNGRADED).unlink(missing_ok=True)


UNGRADED = "ungraded.json"  # there while a run has an agent's work but no result.json


def save_ungraded(run_dir: Path, rec: dict, commits: dict, work: Path, base: str, leftovers: list[Path]):
    """Keep what the agent delivered, so that a stop from here on costs only the grading and not the agent run.

    `leftovers` is what a killed harness fails to delete; finish_grading does it instead.
    """
    refs = []
    for name, sha in commits.items():
        if sha:
            refs.append(f"refs/ks-eval/{name}")
            sh(["git", "-C", str(work), "update-ref", refs[-1], sha])
    if refs:
        sh(["git", "-C", str(work), "bundle", "create", "-q", str(run_dir / "agent-code.bundle"), *refs, f"^{base}"])
    part = run_dir / (UNGRADED + ".part")  # renamed when complete, so a kill can't leave half a file
    part.write_text(json.dumps({"rec": rec, "commits": commits, "leftovers": [str(p) for p in leftovers]}))
    part.rename(run_dir / UNGRADED)


def finish_grading(out_dir: Path, cases: dict, args) -> bool:
    """Grade the runs whose agent had finished when the harness was stopped. Starts no agent."""
    found = False
    for saved in sorted(out_dir.glob(f"run-*/{UNGRADED}")):
        run_dir, s, found = saved.parent, json.loads(saved.read_text()), True
        for p in (*s["leftovers"], run_dir / "grade", run_dir / "grade-pre-review"):
            shutil.rmtree(p, ignore_errors=True)
        if (run_dir / "result.json").exists():  # stopped just after the grading
            try:
                json.loads((run_dir / "result.json").read_text())
                saved.unlink()
                continue
            except json.JSONDecodeError:
                pass
        rec = s["rec"]
        print(f'grading {run_dir.name}, stopped earlier: {rec["case"]} / {rec["variant"]} / run {rec["run"]}', flush=True)
        case_dir, case, base = cases[rec["case"]]
        Path(args.work_dir).expanduser().mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=AREA_PREFIX, dir=Path(args.work_dir).expanduser()) as t:
            work = build_fixture(case, Path(t).resolve())
            if s["commits"]["final"]:
                sh(["git", "-C", str(work), "fetch", "-q", str(run_dir / "agent-code.bundle"), "refs/ks-eval/*:refs/ks-eval/*"])
            grade_run(rec, s["commits"], case, case_dir, work, run_dir, base)
        rec |= {"graded_on_resume": True, "outcome": classify(rec)}
        store_result(run_dir, rec)
    return found


def grade_checkpoint(case, case_dir, work, run_dir, base, sha, final) -> dict:
    """Grade the commit that existed when the first reviewer started: what review itself changed."""
    if same_tree(work, sha, final["result_commit"]):
        return {**final, "result_commit": sha, "same_tree_as_final": True}
    try:
        return grade_commit(case, case_dir, work, run_dir, base, sha, "-pre-review")
    except Exception as e:  # an extra measurement; losing it doesn't invalidate the run
        return {"error": f"{type(e).__name__}: {str(e)[:500]}"}


def check_case(name: str, args) -> bool:
    """Do the graders tell the unfixed code from the real fix? Needs no agent."""
    case_dir, case, base = load_case(name, args.cases_dir)
    out = Path(args.out).expanduser() / f"check-{case_dir.name}-{dt.datetime.now():%Y%m%d-%H%M%S}"
    out.mkdir(parents=True)
    work = build_fixture(case, out)
    graded = {"base": grade_commit(case, case_dir, work, out, base, base, "-base")}
    if case.get("solution_commit"):
        src = str(Path(case["repo"]).expanduser())
        sol = sh(["git", "-C", src, "rev-parse", case["solution_commit"] + "^{commit}"]).stdout.strip()
        sh(["git", "-C", src, "push", "-q", str(work), f"{sol}:refs/heads/solution"])
        graded["solution"] = grade_commit(case, case_dir, work, out, base, sol, "-solution")
    problems = []
    for label, g in graded.items():
        print(f"{name} / {label}: " + ", ".join(f'{n}={d["status"]}' for n, d in g["details"].items()))
        problems += [f"{n} could not run on {label}" for n in g["grader_errors"]]
    if graded["base"]["passed_required"]:
        problems.append("every required grader already passes on the base commit, so the case can't detect a failure")
    if "solution" not in graded:
        problems.append("no solution_commit in case.json, so nothing shows that the graders accept the real fix")
    elif not graded["solution"]["passed_required"]:
        problems.append("the real fix doesn't pass every required grader")
    for p in problems:
        print(f"  PROBLEM: {p}")
    shutil.rmtree(work, ignore_errors=True)
    for leftover in ("origin.git", *(ref["name"] for ref in case.get("reference_repos", []))):
        shutil.rmtree(out / leftover, ignore_errors=True)
    print(f"  logs: {out}")
    return not problems


def dir_hash(d: Path) -> str:
    h = hashlib.sha256()
    for p in sorted(x for x in d.rglob("*") if x.is_file()):
        h.update(str(p.relative_to(d)).encode() + b"\0" + p.read_bytes() + b"\0")
    return h.hexdigest()[:12]


def cli_version(args) -> str:
    return sh([args.claude, "--version"]).stdout.strip()


def get_comparisons(spec: dict, labels: list[str]) -> list[dict]:
    comparisons = spec.get("comparisons") or [
        {"name": f"{v} vs {labels[0]}", "treatment": [v], "control": [labels[0]]} for v in labels[1:]]
    for c in comparisons:
        missing = {*c["treatment"], *c["control"]} - set(labels)
        if missing:
            raise SystemExit(f'comparison {c["name"]!r} uses variants that aren\'t in this experiment: {", ".join(sorted(missing))}')
    return comparisons


def start_experiment(args, spec: dict, sources: dict) -> tuple[Path, dict]:
    out_dir = Path(args.out).expanduser().resolve() / dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    out_dir.mkdir(parents=True)
    vs = []
    for i, v in enumerate(args.variant):
        vs.append(variants.materialize(v, out_dir / f"skill-{i + 1}"))
    labels = [v["label"] for v in vs]
    if len(set(labels)) != len(labels):
        raise SystemExit("variant labels must be unique")
    cases = {}
    for name in args.case or []:
        case_dir, case, base = load_case(name, args.cases_dir)
        if case_dir.name in cases:
            raise SystemExit(f"two cases are both named {case_dir.name}")
        cases[case_dir.name] = {"dir": str(case_dir), "base_commit": base, "content_hash": dir_hash(case_dir)}
    for i, (name, source) in enumerate(sources.items()):
        entry = prepare_replay(source, out_dir / f"start-{i + 1}", args)
        print_start(name, entry["start"])
        if errors := entry["start"]["grade"]["grader_errors"]:
            raise SystemExit(f"graders that can't run: {', '.join(errors)}; logs in {out_dir / f'start-{i + 1}'}. No agent was started")
        cases[name] = entry
    manifest = {
        "name": spec.get("name", "ad hoc"), "question": spec.get("question"),
        "created": dt.datetime.now().isoformat(timespec="seconds"),
        "seed": args.seed, "runs": args.runs, "model": args.model, "effort": args.effort,
        "max_budget_usd": args.max_budget_usd, "checkpoint_grading": not args.no_checkpoint,
        "retry_infra": args.retry_infra, "margins": spec.get("margins", {}),
        "claude_version": cli_version(args),
        "harness_commit": sh(["git", "-C", str(REPO_ROOT), "describe", "--always", "--dirty"], check=False).stdout.strip(),
        "variants": vs, "cases": cases, "comparisons": get_comparisons(spec, labels),
        "plan": make_plan(list(cases), labels, args.runs, args.seed),
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False))
    return out_dir, manifest


def resume_experiment(args) -> tuple[Path, dict]:
    """Continue with the manifest's settings, refusing if anything that must stay constant has changed.

    Grading comes first and needs only unchanged tickets: the skill text and the CLI matter to runs still to come.
    """
    out_dir = Path(args.resume).expanduser().resolve()
    m = json.loads((out_dir / "manifest.json").read_text())
    for key in ("model", "effort", "max_budget_usd", "retry_infra"):
        setattr(args, key, m[key])
    args.no_checkpoint = not m["checkpoint_grading"]
    refuse = "can't resume, these changed since the experiment started: "
    if changed := [n for n, c in m["cases"].items() if dir_hash(Path(c["dir"])) != c["content_hash"]]:
        raise SystemExit(refuse + ", ".join(changed))
    if finish_grading(out_dir, load_cases(m, args), args):
        write_summary(report.load_results(out_dir), out_dir)
        report.write_report(out_dir)
    last = {tuple(r[k] for k in ("case", "run", "variant")): r["outcome"]["class"] for r in report.load_results(out_dir)}
    if all(last.get(tuple(s[k] for k in ("case", "run", "variant")), "infra_failure") != "infra_failure" for s in m["plan"]):
        return out_dir, m  # nothing left to run
    changed = [v["label"] for v in m["variants"] if variants.tree_hash(Path(v["plugin_dir"])) != v["content_hash"]]
    version = cli_version(args)
    if version != m["claude_version"]:
        changed.append(f'claude ({m["claude_version"]} → {version})')
    if changed:
        raise SystemExit(refuse + ", ".join(changed))
    for d in out_dir.glob("run-*"):
        if d.is_dir() and not (d / "result.json").exists() and not d.name.endswith("-interrupted"):
            d.rename(d.with_name(d.name + "-interrupted"))  # kept, and counted in the report
    return out_dir, m


def run_experiment(out_dir: Path, m: dict, args) -> bool:
    plugin_dirs = {v["label"]: Path(v["plugin_dir"]) for v in m["variants"]}
    cases = load_cases(m, args)
    results = report.load_results(out_dir)
    in_a_row = 0
    for i, slot in enumerate(m["plan"], 1):
        prior = [r for r in results if all(r[k] == slot[k] for k in slot)]
        tries = 0  # in this session: resuming after an outage gives the runs it hit a new chance
        while not prior or (prior[-1]["outcome"]["class"] == "infra_failure" and tries <= args.retry_infra):
            tries += 1
            if (now := cli_version(args)) != m["claude_version"]:
                print(f"\nStopped: Claude Code changed during the experiment ({m['claude_version']} → {now}). "
                      f"Install the first version again, or point --claude at it, then: --resume {out_dir}")
                return False
            attempt = len(prior) + 1
            n = 1 + max((int(re.match(r"run-(\d+)", d.name)[1]) for d in out_dir.glob("run-*")), default=0)
            print(f'[{dt.datetime.now():%H:%M}] {i}/{len(m["plan"])} {slot["case"]} / {slot["variant"]} / run {slot["run"]}'
                  + (f" (attempt {attempt})" if attempt > 1 else ""), flush=True)
            case_dir, case, base = cases[slot["case"]]
            rec = one_run(slot, case_dir, case, base, plugin_dirs[slot["variant"]], out_dir / f"run-{n:03d}", args, attempt, m["claude_version"])
            results.append(rec)
            prior.append(rec)
            agent, g = rec.get("agent") or {}, rec.get("grade") or {}
            print(f'    {rec["outcome"]["class"]}: {rec["outcome"]["reason"][:200]} score={g.get("score")} '
                  f'cost=${agent.get("cost_usd")} min={agent.get("wall_minutes")} agents={agent.get("agent_dispatches")}', flush=True)
            in_a_row = in_a_row + 1 if rec["outcome"]["class"] == "infra_failure" else 0
            write_summary(results, out_dir)
            report.write_report(out_dir)
            if agent.get("usage_limit"):  # every further run would fail the same way
                print(f"\nStopped: usage limit ({agent['usage_limit']}). Once it has reset: --resume {out_dir}")
                return False
            if in_a_row >= 3:
                print(f"\nStopped: 3 infrastructure failures in a row. Fix the cause, then: --resume {out_dir}")
                return False
    return True


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--case", action="append", help="case name (dir under --cases-dir) or path")
    ap.add_argument("--review-from", action="append", metavar="RUN_DIR",
                    help="replay only the review: start from the code this earlier run (results/<timestamp>/run-NNN) had when its review began")
    ap.add_argument("--variant", action="append",
                    help="a name from `variants.py list`, or label=<name, git ref or plugin dir>, e.g. before=origin/main after=plugins/ks")
    ap.add_argument("--experiment", help="JSON file with variants, comparisons and defaults (see evals/experiments/)")
    ap.add_argument("--runs", type=int, help="repetitions per case and variant (default 1, or the experiment's)")
    ap.add_argument("--seed", type=int, help="fixes the run order (default 0, or the experiment's)")
    ap.add_argument("--cases-dir", default=str(DEFAULT_CASES))
    ap.add_argument("--out", default=str(REPO_ROOT / "evals/results"))
    ap.add_argument("--model")
    ap.add_argument("--effort")
    ap.add_argument("--max-budget-usd", type=float, default=30.0, help="per run, unless the case sets one")
    ap.add_argument("--retry-infra", type=int, default=1, help="replacement runs after an infrastructure failure (default 1)")
    ap.add_argument("--no-checkpoint", action="store_true", help="don't also grade the commit that existed when review began")
    ap.add_argument("--claude", default="claude")
    ap.add_argument("--work-dir", default="~/.cache/checkouts", help="where each run's throwaway checkout goes")
    ap.add_argument("--keep", action="store_true", help="keep checkouts after grading (their path is in result.json)")
    ap.add_argument("--dry-run", action="store_true", help="print the run order and the budget ceiling, start nothing")
    ap.add_argument("--resume", metavar="DIR", help="continue an interrupted experiment")
    ap.add_argument("--check-case", action="store_true", help="grade the base commit and solution_commit of each --case, and the starting code of each --review-from, without an agent")
    args = ap.parse_args()

    if args.resume:
        out_dir, manifest = resume_experiment(args)
    else:
        if not args.case and not args.review_from:
            ap.error("give --case or --review-from")
        sources = read_sources(args.review_from or [], args)
        if args.check_case:
            return 0 if all([check_case(c, args) for c in args.case or []] + [check_replay(n, s, args) for n, s in sources.items()]) else 1
        spec = json.loads(Path(args.experiment).read_text()) if args.experiment else {}
        args.variant = args.variant or spec.get("variants")
        if not args.variant:
            ap.error("give --variant or --experiment")
        for key, default in (("runs", 1), ("seed", 0), ("model", None), ("effort", None)):
            if getattr(args, key) is None:
                setattr(args, key, spec.get(key, default))
        labels = [v.partition("=")[0] for v in args.variant]
        get_comparisons(spec, labels)  # refuses a mismatch before anything is graded
        if args.dry_run:
            cases = {load_case(c, args.cases_dir)[0].name: load_case(c, args.cases_dir)[1] for c in args.case or []}
            cases |= {n: s["case"] for n, s in sources.items()}
            plan = make_plan(list(cases), labels, args.runs, args.seed)
            for i, p in enumerate(plan, 1):
                print(f'{i:3} rep {p["run"]} {p["case"]} / {p["variant"]}')
            print(f'{len(plan)} runs, at most ${sum(cases[p["case"]].get("max_budget_usd", args.max_budget_usd) for p in plan):.0f} '
                  "before replacements for infrastructure failures")
            return 0
        out_dir, manifest = start_experiment(args, spec, sources)
    done = run_experiment(out_dir, manifest, args)
    print((out_dir / "summary.md").read_text())
    print(f"report: {out_dir / 'report.md'}")
    return 0 if done else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except variants.VariantError as err:
        raise SystemExit(f"error: {err}")
