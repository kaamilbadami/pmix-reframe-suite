"""Exercise PRRTE fan-out and checkpoint behavior without running Frontier jobs."""
import json
from pathlib import Path
import tempfile
import unittest

from prrte_batch import apply, render
from run_scheduled_prrte import BASELINE, PMIX, read_checkpoint, test_pair, write_json
from pmix_result_summary import TESTS


class BatchTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.state = self.root / "state.json"
        self.summary = self.root / "summary.json"
        self.first, self.middle, self.last = [letter * 40 for letter in "abc"]
        self.env = dict(CI_COMMIT_SHA="d" * 40, CI_PIPELINE_ID="101",
                        CI_PIPELINE_URL="https://gitlab.example/project/-/pipelines/101")
        self.candidate = "e" * 40
        self.manifest = dict(baseline=BASELINE, suite=self.env["CI_COMMIT_SHA"],
                             head=self.last, commits=[self.first, self.middle, self.last],
                             pmix_candidate=self.candidate)

    def result(self, sha, code, pipeline="101", pmix=PMIX, policy=None):
        write_json(self.root / (sha + ".json"), dict(
            prrte_commit=sha, pmix_commit=pmix, suite_commit=self.env["CI_COMMIT_SHA"],
            job_id="102", pipeline_id=pipeline, exit_code=code, pmix_policy=policy,
            finished_at="2026-12-22T17:00:00Z"))

    def fallback_result(self, sha, code=0):
        self.result(sha, code, pmix=self.candidate, policy=dict(
            pinned=PMIX, candidate=self.candidate, fallback_attempted=True,
            attempts=[dict(pmix_commit=PMIX, exit_code=1),
                      dict(pmix_commit=self.candidate, exit_code=code)]))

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

    def test_report_preserves_latest_tested_batch_on_empty_schedule(self):
        for sha in self.manifest["commits"]:
            self.fallback_result(sha)
        self.assertEqual(self.apply(), 0)
        report = (self.root / "latest-summary.txt").read_text()
        self.assertIn("Result: All 3 commits passed", report)
        self.assertIn("Tests finished: 12/22/26 12:00 PM EST", report)
        self.assertIn("Checkpoint saved:", report)
        self.assertIn("Report generated:", report)
        self.assertIn("OpenPMIx pin advanced from " + PMIX, report)
        original = self.state.read_bytes()
        history = self.state.with_suffix(".last-tested-batch.json")
        history_before = history.read_bytes()
        self.manifest.update(baseline=read_checkpoint(self.state), commits=[],
                             upstream_committed_at="2026-12-21T21:20:00Z")
        self.env.update(CI_PIPELINE_ID="102",
                        CI_PIPELINE_URL="https://gitlab.example/project/-/pipelines/102")
        self.assertEqual(self.apply(), 0)
        report = (self.root / "latest-summary.txt").read_text()
        self.assertIn("Result: No new commits to test since 12/21/26 4:20 PM EST.", report)
        self.assertIn("Most recent tested batch: 3 commits passed", report)
        self.assertIn("Pipeline: https://gitlab.example/project/-/pipelines/101", report)
        self.assertNotIn("pipelines/102", report)
        self.assertNotIn("OpenPMIx pin advanced from", report)
        self.assertEqual(self.state.read_bytes(), original)
        self.assertEqual(history.read_bytes(), history_before)

    def test_build_only_failure_does_not_claim_runtime_testing(self):
        self.result(self.first, 1)
        self.assertEqual(self.apply(), 1)
        report = (self.root / "latest-summary.txt").read_text()
        self.assertIn("Attempt finished: 12/22/26 12:00 PM EST", report)
        self.assertFalse(self.state.with_suffix(".last-tested-batch.json").exists())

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

    def test_promote_validated_pin_with_passing_prefix(self):
        self.fallback_result(self.first)
        self.fallback_result(self.middle)
        self.fallback_result(self.last)
        self.assertEqual(self.apply(), 0)
        self.assertEqual(read_checkpoint(self.state)["pmix_commit"], self.candidate)
        self.assertEqual(read_checkpoint(self.state)["prrte_commit"], self.last)

    def test_failed_fallback_or_unproven_pin_cannot_advance(self):
        self.fallback_result(self.first, 1)
        self.fallback_result(self.middle)
        self.assertEqual(self.apply(), 1)
        self.assertFalse(self.state.exists())
        self.result(self.first, 0, pmix=self.candidate)
        self.assertEqual(self.apply(), 1)
        self.assertFalse(self.state.exists())

    def test_no_pin_rollback_after_promotion(self):
        self.fallback_result(self.first)
        self.result(self.middle, 0)
        self.fallback_result(self.last)
        self.assertEqual(self.apply(), 1)
        self.assertEqual(read_checkpoint(self.state)["pmix_commit"], self.candidate)
        self.assertEqual(read_checkpoint(self.state)["prrte_commit"], self.first)

    def test_fallback_requires_specific_dependency_error(self):
        for compatible_error in (True, False):
            with self.subTest(compatible_error=compatible_error), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                prefix = root / "reframe"
                calls = []
                env = dict(PMIX_JOB_ROOT=str(root), PMIX_RFM_PREFIX=str(prefix), PRRTE_COMMIT=self.first)

                def execute(argv, child):
                    calls.append(child["PMIX_COMMIT"])
                    stage = prefix / "stage/build_prrte_123"
                    stage.mkdir(parents=True)
                    first = len(calls) == 1
                    cases = [dict(name="build_prrte", fixture=True,
                                  result="fail" if first else "pass", fail_phase="compile_wait")]
                    cases += [dict(name=name, fixture=False, result="fail_deps" if first else "pass")
                              for name in TESTS]
                    write_json(prefix / "run-report.json", {"runs": [{"testcases": cases}]})
                    (stage / "rfm_build.err").write_text(
                        "configure: error: PRRTE requires a PMIx that keeps the identity a relayed request carries (PMIX_CAP_RELAYED_ID)."
                        if compatible_error else "configure: error: missing unrelated library")
                    return int(first)

                code, policy = test_pair(env, PMIX, self.candidate, execute)
                self.assertEqual(code, 0 if compatible_error else 1)
                self.assertEqual(calls, [PMIX, self.candidate] if compatible_error else [PMIX])
                self.assertEqual(policy["fallback_attempted"], compatible_error)
                self.assertEqual((root / "pmix-pinned-attempt/run-report.json").exists(), compatible_error)


if __name__ == "__main__":
    unittest.main()
