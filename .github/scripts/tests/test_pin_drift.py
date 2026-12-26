"""Tests for pin_drift.py. Offline: releases are stubbed, inputs are a temp tree.

Run: python3 -m unittest discover -s .github/scripts/tests
"""
import contextlib
import datetime
import io
import pathlib
import sys
import tempfile
import unittest
import urllib.error
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import pin_drift as pd  # noqa: E402

TODAY = datetime.date(2026, 12, 26)
OLD = datetime.date(2026, 11, 1)
FRESH = datetime.date(2026, 12, 20)

RENOVATERC = r"""{
  // a comment with "quotes" and a trailing comma below
  $schema: "https://example.com/schema.json",
  packageRules: [
    { matchPackageNames: ["/library\\/mysql/"], allowedVersions: "<9.0.0" },
    { matchFileNames: ["req.txt"], enabled: false, },
    { matchPackageNames: ["x"], automerge: true },
  ],
  customManagers: [
    {
      managerFilePatterns: [".github/workflows/renovate.yaml"],
      matchStrings: ["RUNNER: \"(?<currentValue>[0-9.]+)\""],
      datasourceTemplate: "github-releases",
      depNameTemplate: "renovatebot/renovate",
    },
  ],
}
"""
HOLDS = r"""
holds:
  - {package: '/library\/mysql/', allowed: <9.0.0, review_by: 2999-01-01, reason: LTS}
  - {package: req.txt, allowed: disabled, review_by: never, reason: lock file}
"""
WORKFLOW = """
env: {RUNNER: "45.0.0"}
jobs:
  main:
    steps:
      - uses: 1password/load-secrets-action@abc
        with: {version: 2.44.0}
"""


def release(tag, date=OLD, **kw):
    return {"tag_name": tag, "published_at": f"{date}T00:00:00Z", "draft": False,
            "prerelease": False, **kw}


def pages(releases):
    """A get_page stub serving releases in pages of PAGE_SIZE."""
    return lambda slug, page: releases[(page - 1) * pd.PAGE_SIZE:page * pd.PAGE_SIZE]


def review(**kw):
    return {"package": "a", "allowed": "<2", "review_by": "never", "reason": "r", **kw}


class Json5(unittest.TestCase):
    def test_subset(self):
        self.assertEqual(
            pd.parse_json5('{a: 1, /* x */ "b": [true, null,], // c\n c: "// no, {k: 1,}",}'),
            {"a": 1, "b": [True, None], "c": "// no, {k: 1,}"})

    def test_unsupported_syntax_is_a_problem(self):
        for text in ("{a: 'single'}", "{a: +1}", "{a: 1,, b: 2}", "{a: 1", "[,]x"):
            with self.subTest(text), self.assertRaises(pd.Problem):
                pd.parse_json5(text)


class Pins(unittest.TestCase):
    def check(self, name, version, releases):
        stub = pages([release(*r) for r in releases]) if releases is not None else (
            lambda slug, page: None)
        with mock.patch.object(pd, "get_page", side_effect=stub):
            return pd.check_pins([(name, version, "f")], TODAY, 14)

    def test_lagging_counts_from_the_first_missed_release(self):
        lagging, unchecked = self.check("aqua:o/r", "1.0.0", [("v1.2.0", FRESH), ("v1.1.0", OLD)])
        self.assertEqual(lagging, [("aqua:o/r", "1.0.0", "v1.2.0", 55, "f")])
        self.assertEqual(unchecked, [])

    def test_current_or_recent_is_quiet(self):
        self.assertEqual(self.check("aqua:o/r", "v1.2", [("1.2.0", OLD), ("1.1.0", OLD)]),
                         ([], []))
        self.assertEqual(self.check("aqua:o/r", "1.1.0", [("1.2.0", FRESH)]), ([], []))

    def test_monorepo_prefix_ignores_sibling_components(self):
        releases = [("oxlint_v9.0.0", OLD), ("oxfmt_v0.84.0", OLD)]
        tool = "aqua:oxc-project/oxc/oxfmt"
        self.assertEqual(self.check(tool, "0.84.0", releases), ([], []))
        self.assertEqual(self.check(tool, "0.83.0", releases)[0][0][2], "v0.84.0")

    def test_reads_past_a_page_of_recent_releases(self):
        busy = [(f"2.{n}.0", FRESH) for n in range(150, 0, -1)]
        lagging, _ = self.check("aqua:o/r", "1.0.0", [*busy, ("1.1.0", OLD), ("1.0.0", OLD)])
        self.assertEqual(lagging[0][2:4], ("2.150.0", 55))

    def test_pin_beyond_the_page_limit_is_not_reported_clean(self):
        busy = [(f"2.{n}.0", FRESH) for n in range(150, 0, -1)]
        with mock.patch.object(pd, "MAX_PAGES", 1):
            lagging, unchecked = self.check("aqua:o/r", "1.0.0", [*busy, ("1.0.0", OLD)])
        self.assertEqual((lagging, len(unchecked)), ([], 1))

    def test_unresolvable_pins_are_reported(self):
        cases = [("node", "1.0.0", []), ("aqua:o/r", "latest", []), ("aqua:o/r", "1.0", None),
                 ("aqua:o/r", "1.0", [("tool-v1.0", OLD)])]
        for name, version, releases in cases:
            with self.subTest(name=name, version=version, releases=releases):
                lagging, unchecked = self.check(name, version, releases)
                self.assertEqual((lagging, len(unchecked)), ([], 1))


class Holds(unittest.TestCase):
    def test_missing_due_and_unused(self):
        holds = [(["a", "b"], "<2"), (["c"], "<3"), (["d"], "disabled")]
        reviews = [review(package="b", review_by=TODAY), review(package="d", allowed="disabled"),
                   review(package="c", allowed="<2")]
        missing, due, unused = pd.check_holds(holds, reviews, TODAY)
        self.assertEqual(missing, [("c", "<3")])
        self.assertEqual(due, [reviews[0]])
        self.assertEqual(unused, [reviews[2]])

    def test_future_review_is_quiet(self):
        entry = review(review_by=datetime.date(2027, 1, 1))
        self.assertEqual(pd.check_holds([(["a"], "<2")], [entry], TODAY), ([], [], []))

    def test_malformed_reviews(self):
        base = "holds:\n  - {package: a, allowed: <2, reason: r"
        for text in ("[]", base + "}", base + ", review_by: soon}",
                     "holds:\n  - {package: a, allowed: <2, review_by: never}"):
            with self.subTest(text), tempfile.TemporaryDirectory() as tmp:
                path = pathlib.Path(tmp, "h.yaml")
                path.write_text(text, encoding="utf-8")
                with self.assertRaises(pd.Problem):
                    pd.load_reviews(path)


class EndToEnd(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        for rel, text in {
            ".renovaterc.json5": RENOVATERC,
            ".mise/config.toml": '[tools]\njust = "1.0.0"\n"aqua:o/r" = {version = "1.0.0"}\n',
            ".github/workflows/renovate.yaml": WORKFLOW,
            "infrastructure/Dockerfile": "FROM docker.io/1password/op:2.44.0@sha256:0 AS op\n",
            "infrastructure/vars.yaml":
                "# renovate: datasource=github-releases depName=p/node\nnode_version: \"1.0.0\"\n",
            "holds.yaml": HOLDS,
        }.items():
            path = self.root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")

    def run_main(self, fetch):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(pd, "get_page", side_effect=fetch), \
                mock.patch.dict("os.environ", {"GITHUB_STEP_SUMMARY": ""}), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            status = pd.main(["--root", str(self.root), "--holds", str(self.root / "holds.yaml")])
        return status, out.getvalue(), err.getvalue()

    def test_clean_tree_prints_nothing(self):
        status, out, err = self.run_main(
            lambda slug, page: [release("45.0.0" if "renovate" in slug else "1.0.0")])
        self.assertEqual((status, out), (0, ""), err)
        self.assertIn("4 pins", err)

    def test_every_source_is_reported(self):
        workflow = self.root / ".github/workflows/renovate.yaml"
        workflow.write_text(WORKFLOW.replace("2.44.0", "2.40.0"), encoding="utf-8")
        status, out, _ = self.run_main(lambda slug, page: [release("99.0.0")])
        self.assertEqual(status, 0)
        self.assertTrue(out.startswith(pd.MARKER))
        for text in ("just", "aqua:o/r", "p/node", "renovatebot/renovate", "2.40.0"):
            self.assertIn(f"`{text}`", out)

    def test_outage_fails_instead_of_reporting_clean(self):
        def down(slug, page):
            raise pd.Problem("rate limited")
        self.assertEqual(self.run_main(down)[:2], (2, ""))


class Fetch(unittest.TestCase):
    def test_http_errors(self):
        for status, raises in ((404, False), (403, True), (502, True)):
            error = urllib.error.HTTPError("u", status, "x", {}, None)
            with self.subTest(status), mock.patch.object(pd.time, "sleep"), \
                    mock.patch.object(pd.urllib.request, "urlopen", side_effect=error):
                if raises:
                    with self.assertRaises(pd.Problem):
                        pd.get_page("o/r", 1)
                else:
                    self.assertIsNone(pd.get_page("o/r", 1))

    def test_drops_drafts_and_prereleases(self):
        releases = [release("v3.0", prerelease=True), release("v1.0"),
                    release("v2.0", draft=True, published_at=None)]
        with mock.patch.object(pd, "get_page", side_effect=pages(releases)):
            self.assertEqual(pd.fetch_versions("o/r", "", (1,)), ({(1,): ("v1.0", OLD)}, True))


if __name__ == "__main__":
    unittest.main()
