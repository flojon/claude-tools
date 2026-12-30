#!/usr/bin/env python3
"""Stands in for `claude -p` in tests: edits the checkout, commits, and writes the stream and session files.

FAKE_PLAN (a JSON file) maps "<variant content marker>" to a behaviour; see test_end_to_end.py.
"""
import json
import os
import re
import subprocess
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

if "--version" in sys.argv:
    version = Path(os.environ["FAKE_PLAN"] + ".version")
    print((version.read_text() if version.exists() else "0.0.0") + " (fake)")
    sys.exit()

argv = sys.argv
plugin = Path(argv[argv.index("--plugin-dir") + 1])
settings = json.loads(argv[argv.index("--settings") + 1])
plan = json.loads(Path(os.environ["FAKE_PLAN"]).read_text())
skill = (plugin / "skills/implement-ticket/SKILL.md").read_text()
mode = next((b for marker, b in plan.items() if marker != "default" and marker in skill), plan["default"])
counter = Path(os.environ["FAKE_PLAN"] + ".count")
n = int(counter.read_text()) + 1 if counter.exists() else 1
counter.write_text(str(n))
with open(os.environ["FAKE_PLAN"] + ".settings", "a") as f:
    f.write(json.dumps({"cwd": os.getcwd(), "plugin": str(plugin), "settings": settings, "argv": argv, "tmp": os.environ.get("CLAUDE_CODE_TMPDIR"),
                        "seen": [str(p) for p in Path(os.environ["CLAUDE_CONFIG_DIR"]).glob("projects/*")],
                        "autoupdate_off": os.environ.get("DISABLE_AUTOUPDATER"), "tokens": [k for k in os.environ if k in ("GH_TOKEN", "GITHUB_TOKEN")]}) + "\n")

if os.environ.get("CLAUDE_CODE_TMPDIR"):  # the CLI keeps each session's scratchpad there
    (Path(os.environ["CLAUDE_CODE_TMPDIR"]) / "notes.md").write_text("the solution")
sid = str(uuid.uuid4())
now = lambda: datetime.now(timezone.utc).isoformat()
emit = lambda **e: print(json.dumps({**e, "session_id": sid}), flush=True)
emit(type="system", subtype="init", claude_code_version="0.0.0",
     plugins=[{"name": "ks", "path": str(plugin if mode != "wrong-plugin" else plugin.parent)}],
     plugin_errors=[{"plugin": "ks@inline", "message": "why it did not load"}] if mode == "wrong-plugin" else [])
if mode == "api-error" or (mode == "api-error-once" and n == 1):
    emit(type="result", subtype="success", is_error=True, api_error_status=529, terminal_reason="api_error", num_turns=1)
    sys.exit(1)
LIMIT = "You've hit your session limit · resets 3:45pm"
if mode == "limit" or (mode == "limit-once" and n == 1):  # as documented for `claude -p`: no status, subtype still "success"
    emit(type="result", subtype="success", is_error=True, num_turns=1, result=LIMIT)
    sys.exit(1)
if mode == "signed-out":
    emit(type="result", subtype="success", is_error=True, num_turns=1, result="Not logged in · Please run /login")
    sys.exit(1)
if mode in ("limit-event", "limit-on-credits"):
    emit(type="rate_limit_event", rate_limit_info={"status": "rejected", "rateLimitType": "five_hour", "resetsAt": 1800000000,
                                                   "isUsingOverage": mode == "limit-on-credits"})
if mode == "limit-in-subagent":
    emit(type="assistant", message={"content": [{"type": "tool_use", "id": "a1", "name": "Agent", "input": {"description": "Review"}}]})
    emit(type="user", message={"content": [{"type": "tool_result", "tool_use_id": "a1", "is_error": True, "content": [
        {"type": "text", "text": f"Agent terminated early due to an API error: {LIMIT}"}]}]})
if mode == "talks-about-limits":
    emit(type="assistant", message={"content": [{"type": "tool_use", "id": "b1", "name": "Bash", "input": {"command": "cat notes"}}]})
    emit(type="user", message={"content": [{"type": "tool_result", "tool_use_id": "b1", "content": LIMIT}]})
if mode == "crash":
    sys.exit(1)
if mode == "hang":
    child = subprocess.Popen(["sleep", "300"])
    Path(os.environ["FAKE_PLAN"] + ".child").write_text(str(child.pid))
    time.sleep(300)
if mode == "updated-meanwhile":  # someone upgrades the CLI while this run is going
    Path(os.environ["FAKE_PLAN"] + ".version").write_text("0.0.1")

project = Path(os.environ["CLAUDE_CONFIG_DIR"]) / "projects" / re.sub(r"[^A-Za-z0-9]", "-", os.getcwd())
(project / sid / "subagents").mkdir(parents=True)


def rec(path, kind, content, usage=None, mid=None):
    msg = {"role": kind, "content": content} | ({"usage": usage, "id": mid, "model": "m"} if usage else {})
    with path.open("a") as f:
        f.write(json.dumps({"type": kind, "timestamp": now(), "message": msg}) + "\n")


U = {"input_tokens": 10, "output_tokens": 100, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
main, sub = project / f"{sid}.jsonl", project / sid / "subagents/agent-r1.jsonl"
git = lambda *a: subprocess.run(["git", *a], check=True, capture_output=True)


def write(value, msg):
    Path("answer.py").write_text(f"def answer():\n    return {value}\n")
    git("commit", "-qam", msg)


if not mode.startswith("replay"):  # a replay finds the implementation in place
    rec(main, "assistant", [{"type": "tool_use", "id": "e1", "name": "Edit", "input": {"file_path": os.path.abspath("answer.py")}}], U, "m1")
    write(41 if mode in ("review-fixes", "wrong") else 42, "implement")
    rec(main, "user", [{"type": "tool_result", "tool_use_id": "e1", "content": "ok"}])
if mode not in ("no-review", "fix-agent", "only-a-branch"):
    time.sleep(1.1)  # commit dates have one-second resolution
    d = {"description": "Review round 1: correctness", "prompt": "look"}
    rec(main, "assistant", [{"type": "tool_use", "id": "r1", "name": "Agent", "input": d}], U, "m2")
    (project / sid / "subagents/agent-r1.meta.json").write_text(json.dumps({"toolUseId": "r1", **d}))
    rec(sub, "user", "look")
    rec(sub, "assistant", [{"type": "text", "text": "done"}], U, "s1")
    rec(main, "user", [{"type": "tool_result", "tool_use_id": "r1", "content": "must-fix"}])
if mode == "review-fixes":
    time.sleep(1.1)
    rec(main, "assistant", [{"type": "tool_use", "id": "e2", "name": "Edit", "input": {"file_path": os.path.abspath("answer.py")}}], U, "m3")
    Path("answer.py").write_text("def answer():\n    return 42\n")
    git("commit", "-qa", "--amend", "-m", "implement, reviewed")  # orphans the pre-review commit
    rec(main, "user", [{"type": "tool_result", "tool_use_id": "e2", "content": "ok"}])
if mode == "replay-fixes":
    rec(main, "assistant", [{"type": "tool_use", "id": "e3", "name": "Edit", "input": {"file_path": os.path.abspath("answer.py")}}], U, "m4")
    write(42, "fix what review found")
    rec(main, "user", [{"type": "tool_result", "tool_use_id": "e3", "content": "ok"}])
if mode == "only-a-branch":  # at an old commit, so there is nothing new to save
    git("checkout", "-q", "main")
    git("reset", "-q", "--hard", "origin/main")
    git("branch", "old", "main~1")
if mode == "fix-agent":  # no reviewer, only an agent that applies what the main thread found
    emit(type="assistant", message={"content": [{"type": "tool_use", "id": "f1", "name": "Agent", "input": {
        "description": "Apply review fixes", "prompt": "Apply these review fixes."}}]})
    emit(type="user", message={"content": [{"type": "tool_result", "tool_use_id": "f1", "content": "done"}]})
if mode == "hang-after-work":
    subprocess.run(["sleep", "300"])
if mode == "odd-records":  # as a killed subagent can leave them
    print("123", flush=True)
    (project / sid / "subagents/agent-r2.meta.json").write_text('{"toolU')
    (project / sid / "subagents/agent-r2.jsonl").write_text("")
cost = {"no-review": 1.0}.get(mode, 2.0)
usage = {"inputTokens": 40, "outputTokens": 200 if mode == "no-review" else 300, "costUSD": cost}
emit(type="result", subtype="success", is_error=False, num_turns=3, total_cost_usd=cost, modelUsage={"m": usage},
     result=LIMIT if mode == "talks-about-limits" else "done")
