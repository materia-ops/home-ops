#!/usr/bin/env python3
"""Dispatch a GitHub Actions workflow and check that its runs are completing.

Reads REPOSITORY, WORKFLOW, STALE_HOURS and GITHUB_TOKEN (Actions: write on
the repository). Exits 1 when GitHub refuses the dispatch, or when no run of
the workflow on main has finished within STALE_HOURS. A cancelled run does
not count as finished.
"""
import datetime
import json
import os
import sys
import time
import urllib.error
import urllib.request

API = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
REPOSITORY = os.environ["REPOSITORY"]
WORKFLOW = os.environ["WORKFLOW"]
STALE_HOURS = float(os.environ["STALE_HOURS"])
TOKEN = os.environ["GITHUB_TOKEN"].strip()
REF = "main"
ATTEMPTS = 3
REQUEST_TIMEOUT = 20


def call(method, path, body=None):
    request = urllib.request.Request(
        f"{API}/repos/{REPOSITORY}/actions/workflows/{WORKFLOW}/{path}",
        data=None if body is None else json.dumps(body).encode(),
        method=method,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {TOKEN}",
            "User-Agent": "renovate-trigger",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    for attempt in range(1, ATTEMPTS + 1):
        try:
            with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
                return response.read()
        except urllib.error.HTTPError as error:
            if error.code < 500 or attempt == ATTEMPTS:
                detail = error.read().decode(errors="replace")[:300]
                sys.exit(f"{method} {path}: HTTP {error.code} {detail}")
        except OSError as error:
            if attempt == ATTEMPTS:
                sys.exit(f"{method} {path}: {error}")
        time.sleep(10 * attempt)


def main():
    call("POST", "dispatches", {"ref": REF})
    dispatched = f"dispatched {WORKFLOW} on {REF} in {REPOSITORY}"
    runs = json.loads(call("GET", f"runs?status=completed&branch={REF}&per_page=20"))["workflow_runs"]
    finished = [run for run in runs if run["conclusion"] != "cancelled"]
    if not finished:
        sys.exit(f"{dispatched}, but none of its last {len(runs)} completed runs on {REF} finished")
    run = finished[0]
    ended = datetime.datetime.fromisoformat(run["updated_at"])
    age = (datetime.datetime.now(datetime.timezone.utc) - ended).total_seconds() / 3600
    newest = f"newest finished run {run['id']} ({run['conclusion']}) ended {age:.1f}h ago"
    if age > STALE_HOURS:
        sys.exit(f"{dispatched}, but no run has finished for {STALE_HOURS:g}h: {newest}")
    print(f"{dispatched}; {newest}")


if __name__ == "__main__":
    main()
