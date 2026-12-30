# Design of the skill experiments

## What was there, and what it could not show

`run_eval.py` built a base-only fixture, ran `claude -p` in the sandbox, graded the newest commit with hidden tests, and averaged. That is kept. These problems limited what the first benchmark could show:

| Problem | Effect | Now |
|---|---|---|
| Every run scored 1.0 | no room to show a gain, and only a large loss would show | the report says so instead of calling the variants equal; graders can give partial credit |
| The rewrite changed many instructions in three skills | the result belongs to the bundle, not to an instruction | one-factor variants of the rewritten skill |
| API errors and grader crashes scored 0 | infrastructure looked like agent failure | four outcome classes |
| Fixed A→B order | time effects could favour one side | randomized blocks, stored seed |
| The variant label was in the agent's working path | the agent could see which variant it was | neutral paths |
| The sandbox limited writes, not reads | graders and the real fix were readable | deny rules for Bash and file tools |
| Reference repos were cloned with later commits | the fix could be in them | only the fixed commit and its ancestors |
| Nothing checked that the skill had loaded | a run without the skill counted as a result | checked in every run |
| The host's commit signing applied in the fixture | commits could fail in the sandbox | signing is off in the fixture |
| Averages of three runs, no interval | noise reads as an effect | paired differences, intervals, explicit verdicts |

Still shared by every run, and so not confounders between variants, but they limit how far results carry: the user's other plugins (superpowers gives its own advice about reviews and delegation), user-level `CLAUDE.md`, the model and the CLI version. The report records plugins, model and version.

## Which instructions can vary on their own

| Factor | Sections | Status |
|---|---|---|
| Who implements | Orchestration model, 5a | implemented |
| Review depth | 5b | implemented: prescribed, adaptive, self |
| Spec and plan gate | Phase 3, Phase 4 | possible the same way |
| Verify-leg cache | Phase 2 | possible, but shows only across several tickets in one repo |
| Axis table, fail-check, moved-code step | pr-review-loop | possible; matters only where review runs |

"Done means", intake, recon and Phase 6 are never varied: they hold the acceptance criteria, safety boundaries and final verification.

## Why a 2×2

Delegation {prescribed, adaptive} × review {prescribed, adaptive} is the four rewritten variants that were asked for. Each factor's effect is estimated from all four, so no run is spent on one question only. `baseline` is an extra reference arm: its comparison answers "was the rewrite good overall?" and nothing finer.

The adaptive variants test the *instruction*, not the behaviour. If the agent delegates anyway, the effect of delegating stays unknown, which is why uptake is reported. `self-review` exists because "are independent reviewers worth it?" needs runs without them.

Both adaptive sections keep the round cap, require must-fix findings to be fixed, and ask the agent to note its choice. Under `self-review`, two unvaried sentences (the opening line and the sub-skill list) still mention reviewers.

## Analysis

A block is one ticket and repetition. The effect is the mean within-block difference, treatment minus control: log ratios for cost and time, percentage points for success. Intervals are paired t intervals. `better` and `worse` must also hold after a Bonferroni correction over all verdicts in the experiment.

For success rates with few runs the t interval is an approximation. When no block differs there is no interval at all: if every run succeeded, the report gives the failure rate that could still have gone unseen, otherwise how many succeeded. When every block differs by the same amount the interval would have zero width, so an exact sign test decides instead; it needs at least six blocks to say anything.

**Grading before and after review** compares a run with itself, so it needs far fewer runs than comparing variants to show whether review rescues or breaks results.

**Replaying a review** (`--review-from`) goes one step further: every variant reviews the same code, so differences in the implementation can't hide or imitate an effect of the review. In exchange, what the main agent learned while the code was written is gone, which matters for `self-review`, and the result is about the chosen starting points. They come from real runs, and are usually picked because they contain a known defect.

## Left out on purpose

- **Model-judged quality.** No model grades anything. Maintainability is only the size of the change and whether it stayed in scope.
- **Counting findings or failed approaches from prose.** The proxies are named as proxies.
- **Third-party packages.** The statistics are a few lines each and are tested against published values.
