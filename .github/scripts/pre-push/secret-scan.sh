#!/usr/bin/env bash
# Scan the commits of a push with the rules the Secret Scan check uses.
#
# lefthook runs this as the pre-push hook. The rules come from the shared
# workflow at the commit that .github/workflows/secret-scan.yaml pins, plus
# .github/secret-scan-exceptions.toml, both as they are in the pushed commit.
# The shared workflow is fetched once per pin and kept in the git directory.
#
# Usage:
#   secret-scan.sh REMOTE < REF_LINES
#
# REMOTE and REF_LINES are what git gives a pre-push hook. Commits that a
# tracking ref of REMOTE already holds are skipped. Prints file, line, commit
# and rule of each finding, never the value. Exit 0 when clean, 1 with findings
# or when the scan could not run. Needs git, gitleaks and yq.
set -euo pipefail

CALLER=.github/workflows/secret-scan.yaml
EXCEPTIONS=.github/secret-scan-exceptions.toml
LOG_FORMAT="--no-color --src-prefix=a/ --dst-prefix=b/ --no-ext-diff --no-textconv --no-show-signature --pretty=medium"
EMPTY_TARGETS=$'\ntargetRules = []\n'

die() {
  echo "secret scan: $1" >&2
  echo "secret scan: nothing was pushed. To push unscanned: git push --no-verify" >&2
  exit 1
}

repo_git() {
  MSYS_NO_PATHCONV=1 git "$@"
}

shared_workflow() {
  local uses="$1" cache
  [[ "$uses" =~ ^([^/]+/[^/]+)/(.+)@([0-9a-f]{40})$ ]] ||
    die "$CALLER does not call a shared workflow pinned to a commit"
  local repo="${BASH_REMATCH[1]}" path="${BASH_REMATCH[2]}" commit="${BASH_REMATCH[3]}"
  cache="$(git rev-parse --path-format=absolute --git-common-dir)/secret-scan-rules"
  if ! repo_git --git-dir="$cache" cat-file -e "$commit^{commit}" 2>/dev/null; then
    repo_git --git-dir="$cache" init --quiet --bare
    repo_git --git-dir="$cache" fetch --quiet --depth 1 "https://github.com/$repo" "$commit" ||
      die "cannot fetch the rules from $repo at ${commit:0:8}"
  fi
  repo_git --git-dir="$cache" show "$commit:$path" || die "$repo has no $path at ${commit:0:8}"
}

write_config() {
  local commit="$1" config="$2" uses workflow rules ids rc=0
  uses="$(repo_git show "$commit:$CALLER" | yq '.jobs[].uses')" || die "cannot read $CALLER in ${commit:0:8}"
  workflow="$(shared_workflow "$uses")" || exit 1
  rules="$(yq '.jobs[].steps[] | select(.name == "Write the rules") | .run' <<<"$workflow" |
    sed -n "/<<'TOML'\$/,/^TOML\$/p" | sed '1d;$d')"
  [[ "$rules" == *"$EMPTY_TARGETS"* ]] || die "cannot find the rules in the shared workflow; its layout changed"
  printf '%s\n' "$rules" >"$config"

  ids="$(gitleaks dir "$tmp/empty" --config "$config" --no-banner --log-level error \
    --report-format sarif --report-path - |
    yq -p json -o json -I 0 '[.runs[0].tool.driver.rules[].id]')" || die "gitleaks does not load the shared rules"
  printf '%s\n' "${rules/"$EMPTY_TARGETS"/$'\ntargetRules = '"$ids"$'\n'}" >"$config"
  if repo_git cat-file -e "$commit:$EXCEPTIONS" 2>/dev/null; then
    repo_git show "$commit:$EXCEPTIONS" | yq -p toml -o json | yq -p json -r '.allowlists[] |
      "\n[[allowlists]]\nregexTarget = \"match\"" +
      "\ndescription = " + (.description | @json) +
      "\ntargetRules = " + (.targetRules | @json) +
      "\nregexes = " + ([.regexes[] | "^(?:" + . + ")$"] | @json)' >>"$config" || die "cannot read $EXCEPTIONS"
  fi

  printf 'PASS%s=%s\n' PHRASE aaaaaaaaaaaaaaaaaaaaaaaa |
    gitleaks stdin --config "$config" --no-banner --log-level fatal --redact --exit-code 9 >/dev/null 2>&1 || rc=$?
  [ "$rc" -eq 9 ] || die "the rules miss a planted value (gitleaks exited $rc); check $EXCEPTIONS"
}

for tool in gitleaks yq; do
  command -v "$tool" >/dev/null || die "$tool is not on PATH; run: mise install"
done
[ ! -e .gitleaksignore ] || die ".gitleaksignore is refused; record the exception in $EXCEPTIONS"

published=()
if git config --get "remote.${1:-}.url" >/dev/null; then
  published=(--not "--remotes=$1")
fi
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
mkdir "$tmp/empty"

found=0
while read -r _ commit _; do
  [[ "$commit" == *[!0]* ]] || continue
  range=("$commit" "${published[@]}")
  new="$(git rev-list --max-count=1 "${range[@]}")" || die "cannot list the commits to push"
  [ -n "$new" ] || continue
  write_config "$commit" "$tmp/gitleaks.toml"
  rc=0
  report="$(gitleaks git . --config "$tmp/gitleaks.toml" --no-banner --log-level error --redact \
    --ignore-gitleaks-allow --exit-code 9 --report-format json --report-path - \
    --log-opts="$LOG_FORMAT --diff-merges=first-parent ${range[*]}" </dev/null)" || rc=$?
  case "$rc" in
    0) ;;
    9)
      found=1
      yq -p json -r '.[] | "secret scan: " + .File + ":" + (.StartLine | tostring) +
        " in commit " + .Commit[0:8] + " matches rule " + .RuleID' <<<"$report" >&2
      ;;
    *) die "gitleaks exited $rc" ;;
  esac
done

if [ "$found" -ne 0 ]; then
  echo "secret scan: nothing was pushed. Rewrite the commits: deleting the line in a new one leaves the value in history." >&2
  echo "secret scan: record a false positive in $EXCEPTIONS with its reason." >&2
  exit 1
fi
