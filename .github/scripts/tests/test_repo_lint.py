"""Tests for repo_lint.py.

Offline: each test writes a small manifest tree, or a throwaway git repo for the
Talos check, into a temp directory. Every check has a failing case that
reproduces its incident and a passing one. Run from the repo root:

  python3 -m unittest discover -s .github/scripts/tests -v
"""
import contextlib
import importlib.util
import io
import os
import pathlib
import subprocess
import tempfile
import textwrap
import unittest
from unittest import mock

HERE = pathlib.Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("repo_lint", HERE.parent / "repo_lint.py")
rl = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rl)

APP = "kubernetes/apps/media/app/app/helmrelease.yaml"


class LintCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)

    def write(self, rel, text):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text), encoding="utf-8")

    def messages(self, check):
        return [f"{where} {message}" for where, message in check(rl.Tree(self.root))]

    def assertFinds(self, check, *parts):
        found = self.messages(check)
        self.assertEqual(len(found), 1, found)
        for part in parts:
            self.assertIn(part, found[0])

    def assertClean(self, check):
        self.assertEqual(self.messages(check), [])


class ScheduledBackupTest(LintCase):
    def backup(self, schedule):
        self.write("kubernetes/components/cnpg/app/scheduledbackup.yaml", f"""\
            apiVersion: postgresql.cnpg.io/v1
            kind: ScheduledBackup
            metadata:
              name: postgres-${{APP}}-backup
            spec:
              schedule: "{schedule}"
            """)

    def test_five_fields_fail(self):
        self.backup("30 2 * * *")
        self.assertFinds(rl.check_scheduled_backup_cron, "30 2 * * *", "six fields")

    def test_six_fields_pass(self):
        self.backup("0 30 2 * * *")
        self.assertClean(rl.check_scheduled_backup_cron)


class AllowedHostsTest(LintCase):
    def app(self, env, probe):
        self.write(APP, f"""\
            apiVersion: helm.toolkit.fluxcd.io/v2
            kind: HelmRelease
            metadata:
              name: prowlarr
            spec:
              values:
                controllers:
                  prowlarr:
                    containers:
                      app:
                        env: {env}
                        probes:
                          liveness: {{enabled: true}}
                          readiness: {probe}
            """)

    HOSTS = '{PROWLARR__SERVER__ALLOWEDHOSTS: "prowlarr.example.com,prowlarr.media,localhost"}'
    PLAIN = "{enabled: true, custom: true, spec: {httpGet: {path: /ping, port: 80}}}"

    def with_host(self, host):
        return ("{enabled: true, custom: true, spec: {httpGet: {path: /ping, port: 80, "
                f"httpHeaders: [{{name: Host, value: {host}}}]}}}}}}")

    def test_probe_without_host_header_fails(self):
        self.app(self.HOSTS, self.PLAIN)
        self.assertFinds(rl.check_allowed_hosts_probe, "PROWLARR__SERVER__ALLOWEDHOSTS", "readiness")

    def test_header_on_a_probe_that_is_not_custom_fails(self):
        self.app(self.HOSTS, self.with_host("localhost").replace("custom: true", "type: HTTP"))
        self.assertFinds(rl.check_allowed_hosts_probe, "None")

    def test_host_header_off_the_list_fails(self):
        self.app(self.HOSTS, self.with_host("other"))
        self.assertFinds(rl.check_allowed_hosts_probe, "'other'")

    def test_generic_http_probe_fails(self):
        self.app(self.HOSTS, "{enabled: true, type: HTTP, path: /ping}")
        self.assertFinds(rl.check_allowed_hosts_probe, "readiness")

    def test_env_list_is_read(self):
        self.app("[{name: RADARR__SERVER__ALLOWEDHOSTS, value: localhost}]", self.PLAIN)
        self.assertFinds(rl.check_allowed_hosts_probe, "RADARR__SERVER__ALLOWEDHOSTS")

    def test_paired_header_passes(self):
        self.app(self.HOSTS, self.with_host("localhost"))
        self.assertClean(rl.check_allowed_hosts_probe)

    def test_host_matching(self):
        for host, allowed, expected in (("x", "*", True), ("radarr.media", "*.media", True),
                                        ("media", "*.media", False), ("localhost:80", "localhost", True),
                                        (None, "localhost", False)):
            self.assertEqual(rl.host_allowed(host, {allowed}), expected, (host, allowed))

    def test_trusted_networks_is_not_a_host_list(self):
        self.app("{PROWLARR__SERVER__TRUSTEDNETWORKS: 10.42.0.0/16}", self.PLAIN)
        self.assertClean(rl.check_allowed_hosts_probe)


class LoginStageTest(LintCase):
    def stage(self, **attrs):
        self.write("kubernetes/apps/security/authentik/app/blueprints/07-stages.yaml", f"""\
            version: 1
            entries:
              - model: authentik_flows.flowstagebinding
                identifiers:
                  target: !Find [authentik_flows.flow, [slug, login]]
              - model: authentik_stages_user_login.userloginstage
                identifiers:
                  name: materia-authentication-login
                attrs: {attrs}
            """)

    def test_bound_session_fails(self):
        self.stage(geoip_binding="no_binding", network_binding="bind_asn")
        self.assertFinds(rl.check_login_stage_binding, "network_binding", "bind_asn")

    def test_missing_field_fails(self):
        self.stage(network_binding="no_binding")
        self.assertFinds(rl.check_login_stage_binding, "geoip_binding")

    def test_missing_stage_fails(self):
        self.write(APP, "kind: HelmRelease\n")
        self.assertFinds(rl.check_login_stage_binding, "update this check")

    def test_no_binding_passes(self):
        self.stage(geoip_binding="no_binding", network_binding="no_binding")
        self.assertClean(rl.check_login_stage_binding)


class ForwardAuthGrantTest(LintCase):
    def setUp(self):
        super().setUp()
        self.list_grants("policies", "more-policies", "routes")

    def list_grants(self, *names):
        self.write("kubernetes/apps/security/authentik/app/kustomization.yaml",
                   "kind: Kustomization\nresources:\n" + "".join(f"  - ./{n}.yaml\n" for n in names))

    def grant(self, name, group, kind, namespaces):
        head = f"- &ref {{group: {group}, kind: {kind}, namespace: {namespaces[0]}}}"
        rest = [f"- {{<<: *ref, namespace: {ns}}}" for ns in namespaces[1:]]
        sources = "".join(f"    {line}\n" for line in [head, *rest])
        self.write(f"kubernetes/apps/security/authentik/app/{name}.yaml",
                   "apiVersion: gateway.networking.k8s.io/v1\nkind: ReferenceGrant\n"
                   f"metadata:\n  name: {name}\nspec:\n  from:\n{sources}"
                   "  to:\n    - {group: '', kind: Service, name: authentik-server}\n")

    def policies(self, *namespaces, name="policies"):
        self.grant(name, "gateway.envoyproxy.io", "SecurityPolicy", namespaces)

    def routes(self, *namespaces):
        self.grant("routes", "gateway.networking.k8s.io", "HTTPRoute", namespaces)

    def consumer(self, namespace):
        self.write("kubernetes/apps/x/app/ks.yaml", f"""\
            apiVersion: kustomize.toolkit.fluxcd.io/v1
            kind: Kustomization
            metadata:
              name: first
            spec:
              targetNamespace: elsewhere
            ---
            apiVersion: kustomize.toolkit.fluxcd.io/v1
            kind: Kustomization
            metadata:
              name: second
            spec:
              components:
                - ../../../../components/authentik-forward-auth
              targetNamespace: {namespace}
            """)

    def test_namespace_missing_from_route_grant_fails(self):
        self.policies("games", "media")
        self.routes("games")
        self.consumer("media")
        self.assertFinds(rl.check_forward_auth_grants, "namespace media", "HTTPRoute")

    def test_namespace_missing_from_policy_grant_fails(self):
        self.policies("games")
        self.routes("games", "media")
        self.consumer("media")
        self.assertFinds(rl.check_forward_auth_grants, "namespace media", "SecurityPolicy")

    def test_grant_left_out_of_the_kustomization_fails(self):
        self.policies("media")
        self.routes("media")
        self.list_grants("policies")
        self.consumer("media")
        self.assertFinds(rl.check_forward_auth_grants, "HTTPRoute")

    def test_seventeen_entries_fail(self):
        self.policies(*(f"ns{i}" for i in range(17)))
        self.routes("ns0")
        self.consumer("ns0")
        self.assertFinds(rl.check_forward_auth_grants, "17 from entries")

    def test_kustomize_include_without_namespace_fails(self):
        self.write("kubernetes/apps/x/app/kustomization.yaml", """\
            apiVersion: kustomize.config.k8s.io/v1beta1
            kind: Kustomization
            components:
              - ../../../components/authentik-forward-auth
            """)
        self.assertFinds(rl.check_forward_auth_grants, "without a namespace")

    def test_grants_split_past_sixteen_pass(self):
        self.policies(*(f"ns{i}" for i in range(16)))
        self.policies("media", name="more-policies")
        self.routes("media")
        self.consumer("media")
        self.assertClean(rl.check_forward_auth_grants)


class BannedTextTest(LintCase):
    def test_ecdh_curves_fail(self):
        self.write("kubernetes/apps/network/envoy-gateway/config/policy.yaml", """\
            kind: ClientTrafficPolicy
            spec:
              tls:
                ecdhCurves: [X25519MLKEM768]
            """)
        self.assertFinds(rl.check_ecdh_curves, "policy.yaml:4")

    def test_default_curves_pass(self):
        self.write("kubernetes/apps/network/envoy-gateway/config/policy.yaml", """\
            kind: ClientTrafficPolicy
            spec:
              tls:
                minVersion: "1.3" # ecdhCurves stays unset
            """)
        self.assertClean(rl.check_ecdh_curves)

    def test_alpha_prefix_fails(self):
        self.write(APP, """\
            kind: HTTPRoute
            metadata:
              annotations:
                external-dns.alpha.kubernetes.io/target: external.example.com
            """)
        self.assertFinds(rl.check_external_dns_prefix, "helmrelease.yaml:4")

    def test_non_yaml_files_are_read_but_markdown_is_not(self):
        self.write(APP, "kind: HelmRelease\n")
        self.write("kubernetes/apps/x/app/config/args.txt", "--prefix=external-dns.alpha.kubernetes.io/\n")
        self.write("kubernetes/apps/x/README.md", "external-dns.alpha.kubernetes.io/ is dead\n")
        self.assertFinds(rl.check_external_dns_prefix, "args.txt:1")

    def test_current_prefix_passes(self):
        self.write(APP, """\
            kind: HTTPRoute
            metadata:
              annotations:
                external-dns.kubernetes.io/target: external.example.com
            """)
        self.assertClean(rl.check_external_dns_prefix)


class ForbidDeadlineTest(LintCase):
    def cronjob(self, settings):
        self.write(APP, f"""\
            kind: HelmRelease
            spec:
              values:
                controllers:
                  sync:
                    type: cronjob
                    cronjob: {settings}
            """)

    def test_forbid_without_deadline_fails(self):
        self.cronjob("{schedule: '*/10 * * * *', concurrencyPolicy: Forbid}")
        self.assertFinds(rl.check_forbid_deadline, "CronJob sync")

    def test_unset_policy_counts_as_forbid(self):
        self.cronjob("{schedule: '*/10 * * * *'}")
        self.assertFinds(rl.check_forbid_deadline, "CronJob sync")

    def test_raw_cronjob_fails(self):
        self.write(APP, """\
            kind: CronJob
            metadata: {name: raw}
            spec: {concurrencyPolicy: Forbid, jobTemplate: {spec: {backoffLimit: 1}}}
            """)
        self.assertFinds(rl.check_forbid_deadline, "CronJob raw")

    def test_deadline_passes(self):
        self.cronjob("{concurrencyPolicy: Forbid, activeDeadlineSeconds: 300}")
        self.assertClean(rl.check_forbid_deadline)

    def test_replace_needs_no_deadline(self):
        self.cronjob("{concurrencyPolicy: Replace}")
        self.assertClean(rl.check_forbid_deadline)


class QbittorrentTest(LintCase):
    APP_DIR = "kubernetes/apps/torrents/qbittorrent/app"
    QUI = """\
    - fromEndpoints:
        - matchLabels:
            io.kubernetes.pod.namespace: torrents
            app.kubernetes.io/controller: qui
            app.kubernetes.io/name: qui
      toPorts: &webui
        - ports:
            - {port: "80", protocol: TCP}
    - fromEntities: [host]
      toPorts: *webui
"""

    def setUp(self):
        super().setUp()
        self.policy()
        self.release()
        self.resources("helmrelease", "networkpolicy")

    def resources(self, *names):
        self.write(f"{self.APP_DIR}/kustomization.yaml",
                   "kind: Kustomization\nresources:\n" + "".join(f"  - ./{n}.yaml\n" for n in names))

    def policy(self, extra=""):
        self.write(f"{self.APP_DIR}/networkpolicy.yaml",
                   "kind: CiliumNetworkPolicy\nmetadata:\n  name: qbittorrent\nspec:\n"
                   "  endpointSelector:\n    matchLabels:\n"
                   "      app.kubernetes.io/controller: qbittorrent\n"
                   "      app.kubernetes.io/name: qbittorrent\n"
                   f"  ingress:\n{self.QUI}{extra}")

    def release(self, extra="", controller="qbittorrent"):
        self.write(f"{self.APP_DIR}/helmrelease.yaml",
                   "kind: HelmRelease\nmetadata:\n  name: qbittorrent\nspec:\n  values:\n"
                   f"    controllers: {{{controller}: {{}}}}\n{extra}")

    def cluster_policy(self, selector):
        self.write("kubernetes/apps/kube-system/cilium/app/networkpolicy.yaml", f"""\
            kind: CiliumClusterwideNetworkPolicy
            metadata: {{name: wide}}
            specs:
              - endpointSelector: {{matchLabels: {selector}}}
                ingress: [{{fromEntities: [cluster]}}]
            """)

    def test_qui_and_host_pass(self):
        self.assertClean(rl.check_qbittorrent_access)

    def test_extra_peer_fails(self):
        self.policy("    - fromEntities: [cluster]\n      toPorts: *webui\n")
        self.assertFinds(rl.check_qbittorrent_access, "admits more", "cluster")

    def test_rule_without_ports_fails(self):
        self.policy("    - fromEntities: [host]\n")
        self.assertFinds(rl.check_qbittorrent_access, "admits more")

    def test_port_range_fails(self):
        self.policy('    - fromEntities: [host]\n      toPorts:\n        - ports:\n'
                    '            - {port: "80", endPort: 65535, protocol: TCP}\n')
        self.assertFinds(rl.check_qbittorrent_access, "admits more")

    def test_clusterwide_policy_that_can_match_fails(self):
        for selector in ('{"k8s:io.cilium.k8s.namespace.labels.kubernetes.io/metadata.name": torrents}',
                         '{"io.cilium.k8s.namespace.labels.team": media}',
                         '{"io.cilium.k8s.policy.cluster": default}',
                         '{"any:app.kubernetes.io/name": qbittorrent}',
                         '{"app.kubernetes.io/managed-by": Helm}'):
            with self.subTest(selector):
                self.cluster_policy(selector)
                self.assertFinds(rl.check_qbittorrent_access, "wide")

    def test_clusterwide_policy_for_another_namespace_passes(self):
        self.cluster_policy('{"io.kubernetes.pod.namespace": network}')
        self.assertClean(rl.check_qbittorrent_access)

    def test_renamed_controller_fails(self):
        self.release(controller="main")
        self.assertFinds(rl.check_qbittorrent_access, "['main']")

    def test_missing_release_fails(self):
        (self.root / self.APP_DIR / "helmrelease.yaml").unlink()
        self.assertFinds(rl.check_qbittorrent_access, "no qBittorrent HelmRelease")

    def test_chart_rendered_policy_fails(self):
        self.release("    networkpolicies: {main: {rules: {ingress: [{}]}}}\n")
        self.assertFinds(rl.check_qbittorrent_access, "sets networkpolicies")

    def test_host_network_fails(self):
        self.release("    defaultPodOptions: {hostNetwork: true}\n")
        self.assertFinds(rl.check_qbittorrent_access, "hostNetwork")

    def test_second_policy_in_the_namespace_fails(self):
        self.write("kubernetes/apps/torrents/other/app/networkpolicy.yaml", """\
            kind: CiliumNetworkPolicy
            metadata: {name: allow-all}
            spec:
              endpointSelector: {}
              ingress:
                - fromEntities: [cluster]
            """)
        self.assertFinds(rl.check_qbittorrent_access, "allow-all")

    def test_policy_in_another_release_fails(self):
        self.write("kubernetes/apps/torrents/other/app/helmrelease.yaml", """\
            kind: HelmRelease
            metadata: {name: other}
            spec:
              values:
                rawResources:
                  open:
                    manifest:
                      kind: CiliumNetworkPolicy
                      metadata: {name: open}
                      spec: {endpointSelector: {}, ingress: [{fromEntities: [cluster]}]}
            """)
        self.assertFinds(rl.check_qbittorrent_access, "open")

    def test_chart_policy_in_another_release_fails(self):
        self.write("kubernetes/apps/torrents/other/app/helmrelease.yaml", """\
            kind: HelmRelease
            metadata: {name: other}
            spec: {values: {networkpolicies: {main: {podSelector: {}, rules: {ingress: [{}]}}}}}
            """)
        self.assertFinds(rl.check_qbittorrent_access, "network policy main")

    def test_name_override_fails(self):
        self.release("    global: {nameOverride: foo}\n")
        self.assertFinds(rl.check_qbittorrent_access, "nameOverride")

    def test_kubernetes_network_policy_fails(self):
        self.write("kubernetes/apps/torrents/other/app/networkpolicy.yaml", """\
            kind: NetworkPolicy
            metadata: {name: allow-all}
            spec: {podSelector: {}, ingress: [{}]}
            """)
        self.assertFinds(rl.check_qbittorrent_access, "allow-all")

    def test_policy_for_another_app_is_ignored(self):
        self.write("kubernetes/apps/torrents/other/app/networkpolicy.yaml", """\
            kind: CiliumNetworkPolicy
            metadata: {name: other}
            spec:
              endpointSelector: {matchLabels: {app.kubernetes.io/name: other}}
              ingress: [{fromEntities: [cluster]}]
            """)
        self.assertClean(rl.check_qbittorrent_access)

    def test_policy_left_out_of_the_kustomization_fails(self):
        self.resources("helmrelease")
        self.assertFinds(rl.check_qbittorrent_access, "no CiliumNetworkPolicy")

    def test_own_route_fails(self):
        self.release("    route: {app: {hostnames: [qbt.example.com]}}\n")
        self.assertFinds(rl.check_qbittorrent_access, "sets route")

    def test_route_elsewhere_fails(self):
        self.write("kubernetes/apps/network/routes/app/httproute.yaml", """\
            kind: HTTPRoute
            metadata: {name: torrents}
            spec: {rules: [{backendRefs: [{name: qbittorrent, port: 80}]}]}
            """)
        self.assertFinds(rl.check_qbittorrent_access, "HTTPRoute torrents")

    def test_ingress_and_backend_elsewhere_fail(self):
        for text in ("kind: Ingress\nspec: {rules: [{http: {paths: [{backend: {service: "
                     "{name: qbittorrent}}}]}}]}\n",
                     "kind: Ingress\nspec: {defaultBackend: {service: {name: qbittorrent}}}\n",
                     "kind: HelmRelease\nspec: {values: {ingress: {main: {hosts: [{paths: [{service: "
                     "{name: qbittorrent}}]}]}}}}\n",
                     "kind: Backend\nspec: {endpoints: [{fqdn: {hostname: "
                     "qbittorrent.torrents.svc.cluster.local, port: 80}}]}\n"):
            with self.subTest(text):
                self.write("kubernetes/apps/network/routes/app/route.yaml", text)
                self.assertFinds(rl.check_qbittorrent_access, "routes to qBittorrent")

    def test_selector_expressions(self):
        def match(operator, *values):
            return rl.selects({"matchExpressions": [
                {"key": "app.kubernetes.io/name", "operator": operator, "values": list(values)}]},
                rl.QBT_LABELS)
        self.assertTrue(match("In", "qbittorrent", "qui"))
        self.assertFalse(match("In", "qui"))
        self.assertTrue(match("NotIn", "qui"))
        self.assertFalse(match("NotIn", "qbittorrent"))
        self.assertTrue(match("Exists"))
        self.assertFalse(match("DoesNotExist"))


class ResetBotLevelTest(LintCase):
    def test_env_on_fails(self):
        self.write(APP, f'kind: HelmRelease\nenv: {{{rl.RESET_ENV}: "1"}}\n')
        self.assertFinds(rl.check_reset_bot_level, "ResetBotLevel")

    def test_env_list_on_fails(self):
        self.write(APP, f'kind: HelmRelease\nenv: [{{name: {rl.RESET_ENV}, value: "1"}}]\n')
        self.assertFinds(rl.check_reset_bot_level, "ResetBotLevel")

    def test_conf_on_fails(self):
        self.write(APP, "kind: ConfigMap\ndata:\n  playerbots.conf: |\n"
                        "    Playerbots.ResetBotLevel.Enabled = 1\n")
        self.assertFinds(rl.check_reset_bot_level, "helmrelease.yaml:4")

    def test_configmap_literal_fails(self):
        self.write(APP, f"kind: Kustomization\nliterals: ['{rl.RESET_ENV}=1']\n")
        self.assertFinds(rl.check_reset_bot_level, "ResetBotLevel")

    def test_mounted_conf_file_fails(self):
        self.write(APP, "kind: HelmRelease\n")
        self.write("kubernetes/apps/games/azerothcore/app/config/playerbots.conf",
                   "Playerbots.ResetBotLevel.Enabled = 1\n")
        self.assertFinds(rl.check_reset_bot_level, "playerbots.conf:1")

    def test_off_or_unset_passes(self):
        self.write(APP, f'kind: HelmRelease\nenv: {{{rl.RESET_ENV}: "0"}}\n')
        self.write("kubernetes/other.yaml", "kind: HelmRelease\n")
        self.assertClean(rl.check_reset_bot_level)


class UnlistedManifestsTest(LintCase):
    DIR = "kubernetes/apps/network/external-dns"

    def setUp(self):
        super().setUp()
        self.flux("kubernetes/flux/cluster/ks.yaml", "./kubernetes/apps")
        self.write("kubernetes/apps/network/kustomization.yaml", "resources: [./external-dns/ks.yaml]\n")
        self.flux(f"{self.DIR}/ks.yaml", f"./{self.DIR}/app")
        self.write(f"{self.DIR}/app/helmrelease.yaml", "kind: HelmRelease\n")
        self.kustomization("resources: [./helmrelease.yaml]")

    def flux(self, rel, path, components="[]"):
        self.write(rel, "apiVersion: kustomize.toolkit.fluxcd.io/v1\nkind: Kustomization\n"
                        f"spec: {{path: {path}, components: {components}}}\n")

    def kustomization(self, text, folder=None):
        self.write(f"{folder or self.DIR + '/app'}/kustomization.yaml", f"kind: Kustomization\n{text}\n")

    def test_a_listed_tree_passes(self):
        self.assertClean(rl.check_unlisted_manifests)

    def test_an_unlisted_file_fails(self):
        self.write(f"{self.DIR}/app/prometheusrule.yaml", "kind: PrometheusRule\n")
        self.assertFinds(rl.check_unlisted_manifests, "app/prometheusrule.yaml", "never applied")

    def test_a_file_listed_only_in_a_comment_fails(self):
        self.write(f"{self.DIR}/app/prometheusrule.yaml", "kind: PrometheusRule\n")
        self.kustomization("resources:\n  - ./helmrelease.yaml\n  # - ./prometheusrule.yaml")
        self.assertFinds(rl.check_unlisted_manifests, "app/prometheusrule.yaml")

    def test_a_folder_that_nothing_names_fails(self):
        self.write("kubernetes/apps/network/old/lokirule.yaml", "kind: ConfigMap\n")
        self.kustomization("resources: [./lokirule.yaml]", "kubernetes/apps/network/old")
        found = self.messages(rl.check_unlisted_manifests)
        self.assertEqual([line.split()[0].rpartition("/")[2] for line in found],
                         ["kustomization.yaml", "lokirule.yaml"])

    def test_a_flux_kustomization_that_is_not_listed_fails(self):
        self.write("kubernetes/apps/network/kustomization.yaml", "resources: []\n")
        self.assertEqual(len(self.messages(rl.check_unlisted_manifests)), 3)

    def test_patches_generators_and_components_are_followed(self):
        self.kustomization("resources: [helmrelease.yaml, ../extra]\n"
                           "patches: [{path: patch.yaml}]\n"
                           "configMapGenerator: [{name: a, files: [a.yaml, key.yaml=resources/b.yml]}]")
        for name in ("app/patch.yaml", "app/a.yaml", "app/resources/b.yml", "extra/c.yaml"):
            self.write(f"{self.DIR}/{name}", "a: 1\n")
        self.kustomization("resources: [c.yaml]", f"{self.DIR}/extra")
        self.flux(f"{self.DIR}/ks.yaml", f"./{self.DIR}/app", "[../../../../shared/volume]")
        self.write("kubernetes/shared/volume/pvc.yaml", "kind: PersistentVolumeClaim\n")
        self.kustomization("resources: [pvc.yaml]", "kubernetes/shared/volume")
        self.assertClean(rl.check_unlisted_manifests)

    def test_flux_applies_a_folder_without_a_kustomization(self):
        (self.root / self.DIR / "app/kustomization.yaml").unlink()
        self.write(f"{self.DIR}/app/deeper/configmap.yaml", "kind: ConfigMap\n")
        self.assertClean(rl.check_unlisted_manifests)

    def test_an_unused_component_passes_but_its_unlisted_file_fails(self):
        self.write("kubernetes/components/restore/patch.yaml", "kind: Cluster\n")
        self.kustomization("patches: [{path: ./patch.yaml}]", "kubernetes/components/restore")
        self.assertClean(rl.check_unlisted_manifests)
        self.write("kubernetes/components/restore/forgotten.yaml", "kind: Cluster\n")
        self.assertFinds(rl.check_unlisted_manifests, "restore/forgotten.yaml")

    def test_files_that_hold_no_manifest_pass(self):
        self.kustomization("resources: []", "kubernetes/apps/network/empty")
        self.write(f"{self.DIR}/README.md", "text\n")
        self.write(f"{self.DIR}/app/by-hand.sql", "SELECT 1;\n")
        self.assertClean(rl.check_unlisted_manifests)


class BootstrapValuesFromTest(LintCase):
    SECRET = "{kind: Secret, name: web, valuesKey: id, targetPath: web.config.clientID}"

    def setUp(self):
        super().setUp()
        self.helmfile()

    def helmfile(self, extra=""):
        self.write(rl.BOOTSTRAP_APPS,
                   "bases:\n  - defaults.yaml\nreleases:\n  - name: operator\n    namespace: flux-system\n"
                   "    hooks:\n      - args:\n          - --namespace={{ .Release.Namespace }}\n" + extra)

    def release(self, *sources, name="operator"):
        self.write(f"kubernetes/apps/flux-system/{name}/app/helmrelease.yaml",
                   f"kind: HelmRelease\nspec: {{valuesFrom: [{', '.join(sources)}], values: {{web: {{}}}}}}\n")

    def test_a_value_the_bootstrap_cannot_see_fails(self):
        self.release(self.SECRET)
        self.assertFinds(rl.check_bootstrap_values_from, "operator/app/helmrelease.yaml", "web.config.clientID")

    def test_an_override_of_another_value_fails(self):
        self.helmfile("    values:\n      - serviceMonitor: {create: false}\n")
        self.release(self.SECRET)
        self.assertFinds(rl.check_bootstrap_values_from, "web.config.clientID")

    def test_a_whole_values_file_fails(self):
        self.helmfile("    values:\n      - web: {enabled: false}\n")
        self.release("{kind: ConfigMap, name: values}")
        self.assertFinds(rl.check_bootstrap_values_from, "the top level")

    def test_a_missing_helmrelease_fails(self):
        self.release(name="moved")
        self.assertFinds(rl.check_bootstrap_values_from, "does not exist")

    def test_a_helmfile_without_releases_fails(self):
        self.release()
        self.write(rl.BOOTSTRAP_APPS, "bases: [defaults.yaml]\n")
        self.assertFinds(rl.check_bootstrap_values_from, "update this check")

    def test_an_override_under_the_same_key_passes(self):
        self.release(self.SECRET)
        for override in ("    values:\n      - web: {enabled: false}\n",
                         "    values:\n      - extra.yaml\n      - web: {enabled: false}\n",
                         "    set:\n      - {name: web.enabled, value: false}\n"):
            with self.subTest(override):
                self.helmfile(override)
                self.assertClean(rl.check_bootstrap_values_from)

    def test_plain_values_and_other_releases_pass(self):
        self.release()
        self.release(self.SECRET, name="not-in-the-bootstrap")
        self.assertClean(rl.check_bootstrap_values_from)

    def test_a_missing_helmfile_is_a_problem(self):
        self.release()
        (self.root / rl.BOOTSTRAP_APPS).unlink()
        with self.assertRaises(rl.Problem):
            list(rl.check_bootstrap_values_from(rl.Tree(self.root)))


class TalosKeysTest(LintCase):
    def git(self, *args):
        env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        subprocess.run(["git", "-C", str(self.root), "-c", "user.name=t", "-c", "user.email=t@t",
                        "-c", "commit.gpgsign=false", *args], check=True, capture_output=True, env=env)

    def keys(self, *names, provider="secretbox", secret="s"):
        entries = "".join(f"              - name: {name}\n                secret: {{{{ secrets.{secret} }}}}\n"
                          for name in names)
        self.write("talos/controlplane.yaml.j2",
                   "apiVersion: v1alpha1\nkind: KubeCoreDNSConfig\nenabled: {{ dns }}\n---\n"
                   "apiVersion: v1alpha1\nkind: KubeEtcdEncryptionConfig\nconfig:\n  resources:\n"
                   f"    - providers:\n        - {provider}:\n            keys:\n{entries}"
                   "        - identity: {}\n      resources: [secrets]\n")

    def setUp(self):
        super().setUp()
        self.write(APP, "kind: HelmRelease\n")

    def base(self, *names):
        self.keys(*names)
        self.git("init", "-q", "-b", "main")
        self.git("add", "-A")
        self.git("commit", "-qm", "base")

    def messages(self, check):
        return [message for _, message in check(rl.Tree(self.root), "main")]

    def test_rename_fails(self):
        self.base("key2")
        self.keys("key1")
        self.assertFinds(rl.check_talos_encryption_keys, "secretbox/key2 are gone", "secretbox/key1")

    def test_swap_beside_a_surviving_key_fails(self):
        self.base("key2", "key3")
        self.keys("key3", "key4")
        self.assertFinds(rl.check_talos_encryption_keys, "secretbox/key2 are gone")

    def test_removing_every_key_fails(self):
        self.base("key2")
        (self.root / "talos/controlplane.yaml.j2").unlink()
        self.assertFinds(rl.check_talos_encryption_keys, "none are new")

    def test_provider_change_fails(self):
        self.base("key2")
        self.keys("key2", provider="aescbc")
        self.assertFinds(rl.check_talos_encryption_keys, "aescbc/key2")

    def test_dropping_the_key_in_use_fails(self):
        self.base("key3", "key2")
        self.keys("key2")
        self.assertFinds(rl.check_talos_encryption_keys, "secretbox/key3 are gone")

    def test_new_secret_under_an_old_name_fails(self):
        self.base("key3")
        self.keys("key3", secret="other")
        self.assertFinds(rl.check_talos_encryption_keys, "different secret", "secretbox/key3")

    def edit(self, old, new):
        path = self.root / "talos/controlplane.yaml.j2"
        text = path.read_text(encoding="utf-8")
        self.assertIn(old, text)
        path.write_text(text.replace(old, new), encoding="utf-8")

    def test_identity_first_fails(self):
        self.base("key3")
        self.edit("        - identity: {}\n", "")
        self.edit("    - providers:\n", "    - providers:\n        - identity: {}\n")
        self.assertFinds(rl.check_talos_encryption_keys, "plaintext")

    def test_secrets_dropped_from_the_resources_fails(self):
        self.base("key3")
        self.edit("resources: [secrets]", "resources: [configmaps]")
        self.assertFinds(rl.check_talos_encryption_keys, "secretbox/key3 are gone")

    def test_unchanged_passes(self):
        self.base("key3")
        self.assertClean(rl.check_talos_encryption_keys)

    def test_adding_a_key_passes(self):
        self.base("key2")
        self.keys("key3", "key2")
        self.assertClean(rl.check_talos_encryption_keys)

    def test_dropping_the_old_key_passes(self):
        self.base("key3", "key2")
        self.keys("key3")
        self.assertClean(rl.check_talos_encryption_keys)

    def test_unknown_base_is_a_problem(self):
        self.base("key3")
        with self.assertRaises(rl.Problem):
            list(rl.check_talos_encryption_keys(rl.Tree(self.root), "nope"))


class MainTest(LintCase):
    def run_main(self, checks, env=""):
        out, err = io.StringIO(), io.StringIO()
        with (mock.patch.object(rl, "CHECKS", checks),
              mock.patch.dict(os.environ, {"GITHUB_ACTIONS": env}),
              contextlib.redirect_stdout(out), contextlib.redirect_stderr(err)):
            code = rl.main(["--root", str(self.root)])
        return code, out.getvalue(), err.getvalue()

    def test_every_check_runs(self):
        defined = {value for name, value in vars(rl).items() if name.startswith("check_")}
        self.assertEqual(set(rl.CHECKS), defined)

    def test_exit_codes(self):
        self.write(APP, "a: ecdhCurves\n")
        self.assertEqual(self.run_main((rl.check_external_dns_prefix,))[0], 0)
        code, out, _ = self.run_main((rl.check_ecdh_curves,))
        self.assertEqual(code, 1)
        self.assertTrue(out.startswith(f"{APP}:1: [ecdh_curves]"), out)

    def test_annotation_on_actions(self):
        self.write(APP, "a: ecdhCurves\n")
        _, out, _ = self.run_main((rl.check_ecdh_curves,), env="true")
        self.assertTrue(out.startswith(f"::error file={APP},line=1::"), out)

    def test_odd_files_do_not_stop_the_run(self):
        self.write(APP, "matchType: =\n")
        (self.root / "kubernetes/icon.png").write_bytes(b"\x89PNG\0\xff")
        self.assertEqual(self.run_main(())[0], 0)

    def test_unreadable_tree_is_exit_2(self):
        self.assertEqual(self.run_main(())[0], 2)
        for text in ("a: [\n", "a: 2026-02-31\n"):
            self.write(APP, text)
            self.assertEqual(self.run_main(())[0], 2)


if __name__ == "__main__":
    unittest.main()
