# Bootstrap

How the matalos cluster goes from bare machines to a Flux-managed cluster, and how to
rebuild it. Everything here is driven by [`bootstrap/`](../bootstrap),
[`talos/`](../talos), and the `just` recipes — there are no manual `helm install` steps.

## Design

The guiding principle is **one source of truth**. The bootstrap helmfile does not carry
its own chart versions or values; every release's chart URL, version, and values are
read at runtime from the _same_ files Flux reconciles later
(`kubernetes/apps/<ns>/<app>/app/ocirepository.yaml` + `helmrelease.yaml`, via
[`bootstrap/helmfile/templates/`](../bootstrap/helmfile/templates)). When Flux takes
over it adopts identical releases — zero drift, nothing to keep in sync. There are two
exceptions, both closed by Flux after handoff: Cilium's Hubble relay, which bootstrap
leaves off, and the flux-operator web UI config, which the helmfile cannot supply and
which stops the `apps` stage today (see stage 5 and Stage 2).

Secrets follow the same rule: nothing secret is stored in `bootstrap/`. Manifests
contain `ref+op://` references that [`vals`](https://github.com/helmfile/vals) resolves
from 1Password at apply time using your local `op` session.

```mermaid
flowchart LR
    iso["Talos ISO<br/>(Image Factory schematic)"] --> nodes[Apply machine configs]
    nodes --> etcd[Bootstrap etcd]
    etcd --> base[Namespaces + seed Secrets + CRDs]
    base --> apps[helmfile: cilium → … → flux-instance]
    apps --> flux[Flux reconciles kubernetes/flux/cluster]
    flux --> done[Cluster converges on Git]
```

## Prerequisites

- **Toolchain:** `mise trust && mise install` (talosctl, kubectl, helmfile, kustomize,
  minijinja, vals, gum, just — all pinned in [`.mise/config.toml`](../.mise/config.toml)).
- **1Password:** an authenticated `op` session (or service account) that can read the
  `kubernetes` vault — the Talos secrets bundle and every `ref+op://` reference are read
  through it.
- **Talos API identity:** a `talosconfig` exported in `TALOSCONFIG` (1Password item
  `talosconfig-matalos`, `kubernetes` vault; mise does not set it).
  `just bootstrap cluster` takes its node list and first endpoint from it. Each node
  entry must be a node file name (`matalos-c1` …) that resolves from the workstation,
  because it is passed to `just talos apply-node`.
- **Network:** switch ports for the bare-metal nodes trunked (native VLAN 20, tagged
  70 + 90); DHCP or the static bond IPs reachable on `192.168.20.0/24`.
- **Machines:** boot media built for the right node type (below).

## Stage 0 — Machine preparation

Talos images come from the Image Factory, built from a schematic that selects system
extensions per node type. The shared
[`talos/schematic.yaml.j2`](../talos/schematic.yaml.j2) covers the bare-metal P330s
(`i915` + `mei` for the iGPU); the `matalos-c1` VM carries a complete override,
[`matalos-c1.schematic.yaml.j2`](../talos/nodes/controlplane/matalos-c1.schematic.yaml.j2),
with `qemu-guest-agent` instead. Both include `iscsi-tools`, `util-linux-tools`,
`intel-ucode`, and `nfsrahead`. Kernel args trade hardening for speed
(mitigations off, SELinux/AppArmor off) and enable IOMMU passthrough.

```sh
just talos download-image matalos-c2 v1.15.0 true   # bare metal: builds the schematic, fetches the ISO
just talos download-image matalos-c1 v1.15.0        # VM: no third argument
```

The version is the tag on `installer.image` (`UnattendedInstallConfig`) in
[`talos/cluster.yaml.j2`](../talos/cluster.yaml.j2). Renovate bumps the example above in
the same PR as that pin (a regex manager in
[`.renovaterc.json5`](../.renovaterc.json5) matches the version on a `download-image`
line), but the template is the source of truth if the two ever disagree.

For bare-metal ISO boots the trailing `true` makes the schematic also inject
`bond=bond0:...:802.3ad` and a static `ip=` kernel arg, so a freshly booted node comes
up on its bonded VLAN-20 address and is immediately reachable in maintenance mode —
no console fiddling. The argument is positional and must be the bare word `true`:
without it, or written as `iso=true`, the ISO is built without those args. Boot each
machine from its ISO (PiKVM for the P330s, Proxmox for `matalos-c1`).

## Stage 1 — `just bootstrap cluster`

One confirmed command runs the whole pipeline. Its stages, in order
([`bootstrap/mod.just`](../bootstrap/mod.just)):

### 1. `nodes` — apply Talos machine configs

For every node in `talosconfig`: compose its machine config from three
layers ([`talos/cluster.yaml.j2`](../talos/cluster.yaml.j2) → role patch
[`talos/controlplane.yaml.j2`](../talos/controlplane.yaml.j2) → the node file
under [`talos/nodes/<role>/`](../talos/nodes) with install disk, links/bonds,
hostname), each rendered through minijinja (secrets from the bundle in 1Password)
and merged by `talosctl machineconfig patch` — see [`talos/README.md`](../talos/README.md) — then `talosctl apply-config --insecure`. Idempotent: a node that answers with
"certificate required" is already configured and is skipped.

### 2. `k8s` — bootstrap etcd

`talosctl bootstrap` against the first controller, retried until it reports
`AlreadyExists`. This is the only stage that creates cluster state.

### 3. `kubeconfig` (direct) — temporary API access

Fetches the kubeconfig and is meant to point its server at the first Talos endpoint
(`endpoints[0]` of the talosconfig): the normal API endpoint (`matalos.internal` → the
`192.168.10.20` VIP) is a Cilium BGP LoadBalancer that doesn't exist yet.

Known gap: the pin does not take effect. The recipe sets the server on a cluster entry
named `main`, and Talos names the entry `matalos`, so the kubeconfig still points at the
VIP and stage 4 waits for ever. When stage 4 starts waiting, run
`KUBECONFIG=./kubeconfig kubectl config set-cluster matalos --server https://<node>:6443`
from a second shell in the repo root, with that endpoint as `<node>`.

### 4. `base` — namespaces, seed secrets, CRDs

Waits until nodes register (they sit at `Ready=False` — expected, there's no CNI yet),
then applies two things:

- **[`bootstrap/kustomize/apps/`](../bootstrap/kustomize/apps)** — the `flux-system`,
  `network`, and `security` namespaces (annotated
  `kustomize.toolkit.fluxcd.io/prune: disabled` so Flux never garbage-collects them)
  plus the three **seed Secrets**, rendered through vals:
    - `onepassword-connect-credentials-secret` + `onepassword-connect-vault-secret`
      (security) — break the chicken-and-egg: External Secrets needs 1Password Connect,
      and Connect needs its credentials. These two are the only credentials applied to
      Kubernetes by hand (the tunnel ID below is an identifier). `ExternalSecret`s take
      over all three once Flux runs.
    - `cloudflare-tunnel-id-secret` (network) — the tunnel ID for cloudflared.
- **CRDs** — [`bootstrap/helmfile/crds.yaml`](../bootstrap/helmfile/crds.yaml) renders
  (never installs) envoy-gateway, grafana-operator, kopiur, prometheus-operator-crds, and
  snapshot-controller with `--include-crds` and pipes only the
  `CustomResourceDefinition` documents to `kubectl apply`. Installing CRDs out-of-band means Flux Kustomizations that _consume_
  CRD-backed resources (HTTPRoutes, ServiceMonitors, dashboards) don't all need
  `dependsOn` chains to the operator that ships the CRD.

### 5. `apps` — the core runtime, in dependency order

`helmfile sync` on [`bootstrap/helmfile/apps.yaml`](../bootstrap/helmfile/apps.yaml)
(each release `needs` the previous one):

| #   | Release                            | Why it's in the chain                                                                                                                                                                             |
| :-- | :--------------------------------- | :------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| 1   | **cilium** (kube-system)           | CNI — nodes go `Ready`. Post-sync hooks wait for the BGP CRDs, then apply the app's own `networks.yaml` (BGP peering to the UDM Pro + the LB IP pool), which brings the `192.168.10.x` VIPs alive |
| 2   | **coredns** (kube-system)          | Cluster DNS                                                                                                                                                                                       |
| 3   | **spegel** (kube-system)           | P2P registry mirror before the image-pull storm                                                                                                                                                   |
| 4   | **cert-manager** (security)        | Post-sync hook applies the ClusterIssuers                                                                                                                                                         |
| 5   | **external-secrets** (security)    | ESO operator                                                                                                                                                                                      |
| 6   | **onepassword-connect** (security) | Consumes the seed Secrets; from here `ExternalSecret`s work                                                                                                                                       |
| 7   | **flux-operator** (flux-system)    | Flux lifecycle manager                                                                                                                                                                            |
| 8   | **flux-instance** (flux-system)    | The `FluxInstance`: GitRepository `https://github.com/materia-ops/home-ops.git`, path `kubernetes/flux/cluster`                                                                                   |

Two known gaps stop a from-scratch rebuild here today: the first fails this stage, the
second keeps Flux from starting after it. Both are read from the manifests and upstream
source; neither has been reproduced.

- **flux-operator does not start.** Its HelmRelease takes the web UI's OAuth2 client ID
  and secret through `valuesFrom`, from the `flux-web-client` Secret that External
  Secrets creates once Flux runs, and the helmfile reads `spec.values` only. Installed
  without them the operator exits at startup, the release never becomes ready, and the
  stage fails before flux-instance. A re-run fails the same way. Until the helmfile
  carries the override itself, give the release in
  [`bootstrap/helmfile/apps.yaml`](../bootstrap/helmfile/apps.yaml) a `values:` entry
  that turns the web UI off:

    ```yaml
    - name: flux-operator
      namespace: flux-system
      needs:
          - security/onepassword-connect
      values:
          - web:
                enabled: false
    ```

    `helmfile -f bootstrap/helmfile/apps.yaml template --selector name=flux-operator`
    must then print no `web-config`, and `WEB_SERVER_PORT` must be `"0"`. Flux turns the
    web UI back on when it reconciles the release. The override has been rendered, not
    run on a cluster.

- **Pods have no external DNS.** CoreDNS forwards external names only to the in-cluster
  dnscrypt-proxy (`192.168.10.2`), which Flux deploys later, so on a from-scratch
  rebuild flux-operator and Flux cannot resolve `ghcr.io` or `github.com`. Before a
  rebuild, merge a Pi-hole fallback into the coredns HelmRelease: add `192.168.1.2` and
  `192.168.20.2` after `192.168.10.2` in the `forward` plugin of the `.` zone, with
  `policy sequential` in its `configBlock`. Without the policy CoreDNS picks an upstream
  at random, and most cluster queries would go to the Pi-holes and their home NextDNS
  profile. Nobody has tried this on a rebuild.

### 6. `kubeconfig` (final)

Re-fetches the kubeconfig pointed at the real API endpoint, now that Cilium is
announcing the VIP.

Both `kubeconfig` stages write to a gitignored `kubeconfig` file in the repo root, and
the bootstrap module exports `KUBECONFIG` pointing at it, so every stage talks to the
cluster being built, never to whatever kubeconfig the shell had. It is a bootstrap
artifact, not the day-to-day credential: routine cluster access uses a kubeconfig
obtained through 1Password (see
[repo-workflow.md](./repo-workflow.md#environment-setup)).

### 7. `handover`

Logs a warning naming that file: it is a plaintext admin credential. Store it in your
secret manager, then delete it. Until you have, pass it explicitly
(`KUBECONFIG=./kubeconfig kubectl …`): outside the bootstrap recipes nothing points at
it, since mise sets neither `KUBECONFIG` nor `TALOSCONFIG` and `kubectl` uses the
shell's own.

## Stage 2 — Handoff to Flux

The moment the `FluxInstance` is ready, Flux clones `main`, applies
[`kubernetes/flux/cluster/ks.yaml`](../kubernetes/flux/cluster/ks.yaml), and reconciles
everything under `kubernetes/apps/` — including the eight bootstrap releases, which it
adopts cleanly because helmfile installed them from the very same values. Two releases
differ. Cilium is installed without Hubble relay, which cannot become ready until CoreDNS
exists, and flux-operator has to be installed without its web UI (the override in
stage 5), whose OAuth2 client ID and secret come from the `flux-web-client` Secret that
External Secrets creates. Flux turns both on. Re-running the `apps` stage on a live
cluster therefore removes relay, and with the override the web UI, until helm-controller
next reconciles the releases. Stateful apps
with the `kopiur/backup` component have their PVC populated by a kopiur `Restore` as it is
provisioned, so **application data restores automatically from the Kopia repository on the
NAS** during a rebuild. Databases are not covered by this. Postgres (authentik, tracearr)
starts empty unless `components/cnpg/restore` is merged before the run (see
[disaster-recovery.md](./disaster-recovery.md#stage-0--workstation-and-prerequisites)), and
the AzerothCore MySQL dumps are loaded by hand: see
[disaster-recovery.md](./disaster-recovery.md#stage-4--application-data-restore).

Bootstrap artifacts are never touched again; day-2 changes all flow through Git
(see [repo-workflow.md](./repo-workflow.md)).

## Verification

```sh
cilium status                      # CNI healthy
cilium bgp peers                   # sessions to the UDM established
kubectl get nodes                  # all Ready
flux check && flux get ks -A       # Flux reconciling, everything Ready
kubectl -n rook-ceph get cephcluster   # HEALTH_OK once storage converges
dig @192.168.1.2 <app>.materia.wtf     # Pi-hole has the internal records
```

Expect 10–20 minutes of churn while Flux works through dependency ordering — transient
`dependency not ready` messages are normal.

## Reset / rebuild

```sh
just talos reset-node matalos-c2 --reboot   # per node, confirmed
```

`reset-node` wipes the `STATE`, `EPHEMERAL`, and `u-local-hostpath` partitions — i.e. the
machine config, everything under `/var` (etcd included), and the OpenEBS hostpath volumes.
Talos itself stays installed. With `--reboot` the node restarts into maintenance mode;
without it the node shuts down and has to be powered on by hand. The installed bare-metal
image does not carry the `bond=`/`ip=` args the ISO has, so check that each node answers
(`talosctl -n <node-ip> get disks --insecure`). If a P330 does not answer on its VLAN 20
address, boot it from its ISO (Stage 0) and choose the ISO's reset entry first: the ISO
halts while Talos is still installed (see
[disaster-recovery.md](./disaster-recovery.md#stage-1--reset-or-reimage-the-nodes)). Note:

- **A full rebuild destroys the Ceph data.** The reset leaves the Micron 7450s alone, but it
  wipes `EPHEMERAL`, which holds etcd and Rook's `/var/lib/rook` (mon stores, keyrings,
  fsid). The rebuilt Rook cluster has a new fsid, and
  `cleanupPolicy.wipeDevicesFromOtherClusters: true` in the `rook-ceph-cluster` HelmRelease
  makes it zap OSD disks that carry another one. No separate zap is needed, and leaving the
  disks alone preserves nothing.
- To keep the old Ceph cluster: before the reset, copy `/var/lib/rook` off every node
  (`talosctl copy`), set `wipeDevicesFromOtherClusters: false` on `main`, and follow Rook's
  "Adopt an existing Rook Ceph cluster into a new Kubernetes cluster". Not rehearsed here.
- App data that kopiur snapshots is recoverable from the NAS either way. The
  [volumes with no backup](./operations.md#reliability) are lost.
- Repeated rebuilds in a short window can hit Docker Hub / Let's Encrypt rate limits;
  Spegel only helps while at least one node still has the images.
