#!/usr/bin/env python3
"""Check a rook-ceph-cluster chart bump for what the diff does not show.

- The HelmRelease sets no Ceph image, so the chart's default decides which Ceph
  version runs. When the chart version changes, a Markdown report shows that
  default before and after.
- The same report lists overridden rules whose upstream definition changed, since
  an override, or a copy of the rule kept in this repo, may now be out of date.
- prometheusRuleOverrides patches the chart's alerts by name, and Helm ignores a
  name the chart does not have. Every such name is a finding, whether or not the
  chart version changes.

It reads the local-cluster rules file, not the external-cluster one.

Usage:
  rook_chart_check.py [--root DIR] [--base REF] [--out FILE|-]

--base is the ref a change will merge into (default origin/main); the comparison
uses its merge base with HEAD. The report is empty when the chart version is
unchanged. Findings print one per line, as error annotations when
$GITHUB_ACTIONS is set. Exit 0 when clean, 1 with findings, 2 when the
manifests, the base or a chart cannot be read. Needs PyYAML, git and helm.
"""
import argparse
import os
import pathlib
import re
import subprocess
import sys
import tarfile
import tempfile
import time

try:
    import yaml
except ImportError:  # pragma: no cover - PyYAML ships on ubuntu-latest
    yaml = None

MARKER = "<!-- rook-chart-check -->"
CLUSTER = "kubernetes/apps/rook-ceph/rook-ceph/cluster"
SOURCE = f"{CLUSTER}/ocirepository.yaml"
RELEASE = f"{CLUSTER}/helmrelease.yaml"
CHART = "rook-ceph-cluster"
VALUES_FILE = f"{CHART}/values.yaml"
RULES_FILE = f"{CHART}/prometheus/localrules.yaml"
PULL_ATTEMPTS = 3
MAJOR_RE = re.compile(r":v?(\d+)(?:\.|\Z)")


class Problem(Exception):
    """Input that makes the result untrustworthy; exit 2."""


def load(text, where):
    try:
        return yaml.safe_load(text)
    except (yaml.YAMLError, ValueError, RecursionError) as exc:
        raise Problem(f"reading {where}: {exc}") from exc


def dig(node, *keys):
    for key in keys:
        node = node.get(key) if isinstance(node, dict) else None
    return node


def git(root, *args):
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    proc = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, env=env)
    if proc.returncode:
        raise Problem(f"git {' '.join(args)}: {proc.stderr.strip()}")
    return proc.stdout


def chart_ref(text, where):
    """(url, tag) of the chart an OCIRepository manifest points at."""
    spec = dig(load(text, where), "spec")
    url, tag = dig(spec, "url"), dig(spec, "ref", "tag")
    if not (isinstance(url, str) and url.startswith("oci://") and isinstance(tag, str)):
        raise Problem(f"{where}: expected an oci:// url and a ref.tag")
    return url, tag


def pull(url, tag, dest):
    """Download the chart archive into dest and return its path."""
    for attempt in range(1, PULL_ATTEMPTS + 1):
        try:
            proc = subprocess.run(["helm", "pull", url, f"--version={tag}", f"--destination={dest}"],
                                  capture_output=True, text=True, timeout=60)
            error = proc.stderr.strip() if proc.returncode else ""
        except subprocess.TimeoutExpired:
            error = "timed out"
        except OSError as exc:
            raise Problem(f"running helm: {exc}") from exc
        if not error:
            break
        if attempt == PULL_ATTEMPTS:
            raise Problem(f"helm pull {url} {tag}: {error}")
        time.sleep(5 * attempt)
    archives = list(pathlib.Path(dest).glob("*.tgz"))
    if len(archives) != 1:
        raise Problem(f"helm pull {url} {tag}: expected one archive, found {len(archives)}")
    return archives[0]


def read_chart(archive):
    """(default Ceph image, {rule name: [definitions]}) of a chart archive."""
    docs = {}
    try:
        with tarfile.open(archive) as tar:
            for name in (VALUES_FILE, RULES_FILE):
                docs[name] = load(tar.extractfile(name).read(), name)
    except (KeyError, AttributeError, OSError, tarfile.TarError) as exc:
        raise Problem(f"reading chart {archive}: {exc}") from exc
    image = [dig(docs[VALUES_FILE], "cephImage", key) for key in ("repository", "tag")]
    if not all(isinstance(part, str) and part for part in image):
        raise Problem(f"{VALUES_FILE} has no cephImage repository and tag")
    rules = {}
    try:
        for group in docs[RULES_FILE]["groups"]:
            for rule in group["rules"]:
                rules.setdefault(rule.get("alert") or rule["record"], []).append(rule)
    except (AttributeError, KeyError, TypeError) as exc:
        raise Problem(f"{RULES_FILE} has an unexpected shape: {exc!r}") from exc
    if not rules:
        raise Problem(f"{RULES_FILE} has no rules")
    return ":".join(image), rules


def fetch(ref):
    with tempfile.TemporaryDirectory() as dest:
        return read_chart(pull(*ref, dest))


def code(value):
    """Chart text is third-party: render it inert in the comment."""
    return "`" + re.sub(r"[^A-Za-z0-9.,/:@_+-]", "?", str(value)) + "`"


def pins_image(values):
    return bool(dig(values, "cephClusterSpec", "cephVersion") or dig(values, "cephImage"))


def redefined(overrides, old_rules, new_rules):
    """(rule name, changed fields) of each overridden rule the two charts define differently."""
    for name in sorted(overrides.keys() & old_rules.keys() & new_rules.keys()):
        old, new = old_rules[name], new_rules[name]
        if old == new:
            continue
        if len(old) != len(new):
            yield name, ["number of rules"]
            continue
        yield name, sorted({field for before, after in zip(old, new)
                            for field in before.keys() | after.keys()
                            if before.get(field) != after.get(field)})


def render(old_tag, new_tag, old_image, new_image, pinned, missing, overrides, drifted):
    lines = [MARKER, "### Rook chart check", "",
             f"| {CHART} | Default Ceph image |", "|---|---|",
             f"| {code(old_tag)} | {code(old_image)} |",
             f"| {code(new_tag)} | {code(new_image)} |", ""]
    if pinned:
        lines.append("The HelmRelease sets its own Ceph image values, so this default may not be "
                     "what runs.")
    elif old_image == new_image:
        lines.append("The default Ceph image does not change.")
    else:
        lines.append("**Merging this changes the Ceph version:** the HelmRelease sets no image, so "
                     "Rook rolls every Ceph daemon to the new default.")
        old_major, new_major = (int(found[1]) if found else None
                                for found in map(MAJOR_RE.search, (old_image, new_image)))
        if old_major is None or new_major is None:
            lines += ["", "The check cannot tell whether this is a Ceph major version change."]
        elif new_major < old_major:
            lines += ["", "**This takes Ceph back a major version, which Ceph does not support.**"]
        elif new_major > old_major:
            lines += ["", "**This is a Ceph major version upgrade.** Ceph does not support going "
                      "back to an older major, so reverting this PR is not a rollback."]
    lines.append("")
    if missing:
        lines += ["**Alert overrides with no matching rule in the new chart:** "
                  + ", ".join(map(code, missing)) + ". Helm ignores them, so a renamed rule "
                  "comes back without its override."]
    else:
        lines += [f"All {len(overrides)} alert overrides still match a rule in the new chart."]
    if drifted:
        lines += ["", "**Overridden rules that changed upstream:** check that the override, or this "
                  "repo's copy of the rule, is still needed and still right.", ""]
        lines += [f"- {code(name)}: {', '.join(map(code, fields))}" for name, fields in drifted]
    return "\n".join(lines) + "\n"


def annotate(name, text, tag):
    line = next((number for number, content in enumerate(text.splitlines(), 1)
                 if content.strip().strip("\"'").startswith(f"{name}:")), 1)
    message = f"prometheusRuleOverrides names {name}, which {CHART} {tag} does not have"
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return f"{RELEASE}:{line}: {message}"
    message = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    return f"::error file={RELEASE},line={line}::{message}"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", default=".", help="repo root (default: cwd)")
    ap.add_argument("--base", default="origin/main", help="ref the change merges into")
    ap.add_argument("--out", default="-", help="report file, or - for stdout")
    args = ap.parse_args(argv)
    if yaml is None:
        print("error: PyYAML is required", file=sys.stderr)
        return 2
    root = pathlib.Path(args.root)
    try:
        try:
            source, release = ((root / rel).read_text(encoding="utf-8") for rel in (SOURCE, RELEASE))
        except (OSError, UnicodeDecodeError) as exc:
            raise Problem(f"reading the Rook manifests: {exc}") from exc
        new_ref = chart_ref(source, SOURCE)
        commit = git(root, "merge-base", "HEAD", args.base).strip()
        old_ref = chart_ref(git(root, "show", f"{commit}:{SOURCE}"), f"{SOURCE} on the base")
        values = dig(load(release, RELEASE), "spec", "values")
        overrides = dig(values, "monitoring", "prometheusRuleOverrides") or {}
        if not isinstance(overrides, dict):
            raise Problem(f"{RELEASE}: prometheusRuleOverrides is not a mapping")
        new_image, rules = fetch(new_ref)
        missing = sorted(str(name) for name in overrides if name not in rules)
        report = ""
        if new_ref != old_ref:
            old_image, old_rules = fetch(old_ref)
            report = render(old_ref[1], new_ref[1], old_image, new_image, pins_image(values),
                            missing, overrides, list(redefined(overrides, old_rules, rules)))
    except Problem as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.out == "-":
        sys.stdout.write(report)
    else:
        pathlib.Path(args.out).write_text(report, encoding="utf-8")
    for name in missing:
        print(annotate(name, release, new_ref[1]))
    print(f"{CHART} {new_ref[1]}: Ceph {new_image}, {len(rules)} rules, "
          f"{len(overrides)} overrides, {len(missing)} findings", file=sys.stderr)
    return 1 if missing else 0


if __name__ == "__main__":
    sys.exit(main())
