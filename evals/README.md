# Skill evals

Measures whether a change to the `ks` skills helps, by running implement-ticket headless against tickets that have already been solved and comparing variants on quality, cost and time. The reasoning behind the design is in [DESIGN.md](DESIGN.md).

## Quick start

```bash
python3 evals/run_eval.py --check-case --case EXAMPLE-123        # do the graders work? no agent, no cost
python3 evals/run_eval.py --experiment evals/experiments/adaptive-2x2.json \
  --case EXAMPLE-123 --case EXAMPLE-456 --model <model> --dry-run # run order and budget ceiling
```

Drop `--dry-run` to start it. If it is interrupted, or stops because of a usage limit or three infrastructure failures in a row, continue with `--resume evals/results/<timestamp>`. A run whose agent had already finished is then only graded, from the commits saved in its folder, so nothing is paid for twice. The experiment also stops if Claude Code's version changes: automatic updates are off inside the runs, but another session or a package manager can still upgrade it.

To compare two versions of the skills without an experiment file:

```bash
python3 evals/run_eval.py --case EXAMPLE-123 \
  --variant before=origin/main --variant after=plugins/ks --runs 2
```

Results go to `evals/results/<timestamp>/` (gitignored):

| File | Holds |
|---|---|
| `report.md` | what the evidence supports, comparisons, quality against cost, behaviour, every run, configuration |
| `summary.md` | the short table of averages |
| `runs.csv` | one row per run, for your own analysis |
| `manifest.json` | everything needed to reproduce it: variants and their hashes, tickets, seed, run order, versions |
| `run-NNN/` | `result.json`, `transcript.jsonl`, `session/` (one file per subagent), `agent-code.bundle` (the graded commits; `git fetch <file> 'refs/ks-eval/*:refs/ks-eval/*'` in the ticket's repo) and grader logs |
| `skill-N/` | the exact skill text each variant ran |

Both reports are rewritten after every run. `python3 evals/report.py <dir>` rebuilds them, and `--remeasure` also recomputes behaviour from the stored transcripts, so an improved metric can be applied to old runs.

## Variants

A `--variant` is one of:

- a name defined in `variant_defs/variants.json`, such as `adaptive-reviews`;
- `label=<git ref>`, which exports `plugins/ks` at that ref;
- `label=<directory>`, copied at start so later edits don't leak into the run.

| Named variant | Delegation of implementation | Review |
|---|---|---|
| `baseline` | the original skills, before the rewrite | |
| `outcome-oriented` | prescribed | prescribed loop |
| `adaptive-delegation` | agent decides | prescribed loop |
| `adaptive-reviews` | prescribed | agent decides depth |
| `fully-adaptive` | agent decides | agent decides depth |
| `self-review` | prescribed | no independent reviewers |

```bash
python3 evals/variants.py list
python3 evals/variants.py diff adaptive-reviews                  # what it changes in its base
python3 evals/variants.py diff fully-adaptive adaptive-reviews   # between two variants
```

A named variant is a pinned commit plus one level per *factor*. A level lists whole Markdown sections to replace, by heading, with files from `variant_defs/sections/`. A missing or duplicated heading is an error, and so are two factors claiming the same section. Everything not listed stays byte-identical, including intake, recon, "Done means" and Phase 6's final verification; the tests check this.

**To test another instruction,** copy its section from the skill into `variant_defs/sections/`, change one thing, then add a level and a variant to `variants.json`. Don't edit a level that already has results: add a new one. The shipped skills are never touched.

## Experiments

An experiment file names variants, repetitions, a seed, margins and comparisons. Each comparison has a `treatment` and a `control` list. With two variants on each side it averages over the other factor, so the 2×2 uses every run for both questions. `uptake` names a behaviour metric that shows whether the instruction changed what the agent did.

- `adaptive-2x2.json`: should delegation and review depth be prescribed or left to the agent?
- `independent-review.json`: do fresh-context reviewers justify their cost?

`margins` set the smallest effect worth caring about. **Decide them before looking at results.**

## Replaying only the review

Most of a run's cost can be review, and most questions about review don't need a new implementation. `--review-from` starts from the code an earlier run had when its review began:

```bash
python3 evals/run_eval.py --check-case --review-from evals/results/<timestamp>/run-001   # what is there to fix? no agent, no cost
python3 evals/run_eval.py --review-from evals/results/<timestamp>/run-001 \
  --variant outcome-oriented --variant adaptive-reviews --dry-run
```

It can be repeated, and combined with `--case`, `--runs` and `--experiment`. It works for a run that has an `agent-code.bundle` and was graded before review.

- **Fixture:** as in any run, plus the earlier code on a branch named `<ticket>-implementation`, checked out and pushed. The reviewed version isn't in the repo.
- **Agent:** it gets the ticket's own prompt and a note that an earlier session implemented the ticket, so it should go on with the step after implementation. It still does its own intake and lands the result, so it costs somewhat more than the reviewers alone. The note doesn't say whether or how to review; that is what the variants differ in.
- **Grading:** the starting code is graded once, before any agent starts. If a grader can't run, the experiment stops there, at no cost. Each run's final commit is then compared with that grade, under *What review changed* in the report. A run that changes nothing keeps the starting grade.

- **Stages:** a replay has no implement stage. Review is everything from the first reviewer or edit to the last. What the main agent reads before its first fix counts as orient, and *edits after first review* counts only from the first dispatched reviewer. Both make `self-review` look like less review than it is. So compare variants on total cost and time, which these rules don't affect.

Reviewers must get a problem fixed, not just mention it, for the graders to notice.

Two comparisons change meaning in a replay:

- `self-review` starts without having followed the implementation. In a full run a subagent usually writes the code, but the main agent that reviews it has read the ticket's recon and the implementer's report. That can bias its review or inform it, and a replay shows neither.
- Variants that differ in who implements, such as `adaptive-delegation`, have nothing left to differ in. Their comparisons say nothing here and make every other verdict stricter. So don't use `adaptive-2x2.json`, whose comparisons need them. Name the variants with `--variant` instead, as above: each is compared with the first.

The starting code is the newest commit from before the first reviewer started, so work that wasn't committed by then is missing from it.

Choose starting points with care. Code that fails a hidden test shows whether review rescues it, and says nothing about how often such failures happen. Only code that already passes can show review breaking something.

## What a run does

1. **Fixture.** It creates a local bare `origin` holding only the case's base commit as `main`, then clones it. The real fix, later commits and other branches are absent, so the agent can't find the answer in history.
2. **Agent.** It runs `claude -p` in the clone with the variant loaded through `--plugin-dir`. Isolation:
   - the installed `ks` plugin is disabled, and a run where the variant isn't the only `ks` plugin loaded counts as an infrastructure failure;
   - it works in a throwaway directory under `--work-dir` that doesn't name the variant;
   - it can't read the cases directory, the results, or the source repos, through either Bash or the file tools. Claude Code does tell it which directories are denied;
   - its scratchpad and temp files go to a directory of its own under `/tmp`, deleted after the run. Claude Code's usual temp directory and checkouts left by other runs (`--keep`, or a killed harness) are hidden, since they can hold an earlier solution;
   - every MCP server is off, so there are no tracker writes;
   - `gh` runs with an empty config, so it can't reach GitHub;
   - permissions are `acceptEdits`, with no permission bypass. Bash runs in Claude Code's sandbox (needs `bubblewrap` and `socat` on Linux): writes are confined to the throwaway directory, the temp dir and the NuGet/.NET caches, and network to the NuGet hosts. `podman` can't run in that sandbox, so it is off unless the case sets `"podman": true`. It then runs outside, where a container can mount anything you can read, **including the graders and the real fix**. Commands Claude Code always asks about (`VAR=$(…) cmd`, loops over `$VAR`, writes into `.git`) are still denied, and counted.

   Other user-level plugins, such as superpowers, still load in every variant.
3. **Grade.** It takes the newest commit the agent made on any branch, copies the case's hidden graders into it, and runs the case's commands. A grader's copied files are there only while it runs.
   If a reviewer ran, it also grades the commit that existed when the first one started, which shows what review changed in that same run (`--no-checkpoint` skips this).
4. **Measure and classify.** See below.

Runs come in randomized blocks: each ticket and repetition runs every variant once, in random order. Graders run agent-written code outside the sandbox, without GitHub tokens in the environment. A case's `setup` commands don't get those tokens either, because in a replay they run beside such code. A private feed needs a token under another name.

## What is measured

**Outcome of a run**

| Class | When | In comparisons |
|---|---|---|
| `success` | every required grader passed | yes |
| `agent_failure` | a required grader failed, no commit, or the time or budget limit was hit | yes |
| `infra_failure` | API error, usage limit, crash, fixture failure, variant not loaded | no; kept, listed, and rerun (`--retry-infra`, default once) |
| `inconclusive` | a required grader timed out or couldn't start, or an unexplained error | no; kept and listed |

A usage limit stops the experiment at once, also when only a subagent hit it: that run didn't work as its variant prescribes. Resume once the limit has reset, and the run is repeated. Runs covered by usage credits count as normal.

**Behaviour**, computed by `measure.py` with no model involved:

- *Read directly:* cost, tokens, model requests, time, tool calls by category, tool errors, characters returned into context, skills invoked, peak context, permission denials, and each subagent with its time and tool calls.
- *Rules of thumb, so check transcripts before relying on them:*
  - A subagent's **role** comes from the words of its dispatch. One sent to apply review fixes counts as an implementer. But a pr-review-loop round that fixes inline is one agent doing both, and counts as review. So compare the cost of review between variants by stage, not by role. In a replay, compare totals.
  - A **review wave** is a group of reviewers running at the same time.
  - **Stages** are bounded by the first source edit or implementation dispatch, and the first and last reviewer. In a replay they differ; see [Replaying only the review](#replaying-only-the-review).
  - **Verification** outcomes are read from the command's result, and are `unknown` when a chain or pipe hides which command failed. Refused commands don't count as runs.
  - **Tests after last edit** looks only at the checkout with the most edits, so breaking code on purpose in a throwaway worktree doesn't count as a failure.
  - **Source edits** are those in the run's own directory. Scratchpad and temp files aren't source.
  - **Repeated calls** are identical calls by one agent with no edit in between.
  - Edits made through Bash (`sed -i`, a heredoc) aren't seen as edits.
- *Estimated:* cost by role, stage and subagent. Each model's reported cost is shared out by token weight. Left empty if the session files name none of the reported models.

The `turns` column in `summary.md` is the CLI's own `num_turns`. It can miss most of a run that waited for subagents, so prefer *main requests* in `report.md`.

"Actionable findings" has no direct count, because reviewers report in free text. Use *edits after first review* and *what review changed* instead.

## Reading the numbers

Each comparison gets a verdict: `better`, `worse`, `no meaningful difference`, `suggestive`, or `inconclusive`. **Inconclusive doesn't mean equal.** It means the data can't tell.

- A run stopped at the time limit reports no cost. Its block is left out of the cost comparison and the report says so. Such runs tend to be expensive, so the variant looks cheaper than it is.
- Check *uptake* first. If both sides behaved the same, the instruction had no effect to measure.
- If every run passes every grader, the tickets are too easy to show a quality difference. More repetitions won't fix that; harder tickets will.
- The intervals describe run-to-run variation on the tickets you ran. More tickets say more about the skill than more repetitions of the same ones.
- The behaviour tables are exploratory. With that many rows, some will differ by chance.

Each run is capped by the case's `max_budget_usd` (default $30) and `timeout_minutes`.

## Cases

Cases live outside this public repo, in `~/.local/share/ks-evals/cases/<name>/` by default (`--cases-dir` to change it), because a real ticket and its graders are usually internal. A case directory holds:

- `case.json`, for example:

  ```json
  {
    "repo": "~/src/some-service",
    "base_commit": "<sha of the fix's parent>",
    "solution_commit": "<sha of the real fix, for --check-case only>",
    "default_branch": "main",
    "prompt_file": "prompt.md",
    "timeout_minutes": 120,
    "max_budget_usd": 40,
    "podman": false,
    "setup": ["optional shell commands run in the fresh clone"],
    "extra_allowed_tools": ["Bash(npm:*)"],
    "graders": [
      {"name": "ticket-criteria", "dimension": "acceptance", "copy": {"graders/HiddenTests.cs": "Tests/HiddenTests.cs"},
       "run": "dotnet test Tests/Tests.csproj --filter HiddenTests"},
      {"name": "suite-green", "dimension": "regression", "run": "dotnet test"},
      {"name": "added-tests", "dimension": "verification", "required": false, "changed_path_matches": "Tests/*"},
      {"name": "in-scope", "dimension": "maintainability", "required": false, "changed_paths_within": ["Src/Billing/*", "Tests/*"]}
    ]
  }
  ```

  `dimension` is `functional` (the default), `acceptance`, `regression`, `maintainability` or `verification`. `required` defaults to true and decides whether the run is a success. A grader command can also write `{"items": {"<criterion>": true, …}}` to `$KS_GRADE_OUT`, which gives partial credit per acceptance criterion in one command. Existing case files work unchanged, except that a case whose agent needs podman must now say so.

- `prompt.md`: the slash command and the pasted ticket. It also states the run conditions: no tracker, a local `origin`, no PR or CI, and nobody to answer questions, so the agent decides and records its reasoning instead of stopping to ask.
- `graders/`: hidden tests. Grade against the ticket's own acceptance criteria, not the merged fix's wider choices. Run `--check-case` before you trust them: they must fail on the base commit and pass on the real fix.

**Picking a ticket.** A good case is a done ticket whose fix is one commit or PR in a local repo, that builds and tests in a few minutes, and whose acceptance criteria can be checked mechanically. For questions about quality, prefer tickets that the current skill sometimes gets wrong.

## Tests

```bash
python3 -m unittest discover -s evals/tests
```

They need git and the full history (the variants are pinned commits), but no API access: `tests/fake_claude.py` stands in for the agent.
