# Working in this Repository

The contract for making changes so that every pipeline stays green and Flux does what
you expect. Pipelines themselves are documented in [cicd.md](./cicd.md).

## Golden rules

1. **Git is the cluster.** Never make a persistent change with `kubectl` — drift
   detection reverts it on the next reconcile. `kubectl` is for reading and debugging.
2. **Everything goes through a PR to `main`.** The PR checks (konflate diff, Image
   Pull) are the safety net; pushing straight to `main` skips them.
3. **Conventional Commits, always** — `feat(scope):`, `fix(scope):`, `chore(scope):`.
   Companion repos cut releases from these; this repo's tags and history depend on them.
4. **Secrets never touch Git.** New secret material goes into 1Password (one item per
   app); the repo only ever references it (`ExternalSecret` in-cluster, `ref+op://` in
   bootstrap manifests, the secrets bundle for Talos).
5. **Alphabetical ordering** in resource lists, `ExternalSecret` data, and similar —
   insert new entries in their slot (see [repo-structure.md](./repo-structure.md#conventions)).

## Environment setup

```sh
mise trust && mise install   # installs pinned talosctl, flux, kubectl, helmfile, just, …
just                         # lists available recipes (bootstrap, kube, talos modules)
```

`mise` sets neither `KUBECONFIG` nor `TALOSCONFIG`: `kubectl`,
`flux` and the `just kube` recipes use whatever kubeconfig your shell already points at
(here it is obtained through 1Password). The bootstrap recipes do not depend on that:
they export `KUBECONFIG` for themselves, pointing at a `kubeconfig` file in the repo root
that their own stages fetch, so a rebuild never talks to the cluster your shell was
pointed at. `just bootstrap cluster` and `just talos generate-kubeconfig` write that
file: a plaintext admin kubeconfig, gitignored, which nothing reads unless you pass it
explicitly (`KUBECONFIG=./kubeconfig kubectl …`). Store it in your secret manager and
delete it rather than keeping it there day to day. Export `TALOSCONFIG` yourself before
running `just talos` or `just bootstrap` recipes
(here it is loaded just-in-time from 1Password, never kept in the checkout). Git hooks
come from lefthook (`.lefthook.toml`): formatting before a commit, and a
[secret scan](./cicd.md#secret-scanyaml--secrets-in-the-tree-and-its-history) of the new
commits before a push.

Every tool is pinned to an exact version in `.mise/config.toml`, and `.mise/mise.lock`
records each one's download URL and sha256 for linux-x64 and windows-x64; `mise install`
verifies against it. Renovate bumps both files together. For a manual bump, edit the
version in `config.toml` and run `mise lock` — never hand-edit the lockfile.

## The change lifecycle

```text
branch → commit (conventional) → PR → checks → merge → Flux deploys
```

1. **Branch and edit.** Keep the YAML schema header comments intact — they're how the
   editor validates against the cluster's actual CRD versions. Before pushing, render
   every affected app with `just kube render-local-ks <ns> <ks>` (flate; `<ks>` is the
   Flux Kustomization's name). It must render clean. `kustomize build` is only a rough
   fallback, because it cannot resolve Flux substitutions. The recipe is private, so
   `just kube` does not list it.
2. **Open the PR.** Watch for:
    - **konflate** comments the rendered Flux diff — _read it_; it's the ground truth of
      what will change in the cluster, including effects of shared components you may
      not have touched directly.
    - **Image Pull** checks that every changed image reference resolves in its registry.
      A failure here usually means a typo'd image reference — fix it before merge, not
      after.
    - **Validate (Image + Syntax Check)** (only when `infrastructure/**`,
      `talos/nodes/**` or the Ansible workflow file changed) checks the playbook without
      credentials; the live `--check` dry-run runs post-merge, gating
      the apply.
3. **Merge.** The GitHub webhook triggers Flux within seconds. If you're impatient or
   the webhook misfires: `just kube reconcile`.
4. **Verify.** `flux get ks -A --status-selector ready=false` and
   `flux get hr -A --status-selector ready=false` should both come back empty; a failed
   HelmRelease will also fire a Pushover alert via Alertmanager.

## Common tasks

### Adding a new app

1. Create `kubernetes/apps/<namespace>/<app>/` with `ks.yaml` + `app/` following an
   existing app in the same namespace (see
   [repo-structure.md](./repo-structure.md#anatomy-of-an-app)).
2. Add the app to the namespace `kustomization.yaml` (alphabetical slot), or to the
   group's `kustomization.yaml` when it joins one (e.g. `media/arr-apps/`).
3. Opt into components in `ks.yaml`: `kopiur/backup` if it has state (set
   `KOPIUR_CAPACITY`; `KOPIUR_SCHEDULE` defaults to `H * * * *`, which kopiur staggers on
   its own), `alerts`, `authentik-forward-auth` if it needs SSO without native OIDC, etc.
4. Secrets: create the 1Password item, add an `externalsecret.yaml`.
5. Routing: `httproute.yaml` against `envoy-internal` (LAN-only) or `envoy-external`
   (public via the tunnel). external-dns handles the records.
6. If the app is behind Authentik forward-auth in a **new namespace**, add the
   namespace to Authentik's ReferenceGrant/SecurityPolicy wiring — otherwise the
   app fails **closed** (a 500 on every request, or a login that cannot complete).

### Handling Renovate PRs

- Auto-merged classes (mise minor/patch, most chart and image minor/patch, trusted digests, own images) need no action —
  but a red auto-merge PR is a signal something upstream broke; investigate rather than
  force it.
- For chart **major** versions, read the upstream changelog; the konflate diff shows the
  rendered effect of values-schema changes.
- Some pins are deliberate — check for Renovate constraints/comments before "helpfully"
  merging a held-back update (e.g. MySQL is pinned `<9`; the iGPU nodes are i915-only,
  so driver-related bumps that assume `xe` don't apply).

### Changing PVC capacity

Change `KOPIUR_CAPACITY` in the app's `ks.yaml`; the `kopiur/backup` component owns the
PVC and sizes it from that value. The kopia mover cache is a separate PVC
(`kopiur-cache-<app>`), sized by `KOPIUR_CACHE_CAPACITY` and owned by the `SnapshotPolicy`.

### Moving an app's backups to another node

Change `KOPIUR_NODE` in the app's `ks.yaml`. Once Flux has applied it, delete the
`kopiur-cache-<app>` PVC with `--wait=false`. Finished mover pods hold it for up to an hour, and
runs in that time use a temporary volume. The first run after it is gone creates the cache on
the preferred node and starts cold.

### Restoring app data

```sh
just kube kopiur-restore <namespace> <app> [previous]
```

It suspends Flux for the app, scales it down, restores from the `materia` repository on the
NAS (`/mnt/apps/kopiur`) into the app PVC, then resumes Flux and waits for the pod to come
back Ready. Browse any PVC with `just kube browse-pvc <ns> <claim>`.

### Talos / Kubernetes changes

```sh
just talos apply-node matalos-c2      # after editing talos/ templates
just talos upgrade-node matalos-c2    # Talos version bump
just talos upgrade-k8s <version>      # Kubernetes version bump
```

Version bumps also arrive as Renovate PRs and are orchestrated in-cluster by tuppr.
Some machine-config changes only take effect with an upgrade, not just an apply.

### Infrastructure (Pi-hole) changes

Edit under `infrastructure/`, open a PR — CI syntax-checks the playbook (PRs never
reach the self-hosted runners); on merge, check mode runs against the live Pis and
then the apply, one Pi at a time. For an ad-hoc scoped run use the workflow's manual
dispatch (`tags`, `limit`, `check_only`).

### Companion-repo changes (azerothcore-image, wow-panel, raidscope)

Work lands there first; home-ops only merges the resulting image bump.

- **azerothcore-image build-input PRs: open as draft → mark ready for ONE trial build →
  wait for green → merge.** Merging promotes the trial image by digest (~3 min);
  merging mid-build triggers a full ~2 h rebuild. If `main` moved, merge `main` into
  the PR branch (never rebase or force-push) and let one fresh trial run.
- wow-panel and raidscope release PRs (release-please) are merged by a human, and
  their home-ops bump PR auto-merges. The azerothcore-image release PR is merged by its
  own workflow, and its home-ops bump PR is the human gate. In every case the image
  publish auto-notifies home-ops Renovate (`repository_dispatch`), so the bump PR
  appears within a minute — no manual bumping.
- If a promotion spans multiple concerns (new module + its conf + a pin), bundle them in
  one home-ops PR so Flux applies them atomically.

## Debugging a failed deploy

```sh
flux get ks -A            # which Kustomization is stuck
flux get hr -A            # which HelmRelease failed
kubectl -n <ns> describe helmrelease <app>
kubectl -n <ns> get events --sort-by=.metadata.creationTimestamp
kubectl -n <ns> logs deploy/<app> -f
just kube debug-node <node>    # privileged shell on a node when it's host-level
```

If an upgrade was interrupted and Helm is stuck in a rollback loop against a
forward-migrated database, **roll forward**:
`flux reconcile hr <app> -n <ns> --reset --force` — never roll back over a completed DB
migration.
