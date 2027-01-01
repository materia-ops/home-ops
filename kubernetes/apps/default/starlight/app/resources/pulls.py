#!/usr/bin/env python3
"""Writes the open pull requests to /pulls/pulls.json every five minutes, for the private part of the docs site.

Reads the token from its file on every try, because it changes while this runs. A try that fails in any part keeps
the last list with its time. Logs hold numbers and kinds of errors, never a title or the name of a repo.
"""
import itertools
import json
import os
import re
import signal
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

GITHUB = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
LIST = Path(os.environ.get("PULLS_FILE", "/pulls/pulls.json"))
PAUSE = float(os.environ.get("PAUSE_SECONDS", "300"))
TIMEOUT = 20
TOKEN = Path(os.environ.get("TOKEN_FILE", "/github/token"))
STATUSES = {"error": "failing", "failure": "failing", "pending": "running"}


class Failed(Exception):
    """Says what went wrong without naming a repo or a title."""


class GitHub:
    """Remembers each answer with its ETag, because an unchanged one does not count against the rate limit."""

    def __init__(self):
        self.known, self.seen, self.token = {}, {}, ""

    def get(self, path, page=1):
        url = f"{GITHUB}/{path}{'&' if '?' in path else '?'}per_page=100&page={page}"
        ask = urllib.request.Request(url, headers={
            "Accept": "application/vnd.github+json", "User-Agent": "docs-pulls", "X-GitHub-Api-Version": "2022-11-28"})
        ask.add_unredirected_header("Authorization", f"Bearer {self.token}")
        tag, body = self.known.get(url, (None, None))
        if tag:
            ask.add_header("If-None-Match", tag)
        try:
            with urllib.request.urlopen(ask, timeout=TIMEOUT) as reply:
                tag, body = reply.headers["ETag"], reply.read()
        except Exception as error:
            code = getattr(error, "code", "")
            if code != 304 or not tag:
                raise Failed(f"{path.partition('?')[0].rpartition('/')[2]}: {type(error).__name__} {code}".strip()) from None
        try:
            answer = json.loads(body)
        except ValueError:
            raise Failed("an answer in an unknown form") from None
        self.seen[url] = self.known[url] = tag, body
        return answer

    def every(self, path, key=None):
        out = []
        for page in itertools.count(1):
            answer = self.get(path, page)
            part = answer[key] if key else answer
            if not isinstance(part, list):
                raise Failed("an answer in an unknown form")
            out += part
            if len(part) < 100:
                return out

    def checks(self, commit):
        """What GitHub shows beside a commit: failing, running, or nothing when all is well or there are no checks."""
        status = self.get(f"{commit}/status")
        runs = self.every(f"{commit}/check-runs", "check_runs")
        states = {STATUSES.get(status["state"], "") if status["total_count"] else ""}
        states |= {"running" if run["status"] != "completed" else
                   "" if run["conclusion"] in ("neutral", "skipped", "success") else "failing" for run in runs}
        return next((state for state in ("failing", "running") if state in states), "")

    def pulls(self):
        try:
            self.seen, self.token = {}, TOKEN.read_text(encoding="utf-8").strip()
        except OSError:
            raise Failed("there is no token") from None
        repos = self.every("installation/repositories", "repositories")
        if not repos:
            raise Failed("the token reaches no repo")
        out = []
        for repo in repos:
            if repo["archived"] or repo["disabled"] or not repo.get("has_pull_requests", True):
                continue
            for pull in self.every(f"repos/{repo['full_name']}/pulls?state=open"):
                bot = (pull["user"] or {}).get("type") == "Bot"
                out.append({
                    "repo": repo["name"], "number": pull["number"], "title": pull["title"], "url": pull["html_url"],
                    "draft": pull["draft"], "checks": self.checks(f"repos/{repo['full_name']}/commits/{pull['head']['sha']}"),
                    "bot": "" if not bot else "release" if pull["head"]["ref"].startswith("release") else "update",
                    "notes": sorted(set(re.findall(r"\bvault:\s*`?([a-z0-9][a-z0-9-]*)", pull["body"] or "")))})
        self.known = self.seen
        return out


def refresh(github):
    """Writes a new list and says how long it is, or says why the old one stays."""
    at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        pulls = github.pulls()
        new = LIST.with_suffix(".new")
        new.write_text(json.dumps({"at": at, "pulls": pulls}), encoding="utf-8")
        new.replace(LIST)
        return f"{len(pulls)} open pull requests"
    except Failed as error:
        return f"no new list, {error}"
    except Exception as error:
        return f"no new list, {type(error).__name__}"


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit())
    github, said = GitHub(), None
    while True:
        line = refresh(github)
        if line != said:
            print(line, flush=True)
        said = line
        time.sleep(PAUSE if LIST.exists() else min(PAUSE, 60))
