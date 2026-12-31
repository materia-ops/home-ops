#!/usr/bin/env python3
"""Test the Silo version of an open Renovate pull request and post the result.

Takes the first open pull request by AUTHOR in REPOSITORY that pins another
IMAGE in FILE than main does and has no result yet. Starts a Job from the
suspended CronJob TEMPLATE with that image, waits for it, deletes it, and
posts its verdict as the commit status CONTEXT. A test that could not run is
posted as an error and tried again after RETRY_HOURS.

The status is public and the image under test holds secrets, so only a
sentence listed in SUMMARIES is posted, never other text from the container.

Needs GITHUB_TOKEN (commit statuses: write, pull requests: read) and the pod's
service account. Exits 1 when GitHub or the Kubernetes API refuses a request.
"""
import datetime
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

GITHUB = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/")
RAW = os.environ.get("GITHUB_RAW_URL", "https://raw.githubusercontent.com").rstrip("/")
KUBERNETES = os.environ.get("KUBERNETES_URL", "https://kubernetes.default.svc").rstrip("/")
ACCOUNT = os.environ.get("ACCOUNT_DIR", "/var/run/secrets/kubernetes.io/serviceaccount")
ATTEMPTS = 3
REQUEST_TIMEOUT = 20
POLL_SECONDS = float(os.environ.get("POLL_SECONDS", "5"))
RETRY_HOURS = 3
WAIT_SECONDS = 1920
TABLE = "(?:api_keys|library_collections|media_items|plugin_installations|user_profiles|user_watch_history|user_watch_progress|users)"
SUMMARIES = {
    "success": (r"ready in \d{1,4}s, database changes: -?\d{1,4}, no rows lost",),
    "failure": (
        r"not ready after \d{1,4}s",
        r"ready after \d{1,4}s, but no longer \d{1,4}s later",
        r"ready after \d{1,4}s, but the web page does not load",
        rf"ready after \d{{1,4}}s, but fewer rows in: {TABLE}(?: {TABLE}){{0,7}}",
        r"stopped by itself \d{1,4}s after its start",
        r"stopped by itself after \d{1,4}s, before it was ready"),
    "error": (
        r"the database copy stopped answering",
        r"the newest backup is \d{1,6} hours old",
        r"the restored copy does not say how old it is",
        r"the restored copy has no users or no titles"),
}


class Refused(Exception):
    """An HTTP error that a retry will not cure."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def request(method, url, headers, body=None, context=None):
    call = urllib.request.Request(
        url, data=None if body is None else json.dumps(body).encode(), method=method,
        headers={"User-Agent": "silo-update-test", "Content-Type": "application/json", **headers})
    for attempt in range(1, ATTEMPTS + 1):
        try:
            with urllib.request.urlopen(call, timeout=REQUEST_TIMEOUT, context=context) as response:
                return response.read().decode()
        except urllib.error.HTTPError as error:
            if error.code < 500 or attempt == ATTEMPTS:
                detail = error.read().decode(errors="replace")[:300]
                raise Refused(error.code, f"{method} {url}: HTTP {error.code} {detail}") from None
        except OSError as error:
            if attempt == ATTEMPTS:
                raise Refused(0, f"{method} {url}: {error}") from None
        time.sleep(5 * attempt)


def github(method, path, body=None):
    return json.loads(request(method, f"{GITHUB}/repos/{os.environ['REPOSITORY']}/{path}", {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {os.environ['GITHUB_TOKEN'].strip()}",
        "X-GitHub-Api-Version": "2022-11-28",
    }, body))


def kubernetes(method, path, body=None):
    with open(f"{ACCOUNT}/token") as token, open(f"{ACCOUNT}/namespace") as namespace:
        headers = {"Authorization": f"Bearer {token.read().strip()}"}
        base = f"{KUBERNETES}/{path.format(ns=namespace.read().strip())}"
    context = ssl.create_default_context(cafile=f"{ACCOUNT}/ca.crt") if base.startswith("https") else None
    return json.loads(request(method, base, headers, body, context))


def pinned(ref):
    """The version and digest of IMAGE in FILE at a commit or branch, or None."""
    text = request("GET", f"{RAW}/{os.environ['REPOSITORY']}/{ref}/{os.environ['FILE']}", {})
    found = re.findall(
        rf"repository: {re.escape(os.environ['IMAGE'])}\s+tag: ([0-9A-Za-z.-]{{1,64}}@sha256:[0-9a-f]{{64}})\s", text)
    return found[0] if len(found) == 1 else None


def untested(sha, now):
    statuses = github("GET", f"commits/{sha}/status?per_page=100")["statuses"]
    last = next((status for status in statuses if status["context"] == os.environ["CONTEXT"]), None)
    if last is None or last["state"] == "pending":
        return True
    age = now - datetime.datetime.fromisoformat(last["updated_at"])
    return last["state"] == "error" and age > datetime.timedelta(hours=RETRY_HOURS)


def candidate(now):
    """(number, commit, tag) of the first pull request to test, or None."""
    current = pinned("main")
    for pull in github("GET", "pulls?state=open&base=main&per_page=100"):
        head = pull["head"]
        if pull["user"]["login"] != os.environ["AUTHOR"] or pull["user"]["type"] != "Bot":
            continue
        if not head["repo"] or head["repo"]["full_name"] != os.environ["REPOSITORY"]:
            continue
        if "silo" not in head["ref"]:
            continue
        tag = pinned(head["sha"])
        if tag and tag != current and untested(head["sha"], now):
            return pull["number"], head["sha"], tag
    return None


def job_from(template, name, tag):
    source = template["spec"]["jobTemplate"]
    pod = source["spec"]["template"]["spec"]
    silo = [container for container in pod["containers"] if container["name"] == "silo"]
    if len(silo) != 1 or not silo[0]["image"].startswith(f"{os.environ['IMAGE']}:"):
        sys.exit(f"CronJob {os.environ['TEMPLATE']} has no silo container with {os.environ['IMAGE']}")
    silo[0]["image"] = f"{os.environ['IMAGE']}:{tag}"
    labels = source.get("metadata", {}).get("labels", {})
    return {"apiVersion": "batch/v1", "kind": "Job", "metadata": {"name": name, "labels": labels},
            "spec": source["spec"]}


def statuses_of(pod):
    status = pod.get("status", {})
    return status.get("initContainerStatuses", []) + status.get("containerStatuses", [])


def verdict_of(pod):
    """The verdict that the silo container left, a failure if it ran out of memory, or None."""
    for container in statuses_of(pod):
        ended = container.get("state", {}).get("terminated") or {}
        message = ended.get("message", "")
        if container["name"] == "silo" and ended.get("reason") == "OOMKilled":
            return "failure", "ran out of memory"
        if container["name"] == "silo" and message:
            try:
                verdict = json.loads(message)
                state, summary = verdict["state"], verdict["summary"]
                if any(re.fullmatch(known, summary, re.ASCII) for known in SUMMARIES[state]):
                    return state, summary
            except (ValueError, KeyError, TypeError):
                pass
            return "error", "the test gave an answer in an unknown form"
    return None


def blocker_of(pod):
    """What a pod without a verdict was stuck on, in a few words."""
    for container in statuses_of(pod):
        state = container.get("state", {})
        ended = state.get("terminated")
        if ended and ended.get("exitCode"):
            return f"{container['name']} ended with {ended.get('reason')} ({ended['exitCode']})"
        reason = state.get("waiting", {}).get("reason")
        if reason and reason != "PodInitializing":
            return f"{container['name']} is waiting: {reason}"
    return "it did not finish in time"


def run(name, tag):
    """Run one test Job to its end and return its (state, summary)."""
    jobs = "apis/batch/v1/namespaces/{ns}/jobs"
    template = kubernetes("GET", f"apis/batch/v1/namespaces/{{ns}}/cronjobs/{os.environ['TEMPLATE']}")
    try:
        kubernetes("POST", jobs, job_from(template, name, tag))
    except Refused as error:
        if error.code != 409:
            raise
    pod = {}
    try:
        for _ in range(int(WAIT_SECONDS / POLL_SECONDS)):
            time.sleep(POLL_SECONDS)
            conditions = kubernetes("GET", f"{jobs}/{name}").get("status", {}).get("conditions", [])
            selector = urllib.parse.quote(f"batch.kubernetes.io/job-name={name}")
            pods = kubernetes("GET", f"api/v1/namespaces/{{ns}}/pods?labelSelector={selector}")["items"]
            pod = pods[0] if pods else pod
            if any(item["type"] in ("Complete", "Failed") and item["status"] == "True" for item in conditions):
                break
    finally:
        kubernetes("DELETE", f"{jobs}/{name}", {"propagationPolicy": "Background"})
    return verdict_of(pod) or ("error", f"the test could not run: {blocker_of(pod)}")


def post(sha, state, summary):
    github("POST", f"statuses/{sha}", {
        "context": os.environ["CONTEXT"], "state": state, "description": summary[:140]})


def main():
    found = candidate(datetime.datetime.now(datetime.timezone.utc))
    if not found:
        print("no Silo update to test")
        return
    number, sha, tag = found
    version = tag.split("@")[0]
    print(f"testing Silo {version} from pull request {number} at {sha}")
    post(sha, "pending", f"Starting Silo {version} on a copy of the live database")
    state, summary = run(f"silo-update-test-{sha[:12]}", tag)
    post(sha, state, f"{version}: {summary}")
    print(f"{state}: {summary}")


if __name__ == "__main__":
    try:
        main()
    except Refused as refused:
        sys.exit(str(refused))
