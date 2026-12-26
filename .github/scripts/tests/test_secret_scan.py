"""Tests for pre-push/secret-scan.sh.

Offline: each test pushes from a throwaway repo, and git's url.insteadOf points
the shared workflow at a local one that holds a single rule. Needs bash, git,
gitleaks, lefthook and yq; without them the tests are skipped, except in CI. Run from the
repo root:

  python3 -m unittest discover -s .github/scripts/tests -v
"""
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[3]
SCRIPT = ROOT / ".github/scripts/pre-push/secret-scan.sh"
CALLER = ".github/workflows/secret-scan.yaml"
EXCEPTIONS = ".github/secret-scan-exceptions.toml"
ZERO = "0" * 40
# Assembled at runtime: a full match here would flag this file.
VALUE = "b" * 24
SECRET = "PASS" + f"PHRASE={VALUE}\n"
SHARED = """\
jobs:
  gitleaks:
    steps:
      - name: Write the rules
        run: |
          cat > "$RUNNER_TEMP/gitleaks.toml" <<'TOML'
          [[rules]]
          id = "keyword-value"
          regex = '''PASSPHRASE=[a-z]{20,}'''

          [[allowlists]]
          targetRules = []
          condition = "AND"
          paths = ['''^excused$''']
          regexes = ['''.''']
          TOML
"""
MISSING = [tool for tool in ("bash", "git", "gitleaks", "lefthook", "yq") if not shutil.which(tool)]


@unittest.skipIf(MISSING and not os.environ.get("CI"), f"not on PATH: {MISSING}")
class SecretScan(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update(
            GIT_CONFIG_GLOBAL=os.devnull,
            GIT_CONFIG_NOSYSTEM="1",
            GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
            GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid",
            GIT_CONFIG_COUNT="1",
            GIT_CONFIG_KEY_0=f"url.{self.tmp.as_posix()}/remotes/.insteadOf",
            GIT_CONFIG_VALUE_0="https://github.com/",
        )
        self.shared = self.tmp / "remotes/org/shared"
        self.repo = self.tmp / "repo"
        for path in (self.shared, self.repo):
            path.mkdir(parents=True)
            self.git("init", "-q", "-b", "main", cwd=path)
        self.commit({"scan.yaml": SHARED}, cwd=self.shared)
        self.pin()
        self.git("remote", "add", "origin", str(self.tmp / "origin"))
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")

    def git(self, *args, cwd=None):
        result = subprocess.run(
            ["git", *args], cwd=cwd or self.repo, env=self.env, check=True, capture_output=True, text=True
        )
        return result.stdout.strip()

    def commit(self, files, cwd=None):
        cwd = cwd or self.repo
        for name, text in files.items():
            path = cwd / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        self.git("add", "-A", cwd=cwd)
        self.git("commit", "-q", "-m", "change", cwd=cwd)
        return self.git("rev-parse", "HEAD", cwd=cwd)

    def pin(self, path="scan.yaml"):
        commit = self.git("rev-parse", "HEAD", cwd=self.shared)
        return self.commit({CALLER: f"jobs:\n  scan:\n    uses: org/shared/{path}@{commit} # main\n"})

    def push(self, *commits, remote="origin"):
        lines = "".join(f"refs/heads/x {commit} refs/heads/x {ZERO}\n" for commit in commits)
        result = subprocess.run(
            ["bash", str(SCRIPT), remote], cwd=self.repo, env=self.env, input=lines, capture_output=True, text=True
        )
        self.assertNotIn(VALUE, result.stdout + result.stderr)
        return result

    def test_clean_push_passes(self):
        result = self.push(self.commit({"a": "nothing\n"}))
        self.assertEqual((result.returncode, result.stderr), (0, ""))

    def test_secret_blocks_and_names_place_and_rule(self):
        bad = self.commit({"dir/a file": f"x\n{SECRET}"})
        result = self.push(bad)
        self.assertEqual(result.returncode, 1)
        self.assertIn(f"dir/a file:2 in commit {bad[:8]} matches rule keyword-value", result.stderr)

    def test_secret_deleted_by_a_later_commit_still_blocks(self):
        self.commit({"a": SECRET})
        self.assertEqual(self.push(self.commit({"a": "gone\n"})).returncode, 1)

    def test_secret_only_in_a_merge_commit_blocks(self):
        self.git("checkout", "-q", "-b", "side")
        self.commit({"side": "x\n"})
        self.git("checkout", "-q", "main")
        self.commit({"a": "x\n"})
        self.git("merge", "-q", "--no-commit", "--no-ff", "side")
        self.assertEqual(self.push(self.commit({"merged": SECRET})).returncode, 1)

    def test_inline_allow_comment_is_ignored(self):
        bad = self.commit({"a": SECRET.rstrip() + " # gitleaks:allow\n"})
        self.assertEqual(self.push(bad).returncode, 1)

    def test_every_pushed_ref_is_scanned(self):
        bad = self.commit({"a": SECRET})
        self.git("checkout", "-q", "-b", "clean", "HEAD~1")
        clean = self.commit({"b": "x\n"})
        self.assertEqual(self.push(clean, bad).returncode, 1)

    def test_commits_the_remote_holds_are_skipped(self):
        self.git("update-ref", "refs/remotes/origin/main", self.commit({"a": SECRET}))
        self.assertEqual(self.push(self.commit({"b": "x\n"})).returncode, 0)

    def test_a_push_to_a_bare_url_scans_the_whole_history(self):
        head = self.commit({"a": SECRET})
        self.git("update-ref", "refs/remotes/origin/main", head)
        self.assertEqual(self.push(head, remote="https://example.invalid/other").returncode, 1)

    def test_deleting_a_branch_passes(self):
        self.assertEqual(self.push(ZERO).returncode, 0)

    def test_recorded_exception_passes(self):
        entry = (
            '[[allowlists]]\ndescription = "x"\ntargetRules = ["keyword-value"]\n'
            "regexTarget = \"match\"\nregexes = ['''^PASSPHRASE=b+$''']\n"
        )
        self.assertEqual(self.push(self.commit({EXCEPTIONS: entry, "a": SECRET})).returncode, 0)

    def test_exception_with_alternatives_covers_whole_matches_only(self):
        entry = (
            '[[allowlists]]\ndescription = "x"\ntargetRules = ["keyword-value"]\n'
            "regexTarget = \"match\"\nregexes = ['''^PASS|zzz$''']\n"
        )
        self.assertEqual(self.push(self.commit({EXCEPTIONS: entry, "a": SECRET})).returncode, 1)

    def test_git_format_settings_do_not_blind_the_scan(self):
        bad = self.commit({"dir/a": SECRET})
        self.env["GIT_CONFIG_COUNT"] = "4"
        for number, (key, value) in enumerate(
            {"color.ui": "always", "diff.noprefix": "true", "format.pretty": "oneline"}.items(), 1
        ):
            self.env[f"GIT_CONFIG_KEY_{number}"] = key
            self.env[f"GIT_CONFIG_VALUE_{number}"] = value
        result = self.push(bad)
        self.assertEqual(result.returncode, 1)
        self.assertIn(f"dir/a:1 in commit {bad[:8]} matches", result.stderr)

    def test_lefthook_runs_the_scan_when_the_net_diff_is_empty(self):
        config = (ROOT / ".lefthook.toml").read_text(encoding="utf-8")
        script = SCRIPT.relative_to(ROOT).as_posix()
        self.commit({
            ".lefthook.toml": re.sub(r"\[\[remotes\]\]\n(?:.+\n)*", "", config),
            script: SCRIPT.read_text(encoding="utf-8"),
        })
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.commit({"a": SECRET})
        self.git("rm", "-q", "a")
        self.git("commit", "-q", "-m", "remove")
        head = self.git("rev-parse", "HEAD")
        result = subprocess.run(
            ["lefthook", "run", "pre-push", "origin", "url"], cwd=self.repo, env=self.env,
            input=f"refs/heads/x {head} refs/heads/x {ZERO}\n", capture_output=True, text=True,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("matches rule keyword-value", result.stdout + result.stderr)

    def test_shared_allowlist_reaches_every_rule(self):
        self.assertEqual(self.push(self.commit({"excused": SECRET})).returncode, 0)

    def test_exception_that_excuses_everything_blocks(self):
        entry = '[[allowlists]]\ndescription = "x"\ntargetRules = ["keyword-value"]\nregexes = [\'\'\'^.*$\'\'\']\n'
        result = self.push(self.commit({EXCEPTIONS: entry}))
        self.assertEqual(result.returncode, 1)
        self.assertIn("miss a planted value", result.stderr)

    def test_gitleaksignore_is_refused(self):
        result = self.push(self.commit({".gitleaksignore": "x\n"}))
        self.assertEqual(result.returncode, 1)
        self.assertIn(".gitleaksignore is refused", result.stderr)

    def test_rules_are_cached_per_pin(self):
        self.assertEqual(self.push(self.commit({"a": "x\n"})).returncode, 0)
        shutil.move(self.shared, self.tmp / "moved")
        self.assertEqual(self.push(self.commit({"a": "y\n"})).returncode, 0)

    def test_unreachable_rules_block(self):
        shutil.move(self.shared, self.tmp / "moved")
        result = self.push(self.commit({"a": "x\n"}))
        self.assertEqual(result.returncode, 1)
        self.assertIn("cannot fetch the rules", result.stderr)

    def test_changed_layout_blocks(self):
        self.commit({"scan.yaml": SHARED.replace("Write the rules", "Rules")}, cwd=self.shared)
        result = self.push(self.pin())
        self.assertEqual(result.returncode, 1)
        self.assertIn("layout changed", result.stderr)

    def test_works_from_a_linked_worktree(self):
        self.git("worktree", "add", "-q", "-b", "wt", str(self.tmp / "wt"))
        main, self.repo = self.repo, self.tmp / "wt"
        self.env["GIT_DIR"] = self.git("rev-parse", "--absolute-git-dir")
        self.assertEqual(self.push(self.commit({"a": SECRET})).returncode, 1)
        del self.env["GIT_DIR"]
        self.assertEqual(self.git("config", "core.bare", cwd=main), "false")


if __name__ == "__main__":
    unittest.main()
