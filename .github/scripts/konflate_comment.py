#!/usr/bin/env python3
"""Fetch konflate's comment on a pull request for the AI review to read.

Anyone can comment on a public pull request, and a login or a comment's text
can be imitated. So this takes only a comment that one of --app-id posted as
itself and that starts with konflate's marker for this pull request. A comment
an App posts for a person carries the App's ID too, but its author is that
person, not a bot. It waits for the comment to name the head commit, because
konflate edits one comment in place after each render.

Usage:
  konflate_comment.py --repo owner/name --pr N --head SHA --app-id ID [--app-id ID] --out FILE [--wait SECONDS]

Needs only the stdlib and `gh` (authenticated via GH_TOKEN). Advisory, never a
gate: when there is no such comment the file says so, and the exit status is 0
unless arguments are bad.
"""
import argparse
import json
import pathlib
import subprocess
import sys
import time

INTERVAL = 10


def fetch(repo, pr):
    proc = subprocess.run(
        ["gh", "api", "--paginate", "--slurp", f"repos/{repo}/issues/{pr}/comments?per_page=100"],
        capture_output=True, text=True, timeout=60)
    if proc.returncode:
        raise RuntimeError(proc.stderr.strip()[:300] or "gh api failed")
    return [comment for page in json.loads(proc.stdout) for comment in page]


def pick(comments, pr, app_ids):
    marker = f"<!-- konflate:pr-{pr} -->"
    found = [c for c in comments
             if (c.get("user") or {}).get("type") == "Bot"
             and (c.get("performed_via_github_app") or {}).get("id") in app_ids
             and (c.get("body") or "").startswith(marker)]
    return max(found, key=lambda c: c.get("updated_at") or "", default=None)


def names_head(comment, head):
    return f"rendered `{head[:7]}`" in comment["body"]


def report(comment, head, error):
    if comment is None:
        why = f" ({error})" if error else ""
        return f"NO KONFLATE COMMENT{why}. The rendered impact is unverified.\n"
    state = "names the head commit" if names_head(comment, head) else "does NOT name the head commit: the rendered impact is unverified"
    return (f"konflate's comment, posted by its GitHub App. It {state} (`{head[:7]}`).\n\n"
            f"--- comment ---\n{comment['body']}\n")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--pr", required=True, type=int)
    parser.add_argument("--head", required=True)
    parser.add_argument("--app-id", required=True, type=int, action="append")
    parser.add_argument("--out", required=True)
    parser.add_argument("--wait", type=int, default=0)
    args = parser.parse_args(argv)

    deadline = time.monotonic() + args.wait
    comment = error = None
    while True:
        try:
            comment, error = pick(fetch(args.repo, args.pr), args.pr, set(args.app_id)) or comment, None
        except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired) as exc:
            error = f"{type(exc).__name__}: {exc}"
        if (comment and names_head(comment, args.head)) or time.monotonic() >= deadline:
            break
        time.sleep(INTERVAL)

    text = report(comment, args.head, error)
    out = pathlib.Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    print(text.splitlines()[0])
    return 0


if __name__ == "__main__":
    sys.exit(main())
