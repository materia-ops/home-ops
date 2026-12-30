"""Tests for the Get Changed Files step of repo-lint.yaml and rook-chart-check.yaml.

Offline: each case commits one change in a throwaway repo, then runs the step's
script, read from the workflow, on it. Needs PyYAML, bash and git. Run from the
repo root:

  python3 -m unittest discover -s .github/scripts/tests -v
"""
import os
import pathlib
import subprocess
import tempfile
import unittest

import yaml

ROOT = pathlib.Path(__file__).resolve().parents[3]
WATCHED = {
    "repo-lint.yaml": (
        "kubernetes/apps/media/app/ks.yaml",
        "bootstrap/helmfile/apps.yaml",
        "talos/machineconfig.yaml.j2",
        ".github/scripts/repo_lint.py",
        ".github/workflows/repo-lint.yaml",
    ),
    "rook-chart-check.yaml": (
        "kubernetes/apps/rook-ceph/rook-ceph/cluster/ocirepository.yaml",
        ".github/scripts/rook_chart_check.py",
        ".github/workflows/rook-chart-check.yaml",
    ),
}
OTHER = "docs/other.md"


def step_script(workflow):
    jobs = yaml.safe_load((ROOT / ".github/workflows" / workflow).read_text(encoding="utf-8"))["jobs"]
    return next(s["run"] for s in jobs["filter"]["steps"] if s.get("id") == "changed-files")


class ChangedFilesStep(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.repo = pathlib.Path(tmp.name)
        cls.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        cls.env.update(
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_NOSYSTEM="1",
            GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
            GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid",
            GITHUB_OUTPUT=".git/output",
        )
        cls.git("init", "-q", "-b", "main")
        for path in (OTHER, *(path for paths in WATCHED.values() for path in paths)):
            cls.write(path, f"{path}\n" * 20)
        cls.commit()

    def setUp(self):
        self.git("switch", "-q", "--detach", "main")

    @classmethod
    def git(cls, *args):
        subprocess.run(["git", *args], cwd=cls.repo, env=cls.env, check=True, capture_output=True)

    @classmethod
    def write(cls, path, text="new\n"):
        (cls.repo / path).parent.mkdir(parents=True, exist_ok=True)
        (cls.repo / path).write_text(text, encoding="utf-8")

    @classmethod
    def commit(cls):
        cls.git("add", "-A")
        cls.git("commit", "-q", "-m", "change")

    def move(self, old, new):
        (self.repo / new).parent.mkdir(parents=True, exist_ok=True)
        (self.repo / old).rename(self.repo / new)

    def run_step(self, workflow):
        output = self.repo / ".git/output"
        output.write_text("", encoding="utf-8")
        result = subprocess.run(["bash", "-e", "-c", step_script(workflow)],
                                cwd=self.repo, env=self.env, capture_output=True, text=True)
        return result.returncode, output.read_text(encoding="utf-8").strip()

    def test_an_edit_of_each_watched_path_counts(self):
        for workflow, paths in WATCHED.items():
            for path in paths:
                with self.subTest(workflow=workflow, path=path):
                    self.git("switch", "-q", "--detach", "main")
                    self.write(path)
                    self.commit()
                    self.assertEqual(self.run_step(workflow), (0, "changed=true"))

    def assertFirstPath(self, change, expected):
        for workflow, (path, *_) in WATCHED.items():
            with self.subTest(workflow=workflow):
                self.git("switch", "-q", "--detach", "main")
                change(path)
                self.commit()
                self.assertEqual(self.run_step(workflow), (0, expected))

    def test_a_deletion_counts(self):
        self.assertFirstPath(lambda path: (self.repo / path).unlink(), "changed=true")

    def test_a_move_out_counts(self):
        self.assertFirstPath(lambda path: self.move(path, "docs/moved.yaml"), "changed=true")

    def test_a_move_in_counts(self):
        self.assertFirstPath(lambda path: self.move(OTHER, f"{path}.new"), "changed=true")

    def test_another_file_does_not_count(self):
        self.assertFirstPath(lambda path: self.write(OTHER), "")

    def test_a_change_only_on_main_does_not_count(self):
        self.write(OTHER)
        self.commit()
        self.git("branch", "-f", "pr", "HEAD")
        self.git("switch", "-q", "--detach", "main")
        for paths in WATCHED.values():
            self.write(paths[0])
        self.commit()
        self.git("merge", "-q", "--no-ff", "-m", "merge", "pr")
        for workflow in WATCHED:
            with self.subTest(workflow=workflow):
                self.assertEqual(self.run_step(workflow), (0, ""))

    def test_a_missing_base_fails(self):
        for workflow in WATCHED:
            with self.subTest(workflow=workflow):
                code, output = self.run_step(workflow)
                self.assertNotEqual(code, 0)
                self.assertEqual(output, "")


if __name__ == "__main__":
    unittest.main()
