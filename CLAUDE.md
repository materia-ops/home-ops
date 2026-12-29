# home-ops — contributor/session instructions

Flux GitOps monorepo for the Materia Talos Kubernetes cluster. Everything
merged here reconciles onto a live cluster: the default posture is small,
reviewable, reversible changes. This repo is PUBLIC — no secrets in git,
ever; secrets flow through ExternalSecrets (one 1Password item per app;
a credential with no single owning app has its own item, e.g.
`azerothcore`, `cloudflare`, `ghcr-pull`).

## Shared checkout — never do branch work here

A checkout of this repo may be shared by several concurrent working
sessions. Git branch, index, and working-tree state are per-checkout, not
per-session — a `git checkout` in one session silently moves HEAD under
every other one, and commits pick up whatever is in the shared index.

- Never run `git commit`, `checkout`, `switch`, `reset`, `rebase`, or
  `merge` in the main checkout. It stays on `main` and only moves by
  `git pull`.
- ALL branch work happens in an isolated worktree:
  `git worktree add <scratchpad>/wt-<topic> -b <branch> origin/main`.
  Edit, commit, and push from the worktree; remove it
  (`git worktree remove <path>`) once the PR is open.
- Foreign dirty files or an unexpected branch mean another session is
  mid-flight: leave its state alone and report it.

## Commit / PR style

Conventional Commits (`type(scope):`) on every commit; PRs are opened
with `gh pr create` and merged by the maintainer; a session merges only
when he explicitly says `land` (global agent rules, PR / CI).

Until home-ops runs Konflate 0.7.4, a PR that changes app manifests
carries no other file (docs, `CLAUDE.md`, Renovate config): the Konflate
check cannot render it otherwise (vault:
`konflate-ocirepository-not-ready`). A scan exception such a PR needs
goes in its own PR first; then merge `main` into the manifest branch.
Delete this paragraph when 0.7.4 lands.

## Layout

- `kubernetes/apps/<namespace>/<app>/` — workloads;
  `kubernetes/{flux,components}/` — shared machinery;
  `talos/`, `bootstrap/`, `infrastructure/` (ansible).
- `docs/` — committed public docs (start at docs/README.md). Work
  notes live in the private materia-vault (below), never in this repo.

## Conventions

- Alphabetical ordering everywhere order isn't functional (kustomization
  `resources:`, ExternalSecret `data:`, env lists): insert new entries in
  their slot, never append. Exception: Authentik flow/stage/policy/
  binding blueprints are order-load-bearing (`!KeyOf` requires the
  referenced entry earlier in the file) — never reorder those.
- New apps copy the pattern of a recently-added neighbor app, not an old
  outlier.
- Comments: stricter here than the global agent rules' Comments section.
  A diff adds no comment. One that seems essential, a trap a reader
  would walk into, goes in the PR body for the maintainer to decide; the
  reason for a change goes in the commit message and the PR body.
  Interface docs the global rule expects (a script header, a docstring,
  a workflow's purpose line) are not comments in this sense. Keep
  machine-read comments (`# yaml-language-server: $schema=` headers,
  `# renovate:` annotations). Don't strip existing comments outside your
  diff.
- A CNPG `ScheduledBackup` schedule has six fields, seconds first: a
  five-field value is read that way too, so a daily cron runs every hour.

## Cluster-safety rules

- Sessions change the cluster via PRs + Flux, not kubectl — no live
  kubectl/flux mutations unless the task explicitly asks for them.
- NEVER cut a stateful pod's shutdown short (`kubectl delete` with
  `--force`, `--now`, or a `--grace-period` below the pod's own):
  preStop hooks (e.g. the game server's world save) must finish.
- The `kopiur/backup` component OWNS the `${APP}` PVC. Never declare a
  second PVC for an app that opts into it. KOPIUR_CAPACITY sizes the PVC
  and KOPIUR_CACHE_CAPACITY is deliberately independent of it.
- Resources annotated `kustomize.toolkit.fluxcd.io/substitute: disabled`
  skip `${VAR}` substitution — check before relying on variables in
  that app.
- An app-template 5.x app that brings its own ServiceAccount manifest
  sets `global.createDefaultServiceAccount: false`, or the chart renders
  a conflicting default one, and names it in the controller's
  `serviceAccount.name`. Apps with no ServiceAccount of their own set
  neither.
- MySQL is pinned to 8.4 LTS: never bump the major, never automerge
  database images.
- Live PromQL through the Grafana MCP: named metrics with label
  matchers, one query at a time. No job-wide regex selectors,
  `count by (__name__)` or 30d `*_over_time`: broad queries have
  OOM-killed vmsingle. For "is this metric used", read
  `/api/v1/status/metric_names_stats?match_pattern=^<name>$` through the
  Grafana datasource proxy; for series per target,
  `scrape_samples_post_metric_relabeling{job=...}`. Brief subagents the
  same way.

## Definition of done

The `verify` skill (`.claude/skills/verify`) holds the mechanics of
steps 1 and 3.

1. `just kube render-local-ks <ns> <ks>` (flate) renders clean for every
   affected app. `kustomize build` is only a rough fallback — it can't
   resolve Flux substitutions, so a clean run proves less than flate.
   For `talos/` the check is `just talos validate`;
   `python3 .github/scripts/repo_lint.py` must be clean for both.
2. Conventions held (alphabetical ordering, neighbor-pattern layout,
   substitution rules).
3. Read the konflate rendered diff for the PR — it is the ground truth
   for what actually reconciles; confirm it matches intent. The PR
   comment is its summary: which commit rendered, any render failure,
   how many resources changed and, on a version bump, the image
   versions. On a dependency PR also read the Claude Review comment: it
   summarises the upstream release notes between the two versions, which
   `.github/scripts/upgrade_evidence.py` collects, so start a deeper
   review from it rather than from the upstream repo.
4. PR describes what changes on the cluster when it reconciles —
   behavior before vs after, not just which files moved — how it was
   validated, and a rollback note for anything stateful.

## Work docs

Code-describing docs (architecture, CI, troubleshooting) live in this
repo. Work-describing docs — decisions, plans, handovers, reviews,
prompts, anything cross-repo — live in the private
`materia-ops/materia-vault` Obsidian vault; its root `AGENTS.md` holds
the note contract (load the `materia-vault` skill before writing there).
