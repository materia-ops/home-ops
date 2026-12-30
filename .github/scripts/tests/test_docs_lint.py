"""Tests for docs_lint.py.

Offline: most tests build a small tree in memory, and the command line runs on a
throwaway git repo. Every check has a failing case, taken from drift that
happened here where there was some, and a passing one. Run from the repo root:

  python3 -m unittest discover -s .github/scripts/tests -v
"""
import contextlib
import importlib.util
import io
import os
import pathlib
import subprocess
import tempfile
import unittest
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("docs_lint", HERE.parent / "docs_lint.py")
dl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(dl)

JUST = {
    ".justfile": "set quiet\n\nmod kube \"kubernetes\"\nmod talos \"talos\"\n\n[private]\nlog lvl msg *args:\n    echo\n",
    "kubernetes/mod.just": "[private]\nrender-local-ks ns ks:\n    flate\n\nkopiur-restore ns app previous='0':\n    kopiur\n",
    "talos/mod.just": "controller := `talosctl config info`\n\ndownload-image node version iso=\"false\":\n    curl\n",
}
LISTS = {
    "docs/cicd.md": "## Workflows in this repo\n\n### `label-sync.yaml` / `ansible.yaml` — hosts\n\n```sh\n# a comment\n```\n\n"
                    "### `tag.yaml` — monthly tag\n\n## Flux\n",
    "docs/repo-structure.md": "| [`infrastructure/`](../infrastructure) | the Pi-holes (network), unattended upgrades, the PiKVM |\n"
                              "| `docs/` | text |\n\n## Components\n\n| `cnpg` | Postgres |\n| `gpu` | claims |\n\n## Next\n\n`dragonfly`\n",
    "docs/bootstrap.md": "### 4. `base` — namespaces\n\nrenders envoy-gateway and kopiur\n\n### 5. `apps`\n\nsnapshot-controller\n",
    ".github/workflows/ansible.yaml": "jobs: {}\n",
    ".github/workflows/tag.yaml": "jobs: {}\n",
    "bootstrap/helmfile/crds.yaml": "releases:\n  - name: envoy-gateway\n  - name: kopiur\n",
    "infrastructure/playbook.yaml": "- tags: [network]\n- tags: [unattended_upgrades]\n- tags: [pikvm]\n",
    "kubernetes/components/cnpg/app/kustomization.yaml": "",
    "kubernetes/components/gpu/kustomization.yaml": "",
}


def tree(files):
    return dl.Tree({path: text.encode() for path, text in files.items()})


class Checks(unittest.TestCase):
    def found(self, check, doc, files=(), path="docs/a.md"):
        return [name for _, name, _ in check(tree({**dict(files), path: doc}))]

    def test_links(self):
        files = {"docs/cicd.md": "## `image-pull.yaml` — verify images\n\n## Runners\n\n## Runners\n", "bgp.conf": ""}
        for doc in ("[x](cicd.md#image-pullyaml--verify-images)", "[x](./cicd.md#runners-1)", "[x](../bgp.conf) [y](../)",
                    "# Top\n[x](#top)", "[x](https://example.invalid/none.md#a)", "`[x](none.md)`", "```\n[x](none.md)\n```"):
            with self.subTest(doc):
                self.assertEqual(self.found(dl.check_links, doc, files), [])
        for target in ("cicd.md#image-pullyaml--pre-warm-images", "cicd.md#runners-2", "none.md", "cicd.md/x", "#top"):
            with self.subTest(target):
                self.assertEqual(self.found(dl.check_links, f"[x]({target})", files), [target])

    def test_paths(self):
        files = {"kubernetes/flux/cluster/ks.yaml": "", "kubernetes/components/gpu/kustomization.yaml": "",
                 "talos/nodes/controlplane/c1.yaml.j2": "", ".mise/config.toml": ""}
        for name in ("kubernetes/{flux,components}/", "kubernetes/components/**", "nodes/<role>/<node>.yaml.j2",
                     "./talos/nodes", "talos/", "cluster/ks.yaml", "/var/lib/rook", "ghcr.io/materia-ops/*",
                     "nas.internal:/mnt/apps", "materia-ops/.github", "flux/other", "ref+op://"):
            with self.subTest(name):
                self.assertEqual(self.found(dl.check_paths, f"see `{name}`", files), [])
        for name, reported in (("kubernetes/{flux,components,templates}/", "kubernetes/templates/"),
                               (".renovate/**", ".renovate/**"), ("nodes/workers/", "nodes/workers/"),
                               ("cluster/other.yaml", "cluster/other.yaml"), ("talos/<role>/x.j2", "talos/<role>/x.j2")):
            with self.subTest(name):
                self.assertEqual(self.found(dl.check_paths, f"see `{name}`", files), [reported])

    def test_a_stray_backtick_spoils_one_paragraph_only(self):
        doc = "a ` stray\n\nsee `docs/a.md` and `docs/none.md`"
        self.assertEqual(self.found(dl.check_paths, doc), ["docs/none.md"])

    def test_just_recipes(self):
        for doc in ("`just`", "`just talos`", "`just --list kube`", "`just kube render-local-ks <ns> <ks>`", "`just talos ...`",
                    "`just kube\n  kopiur-restore`", "`just talos download-image c2 v1 true`",
                    "```sh\njust   # lists recipes\njust talos download-image c1 v1  # iso=true is wrong\n```"):
            with self.subTest(doc):
                self.assertEqual(self.found(dl.check_just_recipes, doc, JUST), [])
        for doc, name in (("`just talos download-image <node> <version> iso=true`", "just talos download-image iso=true"),
                          ("`just kube\n  snapshot-all`", "just kube snapshot-all"), ("`just volsync restore`", "just volsync"),
                          ("```sh\n  just talos upgrade c2\n```", "just talos upgrade")):
            with self.subTest(doc):
                self.assertEqual(self.found(dl.check_just_recipes, doc, JUST), [name])

    def test_job_names(self):
        files = {".github/workflows/ansible.yaml": "name: Configure Infrastructure\n"
                                                   "jobs: {validate: {name: Validate (Image + Syntax Check)}}\n",
                 ".github/workflows/repo-lint.yaml": "name: Repo Lint\njobs: {success: {name: Repo Lint - Success}}\n",
                 ".github/workflows/secret-scan.yaml": "name: Secret Scan\njobs: {call: {name: Secret Scan - Call}}\n"}
        for doc in ("**Validate (Image + Syntax Check)**", "`Repo Lint - Success`", "**Repo Lint**", "`kubeconfig (direct)`",
                    "`Secret Scan - Call / Secret Scan - Gitleaks`",
                    "**Stage 1 - reset**"):
            with self.subTest(doc):
                self.assertEqual(self.found(dl.check_job_names, doc, files), [])
        for name, reported in (("Validate (Syntax Check)", "Validate (Syntax Check)"), ("Repo Lint - Gate", "Repo Lint - Gate"),
                               ("Secret Scan - Run / Secret Scan - Gitleaks", "Secret Scan - Run")):
            with self.subTest(name):
                self.assertEqual(self.found(dl.check_job_names, f"**{name}**", files), [reported])

    def test_a_glob_does_not_hide_the_bold_names_after_it(self):
        files = {".github/workflows/ansible.yaml": "jobs: {validate: {name: Validate (Image + Syntax Check)}}\n"}
        doc = "- **Talos** (only when `talos/**` changed)\n- **Validate (Syntax Check)** (only when\n  `infrastructure/**` changed)"
        self.assertEqual(self.found(dl.check_job_names, doc, files), ["Validate (Syntax Check)"])

    def test_alerts(self):
        files = {"kubernetes/rule.yaml": "alert: CephVolumeNotMounted\n", ".github/scripts/tests/x.py": "CephVolumeGone"}
        self.assertEqual(self.found(dl.check_alerts, "`CephVolumeNotMounted` and CephVolumeGone, `Watchdog`", files), [])
        self.assertEqual(self.found(dl.check_alerts, "`CephVolumeGone` fires", files), ["CephVolumeGone"])

    def test_old_org(self):
        link = "https://github.com/Malpractis/home-ops"
        self.assertEqual(self.found(dl.check_old_org, link, path="docs/cicd.md"), [])
        self.assertEqual(self.found(dl.check_old_org, link, path="talos/README.md"), ["github.com/Malpractis"])

    def test_complete_lists_pass(self):
        self.assertEqual(list(dl.check_lists(tree(LISTS))), [])

    def test_an_item_missing_from_a_list(self):
        for path, text, name in ((".github/workflows/zizmor.yaml", "jobs: {}\n", "zizmor.yaml"),
                                 ("kubernetes/components/dragonfly/kustomization.yaml", "", "dragonfly"),
                                 ("infrastructure/playbook.yaml", "- tags: [observability]\n", "observability"),
                                 ("bootstrap/helmfile/crds.yaml", "releases:\n  - name: snapshot-controller\n", "snapshot-controller")):
            with self.subTest(name):
                self.assertEqual([found for _, found, _ in dl.check_lists(tree({**LISTS, path: text}))], [name])

    def test_a_list_that_moved_is_reported(self):
        files = {**LISTS, "docs/bootstrap.md": "### 4. CRDs\n"}
        self.assertEqual([(path, name) for path, name, _ in dl.check_lists(tree(files))],
                         [("docs/bootstrap.md", "### 4. `base`")])


class CommandLine(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        self.env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        self.env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="t",
                        GIT_AUTHOR_EMAIL="t@example.invalid", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
        self.git("init", "-q", "-b", "main")
        for path, text in LISTS.items():
            self.write(path, text)
        self.write(dl.ALLOW, "allow: []\n")
        self.commit()

    def git(self, *args):
        subprocess.run(["git", *args], cwd=self.root, env=self.env, check=True, capture_output=True)

    def commit(self):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "change")

    def write(self, path, text):
        (self.root / path).parent.mkdir(parents=True, exist_ok=True)
        (self.root / path).write_text(text, encoding="utf-8")

    def lint(self, *args, actions="false"):
        out = io.StringIO()
        with mock.patch.dict(os.environ, {"GITHUB_ACTIONS": actions}), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = dl.main(["--root", str(self.root), *args])
        return code, out.getvalue().splitlines()

    def test_a_clean_repository_passes(self):
        self.assertEqual(self.lint(), (0, []))
        self.assertEqual(self.lint("--base", "HEAD"), (0, []))

    def test_a_planted_error_fails(self):
        self.write("docs/new.md", "one\ntwo `docs/none.md`\n")
        text = "docs/new.md:2: [paths] docs/none.md is a path that does not exist"
        for args in ((), ("--base", "HEAD")):
            with self.subTest(args):
                self.assertEqual(self.lint(*args), (1, [f"error: {text}"]))
                self.assertEqual(self.lint(*args, actions="true"), (1, [f"::error file=docs/new.md,line=2::{text}"]))

    def test_an_error_that_the_base_has_too_only_warns(self):
        self.write("docs/old.md", "see `docs/none.md`\n")
        self.commit()
        self.write("docs/old.md", "a new first line\n\nsee `docs/none.md`\n")
        text = "docs/old.md:3: [paths] docs/none.md is a path that does not exist"
        self.assertEqual(self.lint("--base", "HEAD"), (0, [f"warning: {text}"]))
        self.assertEqual(self.lint(), (1, [f"error: {text}"]))

    def test_removing_what_a_doc_names_fails(self):
        self.write("docs/gpu.md", "see `kubernetes/components/gpu/`\n")
        self.commit()
        (self.root / "kubernetes/components/gpu/kustomization.yaml").unlink()
        self.assertEqual(self.lint("--base", "HEAD"),
                         (1, ["error: docs/gpu.md:1: [paths] kubernetes/components/gpu/ is a path that does not exist"]))

    def test_exceptions(self):
        self.write("docs/old.md", "see `docs/none.md`\n")
        self.write(dl.ALLOW, "allow:\n  - name: docs/none.md\n    reason: an example\n")
        self.assertEqual(self.lint(), (0, []))
        self.write("docs/old.md", "nothing\n")
        self.assertEqual(self.lint(),
                         (1, [f"error: {dl.ALLOW}: [allow] docs/none.md is no exception any more; remove its entry"]))

    def test_removing_an_exception_that_is_still_needed_fails(self):
        self.write("docs/old.md", "see `docs/none.md`\n")
        self.write(dl.ALLOW, "allow:\n  - name: docs/none.md\n    reason: an example\n")
        self.commit()
        self.assertEqual(self.lint("--base", "HEAD"), (0, []))
        self.write(dl.ALLOW, "allow: []\n")
        self.assertEqual(self.lint("--base", "HEAD"),
                         (1, ["error: docs/old.md:1: [paths] docs/none.md is a path that does not exist"]))

    def test_what_cannot_be_read_exits_2(self):
        self.assertEqual(self.lint("--base", "no-such-ref")[0], 2)
        self.write(dl.ALLOW, "allow:\n  - name: docs/none.md\n")
        self.assertEqual(self.lint()[0], 2)
        self.write(dl.ALLOW, "allow: []\n")
        self.write("infrastructure/playbook.yaml", "a: [\n")
        self.assertEqual(self.lint()[0], 2)


if __name__ == "__main__":
    unittest.main()
