set default-list
set default-script
set quiet
set script-interpreter := ['bash', '-euo', 'pipefail']
set shell := ['bash', '-euo', 'pipefail', '-c']

[doc('Apply local Flux Kustomization')]
apply-ks ns ks:
    just kube render-local-ks "{{ ns }}" "{{ ks }}" | kubectl apply --server-side --force-conflicts --field-manager=kustomize-controller -f -

[doc('Browse a PVC')]
browse-pvc ns claim:
    kubectl browse-pvc -n {{ ns }} -i mirror.gcr.io/alpine:latest {{ claim }}

[doc('Debug a node')]
[script]
debug-node node:
    trap 'kubectl delete pod -n kube-system -l app.kubernetes.io/managed-by=kubectl-debug --field-selector spec.nodeName={{ node }} --ignore-not-found --wait=false' EXIT
    kubectl debug node/{{ node }} -n kube-system -it --image=mirror.gcr.io/alpine:latest --profile=sysadmin

[doc('Delete local Flux Kustomization')]
delete-ks ns ks:
    just kube render-local-ks "{{ ns }}" "{{ ks }}" | kubectl delete -f -

[doc('Free the apps of a dead node, once its power is off')]
[script]
fence-node node:
    check() {
        nodes="$(kubectl get nodes -o json)"
        field() { jq -r --arg node "{{ node }}" ".items[] | select(.metadata.name == \$node) | $1" <<< "$nodes"; }
        boot="$(field .status.nodeInfo.bootID)"
        [[ -n "$boot" ]] || { just log error "No such node" node "{{ node }}"; exit 1; }
        ready="$(field '.status.conditions[] | select(.type == "Ready").status')"
        [[ "$ready" == Unknown ]] \
            || { just log error "The node still reports to the cluster, so it is running" node "{{ node }}" ready "$ready"; exit 1; }
        down="$(jq -r --arg node "{{ node }}" '.items[] | select(.metadata.name != $node and all(.status.conditions[]; .type != "Ready" or .status != "True")).metadata.name' <<< "$nodes")"
        [[ -z "$down" ]] || { just log error "Another node is down too, get that one back first" node "${down//$'\n'/,}"; exit 1; }
        address="$(field '.status.addresses[] | select(.type == "InternalIP").address')"
        if ping -c 1 -W 2 "$address" &> /dev/null \
            || timeout 3 bash -c "</dev/tcp/$address/10250" 2> /dev/null \
            || timeout 3 bash -c "</dev/tcp/$address/50000" 2> /dev/null; then
            just log error "The node still answers on the network, so it is running" node "{{ node }}" address "$address"
            exit 1
        fi
    }
    check
    echo "If {{ node }} still has power, two machines will write to the same volumes and ruin them."
    read -r -p "Once its power is off, type its name to free its apps: " answer || true
    [[ "$answer" == "{{ node }}" ]] || { just log error "Not confirmed, nothing changed"; exit 1; }
    check
    kubectl taint nodes "{{ node }}" \
        "node.kubernetes.io/out-of-service=$boot:NoExecute" "node.kubernetes.io/out-of-service=$boot:NoSchedule"
    just log info "Its apps now start elsewhere. Run unfence-node once it has started again" node "{{ node }}"

[doc('Open a shell on a node')]
[script]
node-shell node:
    trap 'kubectl delete pod -n kube-system -l app.kubernetes.io/managed-by=kubectl-debug --field-selector spec.nodeName={{ node }} --ignore-not-found --wait=false' EXIT
    kubectl debug node/{{ node }} -n kube-system -it --image="mirror.gcr.io/alpine:latest" --profile sysadmin

[doc('Force Flux to reconcile')]
reconcile:
    flux reconcile kustomization flux-system --with-source

[doc('Prune pods in Failed, Pending, or Succeeded state')]
[script]
prune-pods:
    for phase in Failed Pending Succeeded; do
        kubectl delete pods -A --field-selector status.phase="$phase" --ignore-not-found=true
    done

[arg('resource', pattern='hr|ks|gitrepo|ocirepo|es')]
[doc('Sync a resource')]
[script]
sync resource:
    now=$(date +%s)
    kubectl get {{ resource }} --no-headers -A | while read -r ns name _; do
        kubectl -n "$ns" annotate --field-manager flux-client-side-apply --overwrite {{ resource }} "$name" \
            "force-sync=$now" \
            "reconcile.fluxcd.io/requestedAt=$now" \
            "reconcile.fluxcd.io/forceAt=$now"
    done

[doc('Let a fenced node take apps again, once it has restarted')]
[script]
unfence-node node:
    info="$(kubectl get node "{{ node }}" -o json)"
    fenced="$(jq -r '[.spec.taints[]? | select(.key == "node.kubernetes.io/out-of-service") | .value // "none"][0] // empty' <<< "$info")"
    [[ -n "$fenced" ]] || { just log error "The node is not fenced" node "{{ node }}"; exit 1; }
    [[ "$fenced" =~ ^[0-9a-f-]{36}$ ]] \
        || { just log error "Fenced by hand, so this cannot tell whether the node restarted. Check that, then remove the taint by hand" node "{{ node }}" value "$fenced"; exit 1; }
    ready="$(jq -r '.status.conditions[] | select(.type == "Ready").status' <<< "$info")"
    [[ "$ready" == True ]] || { just log error "The node is not back yet" node "{{ node }}" ready "$ready"; exit 1; }
    [[ "$fenced" != "$(jq -r .status.nodeInfo.bootID <<< "$info")" ]] \
        || { just log error "The node has not restarted since it was fenced. Switch it off and on first" node "{{ node }}"; exit 1; }
    kubectl taint nodes "{{ node }}" node.kubernetes.io/out-of-service-
    just log info "The node takes apps again. Wait until Ceph says HEALTH_OK" node "{{ node }}"

[doc('View a secret')]
view-secret ns secret:
    kubectl-view-secret -n "{{ ns }}" "{{ secret }}"

[doc('Snapshot a specific kopiur app now and wait for it')]
snapshot-kopiur ns app:
    kubectl kopiur -n "{{ ns }}" snapshot now --policy "{{ app }}" --wait --timeout 120m

[doc('Snapshot all kopiur apps now, one at a time')]
[script]
snapshot-kopiur-all:
    kubectl get snapshotpolicies.kopiur.home-operations.com --no-headers -A | while read -r ns name _; do
        just kube snapshot-kopiur "$ns" "$name"
    done

[doc('Restore a kopiur app in place from its own SnapshotPolicy (0 = latest, 1 = previous, ...)')]
[script]
kopiur-restore ns app previous='0':
    # Additive restore: files written since the snapshot survive.
    components="$(kubectl -n {{ ns }} get kustomization {{ app }} -o jsonpath='{.spec.components}')"
    [[ "$components" == *kopiur/backup* ]] \
        || { just log error "{{ app }}: Kustomization does not carry kopiur/backup, so the app has no snapshots to restore" components "$components"; exit 1; }
    # the one-off Restore inherits nothing from the policy
    puid="$(kubectl -n {{ ns }} get kustomization {{ app }} -o jsonpath='{.spec.postBuild.substitute.KOPIUR_PUID}')"
    pgid="$(kubectl -n {{ ns }} get kustomization {{ app }} -o jsonpath='{.spec.postBuild.substitute.KOPIUR_PGID}')"
    cache="$(kubectl -n {{ ns }} get kustomization {{ app }} -o jsonpath='{.spec.postBuild.substitute.KOPIUR_CACHE_CAPACITY}')"
    flux -n {{ ns }} suspend kustomization {{ app }}
    flux -n {{ ns }} suspend helmrelease {{ app }}
    # The mover has to mount the target PVC, so the app must be off it first.
    just kube quiesce "{{ ns }}" "{{ app }}"
    # a Restore pins its snapshot at admission, so a leftover would serve the old one
    kubectl -n {{ ns }} delete restores.kopiur.home-operations.com/{{ app }}-manual --ignore-not-found
    # onMissingSnapshot Fail: the default Continue "succeeds" against nothing
    kubectl apply --server-side -f - <<EOF
    ---
    apiVersion: kopiur.home-operations.com/v1alpha1
    kind: Restore
    metadata:
      name: {{ app }}-manual
      namespace: {{ ns }}
    spec:
      mover:
        cache:
          capacity: ${cache:-5Gi}
          contentCacheSizeMb: 2048
          metadataCacheSizeMb: 1024
          mode: Ephemeral
          storageClassName: openebs-hostpath
        podSecurityContext:
          fsGroup: ${pgid:-1000}
          fsGroupChangePolicy: OnRootMismatch
        securityContext:
          runAsGroup: ${pgid:-1000}
          runAsUser: ${puid:-1000}
      policy:
        onMissingSnapshot: Fail
      source:
        fromPolicy:
          name: {{ app }}
          offset: {{ previous }}
      target:
        pvcRef:
          name: {{ app }}
    EOF
    # failures below deliberately leave the app suspended and the Restore in place
    just kube wait-restore "{{ ns }}" "{{ app }}-manual"
    snap="$(kubectl -n {{ ns }} get restores.kopiur.home-operations.com/{{ app }}-manual -o jsonpath='{.status.resolved.kopiaSnapshotID}')"
    [[ -n "$snap" ]] \
        || { just log error "{{ app }}: Restore completed without resolving a snapshot; app left suspended"; exit 1; }
    kubectl -n {{ ns }} delete restores.kopiur.home-operations.com/{{ app }}-manual
    flux -n {{ ns }} resume kustomization {{ app }}
    just kube unquiesce "{{ ns }}" "{{ app }}"
    just log info "{{ app }} restored from kopiur at offset {{ previous }}" snapshot "$snap"

# poll for either terminal phase: waiting on Completed alone sits out the whole
# timeout when the Restore has already Failed
[private]
[script]
wait-restore ns name timeout='3600':
    kubectl -n {{ ns }} wait restores.kopiur.home-operations.com/{{ name }} --for=create --timeout=2m
    deadline=$((SECONDS + {{ timeout }}))
    while :; do
        phase="$(kubectl -n {{ ns }} get restores.kopiur.home-operations.com/{{ name }} -o jsonpath='{.status.phase}')"
        if [[ "$phase" == Completed ]]; then break; fi
        if [[ "$phase" == Failed ]]; then
            just log error "{{ name }}: Restore Failed" namespace "{{ ns }}"
            exit 1
        fi
        if (( SECONDS >= deadline )); then
            just log error "{{ name }}: Restore has not reached a terminal phase within {{ timeout }}s" phase "${phase:-Pending}"
            exit 1
        fi
        sleep 10
    done

# Suspending Flux stops neither the zeroscaler HPA nor the CronJob controller: the HPA
# reverses the scale and a leftover CronJob pod holds the PVC open.
[private]
quiesce ns app:
    kubectl -n {{ ns }} delete hpa {{ app }} --ignore-not-found
    kubectl -n {{ ns }} get cronjob -l app.kubernetes.io/name={{ app }} -o name \
        | xargs -r -I{} kubectl -n {{ ns }} patch {} -p '{"spec":{"suspend":true}}'
    kubectl -n {{ ns }} get deploy,sts -l app.kubernetes.io/name={{ app }} -o name \
        | xargs -r -I{} kubectl -n {{ ns }} scale {} --replicas=0
    kubectl -n {{ ns }} delete job -l app.kubernetes.io/name={{ app }}
    if kubectl -n {{ ns }} get pod -l app.kubernetes.io/name={{ app }} -o name | grep -q .; then \
        kubectl -n {{ ns }} wait pod --for=delete --selector="app.kubernetes.io/name={{ app }}" --timeout=5m; fi

# Resume alone does not restore the replica count (drift correction is not guaranteed), and
# `wait --for=condition=ready` exits 1 before the controller has made a Pod.
[private]
unquiesce ns app:
    flux -n {{ ns }} resume helmrelease {{ app }}
    kubectl -n {{ ns }} get cronjob -l app.kubernetes.io/name={{ app }} -o name \
        | xargs -r -I{} kubectl -n {{ ns }} patch {} -p '{"spec":{"suspend":false}}'
    kubectl -n {{ ns }} get deploy,sts -l app.kubernetes.io/name={{ app }} -o name \
        | xargs -r -I{} kubectl -n {{ ns }} scale {} --replicas=1
    kubectl -n {{ ns }} get deploy,sts -l app.kubernetes.io/name={{ app }} -o name \
        | xargs -r -I{} kubectl -n {{ ns }} rollout status {} --timeout=5m

# flate comes from .mise/config.toml; CI's image-pull.yaml pins the same version.
[private]
render-local-ks ns ks:
    flate build ks --namespace "{{ ns }}" --path "{{ justfile_directory() }}/kubernetes" --output yaml "{{ ks }}"
