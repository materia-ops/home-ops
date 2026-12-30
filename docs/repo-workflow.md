# Working in this Repository

The contract for making changes so that every pipeline stays green and Flux does what
you expect. Pipelines themselves are documented in [cicd.md](./cicd.md).

## Golden rules

1. **Git is the cluster.** Never make a persistent change with `kubectl` — drift
   detection reverts it on the next reconcile. `kubectl` is for reading and debugging.
2. **Everything goes through a PR to `main`.** The PR checks are the safety net, and `main`
   takes no direct push. Image Pull, Repo Lint, Rook Chart Check and Secret Scan have to pass
   before GitHub allows the merge ([required checks](./cicd.md#required-checks-on-main));
   the konflate diff is for you to read.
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
   `just kube` does not list it. For `talos/` the check is `just talos validate`.
   `python3 .github/scripts/repo_lint.py`, run from the repo root, must be clean for both,
   and for a change to `bootstrap/helmfile/apps.yaml`. For the docs, and for anything they
   name, it is `python3 .github/scripts/docs_lint.py`.
2. **Open the PR.** Watch for:
    - **konflate** comments the rendered Flux diff — _read it_; it's the ground truth of
      what will change in the cluster, including effects of shared components you may
      not have touched directly.
    - **Image Pull** renders the whole tree with flate, then checks that every changed
      public image reference resolves in its registry; private `ghcr.io/materia-ops/*`
      images are skipped. A failure here usually means a manifest that does not render or a
      typo'd image reference — fix it before merge, not after.
    - **Repo Lint** fails on manifest mistakes that already caused an incident here
      ([cicd.md](./cicd.md#repo-lintyaml--mistakes-that-already-caused-an-incident)).
    - **Docs Lint** fails when the PR leaves the docs naming a path, link, recipe, job or alert
      that does not exist ([cicd.md](./cicd.md#docs-lintyaml--names-in-the-docs-that-do-not-exist)).
    - **Secret Scan** fails on anything credential-shaped in the tree or the branch's
      history; deleting the line later does not clear it.
    - **Talos - Validate** (only when `talos/**` or the tool pins changed) renders every
      node config.
    - **Claude Review** comments on the PR, with the upstream release notes on a
      dependency bump and the docs a change makes wrong on any other PR. Its verdict
      fails the check only on a Renovate PR, when it is "Changes required before merge".
    - **Validate (Image + Syntax Check)** (only when `infrastructure/**`,
      `talos/nodes/**` or the Ansible workflow file changed) checks the playbook without
      credentials; the live `--check` dry-run runs post-merge, once the run is approved,
      and gates the apply.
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
   group's `kustomization.yaml` when it joins one (e.g. `media/arr-apps/`). A new
   namespace gets its own directory and `kustomization.yaml` (copy a neighbour):
   `namespace:`, the `namespace` and `alerts` components, `pod-security` after `namespace`
   unless its pods need something that it refuses, `kopiur/secret` if any app in it is
   backed up, and the `resource.kubernetes.io/admin-access` label patch if one uses `gpu`.
3. Opt into components in `ks.yaml`: `kopiur/backup` if it has state (`KOPIUR_CAPACITY`
   defaults to 5Gi and `KOPIUR_NODE` to `matalos-c1`; `KOPIUR_SCHEDULE` defaults to
   `H * * * *`, which kopiur staggers on its own), `authentik-forward-auth` if it needs
   SSO without native OIDC, etc. `alerts` is not one of them: the namespace
   kustomization already carries it.
4. Secrets: create the 1Password item, add an `externalsecret.yaml`.
5. Routing: the `route:` block of the app-template HelmRelease (other charts name it
   `httpRoute:`) against `envoy-internal` (LAN-only) or `envoy-external` (public via the
   tunnel); a standalone `httproute.yaml` only where the chart's values cannot express
   the route. external-dns handles the records.
6. Network policy: a `networkpolicy.yaml` (`CiliumNetworkPolicy`) that admits the
   gateway the route is on and the node (`host`), as the recent apps do. If the app calls
   in-cluster Services, also copy their `cluster` rule for ports 32768-60999: without it,
   replies from a backend on the same node are dropped (cilium/cilium#47913).
7. Behind Authentik forward-auth (the route must be on `envoy-internal`): add the proxy
   provider, application and group binding to the matching `apps-proxy-*` blueprint and
   the provider to `18-outpost.yaml`; also add an `<app>-sso-guard` check to the gatus
   `config.yaml`. In a **new namespace**, add the namespace to both
   grants in `security/authentik/app/referencegrant.yaml` as well — otherwise the app
   fails **closed** (a 500 on every request, or a login that cannot complete); Repo Lint
   rejects a PR that forgets this.

### Removing an app

Flux never deletes a `kopiur/backup` volume, a `cnpg/app` database or Grafana, so an app
that is removed or renamed leaves its data behind.

1. Merge the PR that removes the app.
2. Once `kubectl -n <namespace> get ks <app>` finds nothing, delete what is left. This
   cannot be undone, and deleting the `Cluster` deletes the database volumes with it:

    ```sh
    kubectl -n <namespace> delete pvc <app>
    kubectl -n <namespace> delete clusters.postgresql.cnpg.io postgres-<app>
    ```

Do not leave a `Cluster` behind for long. It keeps running, but its backup store, schedule
and alerts went with the app, so nothing is backed up and its write-ahead log grows. The
kopiur snapshots and the Postgres archive stay after the deletion. An app added again under
the same name starts on the volume that was left, not on the newest snapshot.

Never drop only the `kopiur/backup` or `cnpg/app` line of an app that keeps running: the
data stays, but its backups stop, possibly without an alert.

### Handling Renovate PRs

- Auto-merged classes (mise minor/patch, most chart and image minor/patch, trusted digests, the raidscope and wow-panel images) need no action —
  but a red auto-merge PR is a signal something upstream broke; investigate rather than
  force it. The azerothcore image never auto-merges: merging its bump restarts the realm.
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
Some machine-config changes only take effect with an upgrade, not just an apply. After a
Kubernetes minor, raise `enforce-version` in the `pod-security` component.

### Infrastructure (Ansible) changes

Edit under `infrastructure/`, open a PR — CI syntax-checks the playbook (PRs never
reach the self-hosted runners). After the merge the run waits for the maintainer's approval
([cicd.md](./cicd.md#credentials-and-host-keys)); then check mode runs against the live hosts
and after it the apply, one Pi at a time. For an ad-hoc scoped run use the workflow's manual
dispatch (`tags`, `limit`, `check_only`), which waits for the same approval.

### Companion-repo changes (azerothcore-image, wow-panel, raidscope)

Work lands there first; home-ops only merges the resulting image bump.

- **azerothcore-image build-input PRs: open as draft → mark ready for ONE trial build →
  wait for green → merge.** Merging promotes the trial image by digest (~1 min);
  merging mid-build triggers a full ~2 h rebuild. If `main` moved, merge `main` into
  the PR branch (never rebase or force-push) and let one fresh trial run.
- wow-panel and raidscope release PRs (release-please) are merged by a human, and
  their home-ops bump PR auto-merges, except a major. The azerothcore-image release PR is merged by its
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

In a namespace with the `pod-security` component, `kubectl debug` on a pod needs
`--profile=baseline` or `--profile=restricted`: the default profile is refused.

If an upgrade failed or was interrupted after the app migrated its database, **roll
forward**: `flux reconcile hr <app> -n <ns> --reset --force` — never roll back over a
completed DB migration.
