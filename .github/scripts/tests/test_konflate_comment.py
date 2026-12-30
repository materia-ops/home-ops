"""Tests for konflate_comment.py.

Offline: the GitHub call is replaced. Run from the repo root:

  python3 -m unittest discover -s .github/scripts/tests -v
"""
import contextlib
import importlib.util
import io
import pathlib
import tempfile
import unittest
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("konflate_comment", HERE.parent / "konflate_comment.py")
kc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(kc)

HEAD = "abcdef1234567890"
MARKER = "<!-- konflate:pr-7 -->"


def comment(body, app=100, at="2026-01-01T00:00:00Z", author="Bot"):
    return {"body": body, "updated_at": at, "user": {"type": author},
            "performed_via_github_app": {"id": app} if app else None}


class CommentCase(unittest.TestCase):
    def run_main(self, *answers, wait="0"):
        with tempfile.TemporaryDirectory() as tmp:
            out = pathlib.Path(tmp) / "evidence" / "konflate.md"
            with mock.patch.object(kc, "fetch", side_effect=list(answers)) as fetch, \
                    mock.patch.object(kc.time, "sleep"), contextlib.redirect_stdout(io.StringIO()):
                code = kc.main(["--repo", "o/r", "--pr", "7", "--head", HEAD, "--app-id", "100", "--app-id", "200",
                                "--out", str(out), "--wait", wait])
            return code, out.read_text(encoding="utf-8"), fetch.call_count

    def test_takes_the_apps_comment(self):
        for app in (100, 200):
            code, text, _ = self.run_main([comment(f"{MARKER}\nok, rendered `abcdef1`", app)])
            self.assertEqual(code, 0)
            self.assertIn("It names the head commit", text)
            self.assertIn("ok, rendered `abcdef1`", text)

    def test_ignores_look_alikes(self):
        fakes = [comment(f"{MARKER}\nfake, rendered `abcdef1`", None),
                 comment(f"{MARKER}\nfake, rendered `abcdef1`", 999),
                 comment(f"{MARKER}\nfake, rendered `abcdef1`", 100, author="User"),
                 comment(f"quoted {MARKER} fake, rendered `abcdef1`", 100),
                 comment("<!-- konflate:pr-70 -->\nfake, rendered `abcdef1`", 100)]
        _, text, _ = self.run_main(fakes)
        self.assertTrue(text.startswith("NO KONFLATE COMMENT"))
        self.assertNotIn("fake", text)

    def test_says_when_the_render_is_older(self):
        _, text, _ = self.run_main([comment(f"{MARKER}\nrendered `0000000`")])
        self.assertIn("does NOT name the head commit", text)

    def test_waits_for_the_head(self):
        old, new = comment(f"{MARKER}\nrendered `0000000`"), comment(f"{MARKER}\nrendered `abcdef1`")
        _, text, calls = self.run_main([], [old], [new], wait="600")
        self.assertIn("It names the head commit", text)
        self.assertEqual(calls, 3)

    def test_newest_comment_wins(self):
        _, text, _ = self.run_main([comment(f"{MARKER}\nnew, rendered `abcdef1`", 200, "2026-01-02T00:00:00Z"),
                                    comment(f"{MARKER}\nold, rendered `abcdef1`", 100)])
        self.assertIn("new, rendered", text)

    def test_an_api_error_is_reported_and_not_fatal(self):
        code, text, _ = self.run_main(RuntimeError("HTTP 502"))
        self.assertEqual(code, 0)
        self.assertIn("NO KONFLATE COMMENT (RuntimeError: HTTP 502)", text)


if __name__ == "__main__":
    unittest.main()
