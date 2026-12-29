## Orchestration model

**Delegate where a fresh context pays for itself, and do the rest yourself.** A subagent costs a cold start and re-reads what it needs, so it earns its place when its work would otherwise bloat your context or when independence is the point:

- **Dispatch** each review round (5b) and the long path's spec and plan writing (Phase 4). These read and write a lot, and reviewers must not share the author's context.
- **Decide for yourself** whether implementation (5a) is worth a subagent. Weigh how much code it will read and write against what you already have in context; either choice is fine, and invoking this skill is permission to dispatch it.
- **These dispatches are what the human asked for.** Invoking this skill is an explicit request for them, so general guidance to avoid subagents unless asked doesn't apply here. A review you run in your own context is not a review round: you wrote or orchestrated the change, so you can't read it fresh. If you can't dispatch reviewers at all, say so, record that no independent review ran, and leave the PR a draft.
- **Do in your own context** Intake (Phase 1), Recon (Phase 2), the size gate (Phase 3) and Land (Phase 6). They are mostly lookups and short commands whose results you need anyway; handing them off means a subagent reads the ticket and you then read its summary of it. Dispatch one of them anyway if it turns out large — a ticket with a long comment history, or a resume across several prior stages.

Dispatch with the Agent tool, `subagent_type: "general-purpose"`, not a fork: a fork inherits your context, and reviewers in particular must not. Keep dispatch prompts short — the ticket id, the repo, which phase of this skill to run, and the state that already exists (`worktree_path`, `notes_path`, the PR number, a human's answer to an earlier question). The subagent loads this skill and reads the phase itself. Ask it to return the phase's **Returns** fields, not a narrative.

**State that must outlive one subagent lives on disk.** The acceptance checklist and verify legs go in the notes file (Phase 2); round history goes in the rolling PR comment and the notes file. A subagent re-derives what it needs from the notes file, the PR and the diff. Never pass a commit SHA as "the tip": every phase reads the branch's actual tip itself, and one told what the tip should be will act on that instead.

**Only you can talk to the human.** A dispatched subagent that hits a question returns it (`open_questions`, `blocked`, or a flag) instead of deciding it. Before you ask, show the human what they are answering about — they often start the run without having read the ticket: the ticket id, title and `ticket_summary` (re-read from the notes file's seed header if your context has been compacted), then for `blocked` the holder and state, and for `open_questions` each question numbered with its options and what each answer would change.

**Track progress** with the session's task-list tool if one exists: one entry per phase, and one per review round added as each round is dispatched, so the list ends up showing how many rounds the run took.
