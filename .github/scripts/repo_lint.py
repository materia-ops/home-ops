#!/usr/bin/env python3
"""Fail on manifest mistakes that already caused an incident here.

Every check_* function holds one assertion. Its docstring says what the mistake
breaks. They read kubernetes/, except that check_bootstrap_values_from also reads
the bootstrap helmfile, and check_talos_encryption_keys compares talos/ with the
version on the base branch.

The checks read source YAML, not rendered output: they see neither chart
defaults nor values that Flux substitutes or loads with valuesFrom.

Usage:
  repo_lint.py [--root DIR] [--base REF]

--base is the ref a change will merge into (default origin/main); the comparison
uses its merge base with HEAD. Prints one line per finding, as an error
annotation when $GITHUB_ACTIONS is set. Exit 0 when clean, 1 with findings, 2
when the tree or the base cannot be read. Needs PyYAML.
"""
import argparse
import os
import pathlib
import posixpath
import re
import subprocess
import sys

try:
    import yaml
except ImportError:  # pragma: no cover - PyYAML ships on ubuntu-latest
    yaml = None

FORWARD_AUTH = "components/authentik-forward-auth"
AUTHENTIK_SERVICE = "authentik-server"
AUTHENTIK_NAMESPACE = "security"
BOOTSTRAP_APPS = "bootstrap/helmfile/apps.yaml"
CLUSTER = "kubernetes/flux/cluster"
COMPONENTS = "kubernetes/components"
KUSTOMIZATION_FILES = ("kustomization.yaml", "kustomization.yml")
KUSTOMIZATION_PATH_KEYS = ("components", "configurations", "crds", "envs", "files", "generators", "path",
                           "resources", "transformers")
LOGIN_STAGE_MODEL = "authentik_stages_user_login.userloginstage"
GRANT_FROM_MAX = 16
GRANT_KINDS = (
    ("gateway.envoyproxy.io", "SecurityPolicy"),
    ("gateway.networking.k8s.io", "HTTPRoute"),
)
ALLOWED_HOSTS_RE = re.compile(r"[A-Z0-9_]+__SERVER__ALLOWEDHOSTS\Z")
RESET_ENV = "AC_PLAYERBOTS_RESET_BOT_LEVEL_ENABLED"
RESET_CONF_RE = re.compile(rf"(?:Playerbots\.ResetBotLevel\.Enabled|{RESET_ENV})\s*=\s*[\"']?([^\s\"']*)")
OFF = ("0", "false")
QBT = "qbittorrent"
QBT_NAMESPACE = "torrents"
CILIUM_LABELS = "io.cilium."
QBT_LABELS = {
    "app.kubernetes.io/controller": QBT,
    "app.kubernetes.io/instance": QBT,
    "app.kubernetes.io/managed-by": "Helm",
    "app.kubernetes.io/name": QBT,
    "io.cilium.k8s.namespace.labels.kubernetes.io/metadata.name": QBT_NAMESPACE,
    "io.kubernetes.pod.namespace": QBT_NAMESPACE,
}
QBT_BANNED_VALUES = ("ingress", "networkpolicies", "rawResources", "route")
QUI_PEER = {
    "app.kubernetes.io/controller": "qui",
    "app.kubernetes.io/name": "qui",
    "io.kubernetes.pod.namespace": QBT_NAMESPACE,
}
COMMENT_RE = re.compile(r"(?:^|\s)#.*")
JINJA_EXPR_RE = re.compile(r"\{\{(.*?)\}\}", re.S)
JINJA_BLOCK_RE = re.compile(r"\{%.*?%\}|\{#.*?#\}", re.S)
IDENTITY = "identity"
DOC_SPLIT_RE = re.compile(r"^---[^\n]*$", re.M)


class Problem(Exception):
    """Input that makes the result untrustworthy; exit 2."""


if yaml is not None:
    class TolerantLoader(yaml.SafeLoader):
        """SafeLoader that ignores custom tags and allows redefined anchors."""

        def compose_node(self, parent, index):
            event = self.peek_event()
            if not isinstance(event, yaml.AliasEvent) and getattr(event, "anchor", None):
                self.anchors.pop(event.anchor, None)
            return super().compose_node(parent, index)

    TolerantLoader.add_multi_constructor("!", lambda loader, suffix, node: None)
    TolerantLoader.add_constructor("tag:yaml.org,2002:value", yaml.SafeLoader.construct_yaml_str)


class Tree:
    """Files under kubernetes/ as text, minus Markdown, and the YAML ones as documents."""

    def __init__(self, root):
        self.root = pathlib.Path(root)
        self.texts, self.parsed = {}, {}
        base = self.root / "kubernetes"
        for path in sorted(base.rglob("*")):
            if path.suffix.lower() == ".md" or not path.is_file():
                continue
            rel = path.relative_to(self.root).as_posix()
            is_yaml = path.suffix.lower() in (".yaml", ".yml")
            try:
                raw = path.read_bytes()
                if b"\0" in raw and not is_yaml:
                    continue
                self.texts[rel] = raw.decode("utf-8")
                if is_yaml:
                    docs = list(yaml.load_all(self.texts[rel], Loader=TolerantLoader))
                    self.parsed[rel] = [doc for doc in docs if isinstance(doc, dict)]
            except (OSError, ValueError, yaml.YAMLError, RecursionError) as exc:
                raise Problem(f"reading {rel}: {exc}") from exc
        if not self.parsed:
            raise Problem(f"no YAML files under {base}")

    def docs(self, kind=None, group=None):
        for rel, docs in self.parsed.items():
            for doc in docs:
                if kind is not None and doc.get("kind") != kind:
                    continue
                if group is not None and api_group(doc) != group:
                    continue
                yield rel, doc

    def lines(self):
        """Every line with its comment removed."""
        for rel, text in self.texts.items():
            for number, line in enumerate(text.splitlines(), 1):
                yield rel, number, COMMENT_RE.sub("", line)


def api_group(doc):
    return str(doc.get("apiVersion", "")).rpartition("/")[0]


def mapping(value):
    return value if isinstance(value, dict) else {}


def items(value):
    return value if isinstance(value, list) else []


def dig(node, *keys):
    for key in keys:
        node = mapping(node).get(key)
    return node


def name_of(doc):
    return dig(doc, "metadata", "name")


def namespace_of(rel, doc):
    """metadata.namespace, else the kubernetes/apps/<namespace>/ the file is in."""
    parts = rel.split("/")
    in_app = parts[:2] == ["kubernetes", "apps"] and len(parts) > 3
    return dig(doc, "metadata", "namespace") or (parts[2] if in_app else None)


def walk(node):
    """Every mapping at or below node."""
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from walk(value)
    elif isinstance(node, list):
        for value in node:
            yield from walk(value)


def controllers(tree):
    """(path, controller name, controller) for every app-template controller."""
    for rel, doc in tree.docs("HelmRelease"):
        for name, controller in mapping(dig(doc, "spec", "values", "controllers")).items():
            yield rel, name, mapping(controller)


def env_of(container):
    """A container's env as {name: value}, from either app-template shape."""
    env = container.get("env")
    if isinstance(env, list):
        return {entry.get("name"): entry.get("value") for entry in env if isinstance(entry, dict)}
    return {key: value.get("value") if isinstance(value, dict) else value
            for key, value in mapping(env).items()}


def check_scheduled_backup_cron(tree, base=None):
    """CNPG reads seconds first, so a five-field daily cron runs every hour."""
    for rel, doc in tree.docs("ScheduledBackup"):
        schedule = dig(doc, "spec", "schedule")
        if len(str(schedule or "").split()) != 6:
            yield rel, (f"ScheduledBackup {name_of(doc)} has schedule {schedule!r}; "
                        "CNPG needs six fields, seconds first")


def check_allowed_hosts_probe(tree, base=None):
    """With ALLOWEDHOSTS set, an arr app answers 400 to a kubelet probe that sends the pod IP."""
    for rel, name, controller in controllers(tree):
        for container_name, container in mapping(controller.get("containers")).items():
            container = mapping(container)
            for key, value in env_of(container).items():
                if not ALLOWED_HOSTS_RE.match(str(key)):
                    continue
                allowed = {host.lower() for host in re.split(r"[\s,;]+", str(value or "")) if host}
                for probe_name, probe in mapping(container.get("probes")).items():
                    probe = mapping(probe)
                    if probe.get("enabled") is False or not is_http(probe):
                        continue
                    host = probe_host(probe)
                    if not host_allowed(host, allowed):
                        yield rel, (f"{name}/{container_name} sets {key}, but its {probe_name} probe "
                                    f"sends Host {host!r}, which is not on that list")


def host_allowed(host, allowed):
    """ASP.NET host filtering: the port is ignored, and * and *.domain are wildcards."""
    if "*" in allowed:
        return True
    host = re.sub(r":\d+\Z", "", host or "").lower()
    return bool(host) and any(host == entry or entry.startswith("*.") and host.endswith(entry[1:])
                              for entry in allowed)


def is_http(probe):
    return (dig(probe, "spec", "httpGet") is not None
            or str(probe.get("type", "")).upper() in ("HTTP", "HTTPS"))


def probe_host(probe):
    """The Host header of a custom probe; the chart ignores spec.httpGet on any other."""
    if not probe.get("custom"):
        return None
    for header in items(dig(probe, "spec", "httpGet", "httpHeaders")):
        if str(mapping(header).get("name", "")).lower() == "host":
            return str(header.get("value"))
    return None


def check_login_stage_binding(tree, base=None):
    """Authentik sees changing client IPs, so any session binding logs everyone out."""
    found = False
    for rel, doc in tree.docs():
        for entry in items(doc.get("entries")):
            if str(mapping(entry).get("model", "")).lower() != LOGIN_STAGE_MODEL:
                continue
            found = True
            for field in ("geoip_binding", "network_binding"):
                value = dig(entry, "attrs", field)
                if value != "no_binding":
                    yield rel, (f"login stage {dig(entry, 'identifiers', 'name')} has {field} "
                                f"{value!r}; it must be set to no_binding")
    if not found:
        yield "kubernetes", f"no {LOGIN_STAGE_MODEL} blueprint entry found; update this check if it moved"


def check_forward_auth_grants(tree, base=None):
    """A namespace missing from either grant answers 500; over 16 entries wedges authentik."""
    granted = {pair: set() for pair in GRANT_KINDS}
    for rel, doc in tree.docs("ReferenceGrant"):
        sources = items(dig(doc, "spec", "from"))
        if len(sources) > GRANT_FROM_MAX:
            yield rel, (f"ReferenceGrant {name_of(doc)} has {len(sources)} from entries; "
                        f"the API allows {GRANT_FROM_MAX}, so split it")
        if (namespace_of(rel, doc) != AUTHENTIK_NAMESPACE
                or not listed_in_kustomization(tree, rel)):
            continue
        if not any(mapping(to).get("kind") == "Service"
                   and mapping(to).get("name") in (None, AUTHENTIK_SERVICE)
                   for to in items(dig(doc, "spec", "to"))):
            continue
        for source in map(mapping, sources):
            pair = (source.get("group"), source.get("kind"))
            if pair in granted:
                granted[pair].add(source.get("namespace"))
    for rel, doc in tree.docs("Kustomization"):
        flux = api_group(doc) == "kustomize.toolkit.fluxcd.io"
        components = dig(doc, "spec", "components") if flux else doc.get("components")
        if not any(str(c).rstrip("/").endswith(FORWARD_AUTH) for c in items(components)):
            continue
        namespace = dig(doc, "spec", "targetNamespace") if flux else doc.get("namespace")
        if not namespace:
            yield rel, "uses the forward-auth component without a namespace this check can read"
            continue
        for pair, namespaces in granted.items():
            if namespace not in namespaces:
                yield rel, (f"namespace {namespace} uses forward-auth, but no ReferenceGrant to "
                            f"{AUTHENTIK_SERVICE} lists it for {pair[1]}")


def check_ecdh_curves(tree, base=None):
    """The list replaces Envoy's default, and a typo takes TLS down at the next proxy restart."""
    for rel, number, line in tree.lines():
        if "ecdhCurves" in line:
            yield f"{rel}:{number}", "ecdhCurves is set; leave Envoy's default key exchange groups"


def check_external_dns_prefix(tree, base=None):
    """external-dns ignores the alpha prefix since 0.22 and deletes the records it described."""
    for rel, number, line in tree.lines():
        if "external-dns.alpha." in line:
            yield f"{rel}:{number}", "external-dns.alpha. is ignored; use external-dns.kubernetes.io/"


def check_forbid_deadline(tree, base=None):
    """Under Forbid, one pod stuck in ContainerCreating blocks every later run."""
    found = []
    for rel, name, controller in controllers(tree):
        if controller.get("type") == "cronjob":
            cronjob = mapping(controller.get("cronjob"))
            found.append((rel, name, cronjob.get("concurrencyPolicy", "Forbid"),
                          cronjob.get("activeDeadlineSeconds")))
    for rel, doc in tree.docs("CronJob"):
        found.append((rel, name_of(doc), dig(doc, "spec", "concurrencyPolicy"),
                      dig(doc, "spec", "jobTemplate", "spec", "activeDeadlineSeconds")))
    for rel, name, policy, deadline in found:
        if policy == "Forbid" and not deadline:
            yield rel, f"CronJob {name} has concurrencyPolicy Forbid but no activeDeadlineSeconds"


def label_key(key):
    return str(key).removeprefix("k8s:").removeprefix("any:")


def selects(selector, labels):
    """Whether a label selector can match a pod with these labels.

    Labels that Cilium adds count as a match when the given set lacks them, since nothing
    here knows their values.
    """
    selector = mapping(selector)
    for key, value in mapping(selector.get("matchLabels")).items():
        key = label_key(key)
        if labels.get(key) != value and (key in labels or not key.startswith(CILIUM_LABELS)):
            return False
    for expression in map(mapping, items(selector.get("matchExpressions"))):
        key = label_key(expression.get("key", ""))
        if key not in labels and key.startswith(CILIUM_LABELS):
            continue
        value = labels.get(key)
        listed = value in items(expression.get("values"))
        if not {"In": value is not None and listed, "NotIn": not listed,
                "Exists": value is not None, "DoesNotExist": value is None,
                }.get(expression.get("operator"), True):
            return False
    return True


def policies(tree, kind):
    """Policies of one kind, including those embedded in Helm values."""
    for rel, doc in tree.docs():
        for node in walk(doc):
            if node.get("kind") == kind and ("spec" in node or "specs" in node):
                yield rel, node


def ingress_rule_allowed(rule):
    """True for the two rules qBittorrent may have: from qui, and from the node."""
    rule = dict(mapping(rule))
    ports = [port for entry in items(rule.pop("toPorts", None))
             for port in items(mapping(entry).get("ports"))]
    if not ports or any({**mapping(port), "port": str(mapping(port).get("port"))}
                        != {"port": "80", "protocol": "TCP"} for port in ports):
        return False
    if rule == {"fromEntities": ["host"]}:
        return True
    peers = items(rule.get("fromEndpoints"))
    return set(rule) == {"fromEndpoints"} and bool(peers) and all(
        peer == {"matchLabels": QUI_PEER} for peer in peers)


def check_qbittorrent_access(tree, base=None):
    """qBittorrent skips login for in-cluster callers, and its API can run programs."""
    guarded = False
    for kind in ("CiliumNetworkPolicy", "CiliumClusterwideNetworkPolicy"):
        for rel, doc in policies(tree, kind):
            if kind == "CiliumNetworkPolicy" and namespace_of(rel, doc) not in (None, QBT_NAMESPACE):
                continue
            for spec in [doc.get("spec"), *items(doc.get("specs"))]:
                spec = mapping(spec)
                if "endpointSelector" not in spec or not selects(spec["endpointSelector"], QBT_LABELS):
                    continue
                rules = items(spec.get("ingress"))
                for rule in rules:
                    if not ingress_rule_allowed(rule):
                        yield rel, (f"{kind} {name_of(doc)} admits more to qBittorrent than qui "
                                    f"and host on 80/TCP: {rule}")
                if (rules and dig(spec, "enableDefaultDeny", "ingress") is not False
                        and listed_in_kustomization(tree, rel)):
                    guarded = True
    for rel, doc in policies(tree, "NetworkPolicy"):
        if (namespace_of(rel, doc) in (None, QBT_NAMESPACE) and dig(doc, "spec", "ingress")
                and selects(dig(doc, "spec", "podSelector"), QBT_LABELS)):
            yield rel, f"NetworkPolicy {name_of(doc)} admits traffic to qBittorrent"
    for rel, doc in tree.docs("HelmRelease"):
        if namespace_of(rel, doc) != QBT_NAMESPACE:
            continue
        for name, policy in mapping(dig(doc, "spec", "values", "networkpolicies")).items():
            if ("podSelector" in mapping(policy) and selects(policy["podSelector"], QBT_LABELS)
                    and dig(policy, "rules", "ingress")):
                yield rel, f"network policy {name} in {name_of(doc)} admits traffic to qBittorrent"
    if not guarded:
        yield "kubernetes", ("no CiliumNetworkPolicy listed in a kustomization restricts ingress "
                             "to qBittorrent")
    releases = [(rel, doc) for rel, doc in tree.docs("HelmRelease") if name_of(doc) == QBT]
    if not releases:
        yield "kubernetes", "no qBittorrent HelmRelease found; update this check if it moved"
    for rel, doc in releases:
        values = mapping(dig(doc, "spec", "values"))
        names_found = sorted(map(str, mapping(values.get("controllers"))))
        if names_found != [QBT]:
            yield rel, (f"the qBittorrent HelmRelease has controllers {names_found}; its network "
                        f"policy only selects one named {QBT}")
        for key in QBT_BANNED_VALUES:
            if values.get(key):
                yield rel, f"the qBittorrent HelmRelease sets {key}, which can open access past qui"
        if dig(values, "global", "nameOverride"):
            yield rel, "global.nameOverride changes the labels that qBittorrent's network policy selects"
        if any(node.get("hostNetwork") for node in walk(values)):
            yield rel, "qBittorrent uses hostNetwork, where its network policy does not apply"
    for rel, doc in tree.docs():
        if any(routes_to_qbittorrent(node) for node in walk(doc)):
            yield rel, f"{doc.get('kind')} {name_of(doc)} routes to qBittorrent; reach it through qui"


def routes_to_qbittorrent(node):
    """True for a Gateway API backendRef, an Ingress backend or an Envoy Gateway Backend host."""
    refs = [*items(node.get("backendRefs")), node.get("backendRef")]
    return (any(mapping(ref).get("name") == QBT for ref in refs)
            or any(dig(node, key, "service", "name") == QBT for key in ("backend", "defaultBackend"))
            or any(dig(path, "service", "name") == QBT for path in items(node.get("paths")))
            or str(dig(node, "fqdn", "hostname")).startswith(f"{QBT}."))


def listed_in_kustomization(tree, rel):
    folder, _, name = rel.rpartition("/")
    return any(str(resource).removeprefix("./") == name
               for path in (f"{folder}/kustomization.yaml", f"{folder}/kustomization.yml")
               for doc in tree.parsed.get(path, [])
               for resource in items(doc.get("resources")))


def check_reset_bot_level(tree, base=None):
    """A level reset ignores friends and groups, so a bot can drop to level 1 mid-group."""
    message = "Playerbots ResetBotLevel is on; leave it unset or 0"
    for rel, doc in tree.docs():
        for node in walk(doc):
            value = node.get(RESET_ENV, "0")
            if node.get("name") == RESET_ENV:
                value = node.get("value")
            if isinstance(value, dict):
                value = value.get("value")
            if str(value).lower() not in OFF:
                yield rel, message
    for rel, number, line in tree.lines():
        match = RESET_CONF_RE.search(line)
        if match and match.group(1).lower() not in OFF:
            yield f"{rel}:{number}", message


def resolve(folder, path):
    return posixpath.normpath(posixpath.join(folder, str(path)))


def named_paths(tree, rel):
    """Every path that the kustomization or the Flux Kustomizations in a file name."""
    folder, name = posixpath.split(rel)
    for doc in tree.parsed[rel]:
        if name in KUSTOMIZATION_FILES:
            for node in walk(doc):
                for key in KUSTOMIZATION_PATH_KEYS:
                    for path in [node.get(key), *items(node.get(key))]:
                        if isinstance(path, str):
                            yield resolve(folder, path.rpartition("=")[2])
        elif doc.get("kind") == "Kustomization" and api_group(doc) == "kustomize.toolkit.fluxcd.io":
            target = resolve("", dig(doc, "spec", "path") or ".")
            yield target
            for component in items(dig(doc, "spec", "components")):
                yield resolve(target, component)


def check_unlisted_manifests(tree, base=None):
    """Flux skips a file that no kustomization lists, so an alert can be missing for months unseen.

    Follows every path from the folder that the FluxInstance syncs. A component counts as used,
    since some are only for opting into.
    """
    kustomizations = {posixpath.dirname(rel): rel for rel in tree.parsed
                      if posixpath.basename(rel) in KUSTOMIZATION_FILES}
    pending = [CLUSTER, *(folder for folder in kustomizations if folder.startswith(f"{COMPONENTS}/"))]
    reached = set()
    while pending:
        path = pending.pop()
        if path in reached:
            continue
        reached.add(path)
        if path in tree.parsed:
            pending.extend(named_paths(tree, path))
        elif path in kustomizations:
            pending.append(kustomizations[path])
        else:
            # without a kustomization Flux applies everything below the folder
            pending.extend(f"{path}/{rel[len(path) + 1:].partition('/')[0]}"
                           for rel in tree.parsed if rel.startswith(f"{path}/"))
    for rel in tree.parsed:
        if rel not in reached and (rel not in kustomizations.values() or any(named_paths(tree, rel))):
            yield rel, "no kustomization that Flux reaches lists this file, so it is never applied"


def value_key(path):
    """The top-level Helm value that a targetPath or a --set name is under."""
    return re.split(r"[.\[]", str(path or ""))[0]


def check_bootstrap_values_from(tree, base=None):
    """The bootstrap helmfile reads only spec.values, so a chart that needs more never starts there.

    An entry passes when its release in the helmfile overrides a value under the same top-level
    key, as flux-operator does by turning its web UI off.
    """
    try:
        helmfile = yaml.load((tree.root / BOOTSTRAP_APPS).read_text(encoding="utf-8"), Loader=TolerantLoader)
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise Problem(f"reading {BOOTSTRAP_APPS}: {exc}") from exc
    releases = [mapping(release) for release in items(mapping(helmfile).get("releases"))]
    if not releases:
        yield BOOTSTRAP_APPS, "no releases found; update this check if they moved"
    for release in releases:
        name = release.get("name")
        rel = f"kubernetes/apps/{release.get('namespace')}/{name}/app/helmrelease.yaml"
        if rel not in tree.parsed:
            yield BOOTSTRAP_APPS, f"release {name} takes its values from {rel}, which does not exist"
        overridden = {value_key(mapping(entry).get("name")) for entry in items(release.get("set"))}
        overridden.update(key for values in items(release.get("values")) for key in mapping(values))
        for doc in tree.parsed.get(rel, []):
            for source in map(mapping, items(dig(doc, "spec", "valuesFrom"))):
                target = source.get("targetPath")
                if value_key(target) not in overridden:
                    yield rel, (f"the bootstrap installs {name} without the value that valuesFrom puts at "
                                f"{target or 'the top level'}; make the chart start without it in {BOOTSTRAP_APPS}")


def jinja_token(match):
    """A YAML-safe word that differs whenever the template expression does."""
    return "x" + "".join(match.group(1).split()).encode().hex()


def encryption_keys(text):
    """({(provider, key name): secret}, {what new writes use}) for Secrets in a Talos template."""
    secrets, writers = {}, set()
    text = JINJA_EXPR_RE.sub(jinja_token, JINJA_BLOCK_RE.sub("", text))
    for chunk in DOC_SPLIT_RE.split(text):
        if not re.search(r"^kind:\s*KubeEtcdEncryptionConfig\s*$", chunk, re.M):
            continue
        try:
            doc = yaml.load(chunk, Loader=TolerantLoader)
        except yaml.YAMLError as exc:
            raise Problem(f"parsing KubeEtcdEncryptionConfig: {exc}") from exc
        for resource in items(dig(doc, "config", "resources")):
            if not {"secrets", "*.", "*.*"} & set(map(str, items(mapping(resource).get("resources")))):
                continue
            providers = [(kind, settings) for provider in items(mapping(resource).get("providers"))
                         for kind, settings in mapping(provider).items()]
            keys = [((kind, str(mapping(key).get("name"))), mapping(key).get("secret"))
                    for kind, settings in providers
                    for key in items(mapping(settings).get("keys"))]
            secrets.update(keys)
            plaintext = providers and providers[0][0] == IDENTITY
            writers.update([(IDENTITY, "")] if plaintext else [key for key, _ in keys[:1]])
    return secrets, writers


def is_talos_config(path):
    return path.endswith((".yaml", ".yml", ".yaml.j2", ".yml.j2"))


def git(root, *args):
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    proc = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, env=env)
    if proc.returncode:
        raise Problem(f"git {' '.join(args)}: {proc.stderr.strip()}")
    return proc.stdout


def check_talos_encryption_keys(tree, base="origin/main"):
    """The key name is stored with every Secret, so a lost or reused name leaves them unreadable.

    A rotation passes as separate changes: add the new key, and later drop the old one.
    """
    commit = git(tree.root, "merge-base", "HEAD", base).strip()
    before, writers, after, new_writers = {}, set(), {}, set()
    for path in git(tree.root, "ls-tree", "-r", "--name-only", commit, "--", "talos").splitlines():
        if is_talos_config(path):
            secrets, first = encryption_keys(git(tree.root, "show", f"{commit}:{path}"))
            before.update(secrets)
            writers |= first
    for path in sorted((tree.root / "talos").rglob("*")):
        if path.is_file() and is_talos_config(path.name):
            secrets, first = encryption_keys(path.read_text(encoding="utf-8"))
            after.update(secrets)
            new_writers |= first
    if (IDENTITY, "") in new_writers:
        yield "talos", "the identity provider comes first, so new Secrets are stored in plaintext"
    removed, added = before.keys() - after.keys(), after.keys() - before.keys()
    if removed and (added or removed & writers):
        yield "talos", (f"encryption keys {names(removed)} are gone and {names(added)} are new; add the "
                        "new key in one PR, rewrite every Secret, then drop the old key in another")
    changed = {key for key in before.keys() & after.keys() if before[key] != after[key]}
    if changed:
        yield "talos", (f"encryption keys {names(changed)} read a different secret under the same name; "
                        "give the new secret a new name")


def names(keys):
    return ", ".join(sorted(f"{kind}/{name}" for kind, name in keys)) or "none"


CHECKS = (
    check_scheduled_backup_cron,
    check_allowed_hosts_probe,
    check_login_stage_binding,
    check_forward_auth_grants,
    check_ecdh_curves,
    check_external_dns_prefix,
    check_forbid_deadline,
    check_qbittorrent_access,
    check_reset_bot_level,
    check_unlisted_manifests,
    check_bootstrap_values_from,
    check_talos_encryption_keys,
)


def report(where, check, message):
    text = f"[{check}] {message}"
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return f"{where}: {text}"
    path, _, line = where.partition(":")
    text = text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    return f"::error file={path}{f',line={line}' if line else ''}::{where}: {text}"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--root", default=".", help="repo root (default: cwd)")
    ap.add_argument("--base", default="origin/main", help="ref the change merges into")
    args = ap.parse_args(argv)
    if yaml is None:
        print("error: PyYAML is required", file=sys.stderr)
        return 2
    failed = 0
    try:
        tree = Tree(args.root)
        for check in CHECKS:
            for where, message in check(tree, args.base):
                failed += 1
                print(report(where, check.__name__.removeprefix("check_"), message))
    except Problem as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(f"{len(CHECKS)} checks, {len(tree.texts)} files, {failed} findings", file=sys.stderr)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
