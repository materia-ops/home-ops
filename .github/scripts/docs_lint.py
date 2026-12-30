#!/usr/bin/env python3
"""Fail when a change leaves the docs naming something the repository does not have.

Every check_* function holds one assertion. Its docstring says what the mistake
costs. They read every tracked Markdown file and compare names only: whether a
sentence is true is for a reader.

Usage:
  docs_lint.py [--root DIR] [--base REF]

With --base, a finding that REF's tree has too is printed as a warning and does
not fail the run, so a change answers only for what it breaks itself. Without
it every finding fails. Prints one line per finding, as an annotation when
$GITHUB_ACTIONS is set. Exit 0 when clean, 1 with findings that count, 2 when a
tree or the exceptions cannot be read. Needs git and PyYAML.

A name that a doc uses on purpose goes into docs-lint-allow.yaml, next to this
script, with its reason. An entry that matches nothing is a finding too.
"""
import argparse
import io
import os
import pathlib
import posixpath
import re
import subprocess
import sys
import tarfile

try:
    import yaml
except ImportError:  # pragma: no cover - PyYAML ships on ubuntu-latest
    yaml = None

ALLOW = ".github/scripts/docs-lint-allow.yaml"
WORKFLOWS = ".github/workflows/"
CICD = "docs/cicd.md"
STRUCTURE = "docs/repo-structure.md"
COMPONENTS = "kubernetes/components/"
PLAYBOOK = "infrastructure/playbook.yaml"
BOOTSTRAP_CRDS = "bootstrap/helmfile/crds.yaml"
NOT_SOURCE = (ALLOW, ".github/scripts/tests/")
OLD_ORG = "github.com/Malpractis"

FENCE_RE = re.compile(r"^([ \t]*)(`{3,}|~{3,}).*?^[ \t]*\2[ \t]*$", re.M | re.S)
CODE_RE = re.compile(r"(?<!`)`((?:(?!\n[ \t]*\n)[^`])+)`(?!`)")
BOLD_RE = re.compile(r"\*\*([^*]+)\*\*")
LINK_RE = re.compile(r"\]\(([^()\s]+)\)")
HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t]*$", re.M)
WORD_RE = re.compile(r"\w+")
ALERT_RE = re.compile(r"(?:[A-Z][a-z0-9]+){2,}[A-Z]*")
FILE_RE = re.compile(r"\.(?:cfg|conf|j2|json5?|just|lua|md|py|sh|toml|txt|ya?ml)\Z")
JOB_RE = re.compile(r"(.+?)(?: - | \()")
JUST_MOD_RE = re.compile(r"^mod[ \t]+([\w-]+)[ \t]+[\"']([^\"']+)", re.M)
QUOTED_RE = re.compile(r"\"[^\"\n]*\"|'[^'\n]*'")
RECIPE_RE = re.compile(r"^@?([a-z][\w-]*)((?:[ \t]+[+*]?[\w-]+(?:=\S*)?)*)[ \t]*:(?!=)", re.M)


class Problem(Exception):
    """Input that makes the result untrustworthy; exit 2."""


class Tree:
    """One version of the repository, from {path: bytes} of its tracked files."""

    def __init__(self, files):
        self.files = files
        self.paths = set(files)
        for path in files:
            while path := posixpath.dirname(path):
                self.paths.add(path)
        self.docs = {path: raw.decode("utf-8").replace("\r\n", "\n")
                     for path, raw in sorted(files.items()) if path.lower().endswith(".md")}
        if not self.docs:
            raise Problem("no Markdown files found")
        self.words = set()
        for path, raw in files.items():
            if path not in self.docs and not path.startswith(NOT_SOURCE):
                self.words.update(WORD_RE.findall(raw.decode("utf-8", "ignore")))

    def text(self, path):
        return self.files.get(path, b"").decode("utf-8")

    def load(self, path):
        try:
            return yaml.safe_load(self.text(path))
        except yaml.YAMLError as exc:
            raise Problem(f"reading {path}: {exc}") from exc

    def prose(self):
        """(path, text) of each doc with its fenced blocks blanked, line numbers kept."""
        for path, text in self.docs.items():
            yield path, FENCE_RE.sub(lambda match: "\n" * match.group().count("\n"), text)

    def spans(self, bold=False):
        """(place, text on one line) of every inline code span, and with bold of every bold one."""
        for path, text in self.prose():
            matches = [*CODE_RE.finditer(text), *(BOLD_RE.finditer(without_code(text)) if bold else ())]
            for match in matches:
                yield place(path, text, match), " ".join(match.group(1).split())

    def workflows(self):
        """{file name: workflow} of every GitHub Actions workflow."""
        return {posixpath.basename(path): self.load(path) for path in sorted(self.files)
                if path.startswith(WORKFLOWS) and path.endswith((".yaml", ".yml"))}


def without_code(text):
    """The text with each inline code span blanked, so that what is in one is no markup; same length."""
    return CODE_RE.sub(lambda code: "x" * len(code.group()), text)


def place(path, text, match):
    line = text.count("\n", 0, match.start()) + 1
    return f"{path}:{line}"


def slugs(text):
    """The anchors GitHub gives the headings of a doc."""
    seen, found = {}, set()
    for _, title in HEADING_RE.findall(FENCE_RE.sub("", text)):
        title = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", title)
        slug = re.sub(r"[^\w\- ]", "", title.lower()).replace(" ", "-")
        count = seen[slug] = seen.get(slug, -1) + 1
        found.add(f"{slug}-{count}" if count else slug)
    return found


def check_links(tree):
    """A renamed heading or file leaves a link that opens the wrong place, or nothing."""
    for path, text in tree.prose():
        for match in LINK_RE.finditer(without_code(text)):
            target, _, anchor = match.group(1).partition("#")
            if ":" in target:
                continue
            linked = posixpath.normpath(posixpath.join(posixpath.dirname(path), target)) if target else path
            if linked not in tree.paths and linked != ".":
                yield place(path, text, match), match.group(1), "is a link to a file that does not exist"
            elif anchor and linked in tree.docs and anchor not in slugs(tree.docs[linked]):
                yield place(path, text, match), match.group(1), "is a link to a heading that does not exist"


def spelled_out(name):
    """The paths that a path with {a,b} in it stands for."""
    match = re.search(r"\{([^{}]*)\}", name)
    if not match:
        return [name]
    return [path for part in match.group(1).split(",")
            for path in spelled_out(name[:match.start()] + part + name[match.end():])]


def check_paths(tree):
    """A path that moved sends the reader, or an agent, to a file that is not there.

    A path counts when it starts at the root of the repository or with a dot directory. One
    that starts lower down counts when it ends like a file or a directory and some directory
    has its first name. <placeholder>, * and ** match anything.
    """
    top = {path for path in tree.paths if "/" not in path}
    folders = {posixpath.basename(path) for path in tree.paths - tree.files.keys()}
    listing = "\n".join(sorted(tree.paths))
    for where, code in tree.spans():
        if "/" not in code or re.search(r"[\s:]", code):
            continue
        for name in spelled_out(code):
            first = name.removeprefix("./").partition("/")[0]
            rooted = first in top or re.match(r"\.\w", first)
            if not rooted and not (first in folders and (name.endswith("/") or FILE_RE.search(name))):
                continue
            pattern = re.escape(re.sub(r"<[^<>]*>", "*", name.removeprefix("./").rstrip("/")))
            pattern = pattern.replace(r"\*\*", ".*").replace(r"\*", "[^/]*")
            if not re.search(rf"^{'' if rooted else '(?:.*/)?'}{pattern}$", listing, re.M):
                yield where, name, "is a path that does not exist"


def recipes(tree):
    """{module: {recipe: parameters}} of the justfiles, the root's own under ""."""
    root = tree.text(".justfile")
    modules = {"": root, **{name: tree.text(f"{folder}/mod.just") for name, folder in JUST_MOD_RE.findall(root)}}
    return {module: {name: set(re.findall(r"[+*]?([\w-]+)(?:=\S*)?", parameters))
                     for name, parameters in RECIPE_RE.findall(QUOTED_RE.sub("x", text))}
            for module, text in modules.items()}


def commands(tree):
    """(place, words) of every just command in a code span or on a line of a fenced block."""
    for where, code in tree.spans():
        yield where, code.split()
    for path, text in tree.docs.items():
        for block in FENCE_RE.finditer(text):
            first = text.count("\n", 0, block.start()) + 1
            for number, line in enumerate(block.group().split("\n"), first):
                yield f"{path}:{number}", re.sub(r"(^|\s)#.*", "", line).split()


def check_just_recipes(tree):
    """A runbook's command fails, or takes name=value as a plain word and quietly does less."""
    known = recipes(tree)
    for where, words in commands(tree):
        if words[:1] != ["just"] or not all(re.match(r"[a-z]", word) for word in words[1:2]):
            continue
        module, names = "", words[1:]
        if names and names[0] in known:
            module, names = names[0], names[1:]
        if not names or not re.fullmatch(r"[a-z][\w-]*", names[0]):
            continue
        command = " ".join(filter(None, ("just", module, names[0])))
        if names[0] not in known[module]:
            yield where, command, "is not a recipe"
            continue
        for word in names[1:]:
            parameter, equals, _ = word.partition("=")
            if equals and parameter in known[module][names[0]]:
                yield where, f"{command} {word}", f"passes {parameter} by name, but just takes it by position"


def check_job_names(tree):
    """A reader looks for a check on the pull request that has another name there.

    GitHub shows a job of a called workflow as "<calling job> / <its own name>". Only the
    calling job is compared, because the called workflow can live in another repository.
    """
    workflows = tree.workflows().values()
    names = {str(job["name"]) for workflow in workflows for job in workflow.get("jobs", {}).values() if "name" in job}
    names |= {str(workflow.get("name")) for workflow in workflows}
    heads = {match.group(1) for match in map(JOB_RE.match, names) if match}
    for where, name in tree.spans(bold=True):
        name = name.partition(" / ")[0]
        match = JOB_RE.match(name)
        if match and match.group(1) in heads and name not in names:
            yield where, name, "is not the name of a workflow or a job"


def check_alerts(tree):
    """A runbook for an alert that was renamed or removed waits for a page that never comes.

    Every CamelCase name in a code span counts, so Kubernetes kinds are checked as well.
    """
    for where, code in tree.spans():
        if ALERT_RE.fullmatch(code) and code not in tree.words:
            yield where, code, "is an alert or a kind that appears in no file but the docs"


def section(text, start):
    """The text below the heading that starts with start, or the one line if it is no heading."""
    match = re.search(rf"^{re.escape(start)}.*$", text, re.M)
    if not match:
        return None
    if not start.startswith("#"):
        return match.group()
    level = len(start) - len(start.lstrip("#"))
    end = re.search(rf"^#{{1,{level}}} ", text[match.end():], re.M)
    return text[match.end():][:end.start() if end else None]


def mirrored_lists(tree):
    """(doc, where its list starts, which lines name items, kind of item, [ways to name each])."""
    yield CICD, "## Workflows in this repo", r"^#.*", "workflow", [[f"`{name}`"] for name in tree.workflows()]
    components = [posixpath.dirname(path).removeprefix(COMPONENTS) for path in sorted(tree.files)
                  if path.startswith(COMPONENTS) and path.endswith("/kustomization.yaml")]
    yield (STRUCTURE, "## Components", r"^.*", "component",
           [[f"`{name}`", f"`{name.partition('/')[0]}`"] for name in components])
    plays = [tag for play in tree.load(PLAYBOOK) or [] for tag in play.get("tags", [])]
    yield (STRUCTURE, "| [`infrastructure/`]", r"^.*", "Ansible play",
           [[tag, tag.replace("_", " ")] for tag in plays])
    releases = (tree.load(BOOTSTRAP_CRDS) or {}).get("releases", [])
    yield "docs/bootstrap.md", "### 4. `base`", r"^.*", "CRD release", [[release["name"]] for release in releases]


def check_lists(tree):
    """A list that reads as complete misses what was added after it was written."""
    docs = dict(tree.prose())
    for path, start, lines, kind, entries in mirrored_lists(tree):
        text = section(docs.get(path, ""), start)
        if text is None:
            yield path, start, "starts a list that this check compares; update the check if it moved"
            continue
        text = "\n".join(re.findall(lines, text, re.M)).lower()
        for ways in entries:
            if not any(way.lower() in text for way in ways):
                yield path, ways[0].strip("`"), f"({kind}) is missing from the list that starts at {start!r}"


def check_old_org(tree):
    """The org moved to materia-ops; cicd.md keeps the old links as history."""
    for path, text in tree.docs.items():
        for match in re.finditer(re.escape(OLD_ORG), text):
            if path != CICD:
                yield place(path, text, match), OLD_ORG, "is the old address of the org, now materia-ops"


CHECKS = (
    check_links,
    check_paths,
    check_just_recipes,
    check_job_names,
    check_alerts,
    check_lists,
    check_old_org,
)


def git(root, *args):
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    proc = subprocess.run(["git", "-C", str(root), *args], capture_output=True, env=env)
    if proc.returncode:
        raise Problem(f"git {' '.join(args)}: {proc.stderr.decode(errors='replace').strip()}")
    return proc.stdout


def working_tree(root):
    names = git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard").decode().split("\0")
    return Tree({name: (root / name).read_bytes() for name in names if name and (root / name).is_file()})


def tree_at(root, ref):
    with tarfile.open(fileobj=io.BytesIO(git(root, "archive", "--format=tar", ref))) as archive:
        return Tree({entry.name: archive.extractfile(entry).read() for entry in archive if entry.isfile()})


def load_allow(tree):
    """{name: reason} of the tree's own exceptions, none when it has no such file."""
    if ALLOW not in tree.files:
        return {}
    try:
        return {entry["name"]: entry["reason"] for entry in tree.load(ALLOW)["allow"]}
    except (KeyError, TypeError) as exc:
        raise Problem(f"{ALLOW} needs an allow list whose entries have a name and a reason: {exc!r}") from exc


def findings(tree):
    """{(path, message): place} without the allowed names; the line number is no part of the key."""
    allow = load_allow(tree)
    found, unused = {}, set(allow)
    for check in CHECKS:
        for where, name, message in check(tree):
            if name in allow:
                unused.discard(name)
            else:
                text = f"[{check.__name__.removeprefix('check_')}] {name} {message}"
                found.setdefault((where.partition(":")[0], text), where)
    for name in sorted(unused):
        found[ALLOW, f"[allow] {name} is no exception any more; remove its entry"] = ALLOW
    return found


def report(where, text, level):
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return f"{level}: {where}: {text}"
    path, _, line = where.partition(":")
    text = text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    return f"::{level} file={path}{f',line={line}' if line else ''}::{where}: {text}"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", default=".", type=pathlib.Path, help="repo root (default: cwd)")
    ap.add_argument("--base", help="ref whose findings do not count (default: all count)")
    args = ap.parse_args(argv)
    if yaml is None:
        print("error: PyYAML is required", file=sys.stderr)
        return 2
    try:
        tree = working_tree(args.root)
        found = findings(tree)
        old = findings(tree_at(args.root, args.base)) if args.base else {}
    except Problem as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    new = found.keys() - old.keys()
    for key, where in found.items():
        print(report(where, key[1], "error" if key in new else "warning"))
    print(f"{len(CHECKS)} checks, {len(tree.docs)} docs, {len(new)} findings, "
          f"{len(found) - len(new)} older ones", file=sys.stderr)
    return 1 if new else 0


if __name__ == "__main__":
    sys.exit(main())
