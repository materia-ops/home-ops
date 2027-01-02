# System Architecture

The **matalos** cluster is a 3-node, highly available [Talos Linux](https://www.talos.dev/)
Kubernetes cluster managed end-to-end with GitOps via [Flux](https://fluxcd.io/)
(flux-operator). Everything that runs in the cluster is declared in this repository;
supporting infrastructure outside the cluster (the two Pi-hole Raspberry Pis, the PiKVM,
and patching and exporters on `pve-0`) is managed by Ansible from
[`infrastructure/`](../infrastructure).

```mermaid
flowchart LR
    subgraph GitHub
        repo[materia-ops/home-ops]
        actions[GitHub Actions]
    end
    subgraph Cluster["matalos cluster (Talos, 3 × control plane)"]
        flux[flux-operator / FluxInstance]
        gw[Envoy gateways]
        apps[Workloads]
        arc[ARC runners]
    end
    subgraph Edge
        cf[Cloudflare DNS + Tunnel]
        udm[UniFi UDM Pro]
    end
    op[1Password]
    nas["NAS (TrueNAS VM on pve-0)"]
    b2[Backblaze B2]
    dev[Workstation] -->|PR + merge| repo
    repo -->|webhook + 1h poll| flux
    flux -->|reconcile| apps
    repo --> actions --> arc
    cf -->|tunnel| gw
    udm -->|BGP routes| gw
    udm -->|"BGP routes: realm, Plex, Emby, DNS"| apps
    gw --> apps
    op -->|ExternalSecrets| apps
    apps -->|NFS media, backups| nas
    nas -->|encrypted offsite copy| b2
```

## Hardware

### Compute

| Node         | Type                       | Hardware                             | CPU                             | Memory | IP              |
| :----------- | :------------------------- | :----------------------------------- | :------------------------------ | :----- | :-------------- |
| `matalos-c1` | VM on `pve-0` (Proxmox VE) | 8 vCPU / 32 GB, disks passed through | —                               | 32 GB  | `192.168.20.10` |
| `matalos-c2` | Bare metal                 | Lenovo ThinkStation P330 Tiny        | Intel i7-8700 (6C/12T, UHD 630) | 32 GB  | `192.168.20.11` |
| `matalos-c3` | Bare metal                 | Lenovo ThinkStation P330 Tiny        | Intel i7-8700 (6C/12T, UHD 630) | 32 GB  | `192.168.20.12` |

All three nodes are control-plane nodes with workload scheduling enabled (the
`KubeNodeConfig` document in `talos/controlplane.yaml.j2` sets no control-plane taint),
giving an HA etcd quorum without dedicated workers. `matalos-c1` is sized (8 vCPU / 32 GB)
to match the physical nodes.

**Hypervisor host `pve-0`** — Supermicro X10SDV-4C-TLN2F (Intel Xeon D-1520, 4C/8T),
128 GB ECC. It runs two VMs: `matalos-c1` and the TrueNAS SCALE NAS (4 vCPU / 64 GB).

**GPU note:** the i7-8700 iGPUs (Coffee Lake, UHD 630 / Gen 9.5) are exposed to workloads
via the Intel GPU resource driver and monitored with `drm-exporter`. They are supported
by the `i915` driver only — the newer `xe` driver does not support Gen 9.5.

### Storage devices

Disk roles are declared in the Talos configs ([`talos/cluster.yaml.j2`](../talos/cluster.yaml.j2)
selects by disk model, [`talos/nodes/controlplane/`](../talos/nodes/controlplane) selects the install disk):

| Node              | Disk                                       | Role                                   |
| :---------------- | :----------------------------------------- | :------------------------------------- |
| `matalos-c1`      | Intel Optane 900P 280 GB (`SSDPE21D280GA`) | Talos system disk                      |
| `matalos-c1`      | Corsair MP600 Mini 1 TB                    | `local-hostpath` user volume (OpenEBS) |
| `matalos-c1`      | Micron 7450 960 GB                         | Ceph OSD                               |
| `matalos-c2`/`c3` | Samsung 980 1 TB                           | Talos system disk                      |
| `matalos-c2`/`c3` | Corsair MP600 Mini 1 TB                    | `local-hostpath` user volume (OpenEBS) |
| `matalos-c2`/`c3` | Micron 7450 960 GB                         | Ceph OSD                               |

**NAS (TrueNAS SCALE VM on `pve-0`)** — passed-through disks: 2 × Intel DC S3700 400 GB
SATA SSD and 6 × Seagate Exos 28 TB (`ST28000NM000C`), plus an LVM virtual root disk.
Serves NFS (v4.2, `nconnect=16`) to the cluster for bulk media storage and the Kopia
backup repository. Its web UI, `nas.materia.wtf`, is a TLS passthrough serving TrueNAS's
own Let's Encrypt cert (TrueNAS ACME renews at 10 days left). Gatus warns
(`GatusCertificateExpiringSoon`) once that cert is within 7 days of expiry.

### Supporting devices

| Device  | Hardware                                                                | Role                                    |
| :------ | :---------------------------------------------------------------------- | :-------------------------------------- |
| `pi-0`  | Raspberry Pi 5 16 GB, Argon ONE V3 + NVMe board, Kingston KC3000 512 GB | Pi-hole + dnscrypt (primary home DNS)   |
| `pi-1`  | Raspberry Pi 4 8 GB, Argon ONE                                          | Pi-hole + dnscrypt (secondary home DNS) |
| `pikvm` | PiKVM                                                                   | Out-of-band console access              |

### Network gear

| Device                     | Role                                               | Uplink                             |
| :------------------------- | :------------------------------------------------- | :--------------------------------- |
| UniFi UDM Pro              | Gateway / router, BGP peer, WAN (Aussie Broadband) | 10 GbE DAC to aggregation switch   |
| UniFi USW Aggregation      | 10 GbE SFP+ core                                   | —                                  |
| UniFi USW Pro Max 24 PoE   | Access switch (nodes, Pis, PoE)                    | 2 × 10 GbE DAC LACP to aggregation |
| UniFi USW Flex 2.5G 8 PoE  | Lounge switch (modem, U6 Mesh, Shield, PS5 Pro)    | USW Pro Max 24 PoE                 |
| UniFi U7 Pro Max + U6 Mesh | Wi-Fi (both wired)                                 | 2.5 GbE (U7), 1 GbE (U6)           |

The modem is in the lounge, so the internet line crosses the Flex and the Pro Max on a VLAN
of its own before it reaches the UDM: losing either switch also cuts the internet.

The NAS/`pve-0` connects to the aggregation switch with 2 × 10 GbE LACP
(SFP+ → RJ45 modules). `matalos-c1` and the NAS VM ride those links; `matalos-c2`/`c3`
hang off the Pro Max, each with a 2 × 2.5 GbE 802.3ad LACP bond (`layer3+4` hash,
MTU 9000).

## Network

### VLANs and addressing

| Network                     | Purpose                                                                                                        |
| :-------------------------- | :------------------------------------------------------------------------------------------------------------- |
| `192.168.1.0/24`            | Management (UDM Pro `.1`, UniFi gear, `pi-0` at `.2`)                                                          |
| `192.168.10.0/24`           | Cilium LoadBalancer IP pool — VIPs advertised via BGP (the VLAN 10 L2 segment itself is vestigial)             |
| `192.168.20.0/24` (VLAN 20) | Cluster nodes (`.10`–`.12`) and `pi-1` (`.2`) — native VLAN on node switch ports                               |
| VLAN 70                     | IoT — tagged on node ports; the Multus `iot` network (`bond0.70`) is defined, no workload attaches to it today |
| VLAN 90                     | VPN-isolated — tagged on node ports, reaches pods via Multus (`bond0.90`, e.g. qBittorrent, slskd, Shelfmark)  |
| `10.42.0.0/16`              | Pod network                                                                                                    |
| `10.43.0.0/16`              | Service network                                                                                                |

> [!IMPORTANT]
> Bare-metal node switch ports must stay **trunk** (native VLAN 20, tagged 70 + 90).
> Setting them to access mode breaks the Multus sub-interfaces.

### Load balancing (Cilium BGP)

Cilium replaces kube-proxy and announces LoadBalancer VIPs from the
`192.168.10.0/24` pool over BGP: cluster ASN **64514** peering with the UDM Pro
(`192.168.1.1`, ASN **64513**). The router side is the FRR config in
[`bgp.conf`](../bgp.conf), hand-uploaded to the UDM: that file is the one loaded there.
The peering is IPv4 only on both ends. [`bgp-v6.conf`](../bgp-v6.conf) is a variant
with an added IPv6 peer group that has not been applied, and nothing on the Cilium side
(one IPv4 peer, an IPv4 address family, an IPv4 pool in
[`networks.yaml`](../kubernetes/apps/kube-system/cilium/app/networks.yaml)) would
advertise IPv6 to it. Notable VIPs:

| VIP                       | Service                                                             |
| :------------------------ | :------------------------------------------------------------------ |
| `192.168.10.2`            | dnscrypt-proxy (cluster DNS upstream, NextDNS "kubernetes" profile) |
| `192.168.10.3`            | VictoriaLogs syslog receiver (TCP and UDP 514)                      |
| `192.168.10.5`            | `envoy-internal` gateway                                            |
| `192.168.10.6`            | `envoy-external` gateway                                            |
| `192.168.10.7`            | `envoy-internal-tls` gateway (TLS passthrough)                      |
| `192.168.10.8`            | `envoy-plex` gateway (target of the WAN:443/32400 forwards)         |
| `192.168.10.20`           | Kubernetes API (`matalos.internal`)                                 |
| `192.168.10.110` / `.111` | Emby / Plex                                                         |
| `192.168.10.120`          | AzerothCore realm (`Materia`)                                       |

`CiliumBgpAllRoutesLost` pages when no node has announced a route for 10 minutes, and
`CiliumBgpSessionDown` warns when one node has lost its session. Checks inside the cluster
cannot see either fault, because Cilium translates a VIP on the node.

### Ingress and DNS data flow

Four [Gateway API](https://gateway-api.sigs.k8s.io/) gateways (Envoy Gateway) split
traffic by audience, and three external-dns instances publish records:

```mermaid
flowchart TD
    inet[Internet] --> cf[Cloudflare]
    cf -->|cloudflared tunnel| ext[envoy-external .6]
    inet -->|WAN:32400 forward| plex[envoy-plex .8]
    lan[LAN clients] -->|resolve materia.wtf| ph[Pi-hole / UniFi]
    lan --> int[envoy-internal .5]
    lan -->|NAS and PiKVM| tls[envoy-internal-tls .7]
    ext --> apps[HTTPRoutes]
    int --> apps
    plex --> media[Plex HTTPRoute]
    tls --> pass["TLSRoutes: the device keeps its own certificate"]
    subgraph external-dns
        edcf["cloudflare: public CNAMEs → tunnel"]
        edpi["pihole: internal records"]
        eduni["unifi: internal records"]
    end
    edcf -.->|writes records| cf
    edpi -.->|writes records| ph
    eduni -.->|writes records| ph
```

- **Public apps** attach `HTTPRoute`s to `envoy-external`; external-dns (cloudflare)
  creates a proxied CNAME to the Cloudflare Tunnel. Flux's webhook receiver
  (`flux-webhook.materia.wtf`) and konflate are exposed this way.
- **Internal apps** attach to `envoy-internal`; resolvable only on the LAN via the
  records the pihole/unifi external-dns providers write into Pi-hole and UniFi.
- **Plex is grey-clouded** — Cloudflare's terms do not allow serving video through its
  proxy on this plan, so its record is an unproxied CNAME to the WAN IP
  (`dynamic.materia.wtf`, kept current by the UDM's Cloudflare DDNS), not the tunnel. The
  UDM forwards WAN:32400 (and WAN:443, which in practice never reaches the cluster) to its
  own `envoy-plex` gateway, which admits only `media` routes, so the tunnel-only apps on
  `envoy-external` are not reachable from the WAN IP. Plex advertises
  `https://plex.materia.wtf:32400` to clients via plex.tv.
- **Home DNS chain:** clients → Pi-hole (blocklists) → the Pi's own local
  dnscrypt-proxy → the NextDNS home profile (threat intel, native trackers). The
  in-cluster dnscrypt-proxy at `.2` serves only CoreDNS, via the separate
  NextDNS "kubernetes" profile, and is not a Pi-hole upstream. CoreDNS falls back
  to the Pi-holes only while `.2` does not answer. A
  GitHub-webhooks **Skip rule** in the Cloudflare WAF sits above the "Block
  Non AU" geo-block so US-origin webhook deliveries reach the tunnel.

Pods cannot connect straight to the machines under the cluster: cluster-wide Cilium
policies ([`networkpolicy.yaml`](../kubernetes/apps/kube-system/cilium/app/networkpolicy.yaml))
deny them SSH, the admin pages, the Talos API, the Pi-hole API and the NAS management
controller, except for the few pods that need one. Through `envoy-internal` a pod can still
open the Proxmox, Garage and Pi-hole pages, where only a login stops it. What else the
policies leave out: [operations.md](./operations.md#reliability), "Management access from pods".

## Kubernetes platform

| Layer           | Choice        | Notes                                                                                                  |
| :-------------- | :------------ | :----------------------------------------------------------------------------------------------------- |
| OS              | Talos Linux   | Immutable, API-managed, no SSH; config templated with minijinja                                        |
| Kubernetes      | Talos-managed | Topology-spread defaults in the scheduler                                                              |
| CNI             | Cilium        | kube-proxy replacement, BGP control plane (L2 announcements disabled)                                  |
| Runtime tuning  |               | BBR congestion control, jumbo frames end-to-end, `nvme_tcp`/`vfio` modules, 5-minute hardware watchdog |
| Registry mirror | Spegel        | Node-to-node P2P image caching — pulls survive registry outages                                        |
| Upgrades        | tuppr         | Automated Talos and Kubernetes upgrades from `system-upgrade/`                                         |

Versions are deliberately not repeated here. Talos is the tag on `installer.image`
(`UnattendedInstallConfig`) and Kubernetes the kubelet image tag, both in
[`talos/cluster.yaml.j2`](../talos/cluster.yaml.j2); the badges in the
[README](../README.md) show what is running.

Talos API access from inside the cluster is restricted to the `system-upgrade`
namespace, where tuppr is the only consumer. The allow-list is the
`KubeTalosAPIAccessConfig` document in
[`talos/controlplane.yaml.j2`](../talos/controlplane.yaml.j2); the CI runners hold no
Talos credential (see [cicd.md](./cicd.md#runners)).

## GitOps control plane

Flux is deployed as **flux-operator + FluxInstance** (bootstrap via helmfile, then
self-managed). The reconciliation entrypoint is
[`kubernetes/flux/cluster/ks.yaml`](../kubernetes/flux/cluster/ks.yaml):

```mermaid
sequenceDiagram
    participant G as GitHub (main)
    participant F as Flux (source-controller)
    participant K as kustomize/helm controllers
    participant C as Cluster
    participant A as Alertmanager → Pushover
    G->>F: push webhook (Receiver) or 1h poll
    F->>K: cluster-apps Kustomization (kubernetes/apps)
    K->>K: per-app Kustomizations (ks.yaml, dependsOn, components)
    K->>C: HelmReleases / manifests (server-side apply)
    C-->>K: drift detected → re-apply
    C-->>K: failed upgrade → retried in place, never rolled back + alert
    K-->>A: errors (notification-controller)
    K-->>G: commit status per Kustomization (not for the runner namespaces)
```

The `cluster-apps` Kustomization patches **defaults into every child**: HelmRelease
drift detection, `CreateReplace` CRD handling, and rollback cleanup on failure.
Upgrade remediation is deliberately **not** defaulted. helm-controller runs with
`DefaultToRetryOnFailure`, so a failed upgrade is retried in place about every 5 minutes
and never rolled back (recovery is roll-forward): apps that migrate a database schema on
boot are never auto-rolled-back onto an old image. Manual `kubectl` changes to Flux-managed
resources are reverted on the next reconcile — Git is the only durable interface.

## Storage architecture

| Class                  | Backend                                                                           | Use                                                 |
| :--------------------- | :-------------------------------------------------------------------------------- | :-------------------------------------------------- |
| `ceph-block` (default) | Rook-Ceph, 3 × Micron 7450 NVMe OSDs (`devicePathFilter`, host networking, msgr2) | App state (PVCs)                                    |
| `openebs-hostpath`     | OpenEBS LocalPV on the 1 TB Corsair `local-hostpath` user volume                  | Every Postgres cluster, scratch, kopiur mover cache |
| NFS                    | TrueNAS SCALE (`nas.internal`), NFS v4.2                                          | Bulk media, Kopia backup repository                 |

**Backups:** [kopiur](https://github.com/home-operations/kopiur) runs in `kopiur-system`
and owns one `ClusterRepository` (`materia`, a Kopia repository on
`nas.internal:/mnt/apps/kopiur`); the `kopiur/secret` component distributes the repository
password to every namespace that takes backups, and to `restore-drill`, which only
restores: a drill there loads the realm's newest database dumps into a private MySQL every
Sunday and checks them. The shared
[`kopiur/backup` component](../kubernetes/components/kopiur/backup) gives any app a
`SnapshotPolicy` + `SnapshotSchedule` (scheduled snapshot into that repository) and a
`Restore` that populates the PVC on a rebuild, parameterised per app with `KOPIUR_CAPACITY`
/ `KOPIUR_SCHEDULE` substitutions. Every app takes the hashed default (`H * * * *`, kopiur
spreads the minute per policy) except `azerothcore-db-backups`, which waits for the nightly
SQL dumps. Each policy also verifies the repository — a quick check daily (`H 3 * * *`) and a
deep one monthly (`H 5 1 * *`). The component also owns the app PVC, so capacity is
defined in exactly one place. Backup movers keep a `Persistent` cache per
policy on `openebs-hostpath`, sized independently by `KOPIUR_CACHE_CAPACITY`; delete and
maintenance jobs keep their own through `moverDefaults.cache` on the `ClusterRepository`.
Each cache ties its jobs to one node, so `KOPIUR_NODE` gives each app a preferred node
(default `matalos-c1`) and spreads the caches across all three. It only counts when the cache
is created.

## Secrets

1Password is the single source of truth. Two consumption paths:

- **In-cluster:** 1Password Connect + External Secrets Operator (ESO). Apps declare an
  `ExternalSecret` referencing one 1Password item per app (multiple fields per item).
- **At template/bootstrap time:** the Talos machine configs read one secrets bundle from
  1Password, and `vals` resolves the `ref+op://` references in the bootstrap manifests,
  so no secret material is committed.

`PushSecret`s go the other way: the passwords CNPG makes for Authentik's and Tracearr's
databases, the `materia.wtf` certificate and Authentik's OIDC signing key are written back to
1Password.

Connect reaches the `kubernetes` and `pihole` vaults only. The keys that control the cluster
itself (the Talos secrets bundle, the `talosconfig` and the admin client certificate) are in
the `cluster-root` vault, which only an admin's own 1Password login may read.

Nothing secret lives in Git; `.gitignore` additionally guards local artifacts
(`kubeconfig`, `talosconfig`, tunnel credentials, deploy keys).

## Identity

Authentik (in `security/`) provides SSO: OIDC for apps that speak it, and an
Envoy-integrated forward-auth layer (the
[`authentik-forward-auth` component](../kubernetes/components/authentik-forward-auth))
for apps that don't. Providers, applications, and flows are managed declaratively via
Authentik blueprints. Password recovery starts with the same captcha as sign-in and refuses
superusers after the mailed link, and the settings form does not offer the e-mail address:
an administrator changes it. Adding a passkey, an authenticator app or recovery codes, or
changing the password, asks for a passkey or an authenticator code first (or for the password,
if the user has neither), unless the session signed in less than 10 minutes ago. Sign-in
through Discord, Google, GitHub or Plex needs a passkey or an authenticator code; recovery
codes work only after the password. A passkey must check its user by PIN, fingerprint or face.
A security key without a PIN needs one set first, which some browsers offer while it is added;
otherwise it is refused. The Authentik worker has no Kubernetes access, so a standalone outpost
would need its own manifests.

The rules in
[`22-permission-checks.yaml`](../kubernetes/apps/security/authentik/app/blueprints/22-permission-checks.yaml)
act only while Authentik's preview flag "Custom permissions" is on (System > Settings > Flags).
Unless the session signed in less than 10 minutes ago, they then refuse creating or editing an
API token, copying its key, removing a device and editing a linked account through the API. They
always hide recovery codes from it. Deleting a token, and linking or disconnecting an outside
account, stay possible. Superusers are exempt. The flag is stored in the database, so a rebuild
from an empty one needs it switched on again.

## Databases

Databases are deployed per-application, not as a shared tier:

- **CloudNativePG operator** (`database/` namespace) for apps that need Postgres. These
  clusters are not backed up by kopiur: barman-cloud archives to a per-app Garage bucket
  on the NAS, mirrored hourly to Backblaze B2 — see
  [disaster-recovery.md](./disaster-recovery.md#postgres-cloudnativepg).
- **MySQL 8.4 LTS** (`games/azerothcore-db`) for AzerothCore, with its own scheduled
  dumps and kopiur protection of the dump volume.

Schema ownership stays with the upstream applications.
