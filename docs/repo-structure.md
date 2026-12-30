# Repository Structure

How this repository is organised, the anatomy of an app, and the conventions that keep
it consistent. See [architecture.md](./architecture.md) for what the cluster looks like
at runtime and [repo-workflow.md](./repo-workflow.md) for how to make changes.

## Top level

| Path                                                     | Purpose                                                                                                                                                     |
| :------------------------------------------------------- | :---------------------------------------------------------------------------------------------------------------------------------------------------------- |
| [`kubernetes/apps/`](../kubernetes/apps)                 | Everything Flux deploys, one directory per namespace                                                                                                        |
| [`kubernetes/components/`](../kubernetes/components)     | Reusable Kustomize components apps opt into                                                                                                                 |
| [`kubernetes/flux/cluster/`](../kubernetes/flux/cluster) | The single Flux entrypoint (`cluster-apps` Kustomization)                                                                                                   |
| [`talos/`](../talos)                                     | Talos machine configuration (minijinja templates + per-node overrides)                                                                                      |
| [`bootstrap/`](../bootstrap)                             | Day-0 bring-up: helmfile (CRDs, then core apps) and kustomize resources                                                                                     |
| [`infrastructure/`](../infrastructure)                   | Ansible for out-of-cluster hosts: the two Pi-holes (dnscrypt, network, pihole), the PiKVM, and observability and unattended upgrades on the Pis and `pve-0` |
| [`.github/workflows/`](../.github/workflows)             | CI — see [cicd.md](./cicd.md)                                                                                                                               |
| [`.mise/`](../.mise/config.toml)                         | Toolchain versions (talosctl, flux, helmfile, kubectl, …) — `mise install` gets a working environment (two kubectl plugins aside, below)                    |
| [`.justfile`](../.justfile)                              | Task runner — `just` lists recipes, grouped into `bootstrap`, `kube`, and `talos` modules                                                                   |
| `bgp.conf`                                               | FRR BGP config for the UDM Pro side of the Cilium peering (IPv4). The one loaded on the UDM; hand-uploaded, not applied from the repo                       |
| `bgp-v6.conf`                                            | Variant of `bgp.conf` with an added IPv6 peer group. Not applied to the UDM; the Cilium side is IPv4 only                                                   |
| `docs/`                                                  | This documentation (committed); work notes live in the private materia-vault                                                                                |

`just kube snapshot-kopiur` and `just kube browse-pvc` call the `kubectl kopiur` and
`kubectl browse-pvc` plugins, which are not in `.mise/config.toml`: install them
separately, and keep `kubectl kopiur` in step with the kopiur operator version.

## Anatomy of an app

Every app follows the same two-layer pattern:

```text
kubernetes/apps/<namespace>/<app>/
├── ks.yaml            # Flux Kustomization(s): wiring, dependencies, components, substitutions
└── app/
    ├── kustomization.yaml
    ├── helmrelease.yaml       # usually bjw-s app-template or an upstream chart; the route
    │                          #   (envoy-internal / envoy-external) is part of its values
    ├── ocirepository.yaml     # chart source (OCI)
    ├── externalsecret.yaml    # 1Password → Secret via ESO (if needed)
    ├── networkpolicy.yaml     # CiliumNetworkPolicy: who may reach the app
    └── *.yaml                 # prometheusrule.yaml, grafanadashboard.yaml, rbac.yaml, …
```

The app's data PVC comes from `kopiur/backup`; never add a `pvc.yaml` to an app that uses
it. An app whose parts must reconcile in order, or separately, declares several
Kustomizations in the one `ks.yaml`, each with its own sibling directory
(`rook-ceph/rook-ceph/{app,cluster}`,
`network/envoy-gateway/{app,config,external-pve-0,external-services}`); `dependsOn` and
`just kube render-local-ks` take the Kustomization name, not the directory name.

The `ks.yaml` is where the interesting wiring happens (trimmed: `interval`, `prune`,
`sourceRef` and `wait` are left out):

```yaml
apiVersion: kustomize.toolkit.fluxcd.io/v1
kind: Kustomization
metadata:
    name: &app qbittorrent
spec:
    components: # opt into shared behavior
        - ../../../../components/kopiur/backup
        - ../../../../components/zeroscaler
    dependsOn: # ordering across namespaces
        - name: multus-networks
          namespace: network
        - name: rook-ceph-cluster
          namespace: rook-ceph
    path: ./kubernetes/apps/torrents/qbittorrent/app
    postBuild:
        substitute: # parameterise the components
            APP: *app
            KOPIUR_NODE: matalos-c2
    targetNamespace: torrents
```

Namespace directories carry only a `kustomization.yaml`: its `namespace:` field names the
namespace, the `namespace` component (below) supplies the Namespace object, and its
`resources:` list the apps' `ks.yaml` files. Namespace-specific labels or annotations
are a `patches:` entry targeting `kind: Namespace`.

A namespace may also hold a **group directory** for a family of near-identical apps
(`media/arr-apps/` is the one today). A group has a plain `kustomization.yaml` instead
of a `ks.yaml`, listing its members' `ks.yaml` files; each member is a normal
`<app>/{ks.yaml, app/}` one level deeper (so component paths gain one `../`). The
namespace kustomization lists the group directory itself.

## Components

Shared behavior lives in [`kubernetes/components/`](../kubernetes/components) and is
mixed into apps via `spec.components`:

| Component                | What opting in gives you                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| :----------------------- | :------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `alerts`                 | Flux `Alert`/`Provider` routing reconciliation errors to Alertmanager (plus a GitHub commit-status variant). Mixed into namespace-level kustomizations, not apps. A namespace that runs CI jobs takes only `alerts/alertmanager`, as a resource: the GitHub-status half would put the materia-status App key in a Secret there                                                                                                                                            |
| `kopiur/backup`          | The standard backup opt-in: everything in `kopiur/snapshot` **plus** the app PVC (`KOPIUR_CAPACITY`, `KOPIUR_STORAGECLASS`, owned here) and a bootstrap `Restore` that populates it from the latest snapshot. The component owns the PVC, so capacity changes happen here; a bound PVC cannot be re-pointed at the `Restore` afterwards (`dataSourceRef` is immutable). Flux never deletes the PVC (`prune: disabled`)                                                    |
| `kopiur/snapshot`        | Scheduled kopiur backups of an **existing** PVC the component does not own (`SnapshotPolicy` + `SnapshotSchedule`) into the `materia` repository. Parameterised by `APP`, `KOPIUR_SCHEDULE`, `KOPIUR_CACHE_CAPACITY`, `KOPIUR_NODE`, `KOPIUR_PUID`/`KOPIUR_PGID`                                                                                                                                                                                                          |
| `namespace`              | The Namespace object itself (`name: _`, renamed by the kustomization's `namespace:` field) with `prune: disabled`, so no namespace directory carries its own `namespace.yaml`. Mixed into namespace-level kustomizations, not apps                                                                                                                                                                                                                                        |
| `pod-security`           | Pod Security level `baseline` on the namespace: the API server refuses pods that ask for host access, privileges, extra capabilities or an unconfined seccomp profile. Mixed into namespace-level kustomizations after `namespace`, not apps. A new namespace lists it unless its pods need one of those. `enforce-version` is pinned, because a Kubernetes minor can add checks: raise it after each minor, once `warn` shows nothing                                    |
| `kopiur/secret`          | The kopiur repository password (`kopiur-secret`) in a namespace, so that namespace's backup movers can open the `materia` ClusterRepository. Mixed into namespace-level kustomizations, not apps                                                                                                                                                                                                                                                                          |
| `authentik-forward-auth` | Envoy `SecurityPolicy` forward-auth via Authentik for apps without native OIDC                                                                                                                                                                                                                                                                                                                                                                                            |
| `cnpg`                   | A CloudNativePG Postgres cluster for the app (`cnpg/app`), with barman-cloud backups and a pgbouncer pooler. The app user's password is pushed to the 1Password item `postgres-<app>-app`; each app templates its own connection settings from that item. `cnpg/app` also pulls in `cnpg/b2-sync`, an hourly rclone-crypt mirror of the backup bucket to Backblaze B2. `cnpg/restore` overlays a recovery bootstrap. Flux never deletes the `Cluster` (`prune: disabled`) |
| `cnpg/single-instance`   | Layer after `cnpg/app` for databases that don't warrant HA: one instance, no synchronous replication (CNPG rejects `number` >= instances) and no PDB (the primary's `minAvailable: 1` would block node drains). The database is down while its node reboots                                                                                                                                                                                                               |
| `cnpg/timescaledb`       | Layer after `cnpg/app` for apps that need TimescaleDB's community edition: swaps in a CNPG-compatible TimescaleDB image and adds its preload library, licence and extensions                                                                                                                                                                                                                                                                                              |
| `dragonfly`              | A two-replica Dragonfly (Redis-compatible) instance for the app, `${APP}-dragonfly`, with a generated password (`ExternalSecret`) and a `PodMonitor`                                                                                                                                                                                                                                                                                                                      |
| `gpu`                    | Intel iGPU resource claims for transcoding workloads                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `theme-park`             | theme.park styling injection                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `zeroscaler`             | An HPA (0↔1) on the `nfs_probe` blackbox probe: parks the workload at 0 replicas while the NAS NFS export is unreachable and restores it when the probe recovers. Not idle-based. Relies on HPA scale-to-zero, on by default since Kubernetes 1.37; `ZEROSCALER_METRIC_NAME`, `ZEROSCALER_JOB_NAME` and `CONTROLLER` substitutions override the defaults                                                                                                                  |

## Flux entrypoint

[`kubernetes/flux/cluster/ks.yaml`](../kubernetes/flux/cluster/ks.yaml) is the only
Kustomization the FluxInstance applies directly. It walks `kubernetes/apps` and patches
defaults into every child Kustomization/HelmRelease: drift detection enabled, CRDs
`CreateReplace`, rollback cleanup on failure (upgrade remediation is deliberately
unset, and nothing rolls back: a failed upgrade is retried in place every five minutes,
for roll-forward). Any new `ks.yaml` under
`kubernetes/apps/**` inherits all of that for free.

## Talos configuration

```text
talos/
├── cluster.yaml.j2          # documents applied to every node (secrets from the bundle)
├── controlplane.yaml.j2     # control-plane-only documents, including machine.type
├── nodes/controlplane/      # per-node: install disk, links/bonds, hostname (+ optional
│                            #   <node>.schematic.yaml.j2 override — the VM node has one)
├── schematic.yaml.j2        # shared Image Factory schematic (baremetal)
└── README.md                # layering, merge rules, gotchas
```

Rendering is minijinja, with secrets from one bundle in 1Password, driven by `just talos` recipes; a
node's role is the directory its file lives in, and the three layers are merged by
`talosctl machineconfig patch` (cluster → role → node).
Disk roles are model-matched (`diskSelector` / `UserVolumeConfig`), so hardware swaps
mean updating a model string, not device paths.

## Bootstrap

Day-0 only — `just bootstrap cluster` drives Talos install, CRD seeding, and an ordered
helmfile chain (cilium → … → flux-instance) whose chart versions and values are read
from the same files Flux reconciles. Fully documented in [bootstrap.md](./bootstrap.md).

## Infrastructure (Ansible)

[`infrastructure/`](../infrastructure) manages the two Pi-holes, the PiKVM and `pve-0`: a `network` play
(serial; each Pi's static addressing and upstream DNS), a `dnscrypt` play
(serial, one Pi at a time, with a resolve check), a `pihole` play (the FTL settings
in `pihole_ftl_config` plus `webserver.domain`, serial with a web UI check; on pi-0 it
also enforces the adlists and domain entries and ensures the hand-made local DNS records
in `host_vars/pi-0.yaml`, which nebula-sync copies to pi-1, then rebuilds gravity on both),
an `observability` play (every host but the PiKVM), and an `unattended_upgrades` play that configures apt's own
timers on the Pis and `pve-0` (the Pis take all Debian/Raspberry Pi updates and reboot on
their own, staggered an hour apart; `pve-0` takes Debian security updates only and never
reboots, so Proxmox upgrades stay manual), and a `pikvm` play for the PiKVM. That play
switches the PiKVM's read-only root to rw only for its own writes. It installs a nightly
`pikvm-autoupdate` timer (05:30 Melbourne, runs `pikvm-update`) that records each run on the PST partition, and
renders the kvmd overrides, including the ezCoo KVM switch's GPIO config, from
`host_vars/pikvm.yaml`. It also installs node_exporter and the ext4 error-counter
timer (SD-card health), since the observability play skips the PiKVM. It sets the web UI login and TOTP seed and the
certbot Cloudflare token from the `pikvm` 1Password item. It moves the local sshd,
sudoers and journald settings into drop-ins, so the stock files can follow their
packages. It handles each reviewed `.pacnew` (the list is in
`roles/pikvm/vars/main.yaml`) and reports any other. Secrets
come from 1Password via the `op` CLI. CI syntax-checks the playbook on PRs; after the merge,
check mode and then the apply run once the maintainer approves — see [cicd.md](./cicd.md).

## Conventions

- **Alphabetical ordering** in list-shaped files: kustomization `resources`/`components`,
  `ExternalSecret` `data:` entries, and similar. New entries go in their alphabetical
  slot, not at the end. Exception: functionally-ordered content (e.g. Authentik
  flow/binding blueprints where `order:` and `!KeyOf` references impose a sequence).
- **One 1Password item per app**, with multiple fields, holding that app's own secrets;
  the variants of an arr app share one (`radarr`, `sonarr`). An app that needs another
  app's key reads that app's item (dashbrr reads `radarr`; Authentik reads each OIDC
  client's). Credentials with no single owner have an item of their own:
  `actions-runner`, `azerothcore`, `cloudflare`, `cnpg`, `ghcr-pull`, `github-status`,
  `kopiur-template`, `pihole`, `unifi`.
- **Schema headers** — YAML files start with a `yaml-language-server: $schema=` comment
  (about nine in ten do: put one on every new file and keep it when editing). CRD schemas
  are self-published to `schemas.materia.wtf` by `crd-schema-publisher`, so editors
  validate against exactly what the cluster runs; a few (kopiur, app-template) come from
  their own projects.
- **Conventional Commits** on every commit (`feat(scope):`, `fix(scope):`, `chore:`…) —
  companion repos derive releases from them, and this repo's history stays greppable.
- **Git hooks** via lefthook, pulling the shared config from `home-operations/.github`.
- **Renovate config** lives in [`.renovaterc.json5`](../.renovaterc.json5), which
  extends the org preset `github>materia-ops/.github//renovate/default` and carries the
  auto-merge policy per dependency class. (A `.renovate/` directory is wired as an
  optional CI path trigger in the Renovate workflow but doesn't currently exist.)
