---
name: implement-ticket
description: Use when asked to implement a ticket, issue, bug report or feature request end to end, when a request names an issue number or issue URL and asks for it to be taken to a pull request, or when asked to keep code-reviewing work automatically until it looks good.
---

# Implement Ticket

Take a ticket from its tracker to a draft PR that meets the ticket, with fresh-context reviewers checking the finished change.

**Done means:** every item on the acceptance checklist is met; every verify leg has been run on the final commit, with its output recorded, or named as not run and why; the last review round left no unresolved must-fix finding; CI is green where the repo has CI; and nothing is waiting on a human decision. Phase 6 turns that into ready-or-draft. Work toward it, not toward a fixed number of steps — but where order matters (claim before working, review before marking ready), keep it.

**Flags:** `--spec` / `--no-spec` force the size gate either way. `--max-rounds N` raises the review cap from 3 to at most 5.

**Sub-skills:** pr-review-loop runs the review rounds (Phase 5b). superpowers:test-driven-development suits behaviour changes in Phase 5a; superpowers:writing-plans suits the long path's plan.

## Orchestration model

**Delegate where a fresh context pays for itself, and do the rest yourself.** A subagent costs a cold start and re-reads what it needs, so it earns its place when its work would otherwise bloat your context or when independence is the point:

- **Dispatch** implementation (5a), each review round (5b), and the long path's spec and plan writing (Phase 4). These read and write a lot of code, and reviewers must not share the author's context.
- **These dispatches are what the human asked for.** Invoking this skill is an explicit request for them, so general guidance to avoid subagents unless asked doesn't apply here. A review you run in your own context is not a review round: you wrote or orchestrated the change, so you can't read it fresh. If you can't dispatch reviewers at all, say so, record that no independent review ran, and leave the PR a draft.
- **Do in your own context** Intake (Phase 1), Recon (Phase 2), the size gate (Phase 3) and Land (Phase 6). They are mostly lookups and short commands whose results you need anyway; handing them off means a subagent reads the ticket and you then read its summary of it. Dispatch one of them anyway if it turns out large — a ticket with a long comment history, or a resume across several prior stages.

Dispatch with the Agent tool, `subagent_type: "general-purpose"`, not a fork: a fork inherits your context, and reviewers in particular must not. Keep dispatch prompts short — the ticket id, the repo, which phase of this skill to run, and the state that already exists (`worktree_path`, `notes_path`, the PR number, a human's answer to an earlier question). The subagent loads this skill and reads the phase itself. Ask it to return the phase's **Returns** fields, not a narrative.

**State that must outlive one subagent lives on disk.** The acceptance checklist and verify legs go in the notes file (Phase 2); round history goes in the rolling PR comment and the notes file. A subagent re-derives what it needs from the notes file, the PR and the diff. Never pass a commit SHA as "the tip": every phase reads the branch's actual tip itself, and one told what the tip should be will act on that instead.

**Only you can talk to the human.** A dispatched subagent that hits a question returns it (`open_questions`, `blocked`, or a flag) instead of deciding it. Before you ask, show the human what they are answering about — they often start the run without having read the ticket: the ticket id, title and `ticket_summary` (re-read from the notes file's seed header if your context has been compacted), then for `blocked` the holder and state, and for `open_questions` each question numbered with its options and what each answer would change.

**Track progress** with the session's task-list tool if one exists: one entry per phase, and one per review round added as each round is dispatched, so the list ends up showing how many rounds the run took.

## Phase 1 — Intake

**The tracker is pluggable, and it is not the code host.** This skill needs six things from wherever tickets live: the ticket's id, title and body; its comments in order; its assignee, status, and (where it has them) team and sprint; the ability to set status and assignee; one comment to post and later update, as a fallback when there is no PR; and links to related tickets. GitHub provides these through `gh`, except status, which lives on a Project board's status field or a label. For Jira, Linear or anything else, use whatever skill or MCP server is installed for it. With no tracker access at all, ask for the ticket text to be pasted, and say in the report that the rolling comment went to the PR only.

The code host is separate: branches, PRs and CI go to whatever forge the repo pushes to (`gh`, `glab`, …).

**Find prior work before scoping.** Someone may already own this — a parallel job, an earlier session, a merged stage from last week:

```bash
git worktree list                                # the reliable local detector
git branch -a --list '*<n>*'                     # catches unpushed branches
gh pr list --search 'in:title <n>' --state all   # merged stages too, not just open
gh issue view <n> --json comments                # stage comments usually name their PR
```

If anything turns up — a reviewed spec, a merged stage, an open PR, an abandoned branch — read `references/resuming-partial-work.md` before scoping, and resume from the furthest completed work. Say which stage this run implements, and stop at its boundary.

**Look for siblings in flight.** Parallel tickets collide through files, not ticket numbers. Once you know which files this change touches, name every open PR touching them too (`gh pr list --state open --json number,headRefName,files`, plus `git worktree list` for unpushed work). Don't coordinate with, rebase onto, or wait for them — merge order is the human's call. Note the overlap for the PR body, and if two reviews report the same defect in shared code, fix it in the PR that owns that code and say so in the other.

**Read the ticket, then its comments** (`gh issue view <n> --json title,body,comments`, or the tracker's equivalent). Later comments supersede the body and each other — they routinely falsify a claim the body makes — and a superseded claim must not reappear in the spec, commit message or PR body. If `gh` returns empty output with exit 0, treat it as a failed call (it happens under a sandbox), not an empty ticket.

**Build the acceptance checklist from the whole ticket** — body, every section, and the comments. Hard requirements hide in "Scope", in prose, and in comments that postdate the "Acceptance" heading. For sibling tickets it references, distinguish adjacent behaviour (don't build it), something to decide together but ship separately (raise it now), and something this ticket absorbs (build it).

**Claim the ticket** so the board shows the work is under way: move it to In Progress and assign it to the developer running this (resolved from the tracker's own account). Both are idempotent. If you can't write to the tracker, ask the human to claim it and carry on; say in the final report if it is still unclaimed.

- **Assigned to someone else, or In Progress under another name:** stop. Don't claim or start it; tell the human who holds it and in what state. Guessing at that wastes someone's day or duplicates their work.
- **Filed wrong** — a different team from the repo's, not in the current sprint, or missing an estimate or fix version the project requires: tell the human what it says and what it probably should say. Don't change it yourself; moving a ticket into a sprint is a planning decision.

**Ask before guessing at the shape of the work.** If the ticket leaves a question whose answers lead to materially different work — a product decision, or an ambiguity the ticket can't settle — ask the human before Phase 2. This holds for questions that surface in any later phase too.

Write down for the notes file: the ticket id and title, a `ticket_summary` (the problem, what's asked, constraints or decisions from comments), the acceptance checklist, what resume point was found, and sibling PRs.

## Phase 2 — Recon

Done before touching code, so a missing prerequisite fails in seconds rather than an hour in.

1. **Base:** `git fetch origin`, then branch from the freshly fetched `origin/<default>`, never a stale local branch.
2. **Verify legs**, from a repo-level cache when it is still valid. Legs rarely change between tickets, so they are cached per repo at `"$(git rev-parse --path-format=absolute --git-common-dir)/repo-recon-cache.md"`, with the source files they came from and a hash of each. The cache is valid when every named source still hashes the same and no higher-ranked source (below) has appeared since. Otherwise rediscover and rewrite it:
   - **Find the real legs**, in this order: CI config (`.github/workflows/` or equivalent — for a repo with CI the only place the true matrix is recorded), then CLAUDE.md / AGENTS.md / CONTRIBUTING, then README, then project files as a hint of what builds.
   - **Record a list, not one blurred command:** each leg's command, whether it covers the matrix in one invocation or needs a separate toolchain, and whether it is cheap enough for every review round or belongs once before the PR.
   - **Keep the flags that decide green from red** (`-warnaserror`, `--strict`, `-Werror`, a coverage floor). A local green without them is a false green.
   - **Name a leg that can't run locally** (Docker, pinned toolchain, credentials) and why, so silence never implies it passed.
   - **Release notes:** if the repo keeps them (`CHANGELOG.md`, `docs/release-notes/`, `.changeset/`, `newsfragments/`), an entry is part of done; match the last few entries, and check whether cosmetic changes get one.
3. **Check `gh auth status`** live, cache or not — auth can be revoked between tickets.
4. **Create a worktree** with a collision-proof name; a plain `issue-<n>` directory gets taken by a parallel job. Derive branch and directory from one suffix:

   ```bash
   BASE=$(git symbolic-ref --short refs/remotes/origin/HEAD)   # e.g. origin/main
   SLUG=<n>-<short-slug>-$(od -An -N2 -tx1 /dev/urandom | tr -d ' ')
   git worktree add -b "$SLUG" ".claude/worktrees/$SLUG" "$BASE"
   ```

   If `git` on the PATH is a convenience wrapper that picks a different git by location (for example a WSL shim that runs `git.exe` under `/mnt/c`) and it fails inside worktrees, call `/usr/bin/git`. This is not a way around a wrapper that enforces policy; if one blocks you, stop and tell the human. Use absolute paths if your cwd is pinned outside the worktree.
5. **Write the notes file** where the repo never commits it, seeded with Phase 1's ticket title, `ticket_summary`, checklist and resume point, plus the verify legs: `NOTES="$(git rev-parse --absolute-git-dir)/ticket-notes.md"`. Later phases and reviewer subagents read it instead of any conversation.

## Phase 3 — Size gate

Escalate to the long path (Phase 4) only when there is a decision about **what to build** that a spec would settle. These usually signal one:

| Signal | Reading |
|---|---|
| Multiple independent deliverables | Separately shippable pieces, not bullet count. |
| New public API surface | Anything a consumer outside this repo can call, or that an export/codegen surface publishes. (pr-review-loop uses the same predicate to earn type design; keep both in sync.) |
| More than one module touched | Module = a packaged or deployable unit; `src` plus its own `test` project is one. |
| Config or data format change | A field added, removed, renamed, moved or reshaped, or a wire contract change. A validation change is not. |
| The ticket asks for a decision | It investigates, weighs options, or leaves the design open. |

A spec commits the ticket to spec review, plan review and code review — right when the shape of the work is uncertain, wrong when the work is merely careful. If you can't name the decision a spec would settle, implement directly even if a signal fired. An existing spec or plan found in Phase 1 means resume at the furthest incomplete step. `--spec` and `--no-spec` override.

**Fast path:** a change to one file (plus its test), mechanical in intent (a bump, a rename, a lint fix, a one-clause bug fix), with one acceptance criterion, and nowhere near anything that would earn the security axis. It caps review at one round (Phase 5b). Mark it only when all four hold.

## Phase 4 — Long path only: spec, then plan

Two subagents in sequence — the plan needs the reviewed spec. Follow the repo's convention (`docs/**/specs/`, `docs/**/plans/`), else `docs/specs/` and `docs/plans/`, and commit each to the branch.

- **Spec subagent** (given `worktree_path`, `notes_path`): writes the spec marked `Draft` with an explicit Open Questions section, then reviews it once — the attack surface the design creates, contradictions and placeholders, claims false about the actual code, scope, and requirements that read two ways. **Returns:** `spec_path`, `key_decisions`, `open_questions`.
- **Plan subagent** (given `spec_path`): writes the plan with each task naming its test first, reviews it once — does it implement the spec, is each step verifiable, is the order real. **Returns:** `plan_path`, `task_list`, `open_questions`.

Non-empty `open_questions` → ask the human before the next dispatch.

**A document gets one review round, not the loop.** The loop's cap exists because fixing code can break code; editing a paragraph doesn't carry that risk. Run a second round only if the first changed the design rather than the wording.

## Phase 5 — Implementation, then review

### 5a — Implementation

**Dispatched:** one subagent, given `plan_path` (long path) or the ticket and checklist via `notes_path` (short path).

It implements the change with tests, gets the cheap verify legs green, pushes the branch, and **opens a draft PR** so the human can watch rounds land:

```bash
PR=$(gh pr create --draft --base "${BASE#origin/}" --title "<subject> (#<n>)" --body-file "$NOTES_PR")
```

If the PR is **stacked** on another branch, `--base` names that branch and the PR body says so — see `references/resuming-partial-work.md`. A stacked PR that reads as an ordinary one gets reviewed against the wrong base.

**Returns:** `pr_number`, `pr_url`, `build_status` (it doesn't hand off until green), `axes_earned` per pr-review-loop's axis table.

### 5b — Review

You drive pr-review-loop as its caller, with: `context` = the ticket and acceptance checklist; `notes_path`, `pr_number`, `verify_legs`; `fix_mode: fix-inline`; `seed_axes` = 5a's `axes_earned`; `cap` = 3 (`--max-rounds` up to 5), or 1 on the fast path. Round mechanics, the stop rule and the guards are pr-review-loop's.

A fast-path ticket whose round 1 finds a must-fix was misjudged: it goes back to the standard cap.

**You post the rolling comment.** After each round, put its `round_summary` into one PR comment edited in place (`gh pr comment "$PR" --edit-last --create-if-none --body-file "$ROUND_SUMMARY"`), or on the ticket if there is no PR. One comment per round buries the PR.

Findings outside the ticket's scope go to the human, not built and not filed — filing an issue is a remote write nobody asked for.

When the loop exits, go to Phase 6.

## Phase 6 — Land

You do this yourself (or dispatch it at `model: "haiku"` if your context is already large — it is rule-following against the list below).

**Read the branch tip before touching it.** Commits you weren't told about are most likely a later round's work: bring them in, don't discard them.

1. **Bring the branch up to date with `$BASE`** — main moves during long runs. `git fetch origin`, then: if the PR has no line-anchored review comments, `git rebase "$BASE"` and `git push --force-with-lease`; if it has any, `git merge "$BASE"` and push, because a rebase detaches those threads (see `references/resuming-partial-work.md`). Re-check anything citing line numbers afterwards.
2. **Re-run every verify leg** after the update, including the expensive ones, and put the real output in the notes file. Name any leg that couldn't run locally.
3. Shape the history — one clean commit or a clean series. A squash merge takes the commit message, not the PR body, so write the message as the thing that lands.
4. Push and update the PR body: what changed and why, the acceptance checklist, the review history (rounds, findings fixed, findings rejected and why), test evidence, and any leg left to CI. Note sibling PRs and, for a staged ticket, departures from the ticket.
5. **CI:** `gh pr checks "$PR" --watch`. A failing check is a must-fix finding: if rounds remain under the cap, dispatch one round targeted at the failure, then land again; if not, report red and stop.

**Mark the PR ready only when "Done means" at the top holds** — and additionally the loop exited because a round found no must-fix, not because the cap ran out. Otherwise it stays a draft and the report says which condition failed. A ready PR that turns out unfinished costs a reviewer their time.

**Record the stage.** Where a ticket is staged, comment on the issue with what this stage delivered, its PR, and every departure from the ticket's description. The next run reads that comment to compute its delta.

**Clean up.** Once the branch is pushed, remove the worktree (`git worktree remove "$WORKTREE"`) and name anything deliberately left behind. Never delete a branch holding work that exists nowhere else.

**Boundaries:** never push to main and never merge. Force-push only your own branch, only with `--force-with-lease`, and never a branch someone else has committed to or one carrying line-anchored review comments (those detach — merge the default branch in instead once review has started). If the repo reserves git for the human, stop at commits and say so.

**Report** to the human from what you hold and the subagents' returns, not by re-reading the diff: PR URL, ready or draft and why, verify-leg results, CI status, rounds run, and anything left behind. If a `/loop` wakeup is driving this run, stop it now (`ScheduleWakeup({stop: true})`) — a leftover wakeup resumes into a finished run.

## Things that have gone wrong before

| Mistake | Why it bites |
|---|---|
| Trusting a wrapper's success line | A `git`/`gh` wrapper can print a canned "ok" for a command that did nothing, including a remote write. Read the result back. |
| Building the resume delta from diffs alone | Diffs show what exists; only comments show what the criteria now are. |
| Stopping because a reviewer said "ready to merge" | One opinion, not the exit condition. |
| Trusting a Recon cache hit for auth or the worktree | Only the legs and the release-note convention are cached. |
