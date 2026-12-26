"""Tests for rook_chart_check.py.

Offline: each test builds a throwaway git repo and small chart archives, and
replaces the helm download. Run from the repo root:

  python3 -m unittest discover -s .github/scripts/tests -v
"""
import contextlib
import importlib.util
import io
import os
import pathlib
import subprocess
import tarfile
import tempfile
import unittest
from unittest import mock

import yaml

HERE = pathlib.Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("rook_chart_check", HERE.parent / "rook_chart_check.py")
rc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rc)

RULES = ("CephFilesystemDamaged", "CephNodeNetworkPacketDrops", "CephHealthWarning")


class ChartCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        self.repo = self.root / "repo"
        self.charts = {}
        self.pulled = []
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")

    def git(self, *args):
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        subprocess.run(["git", "-C", str(self.repo), "-c", "user.name=t", "-c", "user.email=t@t",
                        "-c", "commit.gpgsign=false", *args], check=True, capture_output=True, env=env)

    def commit(self, tag, overrides=("CephFilesystemDamaged",), **values):
        values["monitoring"] = {"prometheusRuleOverrides": {name: {"disabled": True} for name in overrides}}
        docs = {
            rc.SOURCE: {"spec": {"url": "oci://ghcr.io/rook/rook-ceph-cluster", "ref": {"tag": tag}}},
            rc.RELEASE: {"spec": {"values": values}},
        }
        for rel, doc in docs.items():
            path = self.repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(yaml.safe_dump(doc), encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", tag)

    def chart(self, tag, ceph, rules=RULES, values=None):
        path = self.root / f"{tag}.tgz"
        files = {
            rc.VALUES_FILE: values or {"cephImage": {"repository": "quay.io/ceph/ceph", "tag": ceph}},
            rc.RULES_FILE: {"groups": [{"name": "g", "rules": [{"alert": name, **(rules[name] if isinstance(rules, dict) else {})}
                                                               for name in rules]}]},
        }
        with tarfile.open(path, "w:gz") as tar:
            for name, doc in files.items():
                raw = yaml.safe_dump(doc).encode()
                info = tarfile.TarInfo(name)
                info.size = len(raw)
                tar.addfile(info, io.BytesIO(raw))
        self.charts[tag] = path

    def pull(self, url, tag, dest):
        self.pulled.append(tag)
        return self.charts[tag]

    def run_main(self, base="HEAD^1", env=""):
        out, err = io.StringIO(), io.StringIO()
        report = self.root / "report.md"
        with (mock.patch.object(rc, "pull", self.pull),
              mock.patch.dict(os.environ, {"GITHUB_ACTIONS": env}),
              contextlib.redirect_stdout(out), contextlib.redirect_stderr(err)):
            code = rc.main(["--root", str(self.repo), "--base", base, "--out", str(report)])
        text = report.read_text(encoding="utf-8") if report.exists() else None
        return code, text, out.getvalue(), err.getvalue()


class CephImageTest(ChartCase):
    def bump(self, old_ceph, new_ceph, **values):
        self.chart("v1.19.8", old_ceph)
        self.chart("v1.19.9", new_ceph)
        self.commit("v1.19.8", **values)
        self.commit("v1.19.9", **values)
        code, report, _, _ = self.run_main()
        self.assertEqual(code, 0)
        self.assertTrue(report.startswith(rc.MARKER))
        return report

    def test_patch_chart_bump_that_upgrades_ceph(self):
        report = self.bump("v19.2.4", "v19.2.6")
        self.assertIn("| `v1.19.8` | `quay.io/ceph/ceph:v19.2.4` |", report)
        self.assertIn("| `v1.19.9` | `quay.io/ceph/ceph:v19.2.6` |", report)
        self.assertIn("Merging this changes the Ceph version", report)
        self.assertNotIn("major", report)

    def test_major_change_says_revert_is_no_rollback(self):
        self.assertIn("reverting this PR is not a rollback", self.bump("v19.2.6", "v20.2.4"))

    def test_major_downgrade_is_unsupported(self):
        report = self.bump("v21.2.0", "v20.2.4")
        self.assertIn("back a major version, which Ceph does not support", report)
        self.assertNotIn("rollback", report)

    def test_unreadable_major_is_said_so(self):
        self.assertIn("cannot tell whether", self.bump("v20.2.4", "latest"))

    def test_same_image(self):
        report = self.bump("v20.2.4", "v20.2.4")
        self.assertIn("does not change", report)
        self.assertNotIn("Merging this changes", report)

    def test_pinned_image(self):
        for values in ({"cephImage": {"tag": "v19.2.6"}},
                       {"cephClusterSpec": {"cephVersion": {"image": "quay.io/ceph/ceph:v19.2.6"}}}):
            report = self.bump("v19.2.6", "v20.2.4", **values)
            self.assertIn("sets its own Ceph image", report)
            self.assertNotIn("Merging this changes", report)

    def test_unchanged_version_reports_nothing(self):
        self.chart("v1.19.8", "v19.2.4")
        self.commit("v1.19.8")
        self.commit("v1.19.8")
        code, report, _, _ = self.run_main()
        self.assertEqual((code, report, self.pulled), (0, "", ["v1.19.8"]))

    def test_chart_text_is_inert(self):
        report = self.bump("v19.2.4", "v19`|@all")
        self.assertIn("`quay.io/ceph/ceph:v19??@all`", report)


class OverrideTest(ChartCase):
    def test_rule_gone_from_the_new_chart_fails(self):
        self.chart("1.21.5", "v20.2.4")
        self.chart("1.22.0", "v20.2.4", rules=RULES[1:])
        self.commit("1.21.5", overrides=RULES[:2])
        self.commit("1.22.0", overrides=RULES[:2])
        code, report, out, _ = self.run_main()
        self.assertEqual(code, 1)
        self.assertIn("no matching rule in the new chart:** `CephFilesystemDamaged`.", report)
        self.assertEqual(len(out.splitlines()), 1, out)
        self.assertIn("names CephFilesystemDamaged, which rook-ceph-cluster 1.22.0", out)

    def test_typo_without_a_bump_fails(self):
        self.chart("1.21.5", "v20.2.4")
        self.commit("1.21.5")
        self.commit("1.21.5", overrides=("CephFilesystemDamagd",))
        code, report, out, _ = self.run_main(env="true")
        self.assertEqual((code, report), (1, ""))
        lines = (self.repo / rc.RELEASE).read_text(encoding="utf-8").splitlines()
        line = 1 + next(i for i, text in enumerate(lines) if "CephFilesystemDamagd" in text)
        self.assertTrue(out.startswith(f"::error file={rc.RELEASE},line={line}::"), out)

    def test_matching_overrides_pass(self):
        self.chart("1.21.4", "v20.2.4")
        self.chart("1.21.5", "v20.2.4")
        self.commit("1.21.4", overrides=RULES[:2])
        self.commit("1.21.5", overrides=RULES[:2])
        code, report, out, _ = self.run_main()
        self.assertEqual((code, out), (0, ""))
        self.assertIn("All 2 alert overrides still match", report)

    def drift(self, old, new):
        self.chart("v1.20.8", "v20.2.4", rules={"CephPoolGrowthWarning": old, "Other": {"expr": "1"}})
        self.chart("1.21.0", "v20.2.4", rules={"CephPoolGrowthWarning": new, "Other": {"expr": "2"}})
        self.commit("v1.20.8", overrides=("CephPoolGrowthWarning",))
        self.commit("1.21.0", overrides=("CephPoolGrowthWarning",))
        code, report, out, _ = self.run_main()
        self.assertEqual((code, out), (0, ""))
        return report

    def test_overridden_rule_changed_upstream_is_reported(self):
        report = self.drift({"expr": "x >= 95"}, {"expr": "x >= 0.95", "for": "1h"})
        self.assertIn("- `CephPoolGrowthWarning`: `expr`, `for`\n", report)
        self.assertNotIn("Other", report)

    def test_unchanged_definition_is_not_reported(self):
        self.assertNotIn("changed upstream", self.drift({"expr": "x"}, {"expr": "x"}))

    def test_no_overrides_pass(self):
        self.chart("1.21.5", "v20.2.4")
        self.commit("1.21.5", overrides=())
        self.assertEqual(self.run_main(base="HEAD")[0], 0)


class ProblemTest(ChartCase):
    def assertProblem(self, text, **kwargs):
        code, report, _, err = self.run_main(**kwargs)
        self.assertEqual((code, report), (2, None))
        self.assertIn(text, err)

    def test_missing_manifests(self):
        self.assertProblem("reading the Rook manifests")

    def test_unknown_base(self):
        self.commit("1.21.5")
        self.assertProblem("merge-base", base="nope")

    def test_chart_without_a_ceph_image(self):
        self.chart("1.21.5", "", values={"other": 1})
        self.commit("1.21.5")
        self.assertProblem("no cephImage", base="HEAD")

    def test_chart_without_rules(self):
        self.chart("1.21.5", "v20.2.4", rules=())
        self.commit("1.21.5")
        self.assertProblem("has no rules", base="HEAD")

    def test_chart_missing_a_file(self):
        self.charts["1.21.5"] = self.root / "empty.tgz"
        with tarfile.open(self.charts["1.21.5"], "w:gz"):
            pass
        self.commit("1.21.5")
        self.assertProblem("reading chart", base="HEAD")

    def test_failed_download_is_retried_then_a_problem(self):
        failed = subprocess.CompletedProcess([], 1, "", "denied")
        with (mock.patch.object(rc.subprocess, "run", return_value=failed) as run,
              mock.patch.object(rc.time, "sleep")):
            with self.assertRaisesRegex(rc.Problem, "denied"):
                rc.pull("oci://example.test/chart", "1.21.5", self.root)
        self.assertEqual(run.call_count, rc.PULL_ATTEMPTS)


if __name__ == "__main__":
    unittest.main()
