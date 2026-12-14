"""Exercise PRRTE fan-out and checkpoint behavior without running Frontier jobs."""
import json
from pathlib import Path
import tempfile
import unittest

from prrte_batch import apply, render
from run_scheduled_prrte import BASELINE, PMIX, write_json


class BatchTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / "state.json"
        self.summary = self.root / "summary.json"
        self.first, self.middle, self.last = [letter * 40 for letter in "abc"]
        self.env = dict(CI_COMMIT_SHA="d" * 40, CI_PIPELINE_ID="101")
        self.manifest = dict(baseline=BASELINE, suite=self.env["CI_COMMIT_SHA"],
                             head=self.last, commits=[self.first, self.middle, self.last])

    def result(self, sha, code, pipeline="101"):
        write_json(self.root / (sha + ".json"), dict(
            prrte_commit=sha, pmix_commit=PMIX, suite_commit=self.env["CI_COMMIT_SHA"],
            job_id="102", pipeline_id=pipeline, exit_code=code))

    def apply(self):
        return apply(self.manifest, self.env, self.state, self.root, self.summary)

    def test_fanout_has_one_job_per_commit_and_an_always_run_apply(self):
        pipeline = render(self.manifest)
        jobs = ["prrte-" + sha for sha in self.manifest["commits"]]
        self.assertEqual(pipeline["apply-prrte-checkpoint"]["dependencies"], jobs)
        self.assertEqual(pipeline["apply-prrte-checkpoint"]["when"], "always")
        self.assertTrue(all(pipeline[job]["stage"] == "test" for job in jobs))
        for job in jobs:
            self.assertEqual(pipeline[job]["resource_group"], "pmix-python-suite-frontier")

    def test_middle_failure_keeps_first_pass(self):
        self.result(self.first, 0)
        self.result(self.middle, 1)
        self.result(self.last, 0)
        self.assertEqual(self.apply(), 1)
        self.assertEqual(json.loads(self.state.read_text())["prrte_commit"], self.first)
        self.assertEqual(json.loads(self.summary.read_text())["blocker"], self.middle)
        report = (self.root / "latest-summary.txt").read_text()
        self.assertIn("Commits: 2 passed / 1 failed / 0 incomplete", report)
        self.assertIn("First blocker: " + self.middle, report)
        self.assertIn("Last known good commit:\n" + self.first, report)

    def test_missing_or_wrong_pipeline_record_cannot_advance(self):
        self.result(self.first, 0, pipeline="999")
        self.result(self.last, 0)
        self.assertEqual(self.apply(), 1)
        self.assertFalse(self.state.exists())

    def test_all_passes_advance_to_tip(self):
        for sha in self.manifest["commits"]:
            self.result(sha, 0)
        self.assertEqual(self.apply(), 0)
        self.assertEqual(json.loads(self.state.read_text())["prrte_commit"], self.last)

    def test_concurrent_advance_is_preserved(self):
        write_json(self.state, dict(BASELINE, prrte_commit=self.last))
        self.result(self.first, 0)
        self.assertEqual(self.apply(), 1)
        self.assertEqual(json.loads(self.state.read_text())["prrte_commit"], self.last)

    def test_empty_batch_preserves_state(self):
        self.manifest["commits"] = []
        self.assertEqual(self.apply(), 0)
        self.assertFalse(self.state.exists())
        self.assertIn("No tests ran during this check.", (self.root / "latest-summary.txt").read_text())


if __name__ == "__main__":
    unittest.main()
