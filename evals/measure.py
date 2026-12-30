"""Turn one run's records into behavioural metrics. Deterministic: no model judges anything here.

Two sources:
  transcript.jsonl  the `claude -p` stream. Has the authoritative totals (cost,
                    tokens per model, turns) and permission denials.
  session/          Claude Code's own session files, copied after the run: main.jsonl
                    and one file per subagent. They have timestamps and final token
                    counts per message. The stream's per-message output tokens are
                    partial, so cost by agent or stage needs these files.

Everything that is a heuristic (roles, stages, verification outcomes) is defined
in this file and described in evals/README.md under "What is measured".
"""
from __future__ import annotations

import json
import posixpath
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

DISPATCH = ("Agent", "Task")
EDIT = ("Edit", "Write", "NotebookEdit", "MultiEdit")
EXPLORE = ("Read", "Glob", "Grep", "LS")
STAGES = ("orient", "implement", "review", "land")
PHASE_ROLES = {"1": "orient", "2": "orient", "3": "orient", "4": "plan", "5a": "implement", "5b": "review", "6": "land"}
ROLES = ("main", "review", "implement", "plan", "land", "orient", "other")

# A command counts only where a shell would run it, so `grep "dotnet test"` doesn't.
_AT = r"(?:^|[;&|(\n])\s*(?:\w+=\S*\s+)*(?:(?:time|env|npx|uv run|poetry run|timeout\s+\S+)\s+)*"
_TEST = (r"(?:dotnet\s+test|(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?test|pytest|python3?\s+-m\s+(?:pytest|unittest)|"
         r"go\s+test|cargo\s+test|jest|vitest|mvn\s+(?:\S+\s+)*(?:test|verify)|(?:\./)?gradlew?\s+(?:\S+\s+)*test|make\s+(?:test|check))\b")
_BUILD = (r"(?:dotnet\s+(?:build|format)|(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?(?:build|lint|typecheck)|tsc|eslint|ruff|mypy|"
          r"go\s+(?:build|vet)|cargo\s+(?:build|check|clippy)|mvn\s+(?:\S+\s+)*compile|(?:\./)?gradlew?\s+(?:\S+\s+)*build|make(?!\s+\w))\b")
_GIT = r"(?:/usr/bin/)?(?:git|gh)\b"
_LOOK = r"(?:ls|cat|head|tail|grep|rg|find|wc|sed\s+-n|diff|jq|pwd)\b"
_DISCARD = r"(?:/usr/bin/)?git\s+(?:-C\s+\S+\s+)?(?:reset\s+--hard|checkout\s+(?:\S+\s+)?--\s|restore\b|revert\b|stash\b(?!\s+(?:list|pop|show)))"
_FAILED = re.compile(r"Failed!|\bFAILED\b|\b[1-9]\d* (?:tests? )?failed|Failed:\s*[1-9]|\berror (?:CS|TS)\d+|npm ERR!")
_PASSED = re.compile(r"Passed!|\b[1-9]\d* passed|Build succeeded|^OK\b|test result: ok|^ok\s+\S+", re.M)

# "Apply review round 1 fixes" names a review, but does the implementer's work.
_APPLIES_FIXES = re.compile(r"\W*(?:(?:[a-z]+-\d+|round \d+)\W+)*(?:apply|address|resolve)\b.*\b(?:fix(?:es)?|findings|comments|feedback)\b", re.I)


@dataclass
class Call:
    id: str
    name: str
    input: dict
    at: float | None
    agent: str
    end: float | None = None
    error: bool = False
    returned: bool = False
    result: str = ""
    cwd: str | None = None  # session files only

    @property
    def command(self) -> str:
        return str(self.input.get("command", ""))

    @property
    def path(self) -> str:
        return str(self.input.get("file_path") or self.input.get("notebook_path") or "")


@dataclass
class Agent:
    key: str
    dispatch: str | None = None  # id of the Agent call that started it; None for the main thread
    description: str = ""
    prompt: str = ""
    role: str = "other"
    parent: str | None = None
    calls: list[Call] = field(default_factory=list)
    usage: dict[str, dict] = field(default_factory=dict)  # message id -> usage + model + at
    start: float | None = None
    end: float | None = None


def _ts(ev) -> float | None:
    s = ev.get("timestamp") or ev.get("written_at")
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp() if s else None
    except ValueError:
        return None


def _lines(path: Path) -> list[str]:
    """Not splitlines(): that also splits on U+2028 and U+0085, which JSON strings may contain as they are."""
    return [ln for ln in path.read_text(errors="replace").split("\n") if ln.strip()]


def _events(path: Path):
    for line in _lines(path):
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(ev, dict):
            yield ev


def _text(content) -> str:
    if isinstance(content, str):
        return content
    return "\n".join(b.get("text", "") for b in content or [] if isinstance(b, dict))


def _feed(agent: Agent, ev: dict, calls: dict[str, Call]):
    msg, at = ev.get("message"), _ts(ev)
    if ev.get("type") not in ("assistant", "user") or not isinstance(msg, dict):
        return
    if at is not None:
        agent.start = at if agent.start is None else min(agent.start, at)
        agent.end = at if agent.end is None else max(agent.end, at)
    if ev["type"] == "assistant" and msg.get("usage"):
        # One API message is written once per content block; the last copy is complete.
        agent.usage[msg.get("id") or str(len(agent.usage))] = {**msg["usage"], "model": msg.get("model"), "at": at}
    content = msg.get("content")
    for b in content if isinstance(content, list) else []:
        if not isinstance(b, dict):
            continue
        if b.get("type") == "tool_use" and b["id"] not in calls:
            calls[b["id"]] = c = Call(b["id"], b.get("name", ""), b.get("input") or {}, at, agent.key, cwd=ev.get("cwd"))
            agent.calls.append(c)
        elif b.get("type") == "tool_result" and b.get("tool_use_id") in calls:
            c = calls[b["tool_use_id"]]
            c.returned, c.error, c.end, c.result = True, bool(b.get("is_error")), at, _text(b.get("content"))


def load_agents(run_dir: Path) -> tuple[dict[str, Agent], str]:
    """Agents keyed by the dispatch that started them ("main" for the top level), and the source used."""
    agents = {"main": Agent("main", role="main")}
    calls: dict[str, Call] = {}
    session = run_dir / "session"
    if (session / "main.jsonl").exists():
        for ev in _events(session / "main.jsonl"):
            if not ev.get("isSidechain"):
                _feed(agents["main"], ev, calls)
        for f in sorted(session.glob("subagents/agent-*.jsonl")):
            meta_file = f.with_name(f.stem + ".meta.json")
            meta = next(_events(meta_file), {}) if meta_file.exists() else {}  # half written if the run was killed
            key = meta.get("toolUseId") or f.stem
            a = agents.setdefault(key, Agent(key, dispatch=key, description=meta.get("description", "")))
            for ev in _events(f):
                _feed(a, ev, calls)
        source = "session"
    else:
        for ev in _events(run_dir / "transcript.jsonl"):
            key = ev.get("parent_tool_use_id") or "main"
            if ev.get("type") in ("assistant", "user"):
                _feed(agents.setdefault(key, Agent(key, dispatch=key)), ev, calls)
        source = "stream"
    for c in list(calls.values()):
        if c.name in DISPATCH:
            a = agents.get(c.id)
            if a is None:
                if not c.returned or c.error:
                    continue  # refused or never started
                a = agents[c.id] = Agent(c.id, dispatch=c.id, start=c.at, end=c.end)
            a.parent = c.agent
            a.description = str(c.input.get("description") or a.description)
            a.prompt = str(c.input.get("prompt") or "")
    for a in agents.values():
        if a.key != "main":
            a.role = role(a)
    return agents, source


def role(a: Agent) -> str:
    """From the dispatch's own words: its description first, then the start of its prompt."""
    for text in (a.description, a.prompt[:400]):
        if _APPLIES_FIXES.match(text):
            return "implement"
        phase = re.search(r"phase (\d[ab]?)", text, re.I)
        if phase and phase[1].lower() in PHASE_ROLES:
            return PHASE_ROLES[phase[1].lower()]
        if re.match(r"\W*(?:recon|intake)\b", text, re.I):  # whatever it is to look at
            return "orient"
        lead = re.match(r"\W*(?:(implement|fix)|(?:write|draft)\b.*\b(?:spec|plan)\b)", text, re.I)
        if lead:
            return "implement" if lead[1] else "plan"
        for role, pat in (("review", r"review|\baxis\b"), ("implement", r"(?<!-)\bimplement(?!-ticket)"),
                          ("plan", r"\b(?:spec|plan)\b"), ("land", r"\bland\b"),
                          ("orient", r"intake|recon\b|explore|investigate")):
            if re.search(pat, text, re.I):
                return role
    return "implement" if any(c.name in EDIT and not c.error for c in a.calls) else "other"


# ------------------------------------------------------------------ pieces

def tool_category(c: Call) -> str:
    if c.name in EXPLORE:
        return "explore"
    if c.name in EDIT:
        return "edit"
    if c.name in DISPATCH:
        return "delegate"
    if c.name == "Skill":
        return "skill"
    if c.name != "Bash":
        return "other"
    for cat, pat in (("verify", f"(?:{_TEST}|{_BUILD})"), ("git", _GIT), ("explore", _LOOK)):
        if re.search(_AT + pat, c.command):
            return cat
    return "shell"


def verification(c: Call) -> dict | None:
    """A build/test command and what it showed.

    In a chain or pipe the exit code may belong to another command, so there only
    recognized test output counts, and anything else is `unknown`.
    """
    if c.name != "Bash":
        return None
    kind = "test" if re.search(_AT + _TEST, c.command) else "build" if re.search(_AT + _BUILD, c.command) else None
    if not kind:
        return None
    rest = re.sub(r"^\s*cd\s+\S+\s*&&|\d?>&\d", "", c.command.strip())
    alone = not re.search(r"[|;&\n]", rest)
    if not c.returned or c.input.get("run_in_background"):
        outcome = "unknown"
    elif _FAILED.search(c.result) or (c.error and alone):
        outcome = "fail"
    elif _PASSED.search(c.result) or alone:
        outcome = "pass"
    else:
        outcome = "unknown"
    return {"kind": kind, "outcome": outcome, "command": c.command[:200], "at": c.at, "end": c.end, "agent": c.agent}


def _tree(path: str, area: str | None) -> str:
    """The checkout a path belongs to, told apart from the others in the run's directory."""
    m = re.match(r".*?/\.claude/worktrees/[^/]+", path)
    if m:
        return m[0]
    return path[len(area) + 1:].split("/")[0] if area and path.startswith(area + "/") else ""


def _test_dir(c: Call) -> str | None:
    """Where a test command ran: its last `cd` before the test, else the session's directory. None if unclear."""
    before = c.command[:re.search(_AT + _TEST, c.command).start()]
    cds = re.findall(_AT + r"""cd\s+("[^"]*"|'[^']*'|[^\s;&|]+)""", before)
    if not cds:
        return c.cwd
    values = {k: v.strip("\"'") for k, v in re.findall(r"""(?:^|[\s;&])(\w+)=("[^"]*"|'[^']*'|[^\s;&]+)""", before)}
    to = re.sub(r"\$\{?(\w+)\}?", lambda m: values.get(m[1], m[0]), cds[-1].strip("\"'"))
    if re.search(r"[$`~]|^-", to) or not (to.startswith("/") or c.cwd):
        return None
    return posixpath.normpath(posixpath.join(c.cwd or "/", to))


def _is_source_edit(c: Call, agents, area: str | None = None) -> bool:
    """`area` is the run's own directory. Whatever is written elsewhere (scratchpad, temp files) isn't source."""
    return (c.name in EDIT and c.returned and not c.error
            and not re.search(r"/\.git/|/ticket-notes[^/]*$", c.path)  # the skill's own notes file
            and (area is None or not c.path.startswith("/") or c.path.startswith(area + "/"))
            and agents[c.agent].role != "plan")


def _weight(u: dict) -> float:
    """Relative price of a message within one model: list-price ratios of the token classes to input."""
    cc = u.get("cache_creation") or {}
    write = u.get("cache_creation_input_tokens", 0) or 0
    hour = cc.get("ephemeral_1h_input_tokens", 0) or 0
    return ((u.get("input_tokens", 0) or 0) + 5 * (u.get("output_tokens", 0) or 0)
            + 0.1 * (u.get("cache_read_input_tokens", 0) or 0) + 1.25 * (write - hour) + 2 * hour)


def _context(u: dict) -> int:
    return sum(u.get(k, 0) or 0 for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))


def _waves(reviewers: list[Agent]) -> int:
    """Groups of reviewers whose running times overlap: the observable form of a review round."""
    n, until = 0, None
    for a in sorted((r for r in reviewers if r.start is not None), key=lambda r: r.start):
        if until is None or a.start > until:
            n += 1
            until = a.end
        else:
            until = max(until, a.end)
    return n


def _repeats(agents: dict[str, Agent]) -> tuple[int, int]:
    """Identical calls by one agent with nothing edited in between; and how many of those repeat a failure."""
    order = sorted((c for a in agents.values() for c in a.calls), key=lambda c: c.at or 0)
    seen: dict[tuple, Call] = {}
    repeats = after_failure = 0
    for c in order:
        if c.name in EDIT:
            seen.clear()
            continue
        if c.name in DISPATCH:
            continue
        key = (c.agent, c.name, json.dumps({k: v for k, v in c.input.items() if k != "description"}, sort_keys=True))
        if key in seen:
            repeats += 1
            after_failure += seen[key].error
        seen[key] = c
    return repeats, after_failure


# ------------------------------------------------------------------ the whole run

def safe_measure(run_dir: Path, result_event: dict | None = None, replay: bool = False) -> dict:
    """measure(), but an unforeseen record loses the measurements, not the run they belong to."""
    try:
        return measure(run_dir, result_event, replay)
    except Exception as e:
        return {"error": f"{type(e).__name__}: {str(e)[:500]}"}


def session_tokens(run_dir: Path) -> dict | None:
    """Token totals from the session files, for a run whose CLI was killed before it reported them."""
    if not (run_dir / "session/main.jsonl").exists():
        return None
    usage = [u for a in load_agents(run_dir)[0].values() for u in a.usage.values()]
    return {ours: sum(u.get(theirs) or 0 for u in usage) for ours, theirs in (
        ("input", "input_tokens"), ("output", "output_tokens"),
        ("cache_read", "cache_read_input_tokens"), ("cache_write", "cache_creation_input_tokens"))} if usage else None


def measure(run_dir: Path, result_event: dict | None = None, replay: bool = False) -> dict:
    """`replay`: the run was given a finished implementation, so there is no implement stage and every edit follows from review."""
    agents, source = load_agents(run_dir)
    calls = [c for a in agents.values() for c in a.calls]
    subs = [a for a in agents.values() if a.key != "main"]
    reviews = [a for a in subs if a.role == "review"]
    parents = {a.parent for a in reviews}
    reviewers = [a for a in reviews if a.key not in parents]  # a round subagent that dispatches reviewers isn't one itself
    # The checkout sits in the run's directory, next to any reference repos and sibling worktrees.
    root = next((ev["cwd"] for ev in _events(run_dir / "transcript.jsonl") if ev.get("cwd")), None) if (run_dir / "transcript.jsonl").exists() else None
    area = posixpath.dirname(root) if root else None
    edits = [c for c in calls if _is_source_edit(c, agents, area) and c.at is not None]

    # Stage boundaries, in run order. Each instant belongs to exactly one stage.
    begin, end = agents["main"].start, agents["main"].end
    impl_marks = [c.at for c in edits] + [a.start for a in subs if a.role == "implement" and a.start is not None]
    t_impl = min(impl_marks, default=None)
    after = [a for a in reviews if a.start is not None and (replay or t_impl is not None and a.start >= t_impl)]
    t_review = min((a.start for a in after), default=None)
    if replay:  # review begins with the first reviewer, or without one (self-review) with the first fix
        t_impl = t_review = min((t for t in (t_impl, t_review) if t is not None), default=None)
    last_edit = max((c.end for c in edits if c.end), default=t_impl)
    t_land = max((a.end for a in after), default=None) if after else last_edit
    if replay and after:  # fixes made after the last reviewer are review too, as they are without a reviewer
        t_land = max(t_land, last_edit)

    def stage(at):
        if at is None or t_impl is None or at < t_impl:
            return "orient"
        if t_review is not None and at >= t_review:
            return "review" if at < t_land else "land"
        return "implement" if t_review is not None or at < t_land else "land"

    marks = {"orient": (begin, t_impl if t_impl is not None else end), "implement": (t_impl, t_review or t_land),
             "review": (t_review, t_land if t_review else None), "land": (t_land, end)}
    stage_minutes = {s: round((b - a) / 60, 2) if a is not None and b is not None else 0.0 for s, (a, b) in marks.items()}

    # Split each model's reported cost over its messages, so the parts add up to the reported total.
    by_role = by_stage = coverage = None
    dispatch_cost: dict[str, float] = defaultdict(float)
    # The result may name the context window ("claude-x[1m]"); the session files never do.
    model_usage: dict[str, Counter] = defaultdict(Counter)
    for name, m in ((result_event or {}).get("modelUsage") or {}).items():
        model_usage[re.sub(r"\[[^\]]*\]$", "", name)].update({k: m.get(k) or 0 for k in ("costUSD", "outputTokens")})
    messages = [(a, u) for a in agents.values() for u in a.usage.values()]
    if source == "session" and model_usage and messages:
        weights = Counter()
        for _, u in messages:
            weights[u.get("model")] += _weight(u)
        roles, stages = Counter(), Counter()
        for a, u in messages:
            total = model_usage[u["model"]]["costUSD"] if u.get("model") in model_usage else 0
            cost = total * _weight(u) / weights[u.get("model")] if weights[u.get("model")] else 0
            roles[a.role] += cost
            stages[stage(u.get("at"))] += cost
            dispatch_cost[a.key] += cost
        if sum(roles.values()) or not sum(m["costUSD"] for m in model_usage.values()):  # else no name matched: unknown, not free
            by_role = {r: round(roles[r], 4) for r in ROLES if r in roles}
            by_stage = {s: round(stages[s], 4) for s in STAGES}
        # Share of the reported output tokens found in the session files. Well below 1
        # means messages are missing and the split is not to be trusted.
        reported = sum(m["outputTokens"] for m in model_usage.values())
        coverage = round(sum(u.get("output_tokens") or 0 for _, u in messages) / reported, 3) if reported else None

    denied = {d.get("tool_use_id") for d in (result_event or {}).get("permission_denials") or []}  # these never ran
    ran = sorted((c for c in calls if c.id not in denied and verification(c)), key=lambda c: c.at or 0)
    checks = [verification(c) for c in ran]
    # Agents also try things out in throwaway worktrees, such as breaking the code to see a test fail.
    # The checkout with the most edits is taken as the delivered one, and only its edits and tests count here.
    delivered = Counter(_tree(c.path, area) for c in edits).most_common(1)[0][0] if edits else None
    last_edit = max((c.end or c.at for c in edits if _tree(c.path, area) == delivered), default=None)
    final = [v for c, v in zip(ran, checks) if v["kind"] == "test" and last_edit is not None and (c.at or 0) >= last_edit
             and ((where := _test_dir(c)) is None or _tree(where, area) == delivered)]
    if last_edit is None:
        verified = None
    elif not final:
        verified = "none"
    else:
        verified = final[-1]["outcome"]
    repeats, after_failure = _repeats(agents)
    readers = {(c.path, c.agent) for c in calls if c.name == "Read" and not c.error}
    chars = Counter()
    for c in calls:
        chars[tool_category(c)] += len(c.result)
    first_result = min((a.end for a in after if a.end is not None), default=None)

    return {
        "source": source,
        "tool_calls_by_category": dict(Counter(map(tool_category, calls)).most_common()),
        # Model requests. The stream's num_turns can cover only part of a run that waited for subagents.
        "requests": {"main": len(agents["main"].usage), "subagents": sum(len(a.usage) for a in subs)},
        "tool_errors": sum(c.error for c in calls),
        "result_chars_by_category": dict(chars.most_common()),
        "skills_invoked": dict(Counter(str(c.input.get("skill", "?")) for c in calls if c.name == "Skill")),
        "dispatches": [{"role": a.role, "description": a.description, "depth": _depth(a, agents),
                        "minutes": round((a.end - a.start) / 60, 2) if a.start is not None and a.end is not None else None,
                        "cost_usd": round(dispatch_cost[a.key], 4) if by_role else None,
                        "tool_calls": len(a.calls)} for a in sorted(subs, key=lambda a: a.start or 0)],
        "implementation_delegated": any(a.role == "implement" and (t_review is None or (a.start or 0) < t_review) for a in subs),
        "reviewers": len(reviewers),
        "review_waves": _waves(reviewers),
        "edits_total": len(edits),
        "edits_after_first_review": sum(c.at >= first_result for c in edits) if first_result is not None else 0,
        "repeated_calls": repeats,
        "repeated_after_failure": after_failure,
        "discarded_work_commands": sum(bool(re.search(_AT + _DISCARD, c.command)) for c in calls if c.name == "Bash"),
        "reads_by_another_agent_too": len(readers) - len({p for p, _ in readers}),
        "verification": {
            "runs": len(checks),
            "outcomes": dict(Counter(f'{v["kind"]}:{v["outcome"]}' for v in checks)),
            "test_after_last_edit": verified,
            "commands": [{k: v[k] for k in ("kind", "outcome", "command")} for v in checks],
        },
        "peak_context_tokens": {"main": max(map(_context, agents["main"].usage.values()), default=None),
                                "any_subagent": max((_context(u) for a in subs for u in a.usage.values()), default=None)},
        "stage_minutes": stage_minutes if begin is not None else None,
        "cost_by_role": by_role,
        "cost_by_stage": by_stage,
        "session_token_coverage": coverage,
        "first_review_at": t_review,
    }


def _depth(a: Agent, agents) -> int:
    d, cur = 0, a
    while cur.parent in agents and d < 10:
        d, cur = d + 1, agents[cur.parent]
    return d
