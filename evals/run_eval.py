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
  4. records cost, tokens, wall time, turns, subagent dispatches and grades.

Cases live OUTSIDE this repo (default ~/.local/share/ks-evals/cases), because a
real ticket and its graders are usually internal. See evals/README.md.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shutil
import statistics
import subprocess
import sys
import tarfile
import io
import re
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CASES = Path.home() / ".local/share/ks-evals/cases"
INSTALLED_PLUGIN_ID = "ks@flojon-claude-tools"
# Bash rules match each part of a compound command (`a && b`, `a | b`) separately,
# so every command the skills chain together needs its own entry. Missing ones
# cost the agent a denied call and a retry, which skews cost and turn counts.
ALLOWED_TOOLS = [
    "Read", "Edit", "Write", "Glob", "Grep", "Agent", "Task", "Skill", "TodoWrite",
    "Bash(git:*)", "Bash(/usr/bin/git:*)", "Bash(dotnet:*)", "Bash(gh:*)", "Bash(podman:*)",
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


# --------------------------------------------------------------------------- variants

def materialize_variant(spec: str, dest: Path) -> tuple[str, Path]:
    """`label=<git ref>` exports plugins/ks at that ref; `label=<dir>` uses a directory."""
    label, _, source = spec.partition("=")
    if not source:
        raise SystemExit(f"variant must be label=<ref-or-path>, got {spec!r}")
    p = Path(source).expanduser()
    if p.is_dir():
        # Snapshot it, so editing the working copy mid-run can't change later runs.
        out = dest / f"variant-{label}" / "plugins/ks"
        shutil.copytree(p, out)
        return label, out
    blob = subprocess.run(["git", "-C", str(REPO_ROOT), "archive", "--format=tar", source, "plugins/ks"],
                          capture_output=True, check=True).stdout
    out = dest / f"variant-{label}"
    out.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(blob)) as tf:
        tf.extractall(out, filter="data")
    return label, out / "plugins/ks"


# --------------------------------------------------------------------------- fixture

def build_fixture(case: dict, run_dir: Path) -> Path:
    src = Path(case["repo"]).expanduser()
    base = sh(["git", "-C", str(src), "rev-parse", case["base_commit"]]).stdout.strip()
    branch = case.get("default_branch", "main")
    origin = run_dir / "origin.git"
    work = run_dir / case.get("checkout_name", src.name)
    sh(["git", "init", "-q", "--bare", "-b", branch, str(origin)])
    sh(["git", "-C", str(src), "push", "-q", str(origin), f"{base}:refs/heads/{branch}"])
    sh(["git", "clone", "-q", str(origin), str(work)])
    sh(["git", "-C", str(work), "config", "user.name", "ks-eval"])
    sh(["git", "-C", str(work), "config", "user.email", "ks-eval@example.invalid"])
    for ref in case.get("reference_repos", []):
        # Read-only context the agent may consult (e.g. the backend a frontend
        # ticket depends on), cloned next to the checkout at a fixed commit.
        dest = run_dir / ref["name"]
        sh(["git", "clone", "-q", "--no-checkout", str(Path(ref["repo"]).expanduser()), str(dest)])
        sh(["git", "-C", str(dest), "checkout", "-q", "--detach", ref["commit"]])
    for cmd in case.get("setup", []):
        sh(["bash", "-c", cmd], cwd=work)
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


# --------------------------------------------------------------------------- agent run

NETWORK_ALLOWED = [
    # NuGet restore: nuget.org and the org's GitHub Packages feed, which
    # redirects package downloads to githubusercontent.
    "api.nuget.org", "*.nuget.org", "nuget.pkg.github.com", "*.githubusercontent.com",
]


def run_settings(run_dir: Path, case: dict | None = None) -> dict:
    """Settings for the agent under test.

    Bash runs in Claude Code's sandbox (bubblewrap on Linux) with prompts
    auto-allowed: writes are confined to the run's checkout, the temp dir and
    the build caches below, and network to NETWORK_ALLOWED. Without it, any
    command with $(...) or $VAR needs approval no allowlist can give, and a
    headless run can only be denied.
    """
    home = Path.home()
    case = case or {}
    extra_write = [str(Path(p).expanduser()) for p in case.get("sandbox_allow_write", [])]
    return {
        "enabledPlugins": {INSTALLED_PLUGIN_ID: False},
        "sandbox": {
            "enabled": True,
            "autoAllowBashIfSandboxed": True,
            "allowUnsandboxedCommands": False,
            # podman cannot run inside bubblewrap; it still needs its allowlist entry.
            "excludedCommands": ["podman *"],
            "filesystem": {"allowWrite": [
                str(run_dir),  # the bare origin the agent pushes to
                str(home / ".nuget"), str(home / ".local/share/NuGet"), str(home / ".dotnet"),
                *extra_write,
            ]},
            "network": {"allowedDomains": NETWORK_ALLOWED + case.get("network_allowed", [])},
        },
    }


def run_agent(case: dict, case_dir: Path, plugin_dir: Path, work: Path, run_dir: Path, args) -> dict:
    prompt = (case_dir / case.get("prompt_file", "prompt.md")).read_text()
    gh_cfg = run_dir / "gh-config"
    gh_cfg.mkdir()
    env = {k: v for k, v in os.environ.items() if k not in ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN")}
    env["GH_CONFIG_DIR"] = str(gh_cfg)  # gh is unauthenticated inside the run
    cmd = [args.claude, "-p", prompt,
           "--output-format", "stream-json", "--verbose",
           "--plugin-dir", str(plugin_dir),
           "--add-dir", str(plugin_dir),  # agents read the skill files they run
           *[a for ref in case.get("reference_repos", []) for a in ("--add-dir", str(run_dir / ref["name"]))],
           "--settings", json.dumps(run_settings(run_dir, case)),
           "--strict-mcp-config", "--mcp-config", json.dumps({"mcpServers": {}}),
           # No permission bypass: edits are accepted, Bash runs in the sandbox
           # (auto-allowed there), and anything else must match the allowlist.
           "--permission-mode", "acceptEdits",
           "--allowedTools", *ALLOWED_TOOLS, *case.get("extra_allowed_tools", []),
           "--max-budget-usd", str(case.get("max_budget_usd", args.max_budget_usd))]
    if args.model:
        cmd += ["--model", args.model]
    if args.effort:
        cmd += ["--effort", args.effort]
    transcript = run_dir / "transcript.jsonl"
    started = time.monotonic()
    timed_out = False
    with transcript.open("w") as out:
        proc = subprocess.Popen(cmd, cwd=work, env=env, stdout=out, stderr=subprocess.STDOUT, text=True)
        try:
            proc.wait(timeout=case.get("timeout_minutes", 120) * 60)
        except subprocess.TimeoutExpired:
            proc.kill()
            timed_out = True
    wall = time.monotonic() - started
    return summarize_transcript(transcript, wall, timed_out)


def summarize_transcript(path: Path, wall: float, timed_out: bool) -> dict:
    agents = skills = tool_calls = denied = 0
    review_ids = set()      # Agent/Task dispatches that look like a review
    returned = set()        # tool_use ids whose result came back without error
    result = {}
    for line in path.read_text(errors="replace").splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if ev.get("type") == "assistant":
            for block in ev.get("message", {}).get("content", []) or []:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    tool_calls += 1
                    if block.get("name") in ("Agent", "Task"):
                        agents += 1
                        inp = block.get("input") or {}
                        if re.search(r"review", f'{inp.get("description", "")} {inp.get("prompt", "")[:400]}', re.I):
                            review_ids.add(block.get("id"))
                    elif block.get("name") == "Skill":
                        skills += 1
        elif ev.get("type") == "user":
            for block in ev.get("message", {}).get("content", []) or []:
                if isinstance(block, dict) and block.get("type") == "tool_result" and not block.get("is_error"):
                    returned.add(block.get("tool_use_id"))
        elif ev.get("type") == "system" and ev.get("subtype") == "permission_denied":
            denied += 1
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
    return {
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
    }


# --------------------------------------------------------------------------- grading

def grade(case: dict, case_dir: Path, work: Path, run_dir: Path, base: str) -> dict:
    sha = newest_result_commit(work, base)
    if not sha:
        return {"result_commit": None, "graders": {}, "score": 0.0}
    gdir = run_dir / "grade"
    sh(["git", "-C", str(work), "worktree", "add", "-q", "--detach", str(gdir), sha])
    files_changed = sh(["git", "-C", str(work), "diff", "--name-only", f"{base}..{sha}"]).stdout.split()
    graders = {}
    for g in case.get("graders", []):
        for rel_src, rel_dst in (g.get("copy") or {}).items():
            dst = gdir / rel_dst
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(case_dir / rel_src, dst)
        if "run" in g:
            r = sh(["bash", "-c", g["run"]], cwd=gdir, check=False, timeout=g.get("timeout_seconds", 1800))
            (run_dir / f"grade-{g['name']}.log").write_text(r.stdout + r.stderr)
            graders[g["name"]] = r.returncode == 0
        elif "changed_path_matches" in g:
            import fnmatch
            graders[g["name"]] = any(fnmatch.fnmatch(f, g["changed_path_matches"]) for f in files_changed)
    sh(["git", "-C", str(work), "worktree", "remove", "--force", str(gdir)], check=False)
    score = sum(graders.values()) / len(graders) if graders else 0.0
    return {"result_commit": sha, "files_changed": len(files_changed), "graders": graders, "score": round(score, 3)}


# --------------------------------------------------------------------------- report

def mean(xs):
    xs = [x for x in xs if isinstance(x, (int, float))]
    return round(statistics.mean(xs), 2) if xs else None


def write_summary(results: list[dict], out_dir: Path) -> str:
    rows = ["| case | variant | runs | score | finished | cost $ | out tok | total tok | min | turns | agents | reviewed | denied |",
            "|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    keys = sorted({(r["case"], r["variant"]) for r in results})
    for case, variant in keys:
        rs = [r for r in results if r["case"] == case and r["variant"] == variant]
        tot = [sum(r["agent"]["tokens"].values()) for r in rs]
        rows.append("| " + " | ".join(str(x) for x in [
            case, variant, len(rs),
            mean([r["grade"]["score"] for r in rs]),
            f'{sum(r["agent"]["finished"] for r in rs)}/{len(rs)}',
            mean([r["agent"]["cost_usd"] for r in rs]),
            mean([r["agent"]["tokens"]["output"] for r in rs]),
            mean(tot),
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
    text = "\n".join(rows) + "\n"
    (out_dir / "summary.md").write_text(text)
    return text


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--case", action="append", required=True, help="case name (dir under --cases-dir) or path")
    ap.add_argument("--variant", action="append", required=True,
                    help="label=<git ref or plugin dir>, e.g. before=origin/main after=plugins/ks")
    ap.add_argument("--runs", type=int, default=1)
    ap.add_argument("--cases-dir", default=str(DEFAULT_CASES))
    ap.add_argument("--out", default=str(REPO_ROOT / "evals/results"))
    ap.add_argument("--model")
    ap.add_argument("--effort")
    ap.add_argument("--max-budget-usd", type=float, default=30.0, help="per run, unless the case sets one")
    ap.add_argument("--claude", default="claude")
    ap.add_argument("--keep", action="store_true", help="keep fixtures after grading")
    args = ap.parse_args()

    out_dir = Path(args.out).expanduser() / dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    out_dir.mkdir(parents=True)
    variants = [materialize_variant(v, out_dir) for v in args.variant]
    results = []
    for case_name in args.case:
        case_dir = Path(case_name).expanduser()
        if not case_dir.is_dir():
            case_dir = Path(args.cases_dir).expanduser() / case_name
        case = json.loads((case_dir / "case.json").read_text())
        base = sh(["git", "-C", str(Path(case["repo"]).expanduser()), "rev-parse", case["base_commit"]]).stdout.strip()
        for i in range(args.runs):
            for label, plugin_dir in variants:  # interleave variants so drift hits both alike
                run_dir = out_dir / f"{case_dir.name}-{label}-{i + 1}"
                run_dir.mkdir()
                print(f"[{dt.datetime.now():%H:%M}] {case_dir.name} / {label} / run {i + 1}", flush=True)
                work = build_fixture(case, run_dir)
                agent = run_agent(case, case_dir, plugin_dir, work, run_dir, args)
                g = grade(case, case_dir, work, run_dir, base)
                rec = {"case": case_dir.name, "variant": label, "run": i + 1, "agent": agent, "grade": g}
                (run_dir / "result.json").write_text(json.dumps(rec, indent=2))
                results.append(rec)
                print(f"    score={g['score']} cost=${agent['cost_usd']} min={agent['wall_minutes']} "
                      f"agents={agent['agent_dispatches']} graders={g['graders']}", flush=True)
                if not args.keep:
                    shutil.rmtree(work, ignore_errors=True)
                    shutil.rmtree(run_dir / "origin.git", ignore_errors=True)
                write_summary(results, out_dir)
    print(write_summary(results, out_dir))
    print(f"results: {out_dir}")


if __name__ == "__main__":
    sys.exit(main())
