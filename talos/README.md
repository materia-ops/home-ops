# Talos

Declarative [Talos Linux](https://www.talos.dev) machine configuration for the cluster, built from
composable patches. Nothing in this directory is applied automatically; configs are rendered on
demand and pushed to nodes with `talosctl`.

## Layout

| Path                                    | Purpose                                                                   |
| --------------------------------------- | ------------------------------------------------------------------------- |
| `cluster.yaml.j2`                       | Documents applied to every node                                           |
| `controlplane.yaml.j2`                  | Control-plane-only documents, including `machine.type`                    |
| `workers.yaml.j2`                       | Worker-only documents (does not exist yet; created with the first worker) |
| `nodes/<role>/<node>.yaml.j2`           | Per-node documents (hostname, install disk, links/bonds)                  |
| `nodes/<role>/<node>.schematic.yaml.j2` | Optional per-node schematic override (complete file, not a delta)         |
| `schematic.yaml.j2`                     | Shared [Image Factory](https://factory.talos.dev) schematic (baremetal)   |
| `mod.just`                              | Recipes (`just talos ...`)                                                |

## Rendering

`just talos render-config <node>` builds the final machine config in three layers:

```
talosctl machineconfig patch <(cluster.yaml.j2) \
    -p @<(controlplane.yaml.j2 | workers.yaml.j2) \
    -p @<(nodes/<role>/<node>.yaml.j2)
```

Each layer passes through `minijinja-cli` (strict templating; the schematic ID arrives as a `-D`
define) before `talosctl` merges them. Later patches strategically merge into earlier ones: maps
deep-merge, documents with the same kind/name deep-merge, new documents are appended.

Secrets come from one place: the Talos secrets bundle, the YAML that `talosctl gen secrets`
writes, kept as the 1Password Document `talos-secrets` in the `cluster-root` vault, which nothing
in the cluster and no service account may read. `render-config` reads it once and passes it to the
cluster and role layers as template data, so a template names a value by its path in the bundle
(`{{ certs.k8s.crt }}`). The bundle holds certificates and keys base64-encoded. The legacy
`v1alpha1` fields take that form as it is; the CA and service-account documents take PEM, so
their values carry a `!!binary` tag and `talosctl` decodes them.

Build the bundle from a running control plane node, never from an older `talosctl gen secrets`
file. Its `secrets.secretboxencryptionsecret` must be the current `key3` key, which only the live
config holds; an older key rendered under that name leaves the API server unable to read Secrets.
The same command rebuilds it after a CA rotation:

```sh
secrets="$(talosctl -n <node> get machineconfig v1alpha1 -o jsonpath='{.spec}' |
    talosctl gen secrets --from-controlplane-config /dev/stdin -o -)" &&
    printf '%s\n' "${secrets}" | op document edit talos-secrets - --vault cluster-root
```

The `&&` matters: a failed read must not overwrite the bundle.

The first time there is no Document to edit: end the pipe with
`op document create - --title talos-secrets --file-name secrets.yaml`, then move the Document into
the `cluster-root` vault. A new cluster has no node to read from: pipe `talosctl gen secrets -o -`
straight into that `op document create`.

Two conventions keep the layers honest:

- **Directory placement is the single source of truth for a node's role.** The role patch is chosen
  by which `nodes/<role>/` directory contains the node file, and `machine.type` is set by the role
  patch, not the node file.
- **Secrets never live in this repo.** Every sensitive value is read from the secrets bundle at
  render time.

The content uses the Talos 1.15 multi-document kinds. The residual legacy `v1alpha1` document
carries only what has no successor kind: the Talos CA (`machine.ca`), the machine and cluster
tokens and `machine.features` (apidCheckExtKeyUsage, diskQuotaSupport, rbac).
`controlplane.yaml.j2` layers `machine.type` and the Talos CA key onto the same document, and
carries the Kubernetes, aggregator and etcd CAs, the etcd member settings and the service-account
key as documents of their own. Nameservers live in `ResolverConfig`, and control planes are
schedulable because `KubeNodeConfig` declares no taints, not via
`cluster.allowSchedulingOnControlPlanes`.

## Schematics

The schematic defines the Image Factory build (system extensions, kernel args). `just talos
schematic-id <node>` POSTs it to the factory and gets back a content-addressed ID, which is
templated into `installer.image` of `UnattendedInstallConfig` and used by `download-image` and
`upgrade-node`. That document also selects the install disk per node, with `wipe: false` set
explicitly because Talos defaults it to `true`.

Resolution is per node: `nodes/<role>/<node>.schematic.yaml.j2` wins when present, otherwise the
shared `schematic.yaml.j2` applies. `matalos-c1` is a VM and carries an override (guest agent, no
iGPU); it also overrides `installer.image` in its node file to the generic `installer` path, where
the baremetal nodes use `metal-installer` from `cluster.yaml.j2`.

`just talos download-image <node> <version> true` bakes the static bond + `ip=` kernel args
(from the node file's `# talos:node-ip=` marker) into a baremetal install ISO. The third argument
is positional: it must be the bare word `true`. Written as `iso=true`, `just` passes that literal
string and the args are silently left out, as they are when it is omitted.

## Gotchas

- `machine.ca` merges as a cert+key **unit**: a patch supplying only `key` blanks `crt`. This is
  why `controlplane.yaml.j2` repeats the `crt` reference alongside the key.
- Talos rejects a config that carries a legacy field together with its successor document (for
  example `cluster.etcd` with `EtcdMemberConfig`). Move a field by replacing it, never by adding
  the document beside it.
- A document that takes PEM needs `!!binary` in front of its bundle value. Without it
  `just talos validate` fails with a PEM parse error.
- The Talos templates do not pass through `vals`. A `ref+op://` reference in one is never
  resolved, and `just talos validate` rejects it.
- `compose` prints only the first line of a `minijinja-cli` error. The rest of that output dumps
  the template data, which is the secrets bundle.
- Rendering a worker before `workers.yaml.j2` and `nodes/workers/` exist fails loudly. Adding the
  first worker means creating `workers.yaml.j2` (with `machine: { type: worker }`, a `ca` block
  carrying `crt` only, and a `KubeAPIServerCAConfig` listing the Kubernetes CA certificate under
  `acceptedCAs` with `!!binary`) plus `nodes/workers/<node>.yaml.j2`.
- Talos dry-run diffs print secret material (tokens, CA keys, the secretbox key). Redact before
  sharing a diff anywhere.

## Common tasks

```sh
just talos validate                      # check every node's config with a generated bundle (no 1Password)
just talos render-config <node>          # render a node's full machine config to stdout
just talos apply-node <node>             # render and apply (talosctl apply-config)
just talos apply-node <node> --dry-run   # show what would change, apply nothing
just talos upgrade-node <node>           # upgrade Talos using the node's schematic image
just talos upgrade-k8s <version>         # upgrade Kubernetes across the cluster
just talos download-image <node> <version>        # fetch a metal ISO from the Image Factory
just talos download-image <node> <version> true   # same, with the baremetal bond/ip args baked in
```

Verify a refactor of these templates by diffing rendered output before and after, then confirming
`just talos apply-node <node> --dry-run` reports no changes on every node.

`just talos validate` is the same check CI runs on pull requests: it renders each node through the
layers above with a freshly generated `talosctl gen secrets` bundle in place of the one in
1Password and a placeholder schematic ID, then runs `talosctl validate --strict --mode metal`. It
also renders the schematic templates, for template errors only.
