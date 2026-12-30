"""Tests for the success job that ends image-pull, repo-lint and rook-chart-check.

It is the job to require in a ruleset, and GitHub counts a skipped required job
as passed. So it has to run always, need every other job, and fail when one of
them failed or was cancelled, which is also how a timeout ends. Offline, needs
PyYAML. Run from the repo root:

  python3 -m unittest discover -s .github/scripts/tests -v
"""
import pathlib
import unittest

import yaml

WORKFLOWS = pathlib.Path(__file__).resolve().parents[2] / "workflows"
GATED = {"image-pull.yaml", "repo-lint.yaml", "rook-chart-check.yaml"}


class SuccessGate(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        jobs = {path.name: yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"]
                for path in WORKFLOWS.glob("*.yaml")}
        cls.gated = {name: found for name, found in jobs.items() if "success" in found}

    def test_the_known_gates_are_found(self):
        self.assertLessEqual(GATED, self.gated.keys())

    def test_each_gate_runs_always_and_needs_every_job(self):
        for name, jobs in self.gated.items():
            with self.subTest(name):
                self.assertEqual(jobs["success"]["if"], "${{ always() }}")
                self.assertEqual(set(jobs["success"]["needs"]), jobs.keys() - {"success"})

    def test_each_gate_fails_on_a_failed_or_cancelled_job(self):
        for name, jobs in self.gated.items():
            with self.subTest(name):
                step = jobs["success"]["steps"][0]
                self.assertEqual(step["run"], "exit 1")
                self.assertEqual(step["if"], "${{ contains(needs.*.result, 'failure') || "
                                             "contains(needs.*.result, 'cancelled') }}")

    def test_every_job_before_a_gate_has_a_timeout(self):
        for name, jobs in self.gated.items():
            for job, settings in jobs.items():
                with self.subTest(name, job=job):
                    self.assertIn("timeout-minutes", settings)


if __name__ == "__main__":
    unittest.main()
