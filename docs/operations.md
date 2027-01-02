# Operations

Monitoring, reliability, scaling, and the production deployment checklist for the
matalos cluster.

## Monitoring and logging

The observability stack lives in the `o11y` namespace, built on VictoriaMetrics rather
than kube-prometheus-stack:

| Concern            | Component                                             | Notes                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| :----------------- | :---------------------------------------------------- | :----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Metrics TSDB       | VictoriaMetrics (`vmsingle`)                          | 90-day retention on `ceph-block` (size in the HelmRelease)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| Scraping           | `vmagent` + prometheus-operator CRDs                  | Apps expose `ServiceMonitor`/`PodMonitor`; the operator CRDs are installed standalone                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| Alert evaluation   | `vmalert`                                             | `PrometheusRule` CRs, colocated with apps in their directories; log-based (LogsQL) alerts and a few cluster-wide metric ones sit in the victoria-metrics HelmRelease under `additionalVictoriaMetricsMap`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| Alert delivery     | Alertmanager → **Pushover**                           | Flux reconciliation errors route here too (notification-controller → Alertmanager provider)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| Dead-man's switch  | Alertmanager → healthchecks.io                        | The always-firing `Watchdog` alert pings a hosted check about every five minutes; the check alarms from outside when the pings stop                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| Alert hygiene      | silence-operator                                      | Declarative, Git-managed silences                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| Logs               | VictoriaLogs                                          | Pod logs from the cluster, the nodes' kernel logs (`talos-logs-relay`), and syslog from LAN devices on `192.168.10.3:514` (TCP and UDP)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| Dashboards         | Grafana (grafana-operator)                            | Dashboards as `GrafanaDashboard` CRs next to the app that owns them                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| Uptime / synthetic | gatus-sidecar (bundles gatus)                         | Every HTTPRoute gets an endpoint automatically, built from its Gateway's annotation; `gatus.home-operations.com/endpoint` on the route adjusts it and `…/enabled: "false"` opts out. Public routes are probed through public DNS (`1.1.1.1`), so they test the real public path; internal routes are only checked for having no public DNS record. A Service opts in with `…/enabled: "true"`. Checks with no route (CI dead-man, SSO, Pi-hole and management guards) are in the app's `config.yaml`, and so are the ones that ask Silo whether it is ready and the docs site whether it is up to date. `GatusNotReporting` and `GatusChecksMissing` fire when results stop or a group of checks disappears, because the alerts that read them go quiet then |
| Blackbox probes    | blackbox-exporter                                     | ICMP/TCP/HTTP probes for non-cluster targets                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| Hardware           | smartctl-exporter, node-exporter, drm-exporter (iGPU) | Disk health, node metrics, GPU utilisation                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| Network gear       | unpoller                                              | UniFi controller metrics                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| Pi-holes, PiKVM    | Ansible `observability` and `pikvm` plays             | Exporters on `pi-0`/`pi-1` and the PiKVM feed the same stack; an `ext4_metrics` timer exports ext4 error counters (the SD-card health signal, alert `Ext4FilesystemErrors`)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |

**Strategy:** every app ships its own monitors, metric rules, and dashboards in its own
directory (the standard app pattern), so observability arrives with the deployment
rather than being retrofitted. Alerting is push-based (Pushover) with two independent
sources — metric alerts via vmalert and GitOps failures via Flux notifications — so a
broken deploy pages even when the metrics path is what broke. vmalert also alerts on the
state of Flux objects (not Ready for 30 minutes, suspended for a day), because a Flux event
has no end time: Alertmanager resolves it after 15 minutes, even while the fault remains.
Neither source can report its own death, so a hosted heartbeat check watches from outside: it alarms when the
`Watchdog` alert stops arriving. That is what a dead cluster, vmalert or Alertmanager
looks like, and a home internet outage looks the same from there. It does not watch
Flux's notification-controller.

## Reliability

Defence in depth, roughly outermost-in:

- **HA control plane** — 3 etcd members; any single node can fail. `matalos-c1` runs on
  different hardware (Proxmox VM on the Xeon-D host) than the two P330 Tinys, so a
  model-specific fault can't take all three.
- **GitOps self-healing** — Flux drift detection re-applies manual/mutated state; a
  failed HelmRelease upgrade cleans up and alerts, and helm-controller tries the same
  upgrade again every five minutes. It never rolls back (`DefaultToRetryOnFailure` in the
  flux-instance HelmRelease), so DB-migrating apps are not put back on an old image;
  recovery is roll-forward. The cluster converges on Git even after operator mistakes.
- **Rollout safety** — CI checks before merge that every app renders and that every changed
  public image reference resolves; Spegel P2P-mirrors images between nodes, so workloads
  reschedule even during a registry outage; Reloader restarts pods when their
  ConfigMaps/Secrets rotate.
- **Storage** — Ceph replicates across the three NVMe OSDs (one per node), so the data
  of every `ceph-block` PVC survives a node failure. An app that was using one on the
  dead node does not start elsewhere until the node is fenced (see
  [the failure modes](#known-failure-modes-and-their-runbooks)).
- **Backups** — kopiur snapshots the PVC of each app that opts into the `kopiur/backup`
  component into the `materia` Kopia repository on the NAS on its own schedule; snapshot on
  demand with `just kube snapshot-kopiur` and restore with `just kube kopiur-restore`. For
  MySQL (AzerothCore) that PVC holds the scheduled dumps, not the live database. Postgres
  takes a separate path: the clusters (authentik, silo, tracearr), all built from the `cnpg`
  component, archive to Garage (S3) on the NAS with an hourly encrypted mirror to
  Backblaze B2 — see
  [disaster-recovery.md](./disaster-recovery.md#postgres-cloudnativepg).
- **Not backed up** — VictoriaMetrics, VictoriaLogs, Alertmanager, Grafana and Gatus in
  `o11y`, tracearr's Dragonfly, raidscope's reports, the GeoIP mirror, the docs
  site and the AzerothCore client data. Their volumes start empty after a rebuild. The docs
  site fetches itself again, and the client data has to be extracted again by hand.
- **DNS resilience** — two Pi-holes on separate Pis; Ansible rolls DNS changes
  one Pi at a time with a resolve check between hosts.
- **Pi-hole API access** — three layers. FTL's `webserver.acl` (Ansible `pihole` role)
  serves the web UI and API only to localhost and the k8s node IPs, which pod egress is
  masqueraded to. The role reads those IPs from the Talos node files, the single
  source for node IPs. The `pihole-api` CiliumClusterwideNetworkPolicy then denies ports
  80/443 to both Pis from every pod except `external-dns-pihole`, `pihole-nebula-sync`
  and the `envoy-internal` proxies. Host-network pods and node processes are not covered
  by the Cilium layer, which is what the password layer is for: each Pi has a human
  password with TOTP (set in the UI, kept in 1Password) and a shared app password for
  automation (`webserver.api.app_pwhash`, enforced by the role from the 1Password item
  `pihole/pihole`, a vault only CI and the cluster's Connect token can read). People reach the
  UI only through `pi-0`/`pi-1.materia.wtf`, LAN-only routes on `envoy-internal`, then the
  Pi-hole login.
  The Gatus `pihole-*-api-*guard` checks (ports 80 and 443, run from `o11y`) alert if
  an ordinary pod can connect.
- **Management access from pods** — cluster-wide Cilium denies in
  [`networkpolicy.yaml`](../kubernetes/apps/kube-system/cilium/app/networkpolicy.yaml) keep
  pods away from the machines under the cluster: the admin pages of the router, PiKVM, NAS,
  Proxmox host and Garage (`management-web`, and `management-gateway` for the two that a
  gateway passes through untouched), SSH on those machines, the Pis, the switches and the
  access points (`management-ssh`),
  the NAS management controller (`nas-ipmi`) and the Talos API (`talos-api`). A deny beats
  any allow, so an app that needs one of these has to be exempted there; without that it
  times out, and Hubble shows a `POLICY_DENY` drop. Nine Gatus checks, from
  `garage-admin-guard` to `talos-api-guard` in the app's `config.yaml`, alert if an ordinary
  pod can connect to a sample of these addresses: SSH is tested on the PiKVM and one switch,
  and the Talos API on one node. Nothing watches `management-gateway`, because Gatus is exempt
  from it. Not covered by the denies: host-network pods and the VPN network that some pods join
  through their own interface. The Proxmox page stays reachable through `envoy-internal`,
  behind an Authentik sign-in.
- **Node-level** — hardware watchdog (5 min) reboots a hung node; the descheduler
  rebalances after disruptions. The scheduler's default topology spread only prefers
  separate nodes, so two replicas can still share one. CoreDNS, the gateways and
  `cloudflared` carry a hard spread instead, counted per revision
  (`matchLabelKeys: pod-template-hash`): without that, a rollout can end with both new pods
  on one node, and one of the gateways or `cloudflared` can hang while a node is cordoned
  or down.
- **Out-of-band access** — PiKVM for console access when a node won't boot; Talos can
  always be re-driven from this repo (`just talos apply-node`). The PiKVM updates itself
  nightly at 05:30 Melbourne, after UniFi's ~03:00 switch firmware window and the Pis'
  reboots, and reboots after any update. A run waits up to 15-20 minutes for the package mirror before
  it gives up, and a failed run remounts `/` read-only, except when the update left
  kvmd's config invalid (`rc=101` in the history): then `/` stays writable for the repair
  and the PiKVM does not reboot. `PikvmRootReadWrite` warns if
  `/` stays writable for an hour. Its journal doesn't survive a
  reboot, so each run's result is kept in `/var/lib/kvmd/pst/data/autoupdate/`
  (`history.log`, `last-run.log`) on the device. If that write fails (it does when
  kvmd's config is broken), the result goes to `/var/lib/pikvm-autoupdate.log`
  instead. `pikvm.materia.wtf` is a TLS passthrough, so it serves the PiKVM's own
  Let's Encrypt cert, renewed on the device by `kvmd-certbot` through Cloudflare DNS.
  Like the cluster's wildcard it is a 160h `shortlived`-profile cert, renewed from about
  80h before expiry. Gatus warns (`GatusCertificateExpiringSoon`) when it is within 24h
  of expiry, which means at least two renewal attempts in a row have failed.

### Known failure modes and their runbooks

- **Failed or interrupted Helm upgrade after a DB migration** → helm-controller keeps
  retrying the new version; it does not roll back. Fix the cause forward, then
  `flux reconcile hr <app> -n <ns> --reset --force` to retry at once. Never roll back
  over a completed migration.
- **A node is dead and stays off** → its apps move by themselves after about six minutes,
  apart from two groups. An app with a `ceph-block` PVC waits for as long as the node is
  not fenced, because Kubernetes cannot tell a dead node from an unreachable one: a
  Deployment's new pod stays in `ContainerCreating`, a StatefulSet's old pod in
  `Terminating`. Do not force-delete that pod. Cut the node's power, then run
  `just kube fence-node <node>`. It refuses while the node still reports or answers, or
  while another node is down, and then sets the `node.kubernetes.io/out-of-service` taint.
  Once the node has started again, run `just kube unfence-node <node>`; until then Ceph
  does not start on it either. Never fence a node that is only unreachable: do not rely on
  Ceph to keep two machines off one volume. The second group is the Postgres databases,
  which live on a node's own disk. Authentik's has replicas on the other nodes; those of
  tracearr and Silo stay down until the node returns or they are restored, fenced or not.
  Both commands were rehearsed on `matalos-c3` on 2027-01-02: the waiting apps ran again
  within three minutes of the fence.
- **`PodSecurityRefused`** (an app or a job does not start, and there is no pod to look at) →
  `kubectl get events -A --field-selector reason=FailedCreate` names the pod and the setting
  that `baseline` refuses. Change that setting. If the pod really needs it, take
  `pod-security` out of the namespace's `kustomization.yaml` in a PR. No event means that a
  person, a CI runner or an operator created the pod directly. A `kubectl debug` with the
  default profile also fires this alert without an event. If nobody ran one, treat it as an
  attack until you know.
- **A superuser is locked out of Authentik** → self-service recovery refuses superusers on
  purpose. With cluster admin access, run
  `kubectl -n security exec deploy/authentik-worker -c worker -- ak create_recovery_key 60 <username>`
  and open the printed path on `https://auth.materia.wtf`. The link signs that user in without
  any flow, works once and expires after 60 minutes, so treat it like a password. Enrol a new
  passkey (a security key needs a PIN) within 10 minutes of opening it, because after that
  Authentik asks for the lost one first (a second link starts the 10 minutes again). Then remove
  the lost one, because sign-in asks for a passkey whenever one is registered. Practised on
  2026-12-30, before the 10-minute limit.
- **App boots on an empty volume after node disruption** (looks wiped, and
  `CephVolumeNotMounted` fires) → usually a
  stale ceph-csi staging path making kubelet skip NodeStage; data is intact. Scale to
  zero, clean the stale staging dirs from a node debug pod, restart kubelet.
- **`CiliumBgpAllRoutesLost`** (no LoadBalancer address answers on the LAN, pods healthy) →
  check on the UDM that [`bgp.conf`](../bgp.conf) is still loaded, and upload it again if
  not. `kubectl` through `matalos.internal` fails too, since that is a LoadBalancer address;
  `talosctl` to the node addresses still works.
- **`GatusChecksMissing` after an app was retired** → the alert names every group of checks.
  Drop the group's `absent()` line in
  [its rule](../kubernetes/apps/o11y/gatus-sidecar/app/prometheusrule.yaml) in the PR that
  removes the group's last check.
- **PVC capacity bump** → bump `KOPIUR_CAPACITY` in the app's `ks.yaml`; the mover cache is
  sized separately by `KOPIUR_CACHE_CAPACITY` and needs no change.
- **Backups stuck after losing or resetting a node** → kopiur caches are node-local and their
  PVCs outlive a wiped disk. In the app namespaces and in `kopiur-system`, delete the
  `kopiur-cache-*` PVCs that were on that node (`--wait=false`), then the mover Jobs stuck on
  them: a PVC stays `Terminating` while a pod still uses it. The first run after
  the PVC is gone recreates the cache, which holds no backup data. Three stuck movers use up
  `maxConcurrentJobs` and block every other backup.
- **A node's local disk was lost or reset** → everything on `openebs-hostpath` on that
  node is gone, and the PVCs still point at it. Besides the kopiur caches above: an
  authentik Postgres instance (delete its PVC and pod; CloudNativePG clones a new replica
  from the others), and, if they ran there, the only instance of tracearr's or
  Silo's Postgres (restore it as in
  [disaster-recovery.md](./disaster-recovery.md#postgres-cloudnativepg), which has two
  steps that the component's own procedure leaves out). To reset one node of a running
  cluster use `just talos reset-node <node> --graceful=true --reboot`, which drains it
  and leaves etcd first: the recipe's default is the total-loss form and does neither.
  Neither the replica re-clone nor the graceful reset has been rehearsed here.
- **Need the Pi-hole API directly** (cluster down, or debugging from a workstation),
  but `curl http://192.168.1.2/api/...` is refused → the ACL is working. Query it on
  the Pi itself with the CLI, which logs in with FTL's local CLI password:
  `ssh pi-0.internal 'sudo pihole api info/version'`. First note the current value:
  `sudo pihole-FTL --config webserver.acl`. Break-glass, opening the API
  to everyone: `sudo pihole-FTL --config webserver.acl ''` on the Pi; to drop the
  password too, `sudo pihole-FTL --config webserver.api.pwhash ''`. FTL may restart,
  which is a few seconds without DNS on that Pi only. Put the ACL back as soon as you
  are done by setting the noted value the same way
  (`sudo pihole-FTL --config webserver.acl '<noted value>'`), and set the human password
  again in the UI. Dispatching the **Configure Infrastructure** workflow with
  `tags=pihole`, `check_only=false` also restores the ACL once you approve the run, but its
  apply job runs on the in-cluster runner, so with the cluster down it waits until the
  cluster is back.
- **Renovate workflow red** (a Pushover page links the run) → read the failing step. `Run Renovate` red with an
  uncaught rejection at startup, or `Assert every repository finished` red with
  "wrote no log": the runner pin is broken — revert `RUNNER_VERSION` in
  `.github/workflows/renovate.yaml` to the last green run's version, or dispatch the
  workflow with `version` set to a known-good release
  ([#1681](https://github.com/materia-ops/home-ops/pull/1681)). The assertion red with
  `repo=result`: `missing` means Renovate never reached that repository (the
  `materia-minion` App uninstalled, repository gone — prune it from `RENOVATE_AUTODISCOVER_FILTER`);
  any other value is Renovate's abort reason, detailed in the `Run Renovate` log. A
  yellow warning names transient or by-design skips and needs no action on its own.
- **Pushover "Renovate keeps skipping repositories"** → six runs in a row hit a host
  that fails lookups, and the named repositories get no updates until it recovers. The
  message names the host. Wait if it is a short outage: the next run after it catches
  up. If it lasts, look the package up elsewhere with an `overrideDatasource` rule in
  `.renovaterc.json5`, as the Galaxy collections do, or set `enabled: false` for it. A
  reminder comes only after about 30 more skipped runs.
- **`RenovateTriggerStale`, or `KubeJobFailed` on a `renovate-trigger` Job** (the
  hourly dispatch of the Renovate workflow) → the Job's log gives the reason in one
  line. `HTTP 401`: the token expired or was revoked. Create a fine-grained PAT
  (resource owner `materia-ops`, `home-ops` only, Actions: Read and write) and put it
  in the `token` field of the `renovate-trigger` 1Password item. `HTTP 403` or `404`:
  the token lacks that permission or that repository. "no run has finished for 3h":
  the dispatch was accepted but runs are not finishing, so look at the workflow's run
  list and at GitHub's status. No Job, or a Job with no log: the CronJob is suspended
  or gone, or the `renovate-trigger` ExternalSecret has not synced and the pod never
  started. `RenovateTriggerStale` clears with the next successful Job; `KubeJobFailed`
  clears when the failed Job is removed, two hours after it failed. Until the trigger
  works again Renovate still runs on GitHub's own schedule, a few times a day.
- **`KubeJobFailed` on a `request-tracker` Job** (the hourly log of how far each Seerr
  request has come) → the Job's log names the app and the answer in an `error` line.
  `401` or `403`: that app's key was replaced, so update its 1Password item. "lacks the
  scope": the Silo key needs `admin:catalog:paths`. A `KeyError` or `TypeError` line,
  with or without a `tmdb` number: an app's API changed, so fix the script. No log: the
  `request-tracker` ExternalSecret has not synced and the pod never started. Nothing
  else depends on the job, and the alert clears when the failed Job is removed, two
  hours after it failed.
- **`Silo Update Test` is red on a Silo PR** → `failure`: that version did not start,
  stopped, ran out of memory or lost rows on a copy of the database, so do not merge it
  yet. `error`: nothing was tested, and it is tried again after three hours. The test's
  pod is deleted at its end; its log stays in VictoriaLogs, namespace `update-test`. The
  status carries only sentences that `poll.py` lists, because it is public: a new one in
  `check.sh` needs its line there.
- **`SiloUpdateTestStale`, or `KubeJobFailed` on a `silo-update-test-poller` Job** → the
  Job's log names the API and the HTTP code that refused it. No Job, or a Job with no
  log: the CronJob is suspended or gone, or the `silo-update-test-github` ExternalSecret
  has not synced. Until it works again Silo PRs get no test result; nothing else
  depends on it.
- **Claude Review or the Renovate canary never starts** (the run list shows
  `startup_failure`; for the review, gatus `claude-review-startup` goes red and PRs get
  no comment; for the canary, gatus `renovate-canary-startup` goes red and a PR that
  touches `renovate.yaml` gets no `Renovate canary` status) → open the run's page: its
  one annotation gives the reason. `gh run view` only says "workflow file issue" and the
  API only the conclusion. "GitHub restricts `pull_request_target` on public
  repositories by default" means the Actions policy that allows the event is gone or no
  longer covers that workflow file. "Event '…' is not allowed to trigger Actions
  workflows" means it covers the file but lacks that event. Fix the policy under
  **Settings → Actions → Policies** ([cicd.md](cicd.md#runners)). Nothing retries a
  blocked run, and each check stays red until its workflow's next run starts: push to
  the PR, or close and reopen it. The canary needs a PR that touches `renovate.yaml`.
- **`NodeSystemdServiceFailed`** (a systemd unit failed on an Ansible-managed host) →
  `sudo journalctl -u <unit>` on that host says why. A timer's unit stays failed until
  its next run; a daemon stays failed until restarted. Once the cause is fixed, a clean
  run, a restart or `sudo systemctl reset-failed <unit>` clears it, 15 minutes later.
  On the PiKVM, `kvmd-certbot.service` is the cert renewal, so this fires on its first
  failed attempt, days before `GatusCertificateExpiringSoon`. The likeliest cause is a
  revoked Cloudflare token: put a new one in the `pikvm` 1Password item's
  `CLOUDFLARE_DNS_API_TOKEN` field and dispatch **Configure Infrastructure** with
  `tags=pikvm`, `check_only=false`, then approve the run; it writes the token and renews. That
  renewal runs outside the unit, so finish with `sudo systemctl start kvmd-certbot.service` on
  the PiKVM to clear the failed state.

## Scaling

Vertical headroom is the primary axis (32 GB/node, NVMe-backed everything); the
automation in place:

- **Scale-to-zero** — the `zeroscaler` component (an HPA with `minReplicas: 0`)
  parks NFS-dependent workloads at 0 replicas while the `nfs_probe` blackbox probe fails
  and restores them to 1 when it recovers; idleness plays no part. prometheus-adapter
  serves the probe result as an external metric.
- **CI runners** — ARC scales `home-ops-runner` 0→3 with queue depth (no warm runner
  idles between jobs; the runners hold no Talos credential).
- **Adding a node** — a node file in `talos/nodes/<role>/` with its `# talos:node-ip=`
  header (the first worker also needs `workers.yaml.j2`, see
  [talos/README.md](../talos/README.md)), a neighbour line in `bgp.conf` uploaded to the
  UDM by hand, a switch port trunked for VLANs 20/70/90, and
  `just talos apply-node <node> --insecure` (a new node is in maintenance mode). Merge the
  node file before that last step, then approve the Ansible run it queues and let it finish:
  its Pi-hole play adds the DNS name `apply-node` needs and the node's entry in FTL's ACL.
  Ceph picks up a Micron 7450 960 GB (`MTFDKBA960TFR`) through the `devicePathFilter`; any other disk
  needs the filter changed.
- **Network** — 10 GbE core (aggregation switch, LACP everywhere) means east-west
  replication (Ceph, Spegel) isn't bottlenecked by node links.

## Production deployment checklist

For routine changes the PR checks are the checklist. For **significant** changes
(stateful apps, storage, networking, Talos, anything with a migration):

**Before merge**

- [ ] konflate diff read and matches intent — no surprise deletions or unrelated churn
- [ ] Image Pull check green (every app renders and every changed public image resolves;
      for a `ghcr.io/materia-ops/*` image, check the tag and digest yourself)
- [ ] Stateful app? Confirm a fresh snapshot exists (or trigger one with `just kube
      snapshot-kopiur`) before a risky upgrade
- [ ] DB migration in the release? Plan is roll-forward; don't merge right before
      walking away
- [ ] New namespace behind forward-auth? Authentik ReferenceGrant/SecurityPolicy updated
      (the app fails closed with a 500 otherwise)
- [ ] Renovate majors: upstream changelog read, values schema changes accounted for
- [ ] Envoy Gateway bump? Read `DefaultEnvoyProxyImage` (`api/v1alpha1/shared_types.go`)
      at the new tag and the Envoy changelogs for ecdh, pqc and quic entries; after
      reconcile each gateway must still negotiate X25519MLKEM768 (OpenSSL 3.5+:
      `openssl s_client -connect <ip>:<port> -servername <host> -groups X25519MLKEM768
      -brief`, adding `-quic -alpn h3` for the HTTP/3 listener)
- [ ] Networking/VLAN changes: switch ports stay trunked (native 20, tagged 70/90)

**After merge**

- [ ] Flux reconciled clean: `flux get ks -A` / `flux get hr -A` show Ready
- [ ] Workload healthy: pods running, no CrashLoopBackOff, logs sane
- [ ] Route reachable. A public route's gatus endpoint goes green; an internal route's
      endpoint only proves that the name is not in public DNS, so open the app yourself
- [ ] No new alerts after ~15 minutes (Pushover quiet, vmalert clean)
- [ ] For storage/Talos changes: `ceph status` HEALTH_OK, all nodes Ready

**Rollback triggers** — an upgrade that stays failed, data-integrity doubt, or a
red `external` or `services` gatus endpoint that won't recover: revert the Git commit
(Flux converges back), or for migrated databases roll forward per the runbook above. A
red `internal` endpoint is not an outage: either the hostname has a public DNS record, or
the lookup at `1.1.1.1` failed. Treat it as an exposure when `GatusEndpointExposed` fires;
`GatusExposureCheckBlind` means that the check has had no usable answer for 30 minutes.
