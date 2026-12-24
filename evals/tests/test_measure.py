import sys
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
                ("Land the PR", "", "land")):
            self.assertEqual(M._role(M.Agent("k", description=description, prompt=prompt)), role, description)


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


if __name__ == "__main__":
    unittest.main()
