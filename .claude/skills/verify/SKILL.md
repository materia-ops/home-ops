---
name: verify
description: Check a change to this repo's Kubernetes manifests by rendering each affected Flux Kustomization with flate and, once a PR is open, reading the konflate rendered diff. Use before committing or shipping anything under kubernetes/. Not for docs-only changes.
---

# Verify a home-ops change

A manifest change is verified by what it renders to, not by how the YAML
reads. Nothing here touches the cluster.

## Render what the change touches

From the repo root, once for each Flux Kustomization the diff reaches:

```sh
just kube render-local-ks <namespace> <ks>
```

Prefix it with `mise x --` in a shell where mise is not activated.

- For a file under `kubernetes/apps/<namespace>/<app>/`, `<ks>` is the
  Kustomization's `metadata.name` in the app's `ks.yaml`, not the
  directory name: `network/envoy-gateway/ks.yaml` declares
  `envoy-gateway`, `envoy-config`, `envoy-external-pve-0` and
  `envoy-external-services`, and `o11y/blackbox-exporter` has only `blackbox-exporter-lan` and
  `blackbox-exporter-vpn`. Render each one whose `path` holds a changed
  file. For a changed `ks.yaml`, render every Kustomization it declares.
- A namespace's own `kustomization.yaml`, and whatever it pulls in, is
  rendered only by `flux-system cluster-apps`.
- A change under `kubernetes/components/` reaches whatever includes the
  component, so find the includers first. Where an app's `ks.yaml`
  includes it, render one such app and name it. Where a namespace
  `kustomization.yaml` does, as with `kopiur/secret`, no app render
  shows the change: render `flux-system cluster-apps`.
- A pass is exit 0 with the value you changed present in the output as
  you meant it. Find it there; the exit code alone proves little.
- Where the change relies on a `${VAR}`, find the substituted value in
  the output. It stays as written in three cases: the Kustomization has
  no `postBuild` substitution, the resource is annotated
  `kustomize.toolkit.fluxcd.io/substitute: disabled`, or the variable
  comes from a cluster Secret, which a local render cannot read. flate
  reports the last as `[UnresolvedSubstitution]` on stderr; that warning
  is expected and is not a failure.
- Outside `kubernetes/` there is nothing to render with flate. For
  `talos/` run `just talos validate` (no 1Password needed; inside WSL on
  Windows, like the other recipes). Anywhere else say so, and name the
  CI job that covers the path, or say that none does.
- Run `python3 .github/scripts/repo_lint.py` from the repo root for any
  change under `kubernetes/` or `talos/`, or to
  `bootstrap/helmfile/apps.yaml`; CI fails the PR on the same findings.
  It needs PyYAML and compares with `origin/main`, so fetch first.

Traps:

- `apply-ks` and `delete-ks` in the same just module change the live
  cluster. Never use them to verify.
- The recipe is private: `just --list kube` leaves it out, though it
  runs.
- On Windows run it inside WSL. just's bash recipes fail under
  PowerShell.
- `repository does not exist` (older flate: `kustomization path is not a
  directory`) means flate cannot open this checkout as a git repository,
  as with a Windows worktree opened from WSL. Copy the tree without
  `.git` to a Linux path, `git init` the copy and render there. Copy
  again after each edit.

## Once the PR is open: the konflate rendered diff

konflate renders the PR in the cluster, and its result is the ground
truth for what reconciles. The PR comment is a summary. The full diff is
JSON:

```sh
curl -s https://konflate.materia.wtf/api/prs/<number>/diff
```

- It counts only when `diff.headSha` is the PR head and `diff.failures`
  is null. The top-level `status` reads `ready` even when a render
  failed, so it proves nothing. Not rendered yet, a failure or an older
  commit all mean unverified, never safe.
- In `diff.resources[]`, look for each resource you meant to change,
  nothing you did not, and no deletion you cannot explain. Each carries
  `add` and `del` counts. Its lines are in `unified[]`, where `kind` is
  `add`, `del` or `ctx` and the text sits in `html` as highlighted
  markup.
- The response shape has changed before. If a field is missing, read the
  keys before concluding the diff is empty.
- CRDs and Secret data may be left out, so their absence proves nothing.
  The chart's `checksum/config` annotation is hidden too: a config-only
  change shows no Deployment change, yet the pod rolls.
- A `verifier` subagent cannot load this skill: tell it in its brief to
  read this file.

## Report

Name the Kustomizations you rendered, the command, and what the output
showed for the fields you changed. Quote the error if a render failed. If
you could not render or read the diff, say that: a check you did not run
is not a pass.
