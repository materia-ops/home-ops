"""Tests for run_review.py.

Offline: `claude` is replaced. Run from the repo root:

  python3 -m unittest discover -s .github/scripts/tests -v
"""
import contextlib
import importlib.util
import io
import json
import os
import pathlib
import subprocess
import tempfile
import unittest
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("run_review", HERE.parent / "run_review.py")
rr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rr)

GOOD = {"type": "result", "is_error": False, "num_turns": 9, "total_cost_usd": 0.28, "result": "text from the pull request"}
NO_CREDITS = {"type": "result", "is_error": True, "num_turns": 1, "total_cost_usd": 0, "result": "Credit balance too low"}
RAN_OUT = {"type": "result", "is_error": True, "num_turns": 7, "total_cost_usd": 0.2, "result": "Credit balance is too low"}
AT_LIMIT = {**RAN_OUT, "result": "You have reached your specified workspace API usage limits."}
MODEL_FAILED = {"type": "result", "is_error": True, "num_turns": 60, "total_cost_usd": 1.5, "result": "text from the pull request"}


class ReviewCase(unittest.TestCase):
    def run_main(self, *results, **secrets):
        self.calls = []
        answers = iter(results)

        def claude(command, input, stdout, env, **_):
            self.calls.append((command, input, env))
            answer = next(answers)
            lines = answer if isinstance(answer, list) else [answer]
            stdout.write('{"type": "system"}\nnot json\n' + "".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines))
            good = lines and lines[-1].get("is_error") is False
            return subprocess.CompletedProcess(command, 0 if good else 1, stderr="::error::boom\n")

        env = {"PATH": "x", "PROMPT": "review this", "API_KEY": "key", "SUBSCRIPTION_TOKEN": "token", **secrets}
        log = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(rr.subprocess, "run", side_effect=claude), contextlib.redirect_stdout(log):
            code = rr.main(["--claude", "/opt/claude", "--out", str(pathlib.Path(tmp) / "out.json"), "--", "--model", "m"])
        return code, log.getvalue()

    def logins(self):
        return [sorted(set(env) - {"PATH"}) for _, _, env in self.calls]

    def test_the_api_key_goes_first_and_alone(self):
        code, log = self.run_main(GOOD)
        self.assertEqual(code, 0)
        self.assertEqual(self.logins(), [["ANTHROPIC_API_KEY"]])
        command, prompt, _ = self.calls[0]
        self.assertEqual((command[:2], command[-2:]), (["/opt/claude", "-p"], ["--model", "m"]))
        self.assertEqual(prompt, "review this")
        self.assertIn("login: API credits | finished: True | turns: 9 | estimated cost: $0.28", log)

    def test_falls_back_when_the_credits_are_gone(self):
        for result in (NO_CREDITS, RAN_OUT, AT_LIMIT, [], [{"type": "assistant", "error": "billing_error"}, NO_CREDITS]):
            code, log = self.run_main(result, GOOD)
            self.assertEqual(code, 0)
            self.assertEqual(self.logins(), [["ANTHROPIC_API_KEY"], ["CLAUDE_CODE_OAUTH_TOKEN"]])
            self.assertIn("::warning title=Claude Review::the API credits could not be used", log)

    def test_a_unicode_line_break_in_the_message_does_not_split_it(self):
        code, _ = self.run_main({**GOOD, "result": "one\u2028two\u2029three\x85four"})
        self.assertEqual(code, 0)
        self.assertEqual(len(self.calls), 1)

    def test_uses_the_subscription_without_an_api_key(self):
        code, log = self.run_main(GOOD, API_KEY="")
        self.assertEqual(code, 0)
        self.assertEqual(self.logins(), [["CLAUDE_CODE_OAUTH_TOKEN"]])
        self.assertIn("no login for the API credits", log)

    def test_a_review_that_failed_is_not_run_twice(self):
        crashed = [{"type": "assistant", "message": {}}]
        for result in (MODEL_FAILED, crashed):
            code, _ = self.run_main(result)
            self.assertEqual(code, 1)
            self.assertEqual(len(self.calls), 1)

    def test_says_why_a_login_could_not_be_used(self):
        _, log = self.run_main(NO_CREDITS, GOOD)
        self.assertIn("the model never ran: Credit balance too low\n", log)
        _, log = self.run_main([], GOOD)
        self.assertIn("the model never ran: ::error::boom\n", log)

    def test_fails_when_no_login_works(self):
        code, _ = self.run_main(NO_CREDITS, NO_CREDITS)
        self.assertEqual(code, 1)

    def test_the_log_holds_no_model_text_and_no_secret(self):
        for results in ((GOOD,), (MODEL_FAILED,), (NO_CREDITS, GOOD)):
            _, log = self.run_main(*results, API_KEY="s3cr3t-a", SUBSCRIPTION_TOKEN="s3cr3t-b")
            self.assertNotIn("pull request", log)
            self.assertNotIn("s3cr3t", log)


if __name__ == "__main__":
    unittest.main()
