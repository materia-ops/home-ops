# CI/CD

Everything that runs between "a change exists" and "the cluster runs it". The
contributor-facing view (what _you_ must do to keep this green) is in
[repo-workflow.md](./repo-workflow.md).

## The big picture

There are two deployment paths, both converging on Flux:

```mermaid
flowchart TD
    subgraph companion["Companion repos (wow-panel, raidscope; azerothcore-image differs, see below)"]
        c1[Conventional commit] --> rp[release-please PR] --> tag[semver tag]
        tag --> build[Image build + GHCR push]
        build --> disp["repository_dispatch: image-published"]
    end
    subgraph homeops["home-ops"]
        disp --> ren[Renovate run] --> bump[Bump PR]
        pr[Manual PR] --> checks
        bump --> checks{"Required checks:<br/>Image Pull, Repo Lint,<br/>Rook Chart Check, Secret Scan"}
        pr & bump -.-> report["Not required:<br/>konflate diff, Claude Review"]
        checks -->|merge to main| main[main]
    end
    main -->|webhook / poll| flux[Flux reconcile]
    flux --> cluster[(matalos cluster)]
    main -->|"infrastructure/ or talos/nodes/"| appr{Maintainer approves} --> ans["Ansible: Pi-holes, Proxmox host, PiKVM"]
```

Nothing deploys to the cluster from CI: CI validates, and **Flux is the only deployer**.
The exception sits outside the cluster: a merge that touches `infrastructure/` or
`talos/nodes/` runs Ansible against the Pi-holes, the Proxmox host and the PiKVM, once the
maintainer approves the run ([`ansible.yaml`](#ansibleyaml--infrastructure-configuration)).

## Runners

GitHub's runners, and three self-hosted sets in the cluster:

- **GitHub-hosted (`ubuntu-latest`)** for everything the sets below don't run.
- **Self-hosted (`home-ops-runner`)** — Actions Runner Controller (ARC) in the
  `actions-runner-ansible` namespace, min 0 / max 3, autoscaling per queued job (scale
  from zero). These runners are _inside_ the cluster, which is what lets CI run Ansible
  against the managed hosts (both Pis, `pve-0` and the PiKVM): on the LAN their egress
  reaches only `:22` on those four, beside DNS, the API server, their own namespace and
  public 80/443. The set runs in ARC's Kubernetes container mode, so the runner pod's
  service account can create pods and read Secrets in its own namespace. Workflow steps
  never run in that pod: each job gets a separate job pod under the default service
  account, which has no permissions. Only the Ansible job
  (`ansible.yaml`) uses them, and they hold **no Talos credential**. Until 2026-11 a
  Talos `os:admin` mount served the image pre-pull, and any same-repo branch could have
  reached it.
- **Self-hosted (`azerothcore-image-runner`)** — the rootless BuildKit builder for the
  azerothcore-image repo, including its PR trial builds. It runs alone in the
  `actions-runner-azerothcore` namespace with no Kubernetes API token, egress limited to
  DNS and public 80/443, and no github-bot key in the namespace. No container in the pod
  is privileged: `buildkitd` runs as uid 1000 in a user namespace, with seccomp
  `Unconfined` because rootless BuildKit needs it.
- **Self-hosted (`private-repos-runner`)** — the Linux checks of the org's private repos
  (tests, linters, the secret scan), whose minutes GitHub would bill. It is registered to
  the whole org, min 0 / max 4, and runs alone in the `actions-runner-private` namespace
  with no Kubernetes API token and egress limited to DNS and public 80/443. It has no
  Docker daemon, so jobs that need Docker stay on GitHub's runners, as do Windows and
  release jobs.

A private repo's job picks that last set with
`runs-on: ${{ vars.PRIVATE_RUNNER || 'ubuntu-latest' }}`. The org variable
`PRIVATE_RUNNER` holds the set's name and is visible to private repos only. While the
cluster is down these jobs wait in the queue, and fail after 24 hours. Deleting the
variable sends them, in every repo, back to GitHub's runners. No public repo may use the
set, because pull requests there run code from strangers: the org's Default runner group
has to keep "Allow public repositories" off.

CI secrets follow the same 1Password-first model as the cluster. Workflows load
credentials with `OP_CI_SERVICE_ACCOUNT_TOKEN`, which belongs to the 1Password service
account `gh-actions-ci-ro` (read-only, `ci` vault). Anything that needs to write to
GitHub mints a short-lived **github-bot App token** from the key in `ci`. "github-bot" is
the name of that 1Password item; the GitHub App itself is `materia-minion`, so its PRs and
comments are authored by `materia-minion[bot]`. That token must carry `workflows: write`:
here so Renovate can bump the pinned actions inside `.github/workflows/`, and in the
companion repos for release automation. konflate, the Flux commit statuses and the
`Silo Update Test` status do not use that App. They post as `materia-status` (item
`github-status`), which is installed on this repo only and can write checks, commit
statuses and pull requests, but no files. The Ansible job uses its own,
[Environment-scoped](#credentials-and-host-keys) token.

**No workflow that runs a branch's code can read the `ci` vault.** (The Ansible job's
token is the one exception to the wider rule: a branch dispatch can use it, but like every
use of that token only after a reviewer approves the run, see
[below](#credentials-and-host-keys).)
`OP_CI_SERVICE_ACCOUNT_TOKEN`
exists only as a secret on each repo's `ci-main` GitHub Environment, and its
deployment rule admits `main` alone. It refuses release tags too, because a pushed tag
runs the workflow file it carries. Org and repo secrets reach any branch push or
same-repo PR. Environment secrets reach only a job that names the Environment, and only
when the run's ref matches its rule. Without this, a branch could add a workflow that
reads the github-bot key and self-merge. A typical route would be a Renovate PR carrying
a compromised upstream action. So:

- Jobs that run from `main` (pushes, schedules, dispatches) declare
  `environment: ci-main`.
- PR-time jobs that need `ci` use `pull_request_target`. That runs **main's** copy of the
  workflow, on the base ref, so `ci-main` admits it. The PR contributes only data, never
  code to execute: claude-review and the Renovate canary below.
- Everything else on `pull_request` uses `GITHUB_TOKEN` only, labeler for example.

`pull_request_target` also depends on a repository setting. Since 2 December 2026
GitHub blocks the event in public repositories unless an
[Actions policy](https://docs.github.com/en/actions/reference/security/securely-using-pull_request_target#default-policy-for-pull_request_target)
allows it. The policy is under **Settings → Actions → Policies**, not in Git, and
covers `claude-review.yaml` and `renovate.yaml` only. It is an allow list: every event
those two files trigger on has to be in it, so a new trigger in either file needs the
policy changed first. A blocked run ends in `startup_failure` before any job starts. It
puts no check on the PR and no `Renovate canary` status on its head. The gatus
`claude-review-startup` and `renovate-canary-startup` checks page when a workflow's
latest run ended that way; the runbook is in
[operations.md](operations.md#known-failure-modes-and-their-runbooks).

## Required checks on `main`

The repository ruleset `main-required-checks` keeps every PR out of `main`, Renovate's and
the maintainer's included, until four checks have passed on its latest commit:

| Check                                         | A red one means                                                  |
| :-------------------------------------------- | :--------------------------------------------------------------- |
| `Image Pull - Success`                        | an app does not render, or a changed image does not resolve      |
| `Repo Lint - Success`                         | a manifest repeats a mistake that already caused an incident     |
| `Rook Chart Check - Success`                  | an alert override names a rule that the Rook chart does not have |
| `Secret Scan - Call / Secret Scan - Gitleaks` | something credential-shaped is in the tree or in the history     |

Each has to come from GitHub Actions (App 15368), so a check of the same name from another
App does not count. All four start on every PR that can merge cleanly, drafts and bot PRs
included, and are done in about a minute. The org ruleset `default-branch-protection` goes on
requiring a PR here; this one only adds the checks. Neither has a bypass list.

The main things left out, and why:

- **Checks behind a `paths:` filter**, such as Talos, Ansible Validate, Pin Drift, Renovate
  Lint, Scripts Test and Zizmor. On a PR that touches none of their paths they never report,
  and GitHub waits for a required check without end. To require one, give it the filter and `success` jobs of
  `repo-lint.yaml` first. Require only the `success` job: GitHub counts a skipped job as
  passed.
- **Konflate**: it runs in the cluster, so a cluster that is down would block the PR that
  repairs it. Image Pull renders the same tree on GitHub's runners.
- **Claude Review**: it depends on an outside API and skips drafts.
- **"Require branches to be up to date"**: every open PR would have to be updated, and checked
  again, after each merge, and Renovate, which rebases only on a conflict, would leave its PRs
  behind.

A required check that stays on "Expected" did not start. The usual reasons:

- the PR conflicts with `main`, and GitHub starts no `pull_request` run until it is resolved;
- the PR was opened against another branch and then moved to `main`, which starts no run
  either. Merge `main` into it, or close and reopen it;
- the last commit message holds `[skip ci]` or one of its variants;
- a job was renamed. The ruleset goes by name, so it has to change with the job. The Secret
  Scan name is set in [`materia-ops/.github`](https://github.com/materia-ops/.github).

A PR that repairs a broken workflow needs no way around this, because `pull_request` runs the
PR's own copy. When GitHub Actions or a registry is down and a fix cannot wait, the maintainer
sets the ruleset to **Disabled** under **Settings → Rulesets**, merges, and sets it back to
**Active**. A PR is still required meanwhile.

## Workflows in this repo

### `image-pull.yaml` — render the tree and verify changed images on PRs

On every PR that changes, adds or deletes a file under `kubernetes/**`, or changes the
workflow: `flate test` renders every Flux Kustomization and HelmRelease with
[flate](https://github.com/home-operations/flate), and the check fails with one error for
each that does not render. It runs on a GitHub-hosted runner with no secret, so unlike
konflate it also works while the cluster is down. It says nothing about whether values are
right, and it reports three warnings about cluster Secrets it cannot read, which are
expected. It pulls every chart that the tree uses, so a registry that is down fails it too.

Then flate diffs the rendered Flux state between the PR and main and extracts the
_changed_ image references. That step passes on a render error, because a PR that repairs a
broken `main` would otherwise fail on the state of `main`. A matrix job on GitHub-hosted
runners then checks that each one resolves (`docker manifest inspect`, anonymous, with
retries). A typo'd tag or digest fails the PR instead of the rollout.

The job used to `talosctl image pull` each image onto the nodes from the self-hosted
runner, to pre-warm them. That needed a Talos `os:admin` credential on a runner any
same-repo branch could target, so it was retired in 2026-11. Spegel's P2P mirror covers
most of the warm-up: only the first node to pull a new image waits on the registry.

Private `ghcr.io/materia-ops/*` images are filtered out: the check runs anonymously
(they pull fine at pod start via `ghcr-pull-secret`). (The filter also covered `ghcr.io/malpractis/*`
during the [GHCR namespace migration](#ghcr-namespace-migration-malpractis--materia-ops);
that prefix was dropped once nothing referenced it.)

The last job, `Image Pull - Success`, reports on every PR and passes and fails on the same
terms as `Repo Lint - Success`. It is a [required check](#required-checks-on-main).

### `renovate.yaml` — dependency automation

Self-hosted Renovate run, triggered by:

- an hourly `workflow_dispatch` at minute 50 from the in-cluster `renovate-trigger`
  CronJob, which is what keeps the cadence hourly (below),
- GitHub's own schedule (`20 * * * *`), which is only the fallback: GitHub creates
  scheduled runs hours late and an hourly cron gets a few of its runs a day,
- a push to `main` that changes `.renovaterc.json5`,
- manual dispatch (with dry-run/log-level/version inputs),
- **`repository_dispatch: image-published`** — fired by the companion repos the moment
  they publish an image, so bump PRs open immediately instead of waiting for the
  schedule.

The hourly run comes from the cluster because GitHub's scheduler does not deliver it.
From 1 to 26 December 2026 GitHub created 68 scheduled runs where November had 720,
one to five a day with gaps of up to 26 hours, and every scheduled workflow in the
org arrived hours late in the same way. Runs start within seconds once they exist, so
neither another cron minute nor a second cron line helps. The
[`renovate-trigger`](../kubernetes/apps/actions-runner-system/renovate-trigger)
CronJob dispatches the workflow on `main` with no inputs, so it runs the pinned
`RUNNER_VERSION`. Its token is a fine-grained PAT with Actions: write on home-ops only
(1Password item `renovate-trigger`), which the org lets live for at most 366 days.
The Job fails when GitHub refuses the dispatch, or when no run on `main` has finished
for three hours, a cancelled run not counting. `RenovateTriggerStale` fires after two
hours without a successful Job, or when the CronJob is suspended or gone; the runbook
is in [operations.md](operations.md#known-failure-modes-and-their-runbooks).

Auto-merge policy (see [`.renovaterc.json5`](../.renovaterc.json5)): mise tools
(minor/patch, 3-day cooldown), GitHub Actions (minor/patch/digest, 3-day cooldown; one
minute for `actions/*` and `renovatebot/*`, none for the shared `materia-ops/.github`
workflows), trusted `home-operations` digests, the charts and images under `kubernetes/` (minor/patch), the
raidscope/wow-panel images (semver from release-please), Grafana dashboards, and
Renovate preset bumps (minor/patch) — all via PR automerge (the org ruleset forbids
direct branch pushes). Everything else waits for review. The config file is the full
list.

Minor and patch bumps of these charts and images still wait for a person:

- a minor bump from a 0.x version, because it can carry a breaking change (raidscope and
  wow-panel excepted);
- an authentik minor, because its feature releases (2026.8 to 2026.11) carry breaking
  changes and it cannot be downgraded. Its patches auto-merge,
  and get their own PRs while a minor waits;
- an external-dns chart minor, because it wraps a 0.x app minor and a wrong one deletes
  public DNS records. Its patches auto-merge;
- app-template, because one bump touches nearly every app;
- the cluster core: Kubernetes, Cilium, CoreDNS, Multus, Envoy Gateway, Rook-Ceph, the
  CSI drivers, the snapshot controller, OpenEBS and Flux, plus tuppr, etcd-defrag and
  the Intel GPU resource driver;
- the databases: MySQL, CNPG Postgres, its operator charts and its PgBouncer pooler image,
  the TimescaleDB operand, and Dragonfly and its operator;
- mysqld-exporter, because it runs in the realm database pod and a bump restarts MySQL;
- qBittorrent, because trackers approve clients by version and going back below 5.3
  resets the WebUI settings. Its digest rebuilds still auto-merge;
- Resolvarr, a young image that holds every arr API key;
- Grafana, because an update can migrate its database, and its volume has no backup;
- Silo, because a release may migrate its database and it cannot be downgraded. The
  commit status `Silo Update Test` on the PR says how the new version did on a restored
  copy of the database ([`update-test`](../kubernetes/apps/update-test)). It only reports;
- the AzerothCore server image and the kopiur chart.

Claude Review can hold one of these bumps, never approve it. On a Renovate PR its check
fails when the verdict is "Changes required before merge", and Renovate leaves a PR with a
failed check open for a person. Every other verdict passes, "Unverified" included. To hold
a bump yourself, close its PR or push a commit to its branch.

Of those rules the trusted digests, the `kubernetes/` charts and images, the mise tools,
the Renovate presets and the shared workflow pins wait for all their checks. The others
set `ignoreTests: true`: Renovate turns on GitHub auto-merge as it opens such a PR, and
GitHub merges it once the four [required checks](#required-checks-on-main) have passed,
about a minute later, whatever the other checks say. The mise tools wait because the jobs
that try some of them, Talos and Scripts Test, are not among the four. Some, such as
kubectl and helm, no check runs.
The rules that do not wait cover the
raidscope and wow-panel images, so a new release of either rolls out with no merge by
hand (a major of either waits for a person). A minor bump from a 0.x version of a mise tool
or a GitHub Action merges by itself too, on purpose, although the upstream preset titles
those as breaking (`!`).

The pins of the shared `materia-ops/.github` workflows (the secret scan and the label-sync
watchdog) auto-merge once all their checks are green, because the maintainer already merged
each commit they move to. The bump's PR runs the new secret scan but not the new watchdog,
which first runs on its next daily schedule. The pins carry no release age, because Renovate
finds no release date for a pin that follows `main`, and the 3-day age would hold them as
pending forever.

The two Ansible Galaxy collections in `infrastructure/requirements.yaml` are looked up
as GitHub releases, not on Galaxy: a Galaxy outage in December 2026 stopped every
home-ops update for hours, because of the host-error rule below. A collection added
there needs its own `overrideDatasource` rule, or its lookups go to Galaxy again. The
image build still installs from Galaxy.

A rule that is meant to wait for more than the required checks, such as Konflate or Claude
Review, needs `platformAutomerge: false` beside `ignoreTests: false`. The org preset turns
GitHub auto-merge on, and GitHub waits for the required checks only. With it off, Renovate
merges the PR itself on a later run, once every check that has reported is green: a failed
check leaves the PR open, and one that has not started yet holds it back only if it is
required.

The Renovate runner pin (`RUNNER_VERSION` in the workflow) is the one
self-update Renovate cannot recover from on its own, so its PR opens only after
a 1-day soak (tracked as a GitHub release: GHCR carries no release timestamps), and
only between midnight and 4am Melbourne time,
and a PR that moves it is **canaried**. Renovate does not merge that PR: it calls a
branch green when no check has failed, and it twice merged a pin whose canary had not
run ([#2800](https://github.com/materia-ops/home-ops/pull/2800),
[#2868](https://github.com/materia-ops/home-ops/pull/2868)). The workflow's `merge`
job merges it instead, and only after the canary job succeeded on the same commit, so
a canary that fails or never starts leaves the PR open.

The `merge` job holds no 1Password secret and merges with `GITHUB_TOKEN`. It takes
only a PR that `materia-minion[bot]` opened from `renovate/renovate-runner`, the
branch name the rule's `groupSlug` pins, and refuses one that carries a commit by
anyone else. It then waits up to ten minutes for the commit's other checks, as
Renovate's own automerge did: none may have failed, and Renovate Lint, which validates
the config with the new runner, must have passed. A merge made with `GITHUB_TOKEN`
starts no `push` workflow, so Zizmor and Secret Scan do not run on that commit on
`main`; both ran on the PR. If the job does not merge, it says so in a comment on the
PR.

The canary runs on `pull_request_target`, so it is main's copy of the workflow
under `ci-main`. It takes only the candidate version from the PR head, read through
the API and accepted only as a bare `X.Y.Z`. It runs that image as a full dry run
with a read-only App token. The run's own check is named only `Renovate`, so the
verdict also goes on the PR head as a **`Renovate canary`** commit status: pending
from the job's first step, then success, failure or error. Before every run the
image's keyless signature is verified against
Renovate's own build workflow identity, since the soak does nothing against a
re-pushed tag. The check is tried up to three times, 20 seconds apart, because
cosign's exit code does not separate a registry blip from a bad signature; only a
passing check lets the run continue, and a retried attempt leaves a warning on the run.
Two guards make a bad runner loud instead of silent
([#1681](https://github.com/materia-ops/home-ops/pull/1681)): `NODE_OPTIONS`
strict mode turns a startup crash into a red **Run Renovate** step, and **Assert
every repository finished** reads Renovate's log and fails the run when any
repository in the autodiscover list is missing from it or aborted hard —
transient or by-design results (a PR merged under the run, a paused repository)
only warn. One of those is a host error: when a registry or index answers a lookup with
a 5xx or a rate limit, Renovate abandons the whole repository for that run, and the run
stays green. The sixth such run in a row sends one Pushover message naming the host, and
a run that skips nothing resets the count. A failed scheduled or dispatched run pages
Pushover directly from the workflow within seconds (`op://ci/pushover`); the gatus `ci`
dead-man remains for the case a disabled schedule never runs at all, and
`RenovateTriggerStale` for the case where runs stop finishing. To trial a newer runner
by hand, dispatch the workflow with the `version` input; the runbook is in
[operations.md](operations.md#known-failure-modes-and-their-runbooks).

### `ansible.yaml` — infrastructure configuration

Configures the hosts outside the cluster from `infrastructure/`: the two Pi-holes
(`pi-0`, `pi-1`: networking, dnscrypt-proxy, Pi-hole, unattended upgrades), the Proxmox
host `pve-0` (unattended upgrades) and the PiKVM (nightly update timer, kvmd overrides,
web UI login and TOTP, certbot), plus the observability play (the node exporter, the
`ext4_metrics` error-counter timer and, except on `pi-1`, the smartctl exporter) on
every host except the PiKVM. Its read-only
root needs the `pikvm` play's rw window, so that play installs its node exporter and
ext4 timer, and a `node_exporter_version` bump reaches the
PiKVM on its next `pikvm` run rather than with the other hosts. That keeps an offline
PiKVM from blocking exporter bumps.

The toolchain (Python, `ansible-core`, the Galaxy collections, `op`) is baked into a
job image built from `infrastructure/Dockerfile` and published to the **private** GHCR
package `ghcr.io/materia-ops/home-ops-ansible`. The tag is the first 16 hex characters
of a hash of the Dockerfile, `requirements.txt` and `requirements.yaml`, so the image is
rebuilt only when one of those changes:

- `<hash16>` — built by `main`'s own run of this workflow, with a build-provenance
  attestation. `main` reuses an existing tag only after `gh attestation verify` proves
  it was built on `refs/heads/main`. Any ref with `packages: write` can overwrite a tag,
  so a tag without that attestation is rebuilt.
- `dev-<hash16>` — built by a dispatch on any other ref. It is not attested, and `main`
  never reads it.

Nothing prunes old tags yet, so every input change leaves its previous image (and its
attestation) behind in the package.

PRs run a credential-less **Validate** on a GitHub-hosted runner. When the image inputs
are unchanged, it pulls the published `<hash16>` image. When they changed, or for a
fork without GHCR access, it builds the image locally (unpushed). It then syntax-checks
the playbook in the image. The self-hosted job is gated off the `pull_request` path
entirely. On push to `main` (and manual dispatch):

1. **Image** — on a GitHub-hosted runner, reuses the tag if it exists (and, on `main`,
   is attested), otherwise builds, pushes and attests it, and hands on the
   digest-pinned `tag@sha256` reference.
2. **Plan** — in parallel with Image, on a GitHub-hosted runner; derives `--tags` and
   `--limit` from the changed paths that can touch a host (`infrastructure/` minus
   Markdown outside roles, plus `talos/nodes/`; a renamed file counts under its old
   and new path) with
   [`.github/scripts/ansible_scope.py`](../.github/scripts/ansible_scope.py):
   `roles/dnscrypt_proxy/` → `dnscrypt`, `roles/ext4_metrics/` → `observability` and
   `pikvm` (both plays include it), `roles/network/` → `network`, `roles/pihole/` or
   `talos/nodes/` → `pihole`, `roles/pikvm/` → `pikvm`,
   `roles/unattended_upgrades/` → `unattended_upgrades`,
   `inventory/group_vars/` → `observability`, each on every host its play targets;
   `inventory/host_vars/<host>.yaml` → every play, limited to that host. Structural
   files (playbook, `inventory/hosts.yaml`, requirements, `ansible.cfg`, Dockerfile,
   `known_hosts`) and any path it doesn't recognise (a new role, say) widen the run to
   everything rather than being skipped, and a run's scope is the union over its paths.
   On push, the diff runs from
   the commit of the **last successful push run on `main`**, not from the push's own
   `before`, so a cancelled or failed run's changes fold into the next one; with no
   usable diff (no earlier success, an unexpected compare result, the 300-file API cap,
   an API error) it runs everything. A dispatch takes its `tags` and `limit` inputs
   verbatim, and a blank value means everything.
3. **Check + Apply** — waits for the maintainer's
   [approval](#credentials-and-host-keys), then runs as one job on the self-hosted runner
   (LAN access to the hosts), in the job image, so a run pays for one runner cold start and
   no installs:
   `ansible-playbook --check --diff` against the live hosts, then Apply if Check passed,
   on push to `main` (or manual dispatch on `main` with `check_only=false`). Check and
   Apply are steps of the same job, so **re-running a failed Apply re-runs Check too**.
   A failed Check never reaches Apply.

Only one run touches the hosts at a time: the Check + Apply job sits in a single
`ansible-hosts` concurrency group shared by every event and branch, check-only
dispatches included. GitHub keeps one running and one pending job per group, and a
third arrival cancels the pending one. That cancellation loses nothing, because the
next push run diffs from the last successful Apply; to apply a cancelled push sooner,
**Re-run all jobs** on it. Before Check, an Apply-capable run (push, or a `main`
dispatch with `check_only=false`) fails if its commit is behind the last successful
push run, so rerunning an old run, or a run that reached the group after a newer one,
cannot roll the hosts back. [`.github/scripts/ansible_last_applied.py`](../.github/scripts/ansible_last_applied.py)
does that lookup for both Plan and this guard.

The network, dnscrypt and pihole plays are `serial: 1` + `any_errors_fatal` with a
verification between hosts (the interface still connected; a DNS resolve; the web UI
answering on its ingress hostname), so a bad change can only take out one Pi-hole before
the rollout stops.

**Dependency updates.** `requirements.in` pins `ansible-core`. Renovate's `pip-compile`
manager bumps that pin and regenerates `requirements.txt`, a `uv pip compile
--generate-hashes` lock that pip installs with `--require-hashes`. The plain
`pip_requirements` manager is disabled for the lock, because it would bump the
transitive pins without regenerating their hashes. Updates to the image inputs (the
Dockerfile's base images, both requirements files) are grouped and open weekly, before
6am Monday, because each image change triggers a full Apply on merge. Up to three PRs
can open: **ansible job image**, a separate one for a major or 0.x-minor bump, and lock
maintenance, which refreshes the transitive pins.

**Coupled holds.** Two `allowedVersions` holds in `.renovaterc.json5` keep the image on
a working combination:

- **`ansible-core` < 2.22.** Set when prometheus.prometheus 0.30.x declared
  `requires_ansible: ">=2.14.0,<=2.21.99"` in its runtime metadata.
- **Python < 3.15** (the Dockerfile's `python` base image). ansible-core 2.21 crashes
  on import under 3.15, because `dataclasses._is_type` was removed.

The Python hold exists only because of the ansible-core one, so the two move together.
Their trigger has fired: prometheus.prometheus 0.31.0, pinned since
[#2784](https://github.com/materia-ops/home-ops/pull/2784), admits ansible-core 2.22
(`<=2.22.99`), and ansible-core 2.22 supports Python 3.15. The follow-up PR is owed:
raise the holds to `<2.23` and `<3.16`, and bump `--python-version` in the
`requirements.txt` uv header, which Renovate's regeneration otherwise keeps at 3.14.

#### Credentials and host keys

Check + Apply holds root-equivalent SSH to every host, so it does not use the general
CI token (`OP_CI_SERVICE_ACCOUNT_TOKEN`). Its token, `OP_INFRA_SERVICE_ACCOUNT_TOKEN`, belongs to a
dedicated service account that reads only the `infrastructure` vault (the `ansible` SSH
key, the `dnscrypt` stamps, and the `pikvm` item's web UI password, TOTP seed and
certbot Cloudflare token) and `pihole`, and it exists only as a secret on two GitHub
Environments:

- **`infrastructure`** — deployment branches: `main` only, required reviewer. Every run on
  `main` waits for the maintainer before Check + Apply starts: a push, and a dispatch with or
  without `check_only`.
- **`infrastructure-preview`** — any branch, required reviewer. A `check_only` dispatch
  from a branch (to dry-run a workflow or role change against the live hosts before
  merge) waits for approval. Read the branch diff before approving: the branch's own
  workflow file runs with the token, so the approval is the control, not the
  `ref == main` guard on Apply. A run left waiting still sits in the `ansible-hosts`
  concurrency group, so main's Check + Apply queues behind it: approve it, or reject or
  cancel it, rather than leaving it pending.

The job picks the Environment from `github.ref`. A workflow on any other branch or PR
that names the secret gets nothing without passing one of these gates.

The approval sits before Check, not between Check and Apply, because Check already logs in
with the root key and runs the tasks marked `check_mode: false`. Before approving a run on
`main`, open its **Plan** job: for a push the log lists the files changed since the last Apply
and the tags and hosts they resolve to. Approving is the maintainer's click; no automation
and no agent session does it.

Answer a waiting run rather than leaving it. A run nobody approves fails after 30 days, and
until then the hosts lack the change. When a newer push run comes in behind it, reject or cancel
the older one first, then approve the newer: it covers everything since the last successful
push run, and an older one approved after it is refused. A dispatch covers only the tags and
hosts it was given. A rejected run counts as failed, so its changes go out with the next push
run, or when that run is re-run and approved.

Host keys are pinned in [`infrastructure/known_hosts`](../infrastructure/known_hosts)
with `StrictHostKeyChecking=yes`, keyed by inventory name through `HostKeyAlias`, so a
DNS answer or IP change never alters which key is trusted. A rebuilt or reflashed host
generates new keys and its plays fail with "Host key verification failed" until the
file is updated:

1. On the host's console (not over the network), read the new key:
   `cat /etc/ssh/ssh_host_ed25519_key.pub` and `ssh-keygen -lf` it for the fingerprint.
2. Replace that host's line in `infrastructure/known_hosts` (`<inventory-name> ssh-ed25519 <key>`)
   and open a PR. Merging it queues a run of every play, which waits for approval.

A key mismatch on a host that was _not_ rebuilt is an incident, not a chore. Don't
update the file to make CI green until the cause is understood.

### `tag.yaml` — monthly repo tag

Monthly (or manual) date-based tag on `main` via the github-bot App, giving coarse
restore points for the whole cluster state.

### `labeler.yaml` — housekeeping

Auto-labels PRs by touched area (`.github/labeler.yaml`). It runs on `pull_request`
with `GITHUB_TOKEN` only, so it holds no 1Password token. The label set itself is not
defined here: the org-wide label sync in
[`materia-ops/.github`](https://github.com/materia-ops/.github) owns it for every
repository, so a new label is added to its `labels.yaml`.

### `label-sync-watchdog.yaml` — is the org label sync still running

Daily (or manual) call of the report-only reusable watchdog in `materia-ops/.github`.
It opens one issue here when that repo's nightly label sync is disabled or has not
succeeded for more than three days. The schedule lives in this repo because GitHub
disables schedules in a public repo after 60 days without activity, and that one is quiet.

### `claude-review.yaml` — report-only PR review

Runs Claude Code on every same-repo, non-draft PR and posts **one** top-level comment,
which gives the file and line of each problem that has one. For dependency bumps it walks every release between old and new
and maps findings against what this repo actually configures; for everything else it
checks manifests, Flux wiring and CLAUDE.md conventions. It is report-only (L1): it
never approves, requests changes or merges, and its tool allowlist is read-only plus
`gh pr view|diff|comment` and `gh release list|view`. It runs Opus 5.6 at high effort.

The comment's format is fixed. The verdict is its first line and is one of three values:
safe to merge, changes required before merge, or unverified with the missing evidence
named. On a dependency PR the `**Mechanical**` line sits directly under it. The sections
follow in a set order, each left out when empty: breaking changes, deprecations,
problems, docs affected, features worth adopting, what it checked, what it could not
verify, sources.
A PR that was only rebased gets no new comment, with two exceptions. An earlier verdict
that asked for changes always gets a new one. An earlier verdict that was unverified or
waited on something outside the diff, such as another PR merging, is checked again, and
the reviewer comments if it has changed.

**Docs affected** names, by file and heading, the passages that a change makes wrong or
incomplete, at most four, and never for a version bump. The reviewer greps the Markdown
files for the names and old values in the diff instead of reading the docs, so it can miss
a passage that uses other words. It is report-only: an entry is not a problem and does not
change the verdict.

On a dependency PR the comment also carries a `**Mechanical**` line. It reads `yes`
only for a digest or patch bump of one dependency that is not a Talos or Kubernetes
component and that no `automerge: false` rule in `.renovaterc.json5` holds for a person,
whose release notes were all read, and whose konflate comment for the PR head
either reports no rendered changes, for a diff outside `kubernetes/`, or calls the change
Routine and lists nothing but that dependency's images. A failed condition reads `no` and
names it; missing evidence reads `unknown`. The line is report-only: nothing merges on it.

One verdict has an effect. On a PR that Renovate opened, the job's last step
([`review_verdict.py`](../.github/scripts/review_verdict.py)) fails when the review it just
posted says "Changes required before merge", which stops an automerge that waits for the
checks. It reads the verdict from the `gh pr comment` command in Claude's own output, not
from the PR, where someone else could have written one. A missing or malformed verdict
passes, and so does every verdict on another author's PR. The verdict is still a model's
answer to text that strangers wrote. An instruction hidden in a release note can hold a
good bump until a person looks, or talk the review into "Safe to merge", which leaves the
PR where it would be without this step. It cannot merge anything. The step sees one run
only, which is why a rebased PR gets a new comment when the earlier one asked for changes.

Two limits of the job shape those conditions. Its token cannot read the private
first-party repositories, so for a `ghcr.io/materia-ops` image the reviewer takes the
release notes Renovate quotes in the PR body, and only when the fleet bot authored the
PR. The runner cannot reach konflate's diff API, so the reviewer judges the render from
konflate's comment, which counts the changed resources without naming them.

Three kinds of evidence behind a `yes` are thinner than the rest, each allowed on purpose:
first-party notes that are commit titles quoted by Renovate, a wrapper image judged on the
notes of what it wraps, and a bump outside `kubernetes/`, which konflate does not render.

Anyone can comment on a public PR, so the reviewer tells konflate's comment and its own
earlier comments from look-alikes by who posted them, not by how they look. A workflow
step fetches konflate's by the ID of the GitHub App that posted it as itself, not for a
person ([`konflate_comment.py`](../.github/scripts/konflate_comment.py)), and waits up to
three minutes for the head commit's render. That App is `materia-status` (6457363). The
reviewer's own comments are the ones the job's token authored
(`viewerDidAuthor`), which no login can imitate, that start with `**Verdict**`, which no
other workflow commenting under that token does. That holds for the verdict and the rule
that skips an already-reviewed change as well as for the Mechanical line.

The review runs `claude -p` itself instead of using claude-code-action, because the
monthly API credits of the Claude plan pay for the first and not for the second.
[`run_review.py`](../.github/scripts/run_review.py) signs in with the API key. When that
login cannot be used (credits gone, key rejected or missing), it runs the review on the
subscription instead and the job shows a warning. Its log line names the login that was
used and the estimated cost. A review that started and failed is not run twice, unless
the credits ran out during it.

Commands that Claude starts would inherit the API key, and one of them may post a comment.
So the step sets `CLAUDE_CODE_SUBPROCESS_ENV_SCRUB`, which takes the key out of their
environment and, with bubblewrap installed, hides other processes from them. Claude's own
file reads are kept out of `/proc`. The runner also keeps each step's outputs, the logins
among them, in files under `RUNNER_TEMP`, so a step deletes those before Claude starts.

When a run fails, a later step prints the error code from Claude's output file, which the
log otherwise leaves out. It prints the result message too only when the model never ran;
after that the message can carry text shaped by the PR.

It runs on `pull_request_target`, so main's copy of the workflow holds the credentials
under `ci-main`. It loads only `ANTHROPIC_API_KEY` and `CLAUDE_CODE_OAUTH_TOKEN` from
`op://ci/claude` and comments with `GITHUB_TOKEN`; the github-bot key never enters it. The workspace root is main's
tree, so CLAUDE.md, `.claude/` settings and the evidence script are never the PR's. The
PR head is checked out under `_pr/` as data for the model to read. A same-repo guard
keeps forks out. The prompt treats PR bodies and changelogs as untrusted data.
Residual risk: a prompt injection in a PR could leak a Claude login. The API key draws on
prepaid credits with auto-reload off, so a leaked key can spend only the credits on the
account until it is revoked.

Before the model runs, an **upgrade-evidence** step collects the release notes
deterministically instead of leaving the research to the model.
[`.github/scripts/upgrade_evidence.py`](../.github/scripts/upgrade_evidence.py) reads
the PR diff, finds every version change (OCIRepository chart tags, HelmRelease image
tags, single-line `image:`/`imageName:` references, `# renovate:` annotated pins, Talos
installer images, `.mise/config.toml` pins, pinned `uses:` actions), and cross-checks
them against the Renovate table and title. Image flavour suffixes
(`18.6-standard-bookworm`) are dropped when comparing a tag against release versions.
For a chart bump it also reads `appVersion` from both chart versions with
`helm show chart` and adds the **inner application** as its own row. That is where
breaking changes tend to hide: the external-dns 1.21→1.22 chart bump (#1728) shipped
the app's 0.22 annotation-prefix change, which was only in the app's release notes.
It resolves each dependency to an upstream repo (Renovate source link, then
[`evidence-sources.yaml`](../.github/scripts/evidence-sources.yaml) overrides, then the
chart's `sources`/`home`, charts-mirror metadata, the OCI `image.source` label, then
the `ghcr.io/<owner>/<repo>` pattern), and pulls the notes for **every** release in the
range from GitHub, Codeberg or GitLab releases, falling back to `CHANGELOG.md`. Its
Markdown output, `.review-evidence/upgrade-impact.md`, starts with a summary table and
labels rollbacks, digest-only rebuilds, and anything it could not resolve
(`UNRESOLVED`) or had to cut to fit its size caps (`truncated`). The prompt tells the
model to read this file first, cover every row, and go upstream itself only for those
gaps.

Trust model: the step runs with the read-only `github.token`, never the App token or
the 1Password secrets. It is `continue-on-error` with a 3-minute timeout, and the
script keeps its own time budget below that so it always writes a file, marking any
rows it did not reach as `UNRESOLVED`. If it fails anyway, the model researches
unaided. The script runs from the workspace root, which is main's tree, so a PR
cannot change the code that gathers evidence about itself. The flip side is that a
change to the script takes effect for reviews triggered after it merges, so the PR that
changes it is reviewed with the old script. The step
deletes `.review-evidence/` before writing, so a PR cannot plant a forged evidence
file. Release notes are third-party text: the file is labelled untrusted, HTML
comments are stripped, and code fences are neutralised so a note cannot break out of
its quoted block.

### `recyclarr-drift.yaml` — TRaSH Guides changes to review

The recyclarr configs use guide-backed profiles, so scores, default CF groups and
default CFs follow TRaSH on every sync without a config edit, and the configs list
only deliberate deviations. That makes upstream changes silent, and the optional ones
can never arrive on their own. Weekly (and on pushes that touch the configs or
baseline), [`.github/scripts/recyclarr_drift.py`](../.github/scripts/recyclarr_drift.py)
shallow-clones the TRaSH JSON, lists everything it offers each instance, and diffs that
against the reviewed baseline in `kubernetes/apps/media/arr-apps/recyclarr/drift-baseline.json`.
It reports new optional groups and CFs (a decision to make), default flips in either
direction (something started or stopped syncing), groups and CFs that left upstream,
and config problems: trash_ids that no longer exist, `select` entries the guide has
since made default or required, and a baseline older than the configs. Findings go to
a single open issue ("recyclarr: TRaSH Guides changes to review"), refreshed in place
and closed when clean. The lookup only matches issues the Actions bot opened, so an
issue anyone plants with the marker is never edited. It is report-only (L1) and never
edits the configs.

To clear the issue, decide each item in the config (`add`, `select`, `exclude`, `skip`),
then accept the rest and commit both:

```sh
python3 .github/scripts/recyclarr_drift.py --update-baseline
```

### `api-version-drift.yaml` — manifests behind the cluster's CRD versions

A chart bump can install a newer CRD version while manifests stay on the old one. The
old version keeps working until upstream stops serving it, and then Flux applies fail.
Nothing else flags that window: `yaml-language-server` and konflate only complain once
a version is gone. Weekly (and on manual dispatch),
[`.github/scripts/api_version_drift.py`](../.github/scripts/api_version_drift.py)
reads `all.json`, which crd-schema-publisher builds from the live cluster's CRDs. It
fetches it from the Pages project's own alias,
`https://materia-k8s-schemas.pages.dev/all.json`, not `schemas.materia.wtf`: the
zone's "Block Non AU" rule and Bot Fight Mode return 403 to GitHub-hosted runners. If
the Pages project (set by `cfPagesProject` in the crd-schema-publisher HelmRelease) is
renamed or replaced, update `INDEX_URL` in the script: the old alias keeps serving its
last build, so the check would go stale without failing. It compares that with every
`apiVersion`/`kind` pair under `kubernetes/` (`.yaml` and `.yml`, any case): top-level
documents, nested references such as Flux `healthChecks`, and YAML embedded in strings
such as inline patches. It reports five things:

- versions the cluster does not publish for that kind;
- kinds the cluster does not have at all;
- versions older than the newest published one, by Kubernetes priority (GA over beta
  over alpha, then the higher major and minor), so `v1` outranks `v2alpha1`;
- allowlist entries that no longer match anything;
- pairs it cannot parse, such as a malformed version or a value behind a custom YAML
  tag. Core-group versions (`v1`) and Flux `${VAR}` substitutions are skipped on
  purpose and not counted.

Findings go to one open issue, refreshed in place and closed once clean. The lookup
only matches issues the Actions bot opened, so an issue anyone plants with the marker
is never edited. The run fails, rather than closing the
issue, if the index is not JSON (the site answers unknown paths with an HTML page and
status 200) or not shaped like `all.json`, a sentinel kind (HelmRelease, Kustomization, ExternalSecret) is missing,
or under 90% of the repo's CRD kinds are in the index. PRs that touch the script, its
allowlist or the workflow get a dry run that writes the report to the job summary and
never touches the issue. It is report-only (L1).

Limits:

- The index shows the live cluster, so it can only see a new version after the chart
  bump reconciles. A bump that removes a version in the same release is a
  pre-merge question for the Claude Review comment.
- crd-schema-publisher publishes every version that has a schema, served or not, so
  a version the CRD still lists with `served: false` does not count as unpublished.
- Kubernetes built-in groups and kustomize's own config kinds are skipped. Core API
  deprecations belong to the Talos/Kubernetes upgrade checks.
- Group moves, such as an `x-k8s.io` experimental kind graduating into another group,
  show up only as "kind not on the cluster" once the old CRD is removed.

To keep a stale version on purpose, add it with a reason to
`.github/scripts/api-version-drift-allow.yaml`:

```yaml
allow:
    - apiVersion: example.io/v1beta1
      kind: Widget
      reason: v1 drops spec.legacyField, which the chart still sets
```

Run it locally with `python3 .github/scripts/api_version_drift.py` from the repo root.

### `pin-drift.yaml` — stale tool pins and unreviewed Renovate holds

Renovate fails silently in two ways. When it misreads a tool's release tags, that tool
never gets a PR. When a hold's reason goes away, the hold stays. Weekly (and on manual
dispatch), [`.github/scripts/pin_drift.py`](../.github/scripts/pin_drift.py) reports:

- pins behind upstream whose first missed release is more than 14 days old. It reads
  `.mise/config.toml`, the `github-releases` custom managers in `.renovaterc.json5` and
  the `# renovate: datasource=github-releases` annotations under `infrastructure/`, and
  asks GitHub directly, so a broken Renovate lookup does not hide the lag;
- 1Password CLI versions in workflows that differ from `infrastructure/Dockerfile`;
- pins it cannot look up. A tool whose tags carry a prefix, or whose mise name is not
  its GitHub repository, needs a line in the script's `UPSTREAM` table;
- holds with no review date or past it. A hold is a `packageRules` entry with
  `allowedVersions` or `enabled: false`, or an `ignoreDeps` name;
- review entries that match no hold any more.

Review dates live in `.github/scripts/renovate-holds.yaml`. `package` is one of the
rule's package names (or file names, for a rule without any), and `allowed` repeats its
`allowedVersions`, so raising a hold asks for a new date. `review_by: never` is for rules
that hold no version back:

```yaml
holds:
    - package: /library\/mysql/
      allowed: "<9.0.0"
      review_by: 2027-12-01
      reason: AzerothCore supports only the 8.4 LTS line
```

Findings go to one open issue, refreshed in place and closed once clean. PRs that touch
the script, the holds or `.renovaterc.json5` get a dry run in the job summary. The run
fails, and leaves the issue alone, when GitHub cannot be reached or an input is malformed.
It is report-only (L1). It does not see holds inherited from shared presets, images and
charts, or the companion repos.

Run it locally with `GH_TOKEN=$(gh auth token) python3 .github/scripts/pin_drift.py`
from the repo root.

### `repo-lint.yaml` — mistakes that already caused an incident

Starts on every PR to `main`. When the PR changes `kubernetes/**`, `talos/**`,
`bootstrap/helmfile/apps.yaml`, the script or the workflow, including by deleting a file or
moving it out, it runs
[`.github/scripts/repo_lint.py`](../.github/scripts/repo_lint.py) over the whole tree; on
any other PR the lint job is skipped. The last job, `Repo Lint - Success`, reports on every
PR and is a [required check](#required-checks-on-main): it passes when the lint passed or was
skipped, and fails when a job failed, timed out or was cancelled. Don't require
`Repo Lint - Recorded Traps`, which GitHub counts as passed when it is skipped, even if the
filter before it failed.

Each `check_*` function holds one assertion, and its docstring says what the mistake
breaks. It fails the PR when:

- a CNPG `ScheduledBackup` schedule does not have six fields;
- an arr app sets `ALLOWEDHOSTS` and an HTTP probe sends a `Host` that is not listed;
- the Authentik login stage does not set both session bindings to `no_binding`;
- a namespace that uses forward-auth is missing from the ReferenceGrants, or a grant has
  more than 16 `from` entries;
- `ecdhCurves` or the `external-dns.alpha.` prefix appears anywhere outside a comment;
- a CronJob runs under `concurrencyPolicy: Forbid`, or an app-template one leaves the
  policy unset, without `activeDeadlineSeconds`;
- anything but qui and the node can reach qBittorrent, or a route points at it;
- Playerbots `ResetBotLevel` is on;
- a YAML file under `kubernetes/` is reached from no kustomization, starting at the folder
  the `FluxInstance` syncs, so Flux never applies it. Every component counts as used, because
  some, such as `cnpg/restore`, are only for opting into. Other file types are not checked;
- a release in the bootstrap helmfile has a HelmRelease that takes a value from `valuesFrom`,
  which the bootstrap does not read, and overrides nothing under the same top-level key;
- one change both adds and removes Talos encryption key names, drops the key that is
  listed first on `main`, points a name at another secret, or lists the plaintext
  `identity` provider first. Rotate a key over separate PRs: add the new key, rewrite
  every Secret, then drop the old one. The check cannot see whether the Secrets were
  rewritten.

It reads the source YAML, so it misses chart defaults and values that Flux substitutes or
loads with `valuesFrom`. To add a check, write the function, list it in `CHECKS`, and give
it a failing fixture that reproduces the incident and a passing one. Run it locally with
`python3 .github/scripts/repo_lint.py` from the repo root.

### `rook-chart-check.yaml` — what a Rook chart bump hides

Starts on every PR to `main`. When the PR changes
`kubernetes/apps/rook-ceph/rook-ceph/cluster/**`, the script or the workflow, including by
deleting a file or moving it out, it runs
[`.github/scripts/rook_chart_check.py`](../.github/scripts/rook_chart_check.py), which
downloads the `rook-ceph-cluster` chart and:

- on a version change, comments the chart's default Ceph image before and after. The
  HelmRelease sets no image, so a new default changes the running Ceph version;
- in the same comment, lists overridden rules whose upstream definition changed, because
  the override or the copy in `cluster/prometheusrule.yaml` may be out of date;
- fails the PR when `prometheusRuleOverrides` names a rule the chart does not have. Helm
  ignores such a name, so a renamed rule would come back without its override.

On any other PR that job is skipped. The [required check](#required-checks-on-main) is the
last job, `Rook Chart Check - Success`, which passes and fails on the same terms as
`Repo Lint - Success`.

Run it locally with `python3 .github/scripts/rook_chart_check.py` from the repo root; it
needs `helm`.

### `scripts-test.yaml` — script tests

Runs `python3 -m unittest discover -s .github/scripts/tests` on PRs touching
`.github/scripts/**`, `image-pull.yaml`, `repo-lint.yaml`, `rook-chart-check.yaml`, the
lefthook config, the pinned tool versions, the secret-scan pin, the request-tracker
script or the Silo update test's two scripts. The upgrade-evidence fixtures are real PRs (#1728, #1734, #1761, #1917, #1924, #1953, #1955, #1965) with recorded API responses, so the suite runs
offline. Re-record a fixture with the command in the test module's docstring after a
deliberate behaviour change. The recyclarr-drift tests build a synthetic TRaSH tree in
a temp directory, the api-version-drift tests a small index and manifest tree, the
pin-drift tests a small repo tree with stubbed releases, the repo-lint tests a small
manifest tree and git repo, the docs-lint tests a small tree in memory and a git repo, the
rook-chart-check tests small chart archives and a git repo, the changed-files tests a git
repo in which files are edited, deleted and moved, the success-gate tests the `success` job
of each workflow that has one, the request-tracker tests made-up answers from Seerr, the
arrs and Silo, the Silo update test's made-up answers from GitHub and Kubernetes, and
the pre-push scan tests a git repo with a one-rule shared workflow. A last
step runs that hook with the real pinned rules, so a pin bump that would break it fails
here first.

### `talos.yaml` — validate the Talos machine configs

On PRs that touch `talos/**`, the render recipes or the pinned tool versions, runs
`just talos validate`: every node's config is rendered through the same layers as
`just talos render-config` and checked with `talosctl validate --strict --mode metal`.
It needs no 1Password access. The recipe generates a throwaway secrets bundle with
`talosctl gen secrets` and renders the templates with it in place of the bundle in
1Password, and the schematic ID is a placeholder, so nothing is sent to the Image
Factory. The schematic templates are rendered too, in both ISO modes, but only for template
errors. It catches template errors, unknown document kinds and fields, a template that
names a value the bundle does not hold, and a `ref+op://` reference left in a template,
which the Talos render never resolves. It does not check that values are right for
the cluster: an unknown `extraArgs` flag or an image tag that does not exist still
passes. Because the pinned `talosctl` does the checking, a Talos version bump PR
validates the templates against the new release.

### `zizmor.yaml` — workflow security lint

Runs zizmor on pushes to `main` and PRs that
touch `.github/**`. It is report-only: findings are uploaded to code scanning as SARIF
and never fail the check. Fork PRs are skipped, because they cannot be granted
`security-events: write`.

### `secret-scan.yaml` — secrets in the tree and its history

On pushes to `main` and every PR, calls the report-only reusable scan in
[`materia-ops/.github`](https://github.com/materia-ops/.github): gitleaks over the tree
and the full history, with its default rules plus the org's own. A finding fails the
check, which is [required](#required-checks-on-main), and names file, line and rule, never
the value; nothing is changed. It runs with
`GITHUB_TOKEN` and `contents: read` only. Deleting a flagged line does not clear the
check, because the history scan still sees it. A false positive is recorded in
[`.github/secret-scan-exceptions.toml`](../.github/secret-scan-exceptions.toml): one
entry per shape, with its reason and a regex that covers the whole match.

The lefthook pre-push hook (`.github/scripts/pre-push/secret-scan.sh`) runs the same
rules on the commits of a push, before they reach the public repo. It reads them from
the shared workflow at the commit this caller pins, so a pin bump moves both. The hook
is a convenience, not the control: it does not run without lefthook or with
`--no-verify`, and it leaves the format check of the exceptions file to this check.

### `renovate-lint.yaml` — Renovate config validation

On PRs that touch `.renovaterc.json5` (or the workflow itself), runs
`renovate-config-validator --strict` inside the same Renovate image `renovate.yaml`
executes. The two pins move together in the grouped runner-pin PR, so a new runner
version validates the config before it merges.

### `docs-lint.yaml` — names in the docs that do not exist

On every PR to `main`, runs [`.github/scripts/docs_lint.py`](../.github/scripts/docs_lint.py)
over every tracked Markdown file, `CLAUDE.md` and the app READMEs included. It compares
names with the tree; whether a sentence is true is for a reader. It reports:

- a relative link to a file or a heading that does not exist;
- a repository path in backticks that does not exist;
- a `just` command whose recipe does not exist, or that passes a parameter as `name=value`,
  which just takes as a plain word;
- a name written like a CI job (`Repo Lint - Success`) that no job has;
- an alert or a Kubernetes kind in backticks that no other file mentions;
- an item missing from one of four lists: the workflow sections above, the components table
  and the Ansible row in [repo-structure.md](./repo-structure.md), and the CRD releases in
  [bootstrap.md](./bootstrap.md);
- a `github.com/Malpractis` link (the org moved to `materia-ops`). This file is exempt: its
  [GHCR migration](#ghcr-namespace-migration-malpractis--materia-ops) section keeps them as
  history.

It fails only on what the PR itself breaks. A finding that `main` has too is a warning, so
old drift does not hold a Renovate automerge. Its one job, `Docs Lint - Names and Links`, is
never skipped, so it reports on every PR. Nothing requires it.

A name that is meant to be missing gets an entry in `.github/scripts/docs-lint-allow.yaml`,
and an entry that matches nothing any more is a finding too:

```yaml
allow:
    - name: .review-evidence/
      reason: the Claude Review job creates it at run time
```

Run it locally with `python3 .github/scripts/docs_lint.py` from the repo root. Without
`--base` it lists every finding, old ones included.

## konflate — PR gating and Flux visibility

[konflate](https://github.com/home-operations/konflate) runs **in-cluster** (`flux-system`
namespace) connected to `github://materia-ops/home-ops`:

- **PR status checks + diff comments** — renders the Flux state for each PR and posts
  what would change; this is the primary "will this do what I think" check before merge.
  It is advisory, not one of the [required checks](#required-checks-on-main).
- Serves a web UI at `konflate.materia.wtf` and refreshes state every 15 minutes.

## Flux delivery

- **Receiver webhook** — GitHub `push` events hit
  `flux-webhook.materia.wtf/hook/…` (through the Cloudflare Tunnel), so reconciliation
  starts seconds after merge; the 1 h poll interval is only a fallback. A Cloudflare
  WAF **Skip rule** above the "Block Non AU" geo-block whitelists the webhook paths —
  GitHub delivers from US IPs.
- **Alerts** — Flux notification-controller sends reconciliation errors to the
  in-cluster Alertmanager (→ Pushover), so a failed deploy pages without anyone
  watching CI.

## Companion repo pipelines

Application code lives in separate repos; home-ops consumes their published images by
digest/semver. The one exception is the docs site: the private vault repo builds it and
pushes it to GHCR as the OCI artifact `materia-docs:latest`, and the `starlight` app
fetches the newest one every five minutes, so a changed note needs no commit here.
The pattern wow-panel and raidscope share:

1. Conventional Commits → **release-please** maintains a release PR
   (feat → minor, fix → patch, `feat!` → major).
2. A human merges the release PR → tag → image build → push to GHCR.
3. The publish job fires `repository_dispatch: image-published` at home-ops → Renovate
   opens (and for these repos auto-merges, except a major) the bump PR.

Per-repo notes:

- **azerothcore-image** — also release-please, but the gates sit elsewhere. Its release
  PR is mechanical and merged by its own workflow; the image is built first and the
  version tag is applied to it afterwards. The human gates are the build-input PR in
  that repo and the home-ops bump PR, which never auto-merges. Builds take ~1h50m, so
  PRs that change build inputs open as **draft** (zero builds), get marked ready for
  exactly **one trial build**, and merge only when green (merge _promotes_ the trial
  image by digest, ~1 min; merging mid-build causes a full rebuild). When `main` moves,
  merge `main` into the build-input PR branch (never rebase or force-push) and let one
  fresh trial run. ccache seeding cuts warm builds; `versions.json` is the single realm
  gate.
- **wow-panel / raidscope** — the release-please pattern above. Both release builds check
  out the **release tag** (a past wow-panel bug built from `github.sha` and shipped an empty
  release), push by digest, and tag only after the scan and smoke test pass. A manual
  rebuild of either is a workflow dispatch on `main` that names the tag, which the workflow
  validates and checks out.

## GHCR namespace migration (malpractis → materia-ops)

The GitHub org moved from `Malpractis` to `materia-ops` (2026-07-18). Git-side
references (the `FluxInstance` GitRepository URL, konflate's `github://` repo, the
Renovate org preset) point at `materia-ops`, and the **GHCR image move is complete** —
nothing in `kubernetes/` references `ghcr.io/malpractis/*` anymore.

How each old-namespace reference was resolved:

| Reference                                               | Where                                                                                                                     | Resolution                                                                                                                                                           |
| :------------------------------------------------------ | :------------------------------------------------------------------------------------------------------------------------ | :------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `ghcr.io/malpractis/azerothcore-wotlk-playerbots`       | [`kubernetes/apps/games/azerothcore/app/helmrelease.yaml`](../kubernetes/apps/games/azerothcore/app/helmrelease.yaml)     | Moved to `ghcr.io/materia-ops/azerothcore-wotlk-playerbots` (1.5.1, the first release published under the org)                                                       |
| `ghcr.io/malpractis/*` comment                          | [`kubernetes/apps/games/azerothcore-db/app/pullsecret.yaml`](../kubernetes/apps/games/azerothcore-db/app/pullsecret.yaml) | Comment updated to `ghcr.io/materia-ops/*`; notes the pull PAT stays owned by the personal `malpractis` account                                                      |
| `ghcr.io/malpractis/raidscope` / `wlogs-parser` comment | [`kubernetes/apps/default/raidscope/app/helmrelease.yaml`](../kubernetes/apps/default/raidscope/app/helmrelease.yaml)     | Historical comment reworded to point here                                                                                                                            |
| `instance: Malpractis`                                  | `kubernetes/apps/torrents/qbitmanage/app/externalsecret.yaml`                                                             | Notifiarr instance label renamed to `Materia` (cosmetic); app has since been removed (replaced by qui)                                                               |
| GHCR host-rule username `malpractis`                    | [`.github/workflows/renovate.yaml`](../.github/workflows/renovate.yaml)                                                   | **Stays as-is** — this is the PAT-owning personal account (which still exists), not the org; the token authenticates against `ghcr.io` regardless of image namespace |
| Filter for **both** namespaces                          | [`.github/workflows/image-pull.yaml`](../.github/workflows/image-pull.yaml)                                               | Narrowed to `ghcr.io/materia-ops/` only — see [image-pull](#image-pullyaml--render-the-tree-and-verify-changed-images-on-prs) above                                  |

> [!NOTE]
> `github.com/Malpractis/...` links in old release notes, commit history, and this
> section are deliberate migration history. Everywhere else in the docs the
> [docs-lint workflow](../.github/workflows/docs-lint.yaml) rejects them.
