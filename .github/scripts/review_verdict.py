#!/usr/bin/env python3
"""Fail when the AI review that just ran asks for changes before the merge.

Usage:
  review_verdict.py FILE

FILE is what run_review.py wrote. Only the comments Claude posted in that run
count, as the `gh pr comment` commands in it; comments on the pull request can
come from others. Exit status: 1 when a posted verdict starts with "Changes
required before merge", 0 for every other verdict and for one that is missing,
malformed or unreadable. The log gets fixed text only, never the review's: the
pull request can shape that, and this log is public.
"""
import json
import pathlib
import re
import sys

POSTED_RE = re.compile(r"\bgh pr comment\s.*?\*\*Verdict\*\*:[ \t]*([^\n]*)", re.S)
HOLD = "changes required before merge"


def commands(path):
    """Every shell command that Claude ran."""
    for line in pathlib.Path(path).read_text(encoding="utf-8", errors="replace").split("\n"):
        try:
            message = json.loads(line)
            if message["type"] != "assistant":
                continue
            found = [block["input"]["command"] for block in message["message"]["content"]
                     if block["type"] == "tool_use" and block["name"] == "Bash"]
        except (ValueError, KeyError, TypeError):
            continue
        yield from map(str, found)


def asks_for_changes(command):
    """Whether it posts such a verdict. A comment's first verdict is its own; a later one is a quote."""
    verdict = POSTED_RE.search(command)
    return bool(verdict) and verdict.group(1).lower().startswith(HOLD)


def main(argv=None):
    path, = sys.argv[1:] if argv is None else argv
    try:
        held = any(map(asks_for_changes, commands(path)))
    except OSError:
        held = False
    if held:
        print("::error title=Claude Review::The review asks for changes before this merges. "
              "Read its comment, then fix the pull request or merge it by hand.")
        return 1
    print("No review posted in this run asks for changes.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
