set default-list
set default-script
set quiet
set script-interpreter := ['bash', '-euo', 'pipefail']
set shell := ['bash', '-euo', 'pipefail', '-c']

[confirm('Apply Talos config to ' + node + ' [y|N] ?')]
[doc('Apply Talos config to a node')]
apply-node node *args:
    just talos render-config "{{ node }}" | talosctl -n "{{ node }}" apply-config -f /dev/stdin {{ args }}

[doc('Download Talos machine image (pass true as the third argument to bake the static bond/ip args for baremetal installs)')]
download-image node version iso="false":
    export SCHEMATIC="$(just talos schematic-id "{{ node }}" "{{ iso }}")"
    curl -fL --remove-on-error --retry 5 --retry-delay 5 --retry-all-errors --progress-bar \
        -o "{{ source_directory() }}/talos-{{ version }}-${SCHEMATIC:0:8}.iso" \
        "https://factory.talos.dev/image/${SCHEMATIC}/{{ version }}/metal-amd64.iso"
    just log info "Downloaded Talos" version "{{ version }}" schematic "${SCHEMATIC}"

[doc('Fetch an admin kubeconfig into the repo root (plaintext: store it, then delete it)')]
[private]
generate-kubeconfig:
    talosctl kubeconfig -n "$(talosctl config info -o yaml | yq -e '.endpoints[0]')" -f --force-context-name main {{ justfile_dir() }}

[confirm('Reboot node ' + node + ' [y|N] ?')]
[doc('Reboot a node')]
reboot-node node:
    talosctl -n {{ node }} reboot -m powercycle

[doc('Render Talos config for a node')]
render-config node:
    schematic="$(just talos schematic-id "{{ node }}")"
    just talos compose "{{ node }}" "${schematic}" template

[confirm('Reset node ' + node + ' [y|N] ?')]
[doc('Reset a node')]
reset-node node *args:
    talosctl -n "{{ node }}" reset --system-labels-to-wipe STATE --system-labels-to-wipe EPHEMERAL --system-labels-to-wipe u-local-hostpath --graceful=false {{ args }}

[confirm('Shutdown node ' + node + ' [y|N] ?')]
[doc('Shutdown a node')]
shutdown-node node *args:
    talosctl -n "{{ node }}" shutdown --force {{ args }}

[confirm('Upgrade Kubernetes to ' + version + ' [y|N] ?')]
[doc('Upgrade Kubernetes version on the cluster')]
upgrade-k8s version:
    talosctl -n "$(talosctl config info -o yaml | yq -e '.endpoints[0]')" upgrade-k8s --to {{ version }}

[confirm('Upgrade node ' + node + ' [y|N] ?')]
[doc('Upgrade Talos version on a node')]
upgrade-node node *args:
    talosctl -n "{{ node }}" upgrade -i "$(just talos machine-image "{{ node }}")" -m powercycle --timeout=10m {{ args }}

[doc('Validate every node config, rendered with throwaway secrets instead of 1Password')]
validate:
    TALOS_THROWAWAY_SECRETS="$(mktemp)"
    export TALOS_THROWAWAY_SECRETS
    trap 'rm -f "${TALOS_THROWAWAY_SECRETS}" "${TALOS_THROWAWAY_SECRETS}.config"' EXIT
    trap 'exit 130' INT
    trap 'exit 143' TERM
    talosctl gen secrets -o - | yq '[
        [.certs.k8saggregator.crt, "CLUSTER_AGGREGATORCA_CRT"],
        [.certs.k8saggregator.key, "CLUSTER_AGGREGATORCA_KEY"],
        [.certs.k8s.crt, "CLUSTER_CA_CRT"],
        [.certs.k8s.key, "CLUSTER_CA_KEY"],
        [.certs.etcd.crt, "CLUSTER_ETCD_CA_CRT"],
        [.certs.etcd.key, "CLUSTER_ETCD_CA_KEY"],
        [.cluster.id, "CLUSTER_ID"],
        [.cluster.secret, "CLUSTER_SECRET"],
        [.secrets.secretboxencryptionsecret, "CLUSTER_SECRETBOXENCRYPTIONSECRET_KEY3"],
        [.certs.k8sserviceaccount.key, "CLUSTER_SERVICEACCOUNT_KEY"],
        [.secrets.bootstraptoken, "CLUSTER_TOKEN"],
        [.certs.os.crt, "MACHINE_CA_CRT"],
        [.certs.os.key, "MACHINE_CA_KEY"],
        [.trustdinfo.token, "MACHINE_TOKEN"]
    ] | map({"key": .[1], "value": .[0]}) | from_entries' > "${TALOS_THROWAWAY_SECRETS}"
    for file in "{{ source_directory() }}"/nodes/*/*.yaml.j2; do
        [[ "${file}" == *.schematic.yaml.j2 ]] && continue
        node="$(basename "${file}" .yaml.j2)"
        schematic="$(just talos schematic-file "${node}")"
        minijinja-cli "${schematic}" -D "iso=false" -D "node_ip=192.0.2.1" > /dev/null
        minijinja-cli "${schematic}" -D "iso=true" -D "node_ip=192.0.2.1" > /dev/null
        just talos compose "${node}" validate "talos template-throwaway" > "${TALOS_THROWAWAY_SECRETS}.config"
        talosctl validate --strict --mode metal --config "${TALOS_THROWAWAY_SECRETS}.config" > /dev/null
        echo "${node}: valid"
    done

[private]
compose node schematic templater:
    role="$(just talos node-role "{{ node }}")"
    pem='(select(.kind == "EtcdCAConfig" or .kind == "KubeAPIServerCAConfig" or .kind == "KubeAggregatorCAConfig") | .issuingCA[]) |= @base64d | (select(.kind == "KubeServiceAccountConfig") | .issuer.privateKey) |= @base64d'
    layer() { just {{ templater }} "$@" | yq "${pem}"; }
    cluster="$(layer "{{ source_directory() }}/cluster.yaml.j2" -D "schematic={{ schematic }}")"
    role_patch="$(layer "{{ source_directory() }}/${role}.yaml.j2")"
    node_patch="$(layer "{{ source_directory() }}/nodes/${role}/{{ node }}.yaml.j2" -D "schematic={{ schematic }}")"
    talosctl machineconfig patch <(printf '%s\n' "${cluster}") \
        -p @<(printf '%s\n' "${role_patch}") \
        -p @<(printf '%s\n' "${node_patch}")

[private]
machine-image node:
    just talos render-config "{{ node }}" | yq -e 'select(.kind == "UnattendedInstallConfig") | .installer.image'

[private]
node-role node:
    role="controlplane"
    if [[ -f "{{ source_directory() }}/nodes/workers/{{ node }}.yaml.j2" ]]; then
        role="workers"
    fi
    echo "$role"

[private]
schematic-file node:
    file="{{ source_directory() }}/schematic.yaml.j2"
    for f in "{{ source_directory() }}"/nodes/*/"{{ node }}".schematic.yaml.j2; do
        [[ -f "$f" ]] && file="$f"
    done
    echo "$file"

[private]
schematic-id node iso="false":
    node_file="{{ source_directory() }}/nodes/$(just talos node-role "{{ node }}")/{{ node }}.yaml.j2"
    node_ip="$(grep -m1 '^# talos:node-ip=' "${node_file}" | cut -d= -f2 || true)"
    curl -sX POST --data-binary @<(just template "$(just talos schematic-file "{{ node }}")" -D "iso={{ iso }}" -D "node_ip=${node_ip}") "https://factory.talos.dev/schematics" | jq -r '.id'

[private]
template-throwaway file *args:
    rendered="$(minijinja-cli "{{ file }}" {{ args }} | sed -E "s|ref\+op://kubernetes/talos/([A-Z0-9_]+)|ref+file://${TALOS_THROWAWAY_SECRETS}#/\1|g")"
    if grep -oiE 'ref\+[a-z0-9]+://[^[:space:]+]+' <<< "${rendered}" | grep -qvF "ref+file://${TALOS_THROWAWAY_SECRETS}#/"; then
        echo "{{ file }}: a vals reference has no throwaway value in 'just talos validate'" >&2
        exit 1
    fi
    vals eval -f - <<< "${rendered}"
