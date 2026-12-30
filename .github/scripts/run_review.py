#!/usr/bin/env python3
"""Run the AI review with `claude -p`, on the API credits first.

The plan's monthly API credits pay for `claude -p` with an API key, and not for
runs that anthropics/claude-code-action starts. When the API key cannot be used
(no credits left, spend limit reached, rejected or not set), the review runs
once more on the subscription and the job shows a warning.

Usage:
  PROMPT=... API_KEY=... SUBSCRIPTION_TOKEN=... run_review.py [--claude PATH] --out FILE -- <claude arguments>

Writes Claude's messages to FILE, one JSON object per line. It prints which
login was used and the run's figures, and the reason when the model never ran.
Nothing the model wrote is printed: it can carry text shaped by the pull
request, and this log is public. Exit status: 0 when a review finished, 1 when
none did.
"""
import argparse
import json
import os
import pathlib
import subprocess
import sys

OWN = ("PROMPT", "API_KEY", "SUBSCRIPTION_TOKEN", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN")


def read_run(path):
    result, model_ran = None, False
    for line in pathlib.Path(path).read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if not isinstance(message, dict):
            continue
        if message.get("type") == "result":
            result = message
        elif message.get("type") == "assistant" and not message.get("error"):
            model_ran = True
    return result, model_ran or bool((result or {}).get("total_cost_usd"))


def review(variable, secret, prompt, command, out):
    env = {name: value for name, value in os.environ.items() if name not in OWN}
    env[variable] = secret
    with open(out, "w", encoding="utf-8") as stream:
        proc = subprocess.run(command, input=prompt, stdout=stream, stderr=subprocess.PIPE, env=env, text=True, encoding="utf-8")
    result, model_ran = read_run(out)
    done = proc.returncode == 0 and result is not None and not result.get("is_error")
    if not done and not model_ran:
        reason = str((result or {}).get("result") or proc.stderr or "none given")
        print("the model never ran:", " ".join(reason.split())[:300])
    return done, model_ran, result or {}


def credits_ran_out(result):
    text = str(result.get("result", "")).lower()
    return "credit balance" in text or "api usage limits" in text


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--claude", default="claude")
    parser.add_argument("--out", required=True)
    parser.add_argument("claude_args", nargs="+")
    args = parser.parse_args(argv)
    prompt = os.environ["PROMPT"]
    command = [args.claude, "-p", "--output-format", "stream-json", "--verbose", *args.claude_args]

    logins = [("API credits", "ANTHROPIC_API_KEY", os.environ.get("API_KEY")),
              ("subscription", "CLAUDE_CODE_OAUTH_TOKEN", os.environ.get("SUBSCRIPTION_TOKEN"))]
    for name, variable, secret in logins:
        if not secret:
            print(f"::warning title=Claude Review::no login for the {name}")
            continue
        done, model_ran, result = review(variable, secret, prompt, command, args.out)
        print(f"login: {name} | finished: {done} | turns: {result.get('num_turns')} | "
              f"estimated cost: ${result.get('total_cost_usd') or 0:.2f}")
        if done:
            return 0
        if model_ran and not credits_ran_out(result):
            return 1
        print(f"::warning title=Claude Review::the {name} could not be used")
    return 1


if __name__ == "__main__":
    sys.exit(main())
