"""Offline tests for the Silo update test's poller: made-up GitHub and Kubernetes answers."""
import contextlib
import importlib.util
import io
import json
import os
import pathlib
import re
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[3]
SCRIPT = ROOT / "kubernetes/apps/update-test/silo/app/resources/poll.py"
IMAGE = "ghcr.io/silo-server/silo-server"
OLD, NEW = f"0.24.2@sha256:{'a' * 64}", f"0.25.0@sha256:{'b' * 64}"
ENV = {
    "AUTHOR": "materia-minion[bot]", "CONTEXT": "Silo Update Test", "FILE": "silo.yaml", "GITHUB_TOKEN": "t",
    "IMAGE": IMAGE, "POLL_SECONDS": "0.001", "REPOSITORY": "materia-ops/home-ops", "TEMPLATE": "silo-update-test-run"}
READY = "ready in 9s, database changes: 4, no rows lost"
SUCCESS = json.dumps({"state": "success", "summary": READY})

with mock.patch.dict(os.environ, ENV):
    spec = importlib.util.spec_from_file_location("poll", SCRIPT)
    poll = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(poll)


def pull(number=1, sha="1" * 40, login="materia-minion[bot]", kind="Bot", repo="materia-ops/home-ops",
         ref="renovate/ghcr.io-silo-server-silo-server-0.x"):
    return {"number": number, "user": {"login": login, "type": kind},
            "head": {"sha": sha, "ref": ref, "repo": {"full_name": repo} if repo else None}}


def pin(tag):
    return f"image:\n  repository: {IMAGE}\n  tag: {tag}\ncommand: []\n"


def ended(message=None, code=0, reason="Completed"):
    return {"status": {"containerStatuses": [
        {"name": "silo", "state": {"terminated": {"exitCode": code, "reason": reason, "message": message or ""}}}]}}


class World:
    """GitHub and the Kubernetes API, from plain data."""

    def __init__(self, pulls=(), statuses=(), pod=None, job="Complete", tag=NEW):
        self.pulls, self.statuses, self.pod, self.job, self.tag = list(pulls), list(statuses), pod, job, tag
        self.posted, self.created, self.deleted, self.exists = [], [], [], False
        self.image = f"{IMAGE}:{OLD}"

    def request(self, method, url, headers, body=None, context=None):
        path = url.split("/", 3)[3]
        if url.startswith(poll.RAW):
            return pin(OLD if "/main/" in url else self.tag)
        if url.startswith(poll.GITHUB):
            if method == "POST":
                self.posted.append((path.rsplit("/", 1)[1], body["state"], body["description"]))
                return "{}"
            return json.dumps({"statuses": self.statuses} if "/commits/" in path else self.pulls)
        if "/cronjobs/" in path:
            return json.dumps({"spec": {"jobTemplate": {"spec": {"template": {"spec": {
                "containers": [{"name": "silo", "image": self.image}]}}}}}})
        if method == "POST":
            if self.exists:
                raise poll.Refused(409, "exists")
            self.created.append(body)
            return "{}"
        if method == "DELETE":
            self.deleted.append(path.rsplit("/", 1)[1])
            return "{}"
        if "/pods" in path:
            return json.dumps({"items": [self.pod] if self.pod else []})
        return json.dumps({"status": {"conditions": [{"type": self.job, "status": "True"}] if self.job else []}})


class PollerTest(unittest.TestCase):
    def play(self, world):
        with tempfile.TemporaryDirectory() as account:
            for name, value in (("token", "k"), ("namespace", "update-test")):
                pathlib.Path(account, name).write_text(value)
            with mock.patch.dict(os.environ, ENV), mock.patch.object(poll, "ACCOUNT", account), \
                    mock.patch.object(poll, "KUBERNETES", "http://kubernetes"), \
                    mock.patch.object(poll, "WAIT_SECONDS", 0.005), \
                    mock.patch.object(poll, "request", world.request), \
                    contextlib.redirect_stdout(io.StringIO()):
                poll.main()
        return world

    def assert_untouched(self, world):
        self.play(world)
        self.assertEqual((world.posted, world.created), ([], []))

    def test_tests_the_proposed_image_and_posts_the_verdict(self):
        world = self.play(World([pull()], pod=ended(SUCCESS)))
        self.assertEqual([entry[:2] for entry in world.posted], [("1" * 40, "pending"), ("1" * 40, "success")])
        self.assertEqual(world.posted[1][2], f"0.25.0: {READY}")
        job = world.created[0]
        self.assertEqual(job["spec"]["template"]["spec"]["containers"][0]["image"], f"{IMAGE}:{NEW}")
        self.assertEqual(world.deleted, [job["metadata"]["name"]])

    def test_leaves_pull_requests_of_others_alone(self):
        for other in (pull(login="someone"), pull(kind="User"), pull(repo="someone/home-ops"), pull(repo=None),
                      pull(ref="renovate/plex")):
            with self.subTest(other=other):
                self.assert_untouched(World([other], pod=ended(SUCCESS)))

    def test_leaves_the_running_version_and_odd_tags_alone(self):
        for tag in (OLD, "0.25.0", f"0.25.0@sha256:{'b' * 63}", f"$(id)@sha256:{'b' * 64}"):
            with self.subTest(tag=tag):
                self.assert_untouched(World([pull()], pod=ended(SUCCESS), tag=tag))

    def test_tests_each_commit_once_but_retries_an_error(self):
        now = datetime.now(timezone.utc)
        for state, hours, again in (("success", 90, False), ("failure", 90, False), ("pending", 0, True),
                                    ("error", 1, False), ("error", 4, True)):
            with self.subTest(state=state, hours=hours):
                when = (now - timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
                world = World([pull()], [{"context": "Silo Update Test", "state": state, "updated_at": when}],
                              pod=ended(SUCCESS))
                self.assertEqual(bool(self.play(world).posted), again)

    def test_a_failure_of_silo_is_a_failure(self):
        verdict = json.dumps({"state": "failure", "summary": "not ready after 300s"})
        world = self.play(World([pull()], pod=ended(verdict, 1, "Error"), job="Failed"))
        self.assertEqual(world.posted[-1][1:], ("failure", "0.25.0: not ready after 300s"))

    def test_running_out_of_memory_is_a_failure(self):
        world = self.play(World([pull()], pod=ended(None, 137, "OOMKilled"), job="Failed"))
        self.assertEqual(world.posted[-1][1:], ("failure", "0.25.0: ran out of memory"))

    def test_no_usable_verdict_is_an_error_not_a_failure(self):
        waiting = {"status": {"containerStatuses": [
            {"name": "silo", "state": {"waiting": {"reason": "ImagePullBackOff"}}}]}}
        for pod, words in ((None, "did not finish in time"), (waiting, "silo is waiting: ImagePullBackOff"),
                           (ended(None, 1, "Error"), "silo ended with Error (1)")):
            with self.subTest(words=words):
                world = self.play(World([pull()], pod=pod, job="Failed"))
                self.assertEqual(world.posted[-1][1], "error")
                self.assertIn(words, world.posted[-1][2])
                self.assertEqual(len(world.deleted), 1)

    def test_never_posts_text_of_the_image_under_test(self):
        for state, summary in (("success", "leaked-value"), ("success", f"{READY} leaked-value"), ("success", f"{READY}\n"),
                               ("failure", READY), ("failure", "ready after 9s, but fewer rows in: leaked-value"),
                               ("success", "ready in 12345678s, database changes: 4, no rows lost"),
                               ("leaked-value", READY), ("success", ["leaked-value"]), (["leaked-value"], READY)):
            for message in (json.dumps({"state": state, "summary": summary}), "leaked-value", '"leaked-value"'):
                with self.subTest(message=message):
                    world = self.play(World([pull()], pod=ended(message)))
                    self.assertEqual(world.posted[-1][1:], ("error", "0.25.0: the test gave an answer in an unknown form"))

    def test_knows_every_sentence_of_the_check_script(self):
        script = SCRIPT.with_name("check.sh").read_text(encoding="utf-8")
        said = re.findall(r'verdict (success|failure|error) "([^"]+)"', script)
        said.append(("error", re.search(r'summary="([^"$]+)"', script)[1]))
        self.assertEqual(len(said), 11)
        for state, sentence in said:
            summary = re.sub(r"\$\{\w+\}", "7", sentence.replace("${lost[*]}", "media_items users"))
            with self.subTest(summary=summary):
                verdict = ended(json.dumps({"state": state, "summary": summary}))
                self.assertEqual(poll.verdict_of(verdict), (state, summary))
        tables = re.search(r"TABLES=\((.*?)\)", script)[1].split()
        self.assertEqual(poll.TABLE, f"(?:{'|'.join(tables)})")

    def test_picks_up_a_test_that_an_earlier_run_started(self):
        world = World([pull()], pod=ended(SUCCESS))
        world.exists = True
        self.assertEqual(self.play(world).posted[-1][1], "success")

    def test_refuses_a_template_with_another_image(self):
        world = World([pull()], pod=ended(SUCCESS))
        world.image = "ghcr.io/other/image:1"
        with self.assertRaises(SystemExit):
            self.play(world)
        self.assertEqual(world.created, [])


if __name__ == "__main__":
    unittest.main()
