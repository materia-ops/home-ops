# Disaster Recovery

The total-loss runbook: every node down or wiped → cluster rebuilt → application data
restored. Nothing here is unique to a disaster — it is the normal
[bootstrap](./bootstrap.md) pipeline plus kopiur/Kopia restore, in order. Because the
whole cluster is declared in Git and its backups are on the NAS, the recovery inputs are:
this repository, 1Password, and the NAS. The NAS is a VM on the same host as
`matalos-c1`, so a failure of that host takes it too (see
[If the NAS is lost](#if-the-nas-is-lost)). A few volumes have no backup and start empty:
[operations.md](./operations.md#reliability) lists them.

```mermaid
flowchart LR
    prep[Stage 0<br/>Workstation + media] --> reset[Stage 1<br/>Reset / reimage nodes]
    reset --> boot["Stage 2<br/>just bootstrap cluster"]
    boot --> flux[Stage 3<br/>Flux converges on Git]
    flux --> data[Stage 4<br/>Data restore<br/>automatic via kopiur]
    data --> verify[Verification]
```

## Stage 0 — Workstation and prerequisites

Everything runs from a workstation checkout of this repo:

- **Toolchain:** `mise trust && mise install` (talosctl, kubectl, helmfile, kustomize,
  minijinja, vals, gum, just — pinned in [`.mise/config.toml`](../.mise/config.toml)).
  Two kubectl plugins are not in that file and need installing separately:
  `kubectl kopiur` (for `just kube snapshot-kopiur`; keep it in step with the kopiur
  operator version) and `kubectl browse-pvc` (for `just kube browse-pvc`). The
  1Password CLI (`op`) is not installed by mise either; the `nodes` and `base` stages of
  Stage 2 need it. `rclone` is needed only for copying the Postgres archive back from B2.
- **Talos API identity:** a `talosconfig`, needed to reach the nodes at all. It lives
  only in 1Password (`talosconfig-matalos`, `kubernetes` vault) and is loaded
  just-in-time into `TALOSCONFIG` (tmpfs/temp file) — mise deliberately does not set it.
- **Kubernetes API identity:** the kubeconfig is likewise obtained through 1Password
  for day-to-day access, and mise does not set `KUBECONFIG` either: `kubectl` uses
  the shell's own. `just bootstrap cluster` fetches a fresh one from Talos into
  a gitignored repo-root `kubeconfig` and exports `KUBECONFIG` at it for its own
  stages, so the rebuild neither depends on an existing kubeconfig nor uses the old
  cluster's. That file is a plaintext admin credential: once the rebuild is done,
  store it in 1Password and delete the file (the last stage logs a reminder).
- **1Password:** an authenticated `op` session (or service account) that can read the
  `kubernetes` vault — the Talos secrets bundle and every `ref+op://` reference are read
  through it. Three seed Secrets (two for 1Password Connect, one holding the Cloudflare
  tunnel ID) and the Talos machine configs are the only places a workstation hands
  secrets to the cluster; everything else is an `ExternalSecret`.
- **NAS reachable:** the restore sources are on it: the Kopia repository for app volumes
  and the Garage buckets for Postgres.
- **Postgres starts from its archive:** before Stage 2, merge a PR that adds
  `components/cnpg/restore` as the **last** entry of `components:` in
  `kubernetes/apps/security/authentik/ks.yaml` and
  `kubernetes/apps/media/tracearr/ks.yaml`. Without it Flux creates both databases empty
  and Authentik comes up with no users. Remove the component again once both clusters
  report healthy. If the archive is not reachable (Garage is lost, or slow to come up),
  CloudNativePG marks the cluster unrecoverable but keeps retrying: once the archive is
  back, the recovery should resume and the phase clear by themselves. Give it that chance
  first. Only if it does not, delete the cluster and its PVCs (steps 2 and
  3 of the [restore procedure](../kubernetes/components/cnpg/restore/kustomization.yaml))
  and run `flux reconcile ks <app> -n <namespace>` to start the recovery again. This is
  read from the operator's source at 1.31.0, not rehearsed.
- **Network:** switch ports for the bare-metal nodes trunked (native VLAN 20, tagged
  70 + 90), so freshly booted nodes come up reachable on `192.168.20.0/24`.

If a machine needs reimaging, build its boot media first:

```sh
just talos download-image <node> <version> true   # bare metal, e.g. matalos-c2 v1.15.0 true
just talos download-image matalos-c1 <version>    # the VM takes no third argument
```

`<version>` is the tag on `installer.image` (`UnattendedInstallConfig`) in
[`talos/cluster.yaml.j2`](../talos/cluster.yaml.j2); Renovate keeps the example version
above in step with it. This renders the node's Image Factory
schematic (system extensions, kernel args) and fetches the ISO; the trailing `true` is
what bakes the static bond and `ip=` args into a bare-metal ISO, and it must be that
bare word (not `iso=true`) — see
[bootstrap.md](./bootstrap.md#stage-0--machine-preparation).

## Stage 1 — Reset or reimage the nodes

For nodes that are still running Talos, reset each one:

```sh
just talos reset-node <node> --reboot   # per node, confirmed
```

This wipes the `STATE`, `EPHEMERAL`, and `u-local-hostpath` partitions: OS
configuration, cluster state, and every OpenEBS hostpath volume, which includes the
Postgres data. `--reboot` brings the node back in maintenance mode from its installed
image; without it the node powers off and has to be switched on by hand. The installed
image does not carry the ISO's static `bond=` and `ip=` arguments, so check that each
node answers before Stage 2: `talosctl -n <node-ip> get disks --insecure`.

If a node does not answer, or no longer boots, use the ISO from Stage 0 (PiKVM for the
P330s, Proxmox console for `matalos-c1`). With blank disks it lands in maintenance mode
ready for Stage 2. If the system disk still holds a Talos installation, which it does
after `reset-node`, the default entry stops with "Talos is already installed to disk":
choose the reset entry in the ISO's boot menu first (**Reset system disk**, or **Reset
Talos installation** in GRUB), which wipes the system disk and reboots, then boot the
ISO again.

Hardware that is not like for like needs its node file under `talos/nodes/controlplane/`
updated first: the install-disk model, the NIC MACs in the `LinkAliasConfig` selectors,
and the interface names in the ISO's `bond=` argument
([`talos/schematic.yaml.j2`](../talos/schematic.yaml.j2)) if the NIC layout differs. A
different hostpath or Ceph disk model needs its selector changed in
[`talos/cluster.yaml.j2`](../talos/cluster.yaml.j2) or the rook-ceph HelmRelease. Then
move the node's DHCP reservation to the new MAC: the node gets its fixed address from
DHCP on `bond0`.

> [!IMPORTANT]
> **Nothing on Ceph survives a rebuild.** `reset-node` leaves the OSD disks (the Micron
> 7450s) alone, but it wipes the Ceph monitors' data with `EPHEMERAL`, and the rebuilt
> cluster has none of the old Ceph keys. Rook therefore creates a new Ceph cluster and
> wipes the old OSDs itself (`cleanupPolicy.wipeDevicesFromOtherClusters`). There is
> nothing to zap by hand, and leaving the disks alone preserves nothing. If the cluster
> is still running, save what you need before the first reset: a final MySQL dump, then
> `just kube snapshot-kopiur-all`, and a copy of anything you want from the
> [volumes with no backup](./operations.md#reliability). App data that kopiur snapshots
> comes back from the NAS. Keeping the old Ceph cluster itself takes Rook's adoption
> procedure, prepared before the first reset and not rehearsed here: see
> [bootstrap.md](./bootstrap.md#reset--rebuild).

> [!NOTE]
> Repeated rebuilds in a short window can hit Docker Hub / Let's Encrypt rate limits;
> Spegel only mitigates image pulls while at least one node still has the images.

## Stage 2 — `just bootstrap cluster`

One confirmed command runs the whole day-0 pipeline
([`bootstrap/mod.just`](../bootstrap/mod.just)); it is idempotent, so a failed run can
be re-run, but see the caution below the table first:

| Stage                 | What it does                                                                                                                                         |
| :-------------------- | :--------------------------------------------------------------------------------------------------------------------------------------------------- |
| `nodes`               | Renders and applies each node's Talos machine config (`--insecure`, skips already-configured nodes)                                                  |
| `k8s`                 | `talosctl bootstrap` etcd on the first controller, retried until `AlreadyExists`                                                                     |
| `kubeconfig` (direct) | Fetches a kubeconfig meant to point at a node, as the API VIP doesn't exist until Cilium is up (the pin does not take effect: see below)             |
| `base`                | Waits for nodes to register, applies namespaces + the three seed Secrets (via vals/1Password) + CRDs                                                 |
| `apps`                | `helmfile sync` of the core chain: cilium → coredns → spegel → cert-manager → external-secrets → onepassword-connect → flux-operator → flux-instance |
| `kubeconfig` (final)  | Re-fetches the kubeconfig against the real API endpoint, now announced by Cilium                                                                     |
| `handover`            | Logs a reminder that the repo-root `kubeconfig` is a plaintext admin credential to store and delete                                                  |

Full detail per stage in [bootstrap.md](./bootstrap.md#stage-1--just-bootstrap-cluster).

> [!CAUTION]
> As written, the pipeline does not finish on a from-scratch cluster. Three known gaps
> stop it, in the order a run meets them. They are read from the recipes, the manifests
> and upstream source; none has been reproduced.
>
> - **`kubeconfig` (direct):** the pin to a node does not take effect, so `base` waits
>   for ever on an API endpoint that does not exist yet. When it starts waiting, run
>   `KUBECONFIG=./kubeconfig kubectl config set-cluster matalos --server https://<node>:6443`
>   from a second shell in the repo root, with a control-plane node's address.
> - **`apps`, at flux-operator:** its web UI config needs the `flux-web-client` Secret,
>   which Flux itself creates. The operator exits at startup, the stage fails before
>   flux-instance, and a re-run stops at the same place. To get past it, install
>   flux-operator with its web UI turned off for the bootstrap run:
>   [bootstrap.md](./bootstrap.md#5-apps--the-core-runtime-in-dependency-order) has the
>   override.
> - **External DNS for pods:** CoreDNS forwards external names only to the in-cluster
>   dnscrypt-proxy (`192.168.10.2`), which Flux deploys later, so flux-operator and Flux
>   cannot resolve `ghcr.io` or `github.com`. Before a rebuild, merge a Pi-hole fallback
>   into the coredns HelmRelease:
>   [bootstrap.md](./bootstrap.md#5-apps--the-core-runtime-in-dependency-order) has the
>   details.

## Stage 3 — Flux converges on Git

The moment the `FluxInstance` is ready, Flux clones `main` and reconciles everything
under `kubernetes/apps/` — adopting the eight bootstrap releases, which helmfile
installed from the same `spec.values` Flux uses. Two differ until Flux takes over:
Cilium is installed without Hubble relay, and flux-operator has to be installed without
its web UI (the caution above), because the UI's config takes its OIDC client from a
Secret that only exists once Flux has run. Expect 10–20 minutes of churn
while the dependency ordering works itself out; transient `dependency not ready`
messages are normal. To nudge it (or after fixing something):

```sh
just kube reconcile        # flux reconcile kustomization flux-system --with-source
```

## Stage 4 — Application data restore

**During a rebuild this is automatic.** Every stateful app that opts into the
`kopiur/backup` component gets a `Restore` populator that fills its PVC from the `materia`
repository (`nas.internal:/mnt/apps/kopiur`) as the PVC is provisioned, so application data
restores as part of Stage 3 — no per-app action needed. MySQL (`azerothcore-db`) and
Postgres are the exceptions.

For MySQL only the dump volume is restored. The database pod's `01-init-guard` refuses an
empty data volume until a PR sets `ALLOW_FRESH_INIT: "true"` on it; revert that once the
data volume is populated. Then, with the game servers scaled to zero: let MySQL
initialise, run the database import Job, and load the newest `acore_auth`,
`acore_characters` and `acore_playerbots` dumps from the dump volume over the top. The
import Job and the step-by-step commands are in the maintainer's private runbook.

Postgres is restored from its own archive, not by kopiur: see
[Postgres](#postgres-cloudnativepg) and the Stage 0 step.

For an app that needs a _manual_ restore afterwards (bad restore, or rolling a single
app back to an older snapshot):

```sh
just kube kopiur-restore <namespace> <app> [previous]
# previous defaults to 0 (latest snapshot)
```

The recipe ([`kubernetes/mod.just`](../kubernetes/mod.just)) suspends the app's Flux
Kustomization and HelmRelease, scales the workload to zero, runs a one-off kopiur `Restore`
into the live app PVC (`source.fromPolicy` at that offset, `target.pvcRef` on the PVC;
`previous` selects how many snapshots back), then resumes Flux and waits for the pod to
come back Ready. It refuses to restart the app unless the restore completed against a real
snapshot. The restore is additive: files in the snapshot are written back, but files
created since the snapshot are not removed. For an exact copy of an older state, clear the
volume first or restore into an empty one. To inspect data without restoring:

```sh
just kube browse-pvc <namespace> <claim>
```

### If the NAS is lost

This runbook has no procedure for bringing back the Kopia repository itself. Whatever copy
it is restored from, copy it back **completely** before the cluster can reach it: finish
the copy, and only then export `nas.internal:/mnt/apps/kopiur` or start Stage 2.
While the export is missing, kopiur cannot mount it and the app volumes wait. **An export
that exists but is empty is not safe:** the `ClusterRepository` does not set
`create.enabled: false`, so on a rebuilt cluster kopiur creates a new, empty repository
there. With an empty or a partly copied repository it finds no snapshot for an app and
creates that app's volume empty for good. `KOPIA_PASSWORD` in the `kopiur-template`
1Password item opens the repository.

### Postgres (CloudNativePG)

The CNPG clusters built from `components/cnpg/app` (authentik, tracearr) do not use kopiur.
barman-cloud archives WAL and takes a daily base backup into
a per-app Garage bucket on the NAS (`garage.internal:3900`, `postgres-<app>-backup`), and the
restore procedure lives in [`components/cnpg/restore`](../kubernetes/components/cnpg/restore/kustomization.yaml).
Two things that procedure does not say:

- List `components/cnpg/restore` **last** in `components:`, after `cnpg/single-instance`
  and `cnpg/timescaledb`. Placed before `cnpg/timescaledb`, the cluster renders with both
  `initdb` and `recovery` and CloudNativePG rejects it, after steps 2 and 3 have already
  deleted the cluster and its PVCs.
- After merging the change in its step 5, make sure Flux has it before you resume. A resume
  with the old spec creates an empty cluster:

    ```sh
    just kube reconcile
    flux reconcile ks cluster-apps -n flux-system
    kubectl -n <namespace> get ks <app> -o jsonpath='{.spec.components}'   # must list cnpg/restore
    flux resume ks <app> -n <namespace>
    ```

Every cluster built from `components/cnpg/app` also pulls in
[`components/cnpg/b2-sync`](../kubernetes/components/cnpg/b2-sync/kustomization.yaml): an hourly
`postgres-<app>-b2-sync` CronJob that `rclone sync`s its archive to Backblaze B2
(`materia-cnpg/postgres-<app>-backup/`), encrypted client-side with rclone crypt (only file
contents; names stay readable, with a `.bin` suffix). The crypt password and salt live in the
`cnpg` 1Password item; **without them the B2 copy cannot be read**.
B2 keeps hidden (deleted or superseded) objects for 30 days.

`postgres-silo` is the exception: it is a standalone cluster, not built from
`components/cnpg/app`, with no barman archive and no B2 copy. After a rebuild its database
starts empty. After losing the disk of the node it runs on, it does not start at all until
its Cluster is deleted and Flux creates it again, empty.

**If Garage survived**, restore as normal: the B2 copy is not involved.

**If Garage is lost**, do not point CNPG at B2 directly. Restoring over the WAN was the reason
CNPG moved to Garage in the first place; it does not complete reliably. Instead, put the
archive back on the LAN first:

1. Suspend each `postgres-<app>-b2-sync` CronJob until step 3 is done. A missing or empty
   source prefix only fails the sync, but a partly-copied one would hide up to
   `--max-delete` B2 objects:
   `flux suspend hr postgres-<app>-b2-sync -n <ns>`, then
   `kubectl patch cronjob postgres-<app>-b2-sync -n <ns> -p '{"spec":{"suspend":true}}'`.
2. Rebuild Garage, create `postgres-<app>-backup` with an owner key for barman (if the keys
   are new, update the `cnpg` 1Password item: `s3-key-id` / `s3-secret-key` for the owner
   key and `garage-ro-key-id` / `garage-ro-secret-key` for the read-only one; importing
   the old keys into the new Garage avoids both) and the
   read-only `matalos-cnpg-ro` grant (see the comment in
   [`components/cnpg/app/objectstore.yaml`](../kubernetes/components/cnpg/app/objectstore.yaml)).
3. Copy the archive back with rclone. The remotes are defined by environment variables, the
   same ones the CronJob uses, with keys resolved just-in-time by `op run` from an env file:

    ```sh
    RCLONE_CONFIG_B2CRYPT_TYPE=crypt
    RCLONE_CONFIG_B2CRYPT_REMOTE=b2:materia-cnpg
    RCLONE_CONFIG_B2CRYPT_FILENAME_ENCRYPTION=off
    RCLONE_CONFIG_B2CRYPT_DIRECTORY_NAME_ENCRYPTION=false
    RCLONE_CONFIG_B2CRYPT_PASSWORD=op://kubernetes/cnpg/b2-crypt-password
    RCLONE_CONFIG_B2CRYPT_PASSWORD2=op://kubernetes/cnpg/b2-crypt-salt
    RCLONE_CONFIG_B2_TYPE=s3
    RCLONE_CONFIG_B2_PROVIDER=Other
    RCLONE_CONFIG_B2_ENDPOINT=https://s3.us-west-002.backblazeb2.com
    RCLONE_CONFIG_B2_REGION=us-west-002
    RCLONE_CONFIG_B2_ACCESS_KEY_ID=op://kubernetes/cnpg/b2-key-id
    RCLONE_CONFIG_B2_SECRET_ACCESS_KEY=op://kubernetes/cnpg/b2-secret-key
    RCLONE_CONFIG_GARAGE_TYPE=s3
    RCLONE_CONFIG_GARAGE_PROVIDER=Other
    RCLONE_CONFIG_GARAGE_ENDPOINT=http://garage.internal:3900
    RCLONE_CONFIG_GARAGE_REGION=garage
    RCLONE_CONFIG_GARAGE_FORCE_PATH_STYLE=true
    RCLONE_CONFIG_GARAGE_ACCESS_KEY_ID=op://kubernetes/cnpg/s3-key-id
    RCLONE_CONFIG_GARAGE_SECRET_ACCESS_KEY=op://kubernetes/cnpg/s3-secret-key
    ```

    `op run --env-file=<that file> -- rclone copy b2crypt:postgres-<app>-backup garage:postgres-<app>-backup`.
    Reading through `b2crypt:` decrypts on the fly and strips the `.bin` suffix, so Garage gets
    the original barman objects.
    To recover objects hidden in the last 30 days, add `--s3-version-at "<time before the loss>"`.

4. Follow the `components/cnpg/restore` procedure with the two additions above, then `flux resume hr
   postgres-<app>-b2-sync -n <ns>` and patch `suspend` back to `false`.

#### Restore drill

To prove the backups restore without touching the production clusters, restore into a
throwaway namespace and compare the result with production in `psql`. Both sources are
covered: Garage (optionally to a point in time) and B2 (the "Garage is lost" path above).
The test is applied by hand with `kubectl` and nothing in it is committed. Last run
2026-11-08: tracearr and authentik, from both sources, about 3 minutes each.

> [!CAUTION]
> Do **not** reuse `components/cnpg/restore` for a drill. It is built for in-place
> recovery, so it keeps `components/cnpg/app`'s WAL archiver pointed at the production
> bucket. A drill cluster must only ever _read_ the archive.

The drill's own manifests hold the safety rails:

- **No `spec.plugins` on the Cluster.** Without it there is no WAL archiver, so nothing is
  written to the bucket. The plugin appears only under `externalClusters`, as the recovery
  source.
- **No `retentionPolicy` on the ObjectStore**, so the drill can never prune backups.
- **Its own namespace and cluster name**, with `serverName: postgres-<app>` pointing at
  production's archive prefix.

```yaml
apiVersion: v1
kind: Namespace
metadata:
    name: restore-test
---
# plus an ExternalSecret postgres-backup-secret: copy components/cnpg/app/externalsecret-backup.yaml
apiVersion: barmancloud.cnpg.io/v1
kind: ObjectStore
metadata:
    name: postgres-<app>-backup
    namespace: restore-test
spec:
    configuration: # copy components/cnpg/app/objectstore.yaml's configuration;
        destinationPath: s3://postgres-<app>-backup # drop data.encryption
        endpointURL: http://garage.internal:3900
        # s3Credentials, wal, data: as in the component
    instanceSidecarConfiguration:
        env:
            - name: AWS_DEFAULT_REGION
              value: garage
    # NO retentionPolicy
---
apiVersion: postgresql.cnpg.io/v1
kind: Cluster
metadata:
    name: restore-<app>
    namespace: restore-test
spec:
    instances: 1
    imageName: <the app's current imageName> # TimescaleDB apps: also its preload + parameters
    storage:
        size: 10Gi
        storageClass: openebs-hostpath
    bootstrap:
        recovery:
            source: origin
            database: <app>
            owner: <app>
            # recoveryTarget:
            #   targetTime: "2026-11-08T15:09:00+11:00"   # optional PITR; omit for latest
    externalClusters:
        - name: origin
          plugin:
              name: barman-cloud.cloudnative-pg.io
              parameters:
                  barmanObjectName: postgres-<app>-backup
                  serverName: postgres-<app>
    # NO plugins: block
```

Wait with `kubectl wait -n restore-test cluster/restore-<app> --for=condition=Ready`, then run
the same catalog and row-count queries against `restore-<app>-1` and the production primary
(`kubectl exec -i ... -c postgres -- psql -U postgres -X < queries.sql`). A point-in-time
target is the strongest check: pick a moment just before a known change and confirm the
restore shows the state before it. Expect a restored TimescaleDB cluster to start running its
background jobs immediately. That is harmless, since without an archiver its writes stay on
its own disk.

**From B2.** barman cannot read the rclone-crypt copy itself, so do in-cluster what step 3
above does, with a scratch endpoint standing in for a rebuilt Garage:

1. In `restore-test`, run a pod from the `b2-sync` image with two containers that share an
   `emptyDir`. The loader runs `sleep infinity` with the b2-sync CronJob's `RCLONE_CONFIG_B2*`
   env, plus an ExternalSecret for the `cnpg` item's `b2-crypt-password`, `b2-crypt-salt`,
   `b2-key-id` and `b2-secret-key` fields. The
   server runs `rclone serve s3 /data --addr :8080 --auth-key "$ACCESS_KEY_ID,$SECRET_ACCESS_KEY"`
   with `postgres-backup-secret` as its env, so barman's usual keys work against it. Give the
   pod a Service on port 8080.
2. Copy only what a latest restore needs: the newest `base/<backupId>/`, every
   `wals/<timeline+high>/` directory from that backup's `beginWal` onward (both are in
   `kubectl get backup -o custom-columns=ID:.status.backupId,BEGIN:.status.beginWal`), and the
   timeline history files:

    ```sh
    kubectl exec -n restore-test b2-s3 -c loader -- rclone copy \
      b2crypt:postgres-<app>-backup/postgres-<app> /data/postgres-<app>-backup/postgres-<app> \
      --include 'base/<backupId>/**' --include 'wals/<dir>/**' --include 'wals/*.history.gz'
    ```

    History files are `.history.gz`, not `.history`. A cluster that has failed over (authentik
    was on timeline 0x2B at the 2026-11-08 drill, and every switchover adds one) will not
    recover without them.

3. Apply the ObjectStore and Cluster above with `endpointURL:
   http://b2-s3.restore-test.svc:8080`. The bucket is the directory name under `/data`.

The B2 copy is only as current as the last hourly sync (`:20`).

**Teardown:** `kubectl delete ns restore-test`. openebs-hostpath volumes are deleted with
their PVCs. Afterwards, check that production's ObjectStore `status.serverRecoveryWindow` is
unchanged.

> [!TIP]
> From Git Bash, prefix `kubectl exec` with `MSYS_NO_PATHCONV=1`, or arguments like `/data`
> are rewritten into Windows paths. With it set, `KUBECONFIG` must be a Windows-form path.

## Verification

At each stage, from [bootstrap.md](./bootstrap.md#verification) and the
[operations checklist](./operations.md#production-deployment-checklist):

| After               | Check                                                                                                                                           |
| :------------------ | :---------------------------------------------------------------------------------------------------------------------------------------------- |
| Stage 2 (bootstrap) | `cilium status` — CNI healthy; `cilium bgp peers` — sessions to the UDM established; `kubectl get nodes` — all `Ready`                          |
| Stage 3 (Flux)      | `flux check` and `flux get ks -A` / `flux get hr -A` — everything `Ready` (the `--status-selector ready=false` variants should come back empty) |
| Storage converged   | `kubectl -n rook-ceph get cephcluster` — `HEALTH_OK`                                                                                            |
| DNS                 | `dig @192.168.1.2 <app>.materia.wtf` — Pi-hole serving the external-dns records                                                                 |
| Workloads           | Pods running, no CrashLoopBackOff; routes reachable and gatus green; no new alerts after ~15 minutes (Pushover quiet, vmalert clean)            |
| Stage 4 (restore)   | The restore recipe itself waits for the app pod to be `Ready`; confirm app data in the UI or via `just kube browse-pvc`                         |

> [!IMPORTANT]
> If an app boots on what _looks_ like an empty volume after node disruption, don't
> reach for a restore straight away — it is usually a stale ceph-csi staging path, and
> the data is intact. See the
> [known failure modes](./operations.md#known-failure-modes-and-their-runbooks).
