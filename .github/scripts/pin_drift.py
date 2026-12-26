#!/usr/bin/env python3
"""Report tool pins that lag upstream and Renovate holds nobody has reviewed.

Renovate drops a pin silently when its lookup breaks: a tool with prefixed
release tags just never gets a PR. A hold in .renovaterc.json5 has no expiry
field, so it outlives its reason just as silently. This script reports:

- pins behind upstream, where the first newer release is older than --min-age
  days. Pins come from .mise/config.toml, the github-releases custom managers in
  .renovaterc.json5 and `# renovate: datasource=github-releases` annotations
  under infrastructure/;
- 1Password CLI versions in workflows that differ from the Dockerfile's;
- pins it cannot check, so a lookup that broke here is not silent either;
- holds (a packageRules entry with allowedVersions or enabled: false, and
  ignoreDeps) with no entry in renovate-holds.yaml, or past their review_by;
- renovate-holds.yaml entries that match no hold.

Holds inherited from shared presets are not visible to it.

Usage:
  pin_drift.py [--root DIR] [--holds FILE] [--min-age DAYS] [--out FILE|-]

Prints a Markdown report, empty when there is nothing to review. Report-only:
exit 0 with or without findings; exit 2 when an input is malformed or GitHub
cannot be reached. Reads GH_TOKEN for the API rate limit. Needs PyYAML and
Python 3.11.
"""
import argparse
import datetime
import json
import os
import pathlib
import re
import sys
import time
import tomllib
import urllib.error
import urllib.request

try:
    import yaml
except ImportError:  # pragma: no cover - PyYAML ships on ubuntu-latest
    yaml = None

HERE = pathlib.Path(__file__).resolve().parent
MARKER = "<!-- pin-drift -->"
API = "https://api.github.com"
PAGE_SIZE = 100
MAX_PAGES = 10

# Tool name to (GitHub repository, tag prefix), where the name alone is not enough.
UPSTREAM = {
    "aqua:jqlang/jq": ("jqlang/jq", "jq-"),
    "aqua:kubernetes-sigs/kustomize": ("kubernetes-sigs/kustomize", "kustomize/"),
    "aqua:kubernetes/kubectl": ("kubernetes/kubernetes", ""),
    "aqua:oxc-project/oxc/oxfmt": ("oxc-project/oxc", "oxfmt_"),
    "just": ("casey/just", ""),
}
SLUG_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
VERSION_RE = re.compile(r"v?(\d+(?:\.\d+)+)\Z")
ANNOTATION_RE = re.compile(
    r"#\s*renovate:[^\n]*\bdatasource=github-releases\b[^\n]*\bdepName=(\S+)[^\n]*\n"
    r"\s*[\w-]+:\s*[\"']?([^\s\"'#]+)")
OP_IMAGE_RE = re.compile(r"^FROM\s+\S*1password/op:([^\s@]+)", re.M)
JSON5_TOKEN_RE = re.compile(
    r"""(?P<skip>\s+|//[^\n]*|/\*.*?\*/)
      | (?P<double>"(?:[^"\\\n]|\\.)*")
      | (?P<comma>,)
      | (?P<punct>[{}\[\]:])
      | (?P<number>-?\d+(?:\.\d+)?(?![\w.]))
      | (?P<word>[A-Za-z_$][\w$]*)""", re.X | re.S)


class Problem(Exception):
    """Input that makes the report untrustworthy; exit 2."""


def parse_json5(text):
    """The JSON5 subset Renovate configs here use: comments, bare keys, trailing commas."""
    out, pos, comma = [], 0, False
    while pos < len(text):
        m = JSON5_TOKEN_RE.match(text, pos)
        if not m:
            line = text.count("\n", 0, pos) + 1
            raise Problem(f"JSON5 line {line}: unsupported syntax")
        pos, kind, token = m.end(), m.lastgroup, m.group()
        if kind == "skip":
            continue
        if kind == "comma":
            if comma:
                out.append(",")
            comma = True
            continue
        if comma and token not in "}]":
            out.append(",")
        comma = False
        if kind == "word" and token not in ("true", "false", "null"):
            token = json.dumps(token)
        out.append(token)
    try:
        return json.loads(" ".join(out))
    except ValueError as exc:
        raise Problem(f"JSON5: {exc}") from exc


def read(path):
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise Problem(f"reading {path.name}: {exc}") from exc


def version_key(text):
    """'v1.2.3' as (1, 2, 3) with trailing zeros dropped, or None."""
    m = VERSION_RE.match(text)
    if not m:
        return None
    parts = [int(p) for p in m.group(1).split(".")]
    while parts and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


# --------------------------------------------------------------------------
# pins

def upstream_of(tool):
    if tool in UPSTREAM:
        return UPSTREAM[tool]
    slug = tool.split(":", 1)[-1]
    return (slug, "") if SLUG_RE.match(slug) else None


def mise_pins(root):
    path = root / ".mise" / "config.toml"
    try:
        tools = tomllib.loads(read(path)).get("tools", {})
    except tomllib.TOMLDecodeError as exc:
        raise Problem(f"{path.name}: {exc}") from exc
    for tool, value in tools.items():
        version = value.get("version") if isinstance(value, dict) else value
        yield tool, str(version), ".mise/config.toml"


def custom_manager_pins(root, config):
    for manager in config.get("customManagers", []):
        if manager.get("datasourceTemplate") != "github-releases":
            continue
        name = manager["depNameTemplate"]
        for rel in manager["managerFilePatterns"]:
            text, versions = read(root / rel), []
            for pattern in manager["matchStrings"]:
                versions += [m.group("currentValue") for m in
                             re.finditer(pattern.replace("(?<", "(?P<"), text)]
            for version in versions or ["(no match)"]:
                yield name, version, rel


def annotated_pins(root):
    for path in sorted((root / "infrastructure").rglob("*.yaml")):
        for name, version in ANNOTATION_RE.findall(read(path)):
            yield name, version, path.relative_to(root).as_posix()


def op_mismatches(root):
    """Workflow 1Password CLI versions that differ from the Dockerfile's."""
    m = OP_IMAGE_RE.search(read(root / "infrastructure" / "Dockerfile"))
    if not m:
        raise Problem("infrastructure/Dockerfile: no 1password/op image")
    rows = []
    for path in sorted((root / ".github" / "workflows").glob("*.yaml")):
        jobs = (yaml.safe_load(read(path)) or {}).get("jobs") or {}
        found = {str((step.get("with") or {}).get("version", "unpinned"))
                 for job in jobs.values() for step in job.get("steps") or []
                 if str(step.get("uses", "")).startswith("1password/load-secrets-action@")}
        rows += [(path.name, version, m.group(1)) for version in sorted(found - {m.group(1)})]
    return rows


def get_page(slug, page):
    """One page of a repository's releases, or None if the repository is gone."""
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "pin-drift"}
    if os.environ.get("GH_TOKEN"):
        headers["Authorization"] = f"Bearer {os.environ['GH_TOKEN']}"
    req = urllib.request.Request(
        f"{API}/repos/{slug}/releases?per_page={PAGE_SIZE}&page={page}", headers=headers)
    for attempt in (1, 2, 3):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return None
            error = exc
        except (OSError, ValueError) as exc:
            error = exc
        if attempt < 3:
            time.sleep(5 * attempt)
    raise Problem(f"fetching {slug} releases: {error}")


def fetch_versions(slug, prefix, pinned):
    """({version key: (version, published date)}, complete), or None if the repo is gone.

    Reads back to the pinned version, so the first release it missed is in the result.
    complete is False when MAX_PAGES ran out before that.
    """
    versions = {}
    for page in range(1, MAX_PAGES + 1):
        releases = get_page(slug, page)
        if releases is None:
            return None
        for release in releases:
            tag = release["tag_name"]
            key = version_key(tag[len(prefix):]) if tag.startswith(prefix) else None
            if key is not None and not release["draft"] and not release["prerelease"]:
                versions[key] = (tag[len(prefix):],
                                 datetime.date.fromisoformat(release["published_at"][:10]))
        if pinned in versions or len(releases) < PAGE_SIZE:
            return versions, True
    return versions, False


def check_pins(pins, today, min_age):
    """(lagging rows, unchecked rows) for [(name, version, file)]."""
    lagging, unchecked = [], []
    for name, version, path in pins:
        upstream, pinned = upstream_of(name), version_key(version)
        if upstream is None or pinned is None:
            why = "no GitHub repository known" if upstream is None else "version not parseable"
            unchecked.append((name, version, path, why))
            continue
        fetched = fetch_versions(*upstream, pinned)
        if fetched is None:
            unchecked.append((name, version, path, "repository not found"))
            continue
        versions, complete = fetched
        if not versions:
            unchecked.append((name, version, path, "no release tag matches"))
            continue
        newer = [date for key, (_, date) in versions.items() if key > pinned]
        if newer and (today - min(newer)).days > min_age:
            lagging.append((name, version, versions[max(versions)][0],
                            (today - min(newer)).days, path))
        elif not complete:
            unchecked.append((name, version, path, "pinned release not found upstream"))
    return lagging, unchecked


# --------------------------------------------------------------------------
# holds

def holds_in(config):
    """[(names, allowed)] for every hold in a parsed Renovate config."""
    holds = [([dep], "ignored") for dep in config.get("ignoreDeps", [])]
    for rule in config.get("packageRules", []):
        allowed = "disabled" if rule.get("enabled") is False else rule.get("allowedVersions")
        if allowed is None:
            continue
        names = next((rule[k] for k in ("matchPackageNames", "matchDepNames", "matchFileNames",
                                        "matchManagers") if rule.get(k)), ["*"])
        holds.append((names, allowed))
    return holds


def load_reviews(path):
    try:
        data = yaml.safe_load(read(path))
    except (yaml.YAMLError, ValueError) as exc:
        raise Problem(f"{path.name}: {exc}") from exc
    entries = data.get("holds") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise Problem(f"{path.name}: expected a mapping with a holds list")
    for i, entry in enumerate(entries):
        if not isinstance(entry, dict) or not all(
                isinstance(entry.get(k), str) and entry[k].strip()
                for k in ("package", "allowed", "reason")):
            raise Problem(f"{path.name}: holds[{i}] needs package, allowed and reason")
        review_by = entry.get("review_by")
        if review_by != "never" and type(review_by) is not datetime.date:
            raise Problem(f"{path.name}: holds[{i}] needs review_by: a YYYY-MM-DD date or never")
    return entries


def check_holds(holds, reviews, today):
    """(holds with no entry, entries due for review, entries matching no hold)."""
    missing, due, used = [], [], set()
    for names, allowed in holds:
        i = next((i for i, r in enumerate(reviews)
                  if r["package"] in names and r["allowed"] == allowed), None)
        if i is None:
            missing.append((names[0], allowed))
            continue
        used.add(i)
        if reviews[i]["review_by"] != "never" and reviews[i]["review_by"] <= today:
            due.append(reviews[i])
    return missing, due, [r for i, r in enumerate(reviews) if i not in used]


# --------------------------------------------------------------------------
# report

def code(value):
    return "`" + re.sub(r"[`|\r\n]", "?", str(value)) + "`"


def table(header, rows):
    lines = [f"| {' | '.join(header)} |", "|" + "---|" * len(header)]
    return lines + [f"| {' | '.join(row)} |" for row in rows] + [""]


def render(lagging, unchecked, op_rows, missing, due, unused, min_age):
    out = []
    if lagging:
        out += [f"### Pins behind upstream for more than {min_age} days", "",
                "Either Renovate's PR is waiting or Renovate cannot see the release.", ""]
        out += table(["Pin", "Pinned", "Latest", "Days behind", "File"],
                     [[code(n), code(v), code(new), str(days), code(p)]
                      for n, v, new, days, p in lagging])
    if op_rows:
        out += ["### 1Password CLI pins that differ from infrastructure/Dockerfile", ""]
        out += table(["Workflow", "Pinned", "Dockerfile"], [map(code, r) for r in op_rows])
    if unchecked:
        out += ["### Pins this check could not look up", ""]
        out += table(["Pin", "Pinned", "File", "Why"],
                     [[code(n), code(v), code(p), why] for n, v, p, why in unchecked])
    if due:
        out += ["### Renovate holds due for review", "",
                "Lift the hold, or move `review_by` in `.github/scripts/renovate-holds.yaml`.", ""]
        out += table(["Package", "Hold", "Review by", "Reason"],
                     [[code(r["package"]), code(r["allowed"]), str(r["review_by"]),
                       code(r["reason"])] for r in due])
    if missing:
        out += ["### Renovate holds with no review date", "",
                "Add each to `.github/scripts/renovate-holds.yaml`.", ""]
        out += table(["Package", "Hold"], [map(code, r) for r in missing])
    if unused:
        out += ["### Review entries that match no hold", "",
                "The hold was lifted or changed: remove or update the entry.", ""]
        out += table(["Package", "Hold"], [[code(r["package"]), code(r["allowed"])]
                                           for r in unused])
    if not out:
        return ""
    return "\n".join([MARKER, "Report-only, refreshed by `.github/workflows/pin-drift.yaml`.",
                      "", *out])


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", default=".", help="repo root (default: cwd)")
    ap.add_argument("--holds", default=str(HERE / "renovate-holds.yaml"))
    ap.add_argument("--min-age", type=int, default=14, metavar="DAYS")
    ap.add_argument("--out", default="-", help="report file, or - for stdout")
    args = ap.parse_args(argv)
    if yaml is None:
        print("error: PyYAML is required", file=sys.stderr)
        return 2
    today = datetime.datetime.now(datetime.timezone.utc).date()
    try:
        root = pathlib.Path(args.root).resolve()
        config = parse_json5(read(root / ".renovaterc.json5"))
        pins = [*mise_pins(root), *custom_manager_pins(root, config), *annotated_pins(root)]
        holds = holds_in(config)
        hold_rows = check_holds(holds, load_reviews(pathlib.Path(args.holds)), today)
        op_rows = op_mismatches(root)
        lagging, unchecked = check_pins(pins, today, args.min_age)
    except Problem as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    summary = (f"pin-drift: {len(pins)} pins, {len(lagging)} lagging, {len(unchecked)} unchecked, "
               f"{len(op_rows)} 1Password CLI mismatches; {len(holds)} holds, "
               f"{len(hold_rows[1])} due, {len(hold_rows[0])} without a date, "
               f"{len(hold_rows[2])} unused entries\n")
    sys.stderr.write(summary)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as fh:
            fh.write(summary + "\n")

    report = render(lagging, unchecked, op_rows, *hold_rows, args.min_age)
    if args.out == "-":
        sys.stdout.write(report)
    else:
        pathlib.Path(args.out).write_text(report, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
