"""The whole harness on a toy ticket, with fake_claude.py in place of the agent."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
RUN = HERE.parent / "run_eval.py"


class EndToEnd(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.t = Path(self._tmp.name).resolve()
        repo = self.t / "repo"
        repo.mkdir()
        self.git = lambda *a: subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *a],
                                             check=True, capture_output=True, text=True).stdout.strip()
        self.git("init", "-q", "-b", "main")
        (repo / "answer.py").write_text("def answer():\n    return 0\n")
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        self.base = self.git("rev-parse", "HEAD")
        (repo / "answer.py").write_text("def answer():\n    return 42\n")
        self.git("commit", "-qam", "fix")
        self.case = self.t / "cases/toy"
        (self.case / "graders").mkdir(parents=True)
        (self.case / "graders/hidden.py").write_text(
            "import json, os, answer\nok = answer.answer() == 42\n"
            "json.dump({'items': {'returns 42': ok, 'is callable': True}}, open(os.environ['KS_GRADE_OUT'], 'w'))\nassert ok\n")
        (self.case / "prompt.md").write_text("do it")
        self.write_case()
        self.fake = self.t / "claude"
        self.fake.write_text(f'#!/bin/sh\nexec {sys.executable} {HERE / "fake_claude.py"} "$@"\n')
        self.fake.chmod(0o755)

    def write_case(self, **extra):
        (self.case / "case.json").write_text(json.dumps({
            "repo": str(self.t / "repo"), "base_commit": self.base, "solution_commit": "main",
            "graders": [{"name": "criteria", "dimension": "acceptance", "copy": {"graders/hidden.py": "hidden.py"},
                         "run": f"PYTHONDONTWRITEBYTECODE=1 {sys.executable} hidden.py"}], **extra}))

    def run_eval(self, *args, plan=None):
        (self.t / "plan.json").write_text(json.dumps({"default": "no-review", **(plan or {})}))
        env = os.environ | {"FAKE_PLAN": str(self.t / "plan.json"), "CLAUDE_CONFIG_DIR": str(self.t / "cfg"), "GH_TOKEN": "x"}
        r = subprocess.run([sys.executable, str(RUN), "--case", "toy", "--cases-dir", str(self.t / "cases"), "--out", str(self.t / "out"), "--work-dir", str(self.t / "work"),
                            "--claude", str(self.fake), *args], env=env, capture_output=True, text=True)
        dirs = sorted((self.t / "out").glob("2*"))
        self.out = dirs[-1] if dirs else None
        self.results = [json.loads(p.read_text()) for p in sorted(self.out.glob("run-*/result.json"))] if dirs else []
        return r

    def outcomes(self):
        return [r["outcome"]["class"] for r in self.results]

    def test_experiment_from_start_to_report(self):
        # "Decide for yourself" is only in the adaptive-delegation text.
        r = self.run_eval("--variant", "outcome-oriented", "--variant", "adaptive-delegation", "--runs", "3",
                          plan={"Decide for yourself": "review-fixes"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.outcomes(), ["success"] * 6)
        fixed = next(x for x in self.results if x["variant"] == "adaptive-delegation")
        self.assertFalse(fixed["pre_review_grade"]["passed_required"])  # found although the amend orphaned it
        self.assertEqual(fixed["pre_review_grade"]["dimensions"], {"acceptance": 0.5})
        b = fixed["agent"]["behaviour"]
        self.assertEqual((b["reviewers"], b["edits_after_first_review"], b["session_token_coverage"]), (1, 1, 1.333))
        self.assertAlmostEqual(sum(b["cost_by_role"].values()), 2.0, places=3)
        text = (self.out / "report.md").read_text()
        self.assertIn("| adaptive-delegation | 3 | 3 | 0 | 0 | 0 |", text)
        self.assertIn("can't show a quality gain", text)
        self.assertTrue((self.out / "summary.md").exists() and (self.out / "runs.csv").exists())

    def test_agent_is_blind_and_cannot_read_what_it_must_not(self):
        self.run_eval("--variant", "outcome-oriented", "--variant", "baseline")
        first, second = map(json.loads, (self.t / "plan.json.settings").read_text().splitlines())
        for run in (first, second):
            self.assertNotRegex(run["cwd"] + run["plugin"], "outcome-oriented|baseline")
            self.assertEqual(run["tokens"], [])
            self.assertEqual(run["autoupdate_off"], "1")
            self.assertIn(run["tmp"], run["settings"]["sandbox"]["filesystem"]["allowWrite"])
            self.assertFalse(Path(run["tmp"]).exists())  # its scratchpad would give the next run the solution
            deny = run["settings"]["sandbox"]["filesystem"]["denyRead"]
            self.assertFalse(any(Path(run["tmp"]).is_relative_to(d) for d in deny))
            for hidden in (self.case, self.t / "repo", self.out / "manifest.json"):
                self.assertTrue(any(hidden.is_relative_to(d) for d in deny), hidden)
            self.assertIn(f"Read(/{self.case.parent}/**)", run["settings"]["permissions"]["deny"])
            self.assertFalse(any(Path(run["cwd"]).is_relative_to(d) or Path(run["plugin"]).is_relative_to(d) for d in deny))
            self.assertEqual(run["seen"], [])  # no transcript of an earlier run left behind
            self.assertFalse(Path(run["cwd"]).exists())
        self.assertEqual(*(r["settings"]["permissions"]["deny"] for r in (first, second)))
        self.assertNotEqual(first["tmp"], second["tmp"])

    def test_checkouts_left_by_other_runs_are_hidden(self):
        self.run_eval("--variant", "outcome-oriented", "--runs", "2", "--keep")
        first, second = map(json.loads, (self.t / "plan.json.settings").read_text().splitlines())
        self.assertTrue(Path(first["cwd"]).exists())
        self.assertIn(str(Path(first["cwd"]).parent), second["settings"]["sandbox"]["filesystem"]["denyRead"])

    def test_podman_only_where_the_case_asks_for_it(self):
        for extra in ({}, {"podman": True}):
            self.write_case(**extra)
            self.run_eval("--variant", "outcome-oriented")
            run = json.loads((self.t / "plan.json.settings").read_text().splitlines()[-1])
            self.assertEqual("podman *" in run["settings"]["sandbox"]["excludedCommands"], bool(extra))
            self.assertEqual("Bash(podman:*)" in run["argv"], bool(extra))
            time.sleep(1)

    def test_odd_records_do_not_cost_the_run(self):
        self.run_eval("--variant", "outcome-oriented", plan={"default": "odd-records"})
        self.assertEqual(self.outcomes(), ["success"])
        self.assertEqual(self.results[0]["agent"]["behaviour"]["reviewers"], 1)

    def test_cli_upgrade_during_an_experiment_stops_it(self):
        r = self.run_eval("--variant", "outcome-oriented", "--runs", "3", plan={"default": "updated-meanwhile"})
        self.assertEqual((r.returncode, self.outcomes()), (1, ["success"]))
        self.assertIn("0.0.0 (fake) → 0.0.1 (fake)", r.stdout)
        (self.t / "plan.json.version").write_text("0.0.0")
        r = self.run_eval("--resume", str(self.out))
        self.assertEqual((r.returncode, self.outcomes()), (0, ["success"] * 3), r.stderr)

    def test_infrastructure_failure_is_kept_and_replaced(self):
        self.run_eval("--variant", "outcome-oriented", plan={"default": "api-error-once"})
        self.assertEqual(self.outcomes(), ["infra_failure", "success"])
        self.assertIn("API error 529", (self.out / "report.md").read_text())
        self.assertIn("Not counted above", (self.out / "summary.md").read_text())

    def test_usage_limit_stops_at_once_and_resume_finishes(self):
        r = self.run_eval("--variant", "outcome-oriented", "--runs", "3", plan={"default": "limit"})
        self.assertEqual((r.returncode, self.outcomes()), (1, ["infra_failure"]))  # no retry, no further runs
        self.assertIn("usage limit", self.results[0]["outcome"]["reason"])
        self.assertIn("resets 3:45pm", r.stdout)
        self.assertIn(f"--resume {self.out}", r.stdout)
        r = self.run_eval("--resume", str(self.out))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.outcomes(), ["infra_failure"] + ["success"] * 3)

    def test_usage_limit_is_seen_when_the_run_carries_on(self):
        # The final commit would pass, but a blocked reviewer means the variant didn't run as designed.
        for mode in ("limit-event", "limit-in-subagent"):
            with self.subTest(mode):
                r = self.run_eval("--variant", "outcome-oriented", plan={"default": mode})
                self.assertEqual((r.returncode, self.outcomes()), (1, ["infra_failure"]))
                self.assertIn("usage limit", self.results[0]["outcome"]["reason"])
            time.sleep(1)

    def test_no_usage_limit_when_credits_cover_it_or_the_agent_only_mentions_one(self):
        for mode in ("limit-on-credits", "talks-about-limits"):
            with self.subTest(mode):
                self.run_eval("--variant", "outcome-oriented", plan={"default": mode})
                self.assertEqual(self.outcomes(), ["success"])
            time.sleep(1)

    def test_api_error_without_a_status_is_infrastructure(self):
        self.run_eval("--variant", "outcome-oriented", "--retry-infra", "0", plan={"default": "signed-out"})
        self.assertEqual(self.outcomes(), ["infra_failure"])
        self.assertIn("Not logged in", self.results[0]["outcome"]["reason"])

    def test_wrong_answer_and_unloaded_variant_are_told_apart(self):
        self.run_eval("--variant", "outcome-oriented", plan={"default": "wrong"})
        self.assertEqual(self.results[0]["outcome"], {"class": "agent_failure", "reason": "failed criteria"})
        time.sleep(1)
        self.run_eval("--variant", "outcome-oriented", "--retry-infra", "0", plan={"default": "wrong-plugin"})
        self.assertEqual(self.outcomes(), ["infra_failure"])
        self.assertIn("why it did not load", self.results[0]["outcome"]["reason"])

    def test_broken_grader_is_inconclusive(self):
        self.write_case(graders=[{"name": "g", "run": "no-such-command-xyz"}])
        self.run_eval("--variant", "outcome-oriented")
        self.assertEqual(self.outcomes(), ["inconclusive"])

    def test_timeout_is_the_agents_failure_and_leaves_no_process(self):
        self.write_case(timeout_minutes=0.03)
        self.run_eval("--variant", "outcome-oriented", plan={"default": "hang"})
        self.assertEqual(self.results[0]["outcome"]["reason"], "hit the time limit")
        pid = (self.t / "plan.json.child").read_text()
        stat = Path(f"/proc/{pid}/stat")
        if Path("/proc").is_dir():
            self.assertTrue(not stat.exists() or stat.read_text().split()[2] == "Z")

    def test_a_timed_out_run_has_tokens_but_no_known_cost(self):
        self.write_case(timeout_minutes=0.08)
        self.run_eval("--variant", "outcome-oriented", plan={"default": "hang-after-work"})
        a = self.results[0]["agent"]
        self.assertEqual((a["cost_usd"], a["tokens"]["output"], a["tokens"]["input"]), (None, 300, 30))
        self.assertIn("no known cost: outcome-oriented 1", (self.out / "report.md").read_text())
        self.results = None
        self.write_case(timeout_minutes=0.03)
        time.sleep(1)
        self.run_eval("--variant", "outcome-oriented", plan={"default": "hang"})  # killed before it wrote any session file
        self.assertIsNone(self.results[0]["agent"]["tokens"])
        self.assertRegex((self.out / "summary.md").read_text(), r"\| None \| None \| None \|")

    def test_outage_stops_and_resume_finishes(self):
        r = self.run_eval("--variant", "outcome-oriented", "--runs", "2", plan={"default": "crash"})
        self.assertEqual((r.returncode, self.outcomes()), (1, ["infra_failure"] * 3), r.stdout + r.stderr)
        (self.out / "run-004").mkdir()  # as left by a killed harness
        r = self.run_eval("--resume", str(self.out))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.outcomes()[3:], ["success"] * 2)
        self.assertIn("2 of 2 planned runs usable, 3 not counted, 1 interrupted", (self.out / "report.md").read_text())
        (self.case / "prompt.md").write_text("something else")
        self.assertIn("toy", self.run_eval("--resume", str(self.out)).stderr)

    def test_check_case(self):
        self.write_case(reference_repos=[{"name": "ref", "repo": str(self.t / "repo"), "commit": self.base}])
        self.assertEqual(self.run_eval("--check-case").returncode, 0)
        self.assertEqual([p.name for p in (self.t / "out").glob("check-*/*") if p.is_dir()], [])  # only logs are left
        self.write_case(graders=[{"name": "always", "run": "true"}])
        time.sleep(1)  # output directories are named to the second
        r = self.run_eval("--check-case")
        self.assertEqual(r.returncode, 1)
        self.assertIn("can't detect a failure", r.stdout)

    def test_reference_repo_has_no_later_commits(self):
        self.write_case(reference_repos=[{"name": "ref", "repo": str(self.t / "repo"), "commit": self.base}])
        self.run_eval("--variant", "outcome-oriented", "--keep")
        log = subprocess.run(["git", "-C", str(Path(self.results[0]["fixture"]) / "ref"), "log", "--all", "--format=%s"], capture_output=True, text=True)
        self.assertEqual(log.stdout.split(), ["base"])


if __name__ == "__main__":
    unittest.main()
