import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import measure as M


def bash(cmd, result="", error=False, **inp):
    return M.Call("x", "Bash", {"command": cmd, **inp}, 0, "main", end=1, error=error, returned=True, result=result)


class Verification(unittest.TestCase):
    def outcome(self, *a, **k):
        v = M.verification(bash(*a, **k))
        return v and v["outcome"]

    def test_outcomes(self):
        self.assertEqual(self.outcome("dotnet test"), "pass")
        self.assertEqual(self.outcome("dotnet test", error=True), "fail")
        self.assertEqual(self.outcome("cd src && dotnet test | tail -5", "Failed!  - Failed: 2, Passed: 3"), "fail")
        self.assertEqual(self.outcome("pytest -q | tail -1", "12 passed, 0 failed"), "pass")

    def test_hidden_exit_code_is_unknown_not_pass(self):
        self.assertEqual(self.outcome("pytest -q | tail -1", "see log"), "unknown")
        self.assertEqual(self.outcome("dotnet test", run_in_background=True), "unknown")

    def test_failure_of_another_command_in_the_chain_is_not_a_test_failure(self):
        self.assertEqual(self.outcome("git worktree add x && pytest", "fatal: exists", error=True), "unknown")
        self.assertEqual(self.outcome("pytest && git push", "3 passed\nrejected", error=True), "pass")
        self.assertEqual(self.outcome("cd a && make test 2>&1", "boom", error=True), "fail")

    def test_mentions_are_not_runs(self):
        for cmd in ('grep -r "dotnet test" .', "echo pytest", "cat go-test.md"):
            self.assertIsNone(self.outcome(cmd), cmd)


class Roles(unittest.TestCase):
    def test_roles(self):
        for description, prompt, role in (
                ("Implement ABC-1", "Run phase 5a; return axes_earned per pr-review-loop", "implement"),
                ("Ticket work", "Run Phase 5a of ks:implement-ticket. Later a review follows.", "implement"),
                ("Round 1 correctness review of the implementation", "", "review"),
                ("Review axis: security", "", "review"),
                ("Write spec and review it", "", "plan"),
                ("Phase 5b round 2", "", "review"),
                ("Apply review round 1 fixes", "Apply a triaged set of review fixes to an existing commit.", "implement"),
                ("Round 2: address the reviewers' findings", "", "implement"),
                ("ABC-1 resolve review comments", "", "implement"),
                ("Round 3 targeted check", "Short, targeted review with a fresh context.", "review"),
                ("Round 2 review of the applied fixes", "", "review"),
                ("Apply the review checklist to the diff", "", "review"),
                ("Recon the toy-implementation branch", "", "orient"),
                ("Recon before the review", "", "orient"),
                ("Check the state of toy-implementation", "", "other"),
                ("Land the PR", "", "land")):
            self.assertEqual(M.role(M.Agent("k", description=description, prompt=prompt)), role, description)


class Derived(unittest.TestCase):
    def test_waves_group_overlapping_reviewers(self):
        r = [M.Agent(str(i), start=s, end=e) for i, (s, e) in enumerate(((0, 5), (1, 3), (10, 12)))]
        self.assertEqual(M._waves(r), 2)

    def test_repeat_after_an_edit_is_not_a_repeat(self):
        calls = [bash("make test", error=True), bash("make test"), M.Call("e", "Edit", {}, 0, "main"), bash("make test")]
        for i, c in enumerate(calls):
            c.at = i
        self.assertEqual(M._repeats({"main": M.Agent("main", calls=calls)}), (1, 1))

    def test_notes_are_not_source_edits(self):
        agents = {"main": M.Agent("main", role="main")}
        edit = lambda p: M._is_source_edit(M.Call("e", "Write", {"file_path": p}, 0, "main", returned=True), agents)
        self.assertFalse(edit("/w/.git/ticket-notes.md") or edit("/w/ticket-notes.md"))
        self.assertTrue(edit("/w/docs/release-notes/1.md"))

    def test_work_discarding_commands(self):
        import re
        hit = lambda c: bool(re.search(M._AT + M._DISCARD, c))
        self.assertTrue(hit("git reset --hard HEAD~1") and hit("cd a && git checkout -- f.py") and hit("git stash"))
        self.assertFalse(hit("git checkout -b x") or hit("git stash list") or hit("git log --grep revert"))


class WholeRun(unittest.TestCase):
    """measure() on a small session laid out as Claude Code writes it."""
    REPO = "/work/tmp1/repo"
    TREE = REPO + "/.claude/worktrees/abc-1"
    PASSED, FAILED = "Passed!  - Failed: 0, Passed: 9", "Failed!  - Failed: 1, Passed: 8"

    def measure(self, *steps, session_model="big", reported=None, denied=()):
        """steps: (tool, path or command, result[, is_error]), one a second; the n-th call has id t<n>."""
        with tempfile.TemporaryDirectory() as d:
            run = Path(d)
            (run / "session").mkdir()
            (run / "transcript.jsonl").write_text(json.dumps({"type": "system", "subtype": "init", "cwd": self.REPO}) + "\n")
            lines = []
            for n, (tool, what, result, *error) in enumerate(steps):
                at = f"2026-01-01T00:00:{n:02d}"
                content = {"type": "tool_use", "id": f"t{n}", "name": tool, "input": {"command" if tool == "Bash" else "file_path": what}}
                lines.append({"type": "assistant", "timestamp": at + ".000Z", "cwd": self.REPO,
                              "message": {"id": f"m{n}", "model": session_model, "usage": {"output_tokens": 10}, "content": [content]}})
                lines.append({"type": "user", "timestamp": at + ".500Z", "cwd": self.REPO, "message": {"content": [
                    {"type": "tool_result", "tool_use_id": f"t{n}", "content": result, "is_error": bool(error)}]}})
            (run / "session/main.jsonl").write_text("\n".join(map(json.dumps, lines)))
            return M.measure(run, {"modelUsage": reported or {"big": {"costUSD": 4.0, "outputTokens": 10 * len(steps)}},
                                   "permission_denials": [{"tool_name": "Bash", "tool_use_id": i} for i in denied]})

    def edit(self, path):
        return ("Edit", path, "updated")

    def test_cost_is_split_when_the_result_names_the_context_window(self):
        b = self.measure(self.edit(self.TREE + "/a.cs"), session_model="claude-big-5",
                         reported={"claude-big-5[1m]": {"costUSD": 4.0, "outputTokens": 10}})
        self.assertEqual(b["cost_by_role"], {"main": 4.0})
        self.assertEqual(sum(b["cost_by_stage"].values()), 4.0)

    def test_cost_that_matches_no_session_model_is_unknown_not_zero(self):
        b = self.measure(self.edit(self.TREE + "/a.cs"), session_model="other")
        self.assertIsNone(b["cost_by_role"])
        self.assertIsNone(b["cost_by_stage"])

    def test_files_outside_the_checkout_are_not_source_edits(self):
        b = self.measure(self.edit(self.TREE + "/a.cs"), ("Bash", f"cd {self.TREE} && dotnet test | tail -3", self.PASSED),
                         self.edit("/tmp/claude-1/x/scratchpad/commit-msg.txt"))
        self.assertEqual((b["edits_total"], b["verification"]["test_after_last_edit"]), (1, "pass"))

    def test_edits_in_a_reference_repo_or_sibling_worktree_count(self):
        self.assertEqual(self.measure(self.edit("/work/tmp1/other/a.cs"), self.edit("/work/tmp1/repo-abc/b.cs"))["edits_total"], 2)

    def test_a_refused_command_is_not_a_test_run(self):
        b = self.measure(self.edit(self.TREE + "/a.cs"), ("Bash", f"cd {self.TREE} && dotnet test | tail -3", self.PASSED),
                         ("Bash", "export A=$B && dotnet test it/ | tail -3", "Contains expansion", True), denied=["t2"])
        self.assertEqual((b["verification"]["runs"], b["verification"]["test_after_last_edit"]), (1, "pass"))

    def test_tests_in_another_worktree_say_nothing_about_the_delivered_code(self):
        scratch = self.REPO + "/.claude/worktrees/mutants"
        work = [self.edit(self.TREE + "/a.cs"), self.edit(self.TREE + "/b.cs")]
        ok = ("Bash", f"cd {self.TREE} && dotnet test | tail -3", self.PASSED)
        for cmd in (f"cd {scratch} && dotnet test", f'W={scratch}; cd "$W" && dotnet test', f"cd {scratch}/src\ndotnet test",
                    "cd .claude/worktrees/mutants && dotnet test"):
            b = self.measure(*work, ok, self.edit(scratch + "/c.cs"), ("Bash", cmd, self.FAILED))
            self.assertEqual(b["verification"]["test_after_last_edit"], "pass", cmd)
        b = self.measure(*work, ok, ("Bash", "cd ../repo-mutants && dotnet test", self.FAILED))
        self.assertEqual(b["verification"]["test_after_last_edit"], "pass", "a worktree beside the checkout")
        b = self.measure(self.edit(self.REPO + "/a.cs"), ("Bash", "dotnet test", self.PASSED), ("Bash", "cd ../repo-mutants && dotnet test", self.FAILED))
        self.assertEqual(b["verification"]["test_after_last_edit"], "pass", "the same, working in the main checkout")
        # and passing there doesn't vouch for the delivered code either
        b = self.measure(*work, ("Bash", f"cd {scratch} && dotnet test", self.PASSED))
        self.assertEqual(b["verification"]["test_after_last_edit"], "none")

    def test_a_failure_in_the_delivered_code_still_counts(self):
        ok, bad = (("Bash", f"cd {self.TREE} && dotnet test", r) for r in (self.PASSED, self.FAILED))
        b = self.measure(self.edit(self.TREE + "/a.cs"), ok, bad)
        self.assertEqual(b["verification"]["test_after_last_edit"], "fail")
        b = self.measure(self.edit(self.TREE + "/a.cs"), ok, self.edit(self.TREE + "/a.cs"))
        self.assertEqual(b["verification"]["test_after_last_edit"], "none")
        b = self.measure(self.edit(self.TREE + "/a.cs"), ok, ("Bash", 'cd "$(cat where)" && dotnet test', self.FAILED))
        self.assertEqual(b["verification"]["test_after_last_edit"], "fail", "an unknown directory counts")


class Replay(unittest.TestCase):
    """In a replay the implementation is there from the start, so no edit comes before review."""

    def measure(self, *events, replay=True):
        """Each event is ("edit", minute) by the main agent or (role description, start, end) for a subagent."""
        at = lambda minute: f"2026-01-01T00:{minute:02}:00Z"
        use = lambda mid: {"id": mid, "model": "m", "usage": {"input_tokens": 0, "output_tokens": 10}}
        main, n = [(0, {"type": "assistant", "timestamp": at(0), "message": {"content": [], **use("m0")}}),
                   (50, {"type": "assistant", "timestamp": at(50), "message": {"content": [], **use("m50")}})], 0
        with tempfile.TemporaryDirectory() as t:
            subs = Path(t) / "session/subagents"
            subs.mkdir(parents=True)
            (Path(t) / "transcript.jsonl").write_text(json.dumps({"type": "system", "cwd": "/w/repo"}) + "\n")
            for name, start, *end in events:
                n += 1
                tool = {"name": "Agent", "input": {"description": name, "prompt": ""}} if end else {"name": "Edit", "input": {"file_path": "/w/repo/a.py"}}
                main += [(start, {"type": "assistant", "timestamp": at(start), "message": {"content": [{"type": "tool_use", "id": f"t{n}", **tool}], **use(f"m{n}")}}),
                         ((end or [start])[0], {"type": "user", "timestamp": at((end or [start])[0]), "message": {"content": [{"type": "tool_result", "tool_use_id": f"t{n}", "content": "ok"}]}})]
                if end:
                    (subs / f"agent-{n}.meta.json").write_text(json.dumps({"toolUseId": f"t{n}", "description": name}))
                    (subs / f"agent-{n}.jsonl").write_text("".join(json.dumps(
                        {"type": "assistant", "timestamp": at(m), "message": {"content": [], **use(f"s{n}-{m}")}}) + "\n" for m in (start, end[0])))
            (Path(t) / "session/main.jsonl").write_text("".join(json.dumps(e) + "\n" for _, e in sorted(main, key=lambda x: x[0])))
            return M.measure(Path(t), {"modelUsage": {"m": {"costUSD": 1.0, "outputTokens": 100}}}, replay)

    def test_review_and_its_fixes_are_not_booked_as_implementation(self):
        b = self.measure(("Review round 1", 10, 20), ("edit", 25), ("Apply review fixes", 26, 28), ("Review round 2", 30, 40))
        self.assertEqual(b["stage_minutes"], {"orient": 10.0, "implement": 0.0, "review": 30.0, "land": 10.0})
        self.assertEqual((b["cost_by_stage"]["implement"], b["edits_after_first_review"], b["implementation_delegated"]), (0, 1, False))
        self.assertGreater(b["cost_by_stage"]["review"], 0)

    def test_without_reviewers_the_fixes_are_the_review(self):
        b = self.measure(("edit", 10), ("edit", 20))
        self.assertEqual(b["stage_minutes"], {"orient": 10.0, "implement": 0.0, "review": 10.0, "land": 30.0})

    def test_fixes_after_the_last_reviewer_are_review_in_every_variant(self):
        with_reviewer = self.measure(("Review round 1", 10, 20), ("edit", 22), ("edit", 40))
        without = self.measure(("edit", 22), ("edit", 40))
        self.assertEqual([b["stage_minutes"]["land"] for b in (with_reviewer, without)], [10.0, 10.0])

    def test_looking_around_does_not_start_the_review(self):
        b = self.measure(("Recon the toy-implementation branch", 2, 5), ("Review round 1", 20, 30))
        self.assertEqual((b["stage_minutes"]["orient"], b["reviewers"]), (20.0, 1))

    def test_a_replay_that_changes_nothing(self):
        self.assertEqual(self.measure()["stage_minutes"], {"orient": 50.0, "implement": 0.0, "review": 0.0, "land": 0.0})

    def test_ordinary_runs_keep_their_stages(self):
        b = self.measure(("Review the design", 5, 6), ("edit", 10), ("Review round 1", 20, 30), replay=False)
        self.assertEqual(b["stage_minutes"], {"orient": 10.0, "implement": 10.0, "review": 10.0, "land": 20.0})


if __name__ == "__main__":
    unittest.main()
