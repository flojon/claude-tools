# Skill evals

Measures whether a change to the `ks` skills helps, by running implement-ticket headless against a ticket that has already been solved and comparing variants on score and cost.

```bash
python3 evals/run_eval.py --case EXAMPLE-123 \
  --variant before=origin/main --variant after=plugins/ks --runs 2
```

A variant is `label=<git ref>`, which exports `plugins/ks` at that ref, or `label=<directory>`, which is copied at start so later edits don't leak into the run. Runs interleave the variants, so drift over time affects both alike. Results go to `evals/results/<timestamp>/` (gitignored): one directory per run with `transcript.jsonl` and `result.json`, plus `summary.md`.

## What a run does

1. **Fixture.** It creates a local bare `origin` holding only the case's base commit as `main`, then clones it. The real fix, later commits and other branches are absent, so the agent can't find the answer in history.
2. **Agent.** It runs `claude -p` in the clone with the variant loaded through `--plugin-dir`. Isolation:
   - the installed `ks` plugin is disabled;
   - every MCP server is off, so there are no tracker writes;
   - `gh` runs with an empty config, so it can't reach GitHub;
   - permissions are `acceptEdits`, with no permission bypass. Bash runs in Claude Code's sandbox (needs `bubblewrap` and `socat` on Linux): writes are confined to the run directory, the temp dir and the NuGet/.NET caches, and network to the NuGet hosts. `podman` runs outside the sandbox through the allowlist. Commands Claude Code always asks about (`VAR=$(…) cmd`, loops over `$VAR`, writes into `.git`) are still denied, and counted.

   Other user-level plugins, such as superpowers, still load in every variant.
3. **Grade.** It takes the newest commit the agent made on any branch, copies the case's hidden graders into it, and runs the case's commands.
4. **Measure.** It records:
   - cost in USD
   - tokens (input, output, cache read/write) summed across models, which covers subagents
   - wall-clock minutes
   - turns
   - tool calls
   - Agent dispatches, and whether any reviewer subagent reported back (`reviewed`): a run can pass every grader without an independent review
   - permission denials
   - whether the run finished

## Reading the numbers

One run per variant is an anecdote: an agent run varies a lot between attempts. Use `--runs 3` or more before concluding that a change helped. Following the article this harness came from, a change is worth keeping when the score holds and cost drops. The score is the case's graders; check transcripts for anything the graders can't see.

Each run is capped by the case's `max_budget_usd` (default $30) and `timeout_minutes`.

## Cases

Cases live outside this public repo, in `~/.local/share/ks-evals/cases/<name>/` by default (`--cases-dir` to change it), because a real ticket and its graders are usually internal. A case directory holds:

- `case.json`, for example:

  ```json
  {
    "repo": "~/src/some-service",
    "base_commit": "<sha of the fix's parent>",
    "default_branch": "main",
    "prompt_file": "prompt.md",
    "timeout_minutes": 120,
    "max_budget_usd": 40,
    "setup": ["optional shell commands run in the fresh clone"],
    "extra_allowed_tools": ["Bash(npm:*)"],
    "graders": [
      {"name": "ticket-criteria", "copy": {"graders/HiddenTests.cs": "Tests/HiddenTests.cs"},
       "run": "dotnet test Tests/Tests.csproj --filter HiddenTests"},
      {"name": "suite-green", "run": "dotnet test"},
      {"name": "added-tests", "changed_path_matches": "Tests/*"}
    ]
  }
  ```

- `prompt.md`: the slash command and the pasted ticket. It also states the run conditions: no tracker, a local `origin`, no PR or CI, and nobody to answer questions, so the agent decides and records its reasoning instead of stopping to ask.
- `graders/`: hidden tests. Grade against the ticket's own acceptance criteria, not the merged fix's wider choices. Check that a grader fails on the base commit and passes on the real fix before you trust it.

**Picking a ticket.** A good case is a done ticket whose fix is one commit or PR in a local repo, that builds and tests in a few minutes, and whose acceptance criteria can be checked mechanically.
