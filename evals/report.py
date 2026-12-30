#!/usr/bin/env python3
"""Write report.md and runs.csv for an experiment directory. Reads stored results only.

    python3 evals/report.py evals/results/<timestamp>             # rebuild the report
    python3 evals/report.py evals/results/<timestamp> --remeasure # and recompute behaviour from the transcripts

Comparisons are paired within blocks (one case, one repetition). Each gets one of:
  better / worse         the interval excludes "no effect" after correcting for the number of verdicts
  suggestive             it does so only before that correction
  no meaningful difference   the whole interval lies inside the margin set in the experiment
  inconclusive           none of these: the data can't tell
Where every block shows the same difference in success, a sign test replaces the interval.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import statistics
from pathlib import Path

MARGINS = {"success_pp": 10, "cost_pct": 10, "time_pct": 10}
MIN_BLOCKS = 3


# ------------------------------------------------------------------ statistics

def t_quantile(p: float, df: int) -> float:
    """Student t quantile for p > 0.5, by bisection on a Simpson-integrated density (no scipy needed)."""
    c = math.exp(math.lgamma((df + 1) / 2) - math.lgamma(df / 2)) / math.sqrt(df * math.pi)

    def cdf(t):
        # With t = sqrt(df)·tan(a), the density becomes a bounded cosine power.
        a, n = math.atan(t / math.sqrt(df)), 400
        h = a / n
        ys = [math.cos(i * h) ** (df - 1) for i in range(n + 1)]
        area = h / 3 * (ys[0] + ys[-1] + 4 * sum(ys[1:-1:2]) + 2 * sum(ys[2:-1:2]))
        return 0.5 + c * math.sqrt(df) * area

    lo, hi = 0.0, 1.0
    while cdf(hi) < p:
        hi *= 2
    for _ in range(80):
        mid = (lo + hi) / 2
        lo, hi = (mid, hi) if cdf(mid) < p else (lo, mid)
    return (lo + hi) / 2


def interval(diffs: list[float], confidence: float) -> tuple[float, float]:
    half = t_quantile(1 - (1 - confidence) / 2, len(diffs) - 1) * statistics.stdev(diffs) / math.sqrt(len(diffs))
    m = statistics.mean(diffs)
    return m - half, m + half


def failure_upper_bound(n: int) -> float:
    """With n runs and no failure, the failure rate that would still go unseen 5% of the time."""
    return 1 - 0.05 ** (1 / n)


METRICS = {  # name -> (read from a run, compare as a ratio, margin key, True if more is better)
    "success": (lambda r: float(r["outcome"]["class"] == "success"), False, "success_pp", True),
    "cost": (lambda r: r["agent"]["cost_usd"], True, "cost_pct", False),
    "time": (lambda r: r["agent"]["wall_minutes"], True, "time_pct", False),
}


def compare(comparison: dict, runs: list[dict], metric: str, margins: dict, n_verdicts: int) -> dict:
    """Paired treatment − control difference over blocks; ratios are compared as logs."""
    read, ratio, margin_key, more_is_better = METRICS[metric]
    blocks: dict[tuple, dict[str, float]] = {}
    for r in runs:
        v = read(r)
        if v is not None and (v > 0 or not ratio):
            blocks.setdefault((r["case"], r["run"]), {})[r["variant"]] = math.log(v) if ratio else 100 * v
    diffs: dict[str, list[float]] = {}
    needed = [*comparison["treatment"], *comparison["control"]]
    ran = {(r["case"], r["run"], r["variant"]) for r in runs}
    lost = sum(all((*b, v) in ran for v in needed) and not all(v in blocks.get(b, {}) for v in needed) for b in {k[:2] for k in ran})
    def result(verdict, why):
        # Runs that hit the time limit report no cost, and they are likely the dearest ones.
        note = f"{lost} block{'s' * (lost > 1)} left out: a run's {metric} is unknown" if lost else ""
        return out | {"verdict": verdict, "why": "; ".join(filter(None, (why, note)))}

    for (case, _), vals in sorted(blocks.items()):
        if all(v in vals for v in needed):
            t, c = (statistics.mean(vals[v] for v in comparison[side]) for side in ("treatment", "control"))
            diffs.setdefault(case, []).append(t - c)
    pooled = [d for ds in diffs.values() for d in ds]
    show = (lambda x: 100 * (math.exp(x) - 1)) if ratio else (lambda x: x)
    margin = margins[margin_key]
    out = {"metric": metric, "unit": "%" if ratio else "pp", "blocks": len(pooled), "margin": margin,
           "by_case": {c: show(statistics.mean(ds)) for c, ds in diffs.items()}}
    if len(pooled) < MIN_BLOCKS:
        return result("inconclusive", f"{len(pooled)} complete blocks; at least {MIN_BLOCKS} needed")
    out["effect"] = show(statistics.mean(pooled))
    out["median_effect"] = show(statistics.median(pooled))
    if metric == "success" and not any(pooled):
        # No block differed, so an interval would have zero width and mean nothing.
        treated = [vals[v] > 0 for vals in blocks.values() if all(x in vals for x in needed) for v in comparison["treatment"]]
        n = len(treated)
        return result("inconclusive", "success never differed within a block; "
                      + (f"{n} treatment runs can't exclude failure rates up to {100 * failure_upper_bound(n):.0f}%" if all(treated)
                         else f"{sum(treated)} of {n} treatment runs succeeded, and the control did the same"))
    direction = "better" if (out["effect"] > 0) == more_is_better else "worse"
    if metric == "success" and len(set(pooled)) == 1:
        # Every block differed by the same amount. An interval would again have zero width, however few
        # the blocks, so use the exact sign test: n blocks all fall on one side with p = 2 / 2^n.
        p = 2 / 2 ** len(pooled)
        why = f"the same difference in all {len(pooled)} blocks, p = {p:.2g} by sign test"
        return result(direction if p < 0.05 / n_verdicts else f"suggestive: {direction}" if p < 0.05 else "inconclusive", why)
    lo, hi = (show(x) for x in interval(pooled, 0.95))
    alo, ahi = (show(x) for x in interval(pooled, 1 - 0.05 / n_verdicts))
    out |= {"ci": [lo, hi]}
    if alo > 0 or ahi < 0:
        small = -margin <= lo and hi <= margin
        verdict, why = ("no meaningful difference", f"real but inside the ±{margin} margin") if small else (direction, "")
    elif -margin <= lo and hi <= margin:
        verdict, why = "no meaningful difference", f"95% interval lies inside the ±{margin} margin"
    elif lo > 0 or hi < 0:
        verdict, why = f"suggestive: {direction}", f"doesn't survive correction for {n_verdicts} verdicts"
    else:
        verdict, why = "inconclusive", "the interval includes both no effect and effects beyond the margin"
    return result(verdict, why)


# ------------------------------------------------------------------ data

def load_results(out_dir: Path) -> list[dict]:
    files = [d / "result.json" for d in out_dir.glob("run-*") if (d / "result.json").exists()]
    return sorted((json.loads(f.read_text()) for f in files), key=lambda r: r["dir"])


def counted(results: list[dict]) -> list[dict]:
    """Runs that say something about the agent. At most one per slot: only infrastructure failures are rerun."""
    return [r for r in results if r["outcome"]["class"] in ("success", "agent_failure")]


def behaviour(r: dict, *path, default=None):
    cur = (r.get("agent") or {}).get("behaviour") or {}
    for p in path:
        cur = (cur or {}).get(p)
    return default if cur is None else cur


def spread(xs, digits=1) -> str:
    """median [min–max]"""
    xs = [x for x in xs if isinstance(x, (int, float))]
    if not xs:
        return "–"
    f = lambda x: f"{x:.{digits}f}"
    return f(statistics.median(xs)) + (f" [{f(min(xs))}–{f(max(xs))}]" if min(xs) != max(xs) else "")


def table(head: list[str], rows: list[list]) -> list[str]:
    cell = lambda x: str(x).replace("|", "\\|").replace("\n", " ")
    return ["| " + " | ".join(head) + " |", "|" + "---|" * len(head),
            *("| " + " | ".join(map(cell, r)) + " |" for r in rows), ""]


# ------------------------------------------------------------------ report

def build_report(m: dict, results: list[dict], interrupted: int = 0) -> str:
    ok = counted(results)
    margins = MARGINS | m.get("margins", {})
    labels = [v["label"] for v in m["variants"]]
    by = {v: [r for r in ok if r["variant"] == v] for v in labels}
    done = {(r["case"], r["run"], r["variant"]) for r in ok}
    planned = len(m["plan"])
    n_verdicts = len(m["comparisons"]) * len(METRICS) or 1
    verdicts = [(c, [compare(c, ok, k, margins, n_verdicts) for k in METRICS]) for c in m["comparisons"]]

    one = kind_of_case(m)
    starts = f' with {len(m["cases"])} starting points' if len(m["cases"]) > tickets(m) else ""
    L = [f'# Experiment: {m["name"]}', ""]
    if m.get("question"):
        L += [m["question"], ""]
    L += [f"**Data:** {len(done)} of {planned} planned runs usable, "
          f"{len(results) - len(ok)} not counted, {interrupted} interrupted. "
          f'{tickets(m)} ticket(s){starts}, {m["runs"]} repetition(s) per variant.', ""]

    L += ["## What the evidence supports", ""] + findings(m, verdicts, by, ok)

    L += ["## Comparisons", "",
          f"Treatment against control, paired within {one} and repetition. Cost and time are relative; success is in percentage points. "
          f"Intervals are 95%; `better` and `worse` also survive correction for {n_verdicts} verdicts.", ""]
    rows = []
    for c, vs in verdicts:
        for v in vs:
            u = v["unit"]
            rows.append([c["name"], v["metric"], v["blocks"], f'{v["effect"]:+.0f}{u}' if "effect" in v else "–",
                         f'{v["ci"][0]:+.0f} to {v["ci"][1]:+.0f}{u}' if "ci" in v else "–",
                         ", ".join(f"{k} {x:+.0f}{u}" for k, x in v["by_case"].items()) or "–",
                         v["verdict"] + (f' ({v["why"]})' if v["why"] else "")])
    L += table(["comparison", "metric", "blocks", "effect", "95% interval", f"by {one}", "verdict"], rows)

    L += ["## Quality against cost and time", "", "Median [min–max] over usable runs. Cost per success divides everything spent on usable runs, failed ones included, by the successes.", ""]
    rows = []
    for v in labels:
        rs = by[v]
        wins = sum(r["outcome"]["class"] == "success" for r in rs)
        costs = [r["agent"]["cost_usd"] for r in rs if r["agent"]["cost_usd"] is not None]
        tokens = [r["agent"]["tokens"] for r in rs if r["agent"]["tokens"]]
        per = f"{sum(costs) / wins:.2f}" if wins and len(costs) == len(rs) else ("no success" if rs and not wins else "–")
        rows.append([v, f"{wins}/{len(rs)}", spread([r["grade"]["score"] for r in rs], 2), spread([r["agent"]["cost_usd"] for r in rs], 2), per,
                     spread([r["agent"]["wall_minutes"] for r in rs]), spread([behaviour(r, "requests", "main") for r in rs], 0),
                     spread([t["output"] / 1000 for t in tokens]), spread([sum(t.values()) / 1e6 for t in tokens], 2)])
    L += table(["variant", "success", "score", "cost $", "$ per success", "minutes", "main requests", "output ktok", "total Mtok"], rows)

    dims = sorted({d for r in ok for d in r["grade"].get("dimensions", {})})
    if dims:
        L += ["### By quality dimension", "", "Mean share of the hidden graders (or their criteria) passed. A dimension the tickets have no grader for isn't listed.", ""]
        def dim(rs, d):
            xs = [r["grade"]["dimensions"][d] for r in rs if d in r["grade"].get("dimensions", {})]
            return f"{statistics.mean(xs):.2f} (n={len(xs)})" if xs else "–"
        L += table(["variant", *dims, "lines + / −", "files"],
                   [[v, *(dim(by[v], d) for d in dims),
                     f'{spread([r["grade"].get("lines_added") for r in by[v]], 0)} / {spread([r["grade"].get("lines_removed") for r in by[v]], 0)}',
                     spread([r["grade"].get("files_changed") for r in by[v]], 0)] for v in labels])

    L += review_value(by, labels)

    L += ["## Behaviour", "", "Exploratory: medians [min–max], no verdicts. These show whether an instruction changed what the agent did, and where to read transcripts.", ""]
    rate = lambda rs, f: f"{sum(bool(f(r)) for r in rs)}/{len(rs)}"
    B = [("implementation delegated", lambda rs: rate(rs, lambda r: behaviour(r, "implementation_delegated"))),
         ("subagents", lambda rs: spread([r["agent"]["agent_dispatches"] for r in rs], 0)),
         ("reviewers", lambda rs: spread([behaviour(r, "reviewers") for r in rs], 0)),
         ("review waves", lambda rs: spread([behaviour(r, "review_waves") for r in rs], 0)),
         ("edits after first review", lambda rs: spread([behaviour(r, "edits_after_first_review") for r in rs], 0)),
         ("test/build commands", lambda rs: spread([behaviour(r, "verification", "runs") for r in rs], 0)),
         ("tests seen passing after last edit", lambda rs: rate(rs, lambda r: behaviour(r, "verification", "test_after_last_edit") == "pass")),
         ("tool errors", lambda rs: spread([behaviour(r, "tool_errors") for r in rs], 0)),
         ("repeated calls, nothing edited between", lambda rs: spread([behaviour(r, "repeated_calls") for r in rs], 0)),
         ("… of which after a failure", lambda rs: spread([behaviour(r, "repeated_after_failure") for r in rs], 0)),
         ("commands discarding work", lambda rs: spread([behaviour(r, "discarded_work_commands") for r in rs], 0)),
         ("files re-read by another agent", lambda rs: spread([behaviour(r, "reads_by_another_agent_too") for r in rs], 0)),
         ("peak main context ktok", lambda rs: spread([(behaviour(r, "peak_context_tokens", "main") or 0) / 1000 for r in rs], 0)),
         ("permission denials", lambda rs: spread([r["agent"]["permission_denials"] for r in rs], 0))]
    L += table(["", *labels], [[n, *(f(by[v]) for v in labels)] for n, f in B])
    cats = sorted({k for r in ok for k in behaviour(r, "tool_calls_by_category", default={})})
    L += ["Tool calls:", ""]
    L += table(["category", *labels], [[k, *(spread([behaviour(r, "tool_calls_by_category", k, default=0) for r in by[v]], 0) for v in labels)] for k in cats])

    L += ["### Where time and money go", "",
          "Stages: orient until the first source edit or implementation dispatch, implement until the first reviewer starts, review until the last one returns, then land. "
          + ("But a replay has no implement stage: review is everything from the first reviewer or edit to the last. What the main agent reads "
             "before its first fix counts as orient, so compare variants on total cost and time, not on the review stage. "
             if any(c.get("start") for c in m["cases"].values()) else "") +
          "The dollar split shares out each model's reported cost by token weight, so it is an estimate.", ""]
    for title, key, names, digits in (("Minutes by stage", "stage_minutes", ("orient", "implement", "review", "land"), 1),
                                      ("Dollars by stage", "cost_by_stage", ("orient", "implement", "review", "land"), 2),
                                      ("Dollars by agent role", "cost_by_role", None, 2)):
        ks = names or sorted({k for r in ok for k in behaviour(r, key, default={})})
        # Only runs that have the split: a missing one is unknown, not zero.
        L += table([title, *labels], [[k, *(spread([behaviour(r, key, k, default=0) for r in by[v] if behaviour(r, key)], digits) for v in labels)] for k in ks])

    L += ["## Runs", ""]
    L += table(["dir", "ticket", "rep", "variant", "attempt", "outcome", "score", "$", "min", "reviewers", "commit"],
               [[r["dir"], r["case"], r["run"], r["variant"], r["attempt"], f'{r["outcome"]["class"]}: {r["outcome"]["reason"][:160]}',
                 (r.get("grade") or {}).get("score", "–"), (r.get("agent") or {}).get("cost_usd", "–"), (r.get("agent") or {}).get("wall_minutes", "–"),
                 behaviour(r, "reviewers", default="–"), ((r.get("grade") or {}).get("result_commit") or "–")[:10]] for r in results])

    L += ["## Configuration", "",
          f'- model `{m["model"] or "CLI default"}`, effort `{m["effort"] or "CLI default"}`, {m["claude_version"]}, harness `{m["harness_commit"]}`',
          f'- models that served runs: {", ".join(sorted({x for r in ok for x in r["agent"].get("models", [])})) or "–"}',
          f'- other plugins loaded: {", ".join(sorted({x for r in ok for x in r["agent"].get("other_plugins", [])})) or "–"}',
          f'- seed {m["seed"]}, budget ${m["max_budget_usd"]:g} per run unless the ticket sets one, margins {margins}', ""]
    L += table(["ticket", "base commit", "case hash"], [[n, c["base_commit"][:12], c["content_hash"]] for n, c in m["cases"].items()])
    replays = {n: c["start"] for n, c in m["cases"].items() if c.get("start")}
    if replays:
        L += ["Review replays start from code an earlier run had when its review began:", "",
              *table(["ticket", "starting commit", "from", "required graders before review"],
                     [[n, s["commit"][:12], s["from"], "pass" if s["grade"]["passed_required"] else "fail: " + ", ".join(
                         g for g, d in s["grade"]["details"].items() if d["required"] and d["status"] != "pass")] for n, s in replays.items()])]
    L += table(["variant", "content hash", "from", "what it is"],
               [[v["label"], v["content_hash"], (v.get("definition") or {}).get("ref", v.get("commit") or v["source"])[:12] if v["kind"] != "directory" else v["source"],
                 " ".join(filter(None, [(v.get("definition") or {}).get("description"),
                                         "Replaces " + ", ".join(v["sections_replaced"]) if v.get("sections_replaced") else ""])) or v["kind"]] for v in m["variants"]])
    L += ["The exact skill text each variant ran is in `skill-*/`, in the order listed.", ""]
    return "\n".join(L)


def tickets(m: dict) -> int:
    """Several replays can start from the same ticket, and tell as little about other tickets as repetitions do."""
    return len({c.get("dir", n) for n, c in m["cases"].items()})


def kind_of_case(m: dict) -> str:
    return "starting point" if len(m["cases"]) > tickets(m) else "ticket"


def findings(m, verdicts, by, ok) -> list[str]:
    L = []
    for c, vs in verdicts:
        s, cost, time = vs
        L.append(f'- **{c["name"]}** ({", ".join(c["treatment"])} against {", ".join(c["control"])}): '
                 + "; ".join(f'{v["metric"]} {v["verdict"]}' + (f' ({v["effect"]:+.0f}{v["unit"]})' if "effect" in v else "") for v in vs) + ".")
        if c.get("uptake"):
            means = [statistics.mean(xs) if (xs := [float(behaviour(r, c["uptake"], default=0)) for v in c[side] for r in by[v]]) else None
                     for side in ("treatment", "control")]
            if None not in means:
                L.append(f'  - Uptake, mean `{c["uptake"]}`: {means[0]:.2f} against {means[1]:.2f}.'
                         + (" **The agent behaved the same either way, so this instruction can't be credited with any difference above.**" if means[0] == means[1] else ""))
        for v in vs:
            signs = {x > 0 for x in v["by_case"].values() if x}
            if len(signs) > 1:
                L.append(f'  - {v["metric"]} moved in opposite directions on different {kind_of_case(m)}s; see the table.')
        if s["verdict"] == "inconclusive" and any(v["verdict"].endswith("better") for v in (cost, time)):
            L.append("  - It looks cheaper or faster, but there is no evidence that quality held.")
    L += ["", "**Limits on these conclusions**", ""]
    if ok and all(r["grade"].get("passed_required") for r in ok):
        L.append("- Every usable run passed every required grader. These tickets can't show a quality gain of one variant over another, and only a large loss would show. "
                 "Add harder tickets before concluding anything about quality."
                 + (" Review itself did turn failing code into passing code: see *What review changed*." if any(map(rescued, ok)) else ""))
    if any(c.get("start") for c in m["cases"].values()):
        L.append("- Review replays: every run of such a ticket starts from the same finished code. They show what review does to that code, not what a variant "
                 "achieves on a whole ticket, and their cost and time leave out the implementation.")
    if tickets(m) < 5:
        L.append(f'- {tickets(m)} ticket(s): the intervals cover run-to-run variation on these tickets, not how the effect varies across tickets.')
    lost = {v: n for v in by if (n := sum(p["variant"] == v for p in m["plan"]) - len(by[v]))}
    if lost:
        L.append("- Planned runs without a usable result: " + ", ".join(f"{k} {n}" for k, n in lost.items())
                 + ". Their blocks are left out of any comparison that needs them; uneven losses can bias it.")
    no_cost = {v: n for v, rs in by.items() if (n := sum(r["agent"]["cost_usd"] is None for r in rs))}
    if no_cost:
        L.append("- Runs with no known cost: " + ", ".join(f"{k} {n}" for k, n in no_cost.items())
                 + ". The CLI was stopped, usually at the time limit, before it reported one. Such runs tend to be expensive, so costs for these variants read too low.")
    if unmeasured := [r["dir"] for r in ok if behaviour(r, "error")]:
        L.append("- Behaviour could not be measured for " + ", ".join(unmeasured) + "; the reason is in result.json.")
    if not m["model"]:
        L.append("- No model was pinned (`--model`), so a change of the CLI default would mix models.")
    if len({tuple(r["agent"].get("models", [])) for r in ok}) > 1:
        L.append("- Not every run was served by the same set of models; see Runs and each result.json.")
    if any((behaviour(r, "session_token_coverage") or 0) < 0.9 for r in ok):
        L.append("- Some runs lack complete session files, so their split of cost by stage and role is missing or partial.")
    return L + [""]


def _before(r: dict) -> bool | None:
    """Whether the code passed before review; None if that isn't known, for example because a grader couldn't run."""
    g = r.get("pre_review_grade") or {}
    if g.get("passed_required"):
        return True
    return False if any(d["required"] and d["status"] == "fail" for d in g.get("details", {}).values()) else None


def rescued(r: dict) -> bool:
    return _before(r) is False and r["grade"]["passed_required"]


def review_value(by, labels) -> list[str]:
    """What happened to the hidden graders between the first reviewer starting and the end of the same run."""
    rows = []
    for v in labels:
        pairs = [(r["pre_review_grade"], r["grade"]) for r in by[v] if _before(r) is not None]
        if pairs:
            fixed = sum(map(rescued, by[v]))
            broke = sum(a["passed_required"] and not b["passed_required"] for a, b in pairs)
            same = sum(bool(a.get("same_tree_as_final")) for a, _ in pairs)
            rows.append([v, len(pairs), fixed, broke, len(pairs) - fixed - broke, same])
    if not rows:
        return []
    return ["### What review changed", "",
            "Each run is graded twice: the commit that existed when the first reviewer started (in a replay, the code it was given), and the final one. "
            "It misses work that was uncommitted when review began, and counts anything done after that point as review's.", "",
            *table(["variant", "runs with both", "failing → passing", "passing → failing", "no change in result", "code identical"], rows)]


CSV = {"dir": lambda r: r["dir"], "case": lambda r: r["case"], "rep": lambda r: r["run"], "variant": lambda r: r["variant"],
       "attempt": lambda r: r["attempt"], "class": lambda r: r["outcome"]["class"], "reason": lambda r: r["outcome"]["reason"],
       "score": lambda r: r["grade"]["score"], "cost_usd": lambda r: r["agent"]["cost_usd"], "minutes": lambda r: r["agent"]["wall_minutes"],
       "main_requests": lambda r: behaviour(r, "requests", "main"), "output_tokens": lambda r: r["agent"]["tokens"]["output"],
       "total_tokens": lambda r: sum(r["agent"]["tokens"].values()), "subagents": lambda r: r["agent"]["agent_dispatches"],
       **{k: (lambda r, k=k: behaviour(r, k)) for k in ("implementation_delegated", "reviewers", "review_waves", "edits_after_first_review",
                                                       "tool_errors", "repeated_calls", "reads_by_another_agent_too")},
       "tests_after_last_edit": lambda r: behaviour(r, "verification", "test_after_last_edit")}


def write_report(out_dir: Path) -> Path:
    m = json.loads((out_dir / "manifest.json").read_text())
    results = load_results(out_dir)
    (out_dir / "report.md").write_text(build_report(m, results, len(list(out_dir.glob("run-*-interrupted")))))
    with (out_dir / "runs.csv").open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(CSV)
        for r in results:
            row = []
            for read in CSV.values():
                try:
                    row.append(read(r))
                except (KeyError, TypeError, AttributeError):  # a run that failed before this was measured
                    row.append("")
            w.writerow(row)
    return out_dir / "report.md"


def remeasure(out_dir: Path):
    import measure
    replays = {n for n, c in json.loads((out_dir / "manifest.json").read_text())["cases"].items() if c.get("start")}
    for r in load_results(out_dir):
        d = out_dir / r["dir"]
        if r.get("agent") and (d / "transcript.jsonl").exists():
            result = [e for e in measure._events(d / "transcript.jsonl") if e.get("type") == "result"]
            r["agent"]["behaviour"] = measure.safe_measure(d, result[-1] if result else None, r["case"] in replays)
            (d / "result.json").write_text(json.dumps(r, indent=2))


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("dir", type=Path)
    ap.add_argument("--remeasure", action="store_true")
    args = ap.parse_args()
    if args.remeasure:
        remeasure(args.dir)
    print(write_report(args.dir))


if __name__ == "__main__":
    main()
