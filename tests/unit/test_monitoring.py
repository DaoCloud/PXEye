import base64
import copy
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace

from pxeye.api.errors import failure
from pxeye.deployment.kubernetes import ClusterError
from pxeye.services import monitoring
from pxeye.services.monitoring import (
    ANNOTATION,
    ENV_CREDENTIALS,
    ENV_ENDPOINTS,
    MANAGED_ENV,
    VOLUME,
    HardwareMonitoring,
    MonitoringConflict,
    normalize_endpoints,
    parse_samples,
    render_endpoints,
    toml_string,
)

PASSWORD = "S3cret-Pass-word"
NS = "nico-system"
DEPLOYMENT = "nico-nico-hardware-health"


def merge(target, patch):
    for key, value in patch.items():
        if value is None:
            target.pop(key, None)
        elif isinstance(value, dict) and isinstance(target.get(key), dict):
            merge(target[key], value)
        else:
            target[key] = copy.deepcopy(value)


class FakeCluster:
    """Just enough of the Kubernetes API: merge-patch with resourceVersion checks."""

    namespace = NS

    def __init__(self, env=None):
        self.objects = {
            ("deployments", DEPLOYMENT): {
                "metadata": {"name": DEPLOYMENT, "resourceVersion": "1", "generation": 1},
                "spec": {
                    "replicas": 1,
                    "template": {
                        "metadata": {"annotations": {"keep": "me"}},
                        "spec": {
                            "containers": [
                                {"name": "sidecar", "image": "side"},
                                {
                                    "name": "hardware-health",
                                    "image": "health:1",
                                    "env": env
                                    if env is not None
                                    else [
                                        {"name": "RUST_LOG", "value": "info"},
                                        {
                                            "name": "CARBIDE_HEALTH__SINKS__PROMETHEUS__ENABLED",
                                            "value": "false",
                                        },
                                    ],
                                    "volumeMounts": [{"name": "tmp", "mountPath": "/tmp"}],
                                },
                            ],
                            "volumes": [{"name": "tmp", "emptyDir": {}}],
                        },
                    },
                },
                "status": {
                    "observedGeneration": 1,
                    "updatedReplicas": 1,
                    "availableReplicas": 1,
                    "readyReplicas": 1,
                },
            }
        }
        self.patches = []
        self.stale = False

    def get(self, resource, name, namespace=None):
        row = self.objects.get((resource, name))
        return copy.deepcopy(row) if row else None

    def _bump(self, row):
        row["metadata"]["resourceVersion"] = str(int(row["metadata"]["resourceVersion"]) + 1)
        if row["metadata"].get("generation"):
            row["metadata"]["generation"] += 1
            row["status"]["observedGeneration"] = row["metadata"]["generation"]

    def create(self, resource, body, namespace=None):
        key = (resource, body["metadata"]["name"])
        if key in self.objects:
            error = ClusterError("exists")
            error.code = 409
            raise error
        body = copy.deepcopy(body)
        body["metadata"]["resourceVersion"] = "1"
        self.objects[key] = body
        return body

    def patch(self, resource, name, body, namespace=None, content_type=None):
        row = self.objects[(resource, name)]
        wanted = body.get("metadata", {}).get("resourceVersion")
        if self.stale or (wanted and wanted != row["metadata"]["resourceVersion"]):
            error = ClusterError("conflict")
            error.code = 409
            raise error
        self.patches.append((resource, copy.deepcopy(body)))
        patch = copy.deepcopy(body)
        patch.get("metadata", {}).pop("resourceVersion", None)
        merge(row, patch)
        self._bump(row)
        return row


def make_app(cluster, root, **config):
    static = Path(root) / "static"
    static.mkdir(exist_ok=True)
    return SimpleNamespace(
        nico_deployment=SimpleNamespace(cluster=cluster),
        adapter=SimpleNamespace(data=Path(root) / "data"),
        config={"monitoring": {"enabled": True, **config}},
        static=static,
    )


def power(**extra):
    row = {
        "id": "ps1",
        "kind": "power_shelf",
        "ip": "192.0.2.10",
        "port": 443,
        "mac": "02:00:00:00:00:01",
        "serial": "PS-EXAMPLE-01",
        "rack_id": "rack-01",
        "credentials_profile": "power-shelf",
    }
    return row | extra


def switch(**extra):
    row = {
        "id": "sw1",
        "kind": "switch_bmc",
        "ip": "192.0.2.20",
        "port": 443,
        "mac": "02:00:00:00:00:02",
        "serial": "SW-EXAMPLE-01",
        "rack_id": "rack-01",
        "credentials_profile": "switch-bmc",
    }
    return row | extra


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cluster = FakeCluster()
        self.build()

    def build(self):
        self.svc = HardwareMonitoring(make_app(self.cluster, self.tmp.name))
        self.svc.sleep = lambda _: None

    def add_profiles(self):
        for name in ("power-shelf", "switch-bmc"):
            self.svc.credentials(
                {
                    "name": name,
                    "username": "admin",
                    "password": PASSWORD,
                    "confirmation": "credentials",
                },
                "tester",
            )

    def save(self, rows):
        return self.svc.save({"endpoints": rows, "expected_revision": self.svc.state["revision"]})

    def apply(self):
        return self.svc.apply(
            {"expected_revision": self.svc.state["revision"], "confirmation": "apply"}, "op@x"
        )

    def container(self):
        deployment = self.cluster.get("deployments", DEPLOYMENT)
        return deployment["spec"]["template"]["spec"]["containers"][1]


class ValidationTests(unittest.TestCase):
    def test_valid_rows_are_normalized(self):
        rows, errors = normalize_endpoints([power(mac="02:00:00:00:00:AA", port="8443")])
        self.assertEqual(errors, [])
        self.assertEqual(rows[0]["mac"], "02:00:00:00:00:aa")
        self.assertEqual(rows[0]["port"], 8443)

    def test_rejections(self):
        cases = {
            "ip": power(ip="not-an-ip"),
            "mac": power(mac="02:00:00:00:00"),
            "port": power(port=70000),
            "kind": power(kind="server"),
            "serial": power(serial=""),
            "credentials_profile": power(credentials_profile='a"b'),
            "rack_id": power(rack_id="x" * 65),
        }
        for field, row in cases.items():
            _, errors = normalize_endpoints([row])
            self.assertIn(field, [e["field"] for e in errors], field)

    def test_injection_attempts_are_rejected(self):
        for value in ('x"}, {ip="198.51.100.1', "a\nb", "a\\b", "a b", "x'y", "é"):
            for field in ("serial", "rack_id", "credentials_profile"):
                _, errors = normalize_endpoints([power(**{field: value})])
                self.assertEqual([e["field"] for e in errors], [field], (field, value))

    def test_duplicates_are_rejected(self):
        _, errors = normalize_endpoints([power(), switch(mac="02:00:00:00:00:01", id="ps1")])
        fields = {e["field"] for e in errors}
        self.assertTrue({"id", "mac"} <= fields)

    def test_toml_string_escapes(self):
        self.assertEqual(toml_string('a"b\\c\nd\x01'), '"a\\"b\\\\c\\nd\\u0001"')
        with self.assertRaises(ValueError):
            toml_string(5)

    def test_render_rejects_unsafe_values_even_if_validation_is_bypassed(self):
        with self.assertRaises(ValueError):
            render_endpoints([power(serial='x"}')])
        with self.assertRaises(ValueError):
            render_endpoints([power(ip="192.0.2.10", port=True)])

    def test_render_matches_documented_form(self):
        text = render_endpoints(normalize_endpoints([power(), switch()])[0])
        self.assertEqual(
            text,
            '[{ip="192.0.2.10", port=443, mac="02:00:00:00:00:01", rack_id="rack-01", '
            'credentials_profile="power-shelf", power_shelf={serial="PS-EXAMPLE-01"}}, '
            '{ip="192.0.2.20", port=443, mac="02:00:00:00:00:02", rack_id="rack-01", '
            'credentials_profile="switch-bmc", '
            'switch={serial="SW-EXAMPLE-01", endpoint_role="bmc"}}]',
        )
        try:
            import tomllib
        except ImportError:  # pragma: no cover
            return
        parsed = tomllib.loads("v = " + text)["v"]
        self.assertEqual(parsed[1]["switch"], {"serial": "SW-EXAMPLE-01", "endpoint_role": "bmc"})
        self.assertEqual(parsed[0]["port"], 443)


class PreviewTests(Base):
    def test_unknown_profile_and_empty_list(self):
        result = self.svc.preview({"endpoints": [power()], "expected_revision": 0})
        self.assertFalse(result["valid"])
        self.assertEqual(result["errors"][0]["field"], "credentials_profile")
        empty = self.svc.preview({"endpoints": []})
        self.assertFalse(empty["valid"])

    def test_profiles_submitted_together_count(self):
        result = self.svc.preview({"endpoints": [power()], "profiles": ["power-shelf"]})
        self.assertTrue(result["valid"], result["errors"])
        self.assertTrue(result["restart_required"])
        self.assertEqual(result["changes"]["added"][0]["id"], "ps1")
        self.assertEqual(sorted(result["managed_env"]), sorted(MANAGED_ENV))

    def test_stale_revision_is_reported_and_nothing_is_written(self):
        result = self.svc.preview({"endpoints": [power()], "expected_revision": 5})
        self.assertFalse(result["valid"])
        self.assertFalse(self.svc.path.exists())
        self.assertEqual(self.cluster.patches, [])

    def test_changes_against_applied(self):
        self.add_profiles()
        self.save([power(), switch()])
        self.apply()
        result = self.svc.preview({"endpoints": [power(serial="PS-EXAMPLE-09")]})
        self.assertEqual([r["id"] for r in result["changes"]["removed"]], ["sw1"])
        self.assertEqual(result["changes"]["modified"][0]["fields"], ["serial"])
        same = self.svc.preview({"endpoints": [power(), switch()]})
        self.assertFalse(same["restart_required"])


class ApplyTests(Base):
    def test_save_conflict_returns_409(self):
        self.save([power()])
        with self.assertRaises(MonitoringConflict) as raised:
            self.svc.save({"endpoints": [power()], "expected_revision": 0})
        with redirect_stdout(io.StringIO()):
            status, _ = failure(raised.exception, method="POST", path="/api/monitoring/save")
        self.assertEqual(status, 409)

    def test_apply_requires_endpoints_confirmation_and_secret(self):
        with self.assertRaises(ValueError):
            self.svc.apply({"expected_revision": 0, "confirmation": "yes"}, "a")
        with self.assertRaisesRegex(ValueError, "端点为空"):
            self.apply()
        self.save([power()])
        with self.assertRaisesRegex(ValueError, "Secret"):
            self.apply()
        self.assertEqual(self.cluster.patches, [])

    def test_missing_profile_blocks_apply(self):
        self.svc.credentials(
            {
                "name": "power-shelf",
                "username": "admin",
                "password": PASSWORD,
                "confirmation": "credentials",
            },
            "a",
        )
        self.save([power(), switch()])
        with self.assertRaisesRegex(ValueError, "switch-bmc"):
            self.apply()

    def test_apply_patches_only_managed_parts(self):
        self.add_profiles()
        self.save([power(), switch()])
        result = self.apply()
        self.assertEqual(result["result"]["status"], "applied")
        self.assertTrue(result["result"]["restarted"])
        deployment_patches = [p for r, p in self.cluster.patches if r == "deployments"]
        self.assertEqual(len(deployment_patches), 1)
        patch = deployment_patches[0]
        self.assertEqual(patch["metadata"]["resourceVersion"], "1")
        template = patch["spec"]["template"]
        self.assertEqual(template["metadata"]["annotations"], {ANNOTATION: "1"})
        containers = template["spec"]["containers"]
        self.assertEqual(containers[0], {"name": "sidecar", "image": "side"})
        env = {e["name"]: e["value"] for e in containers[1]["env"]}
        self.assertEqual(env["RUST_LOG"], "info")
        self.assertEqual(env["CARBIDE_HEALTH__SINKS__PROMETHEUS__ENABLED"], "true")
        self.assertEqual(env["CARBIDE_HEALTH__ENDPOINT_SOURCES__NICO_API__ENABLED"], "false")
        self.assertEqual(env["CARBIDE_HEALTH__COLLECTORS__LOGS__ENABLED"], "false")
        self.assertEqual(env[ENV_CREDENTIALS], "/run/secrets/pxeye-monitoring/credentials.json")
        self.assertIn('power_shelf={serial="PS-EXAMPLE-01"}', env[ENV_ENDPOINTS])
        self.assertEqual(
            len(containers[1]["env"]), len(set(e["name"] for e in containers[1]["env"]))
        )
        self.assertEqual([m["name"] for m in containers[1]["volumeMounts"]], ["tmp", VOLUME])
        self.assertTrue(containers[1]["volumeMounts"][1]["readOnly"])
        self.assertEqual([v["name"] for v in template["spec"]["volumes"]], ["tmp", VOLUME])
        live = self.cluster.get("deployments", DEPLOYMENT)["spec"]["template"]["metadata"]
        self.assertEqual(live["annotations"], {"keep": "me", ANNOTATION: "1"})

    def test_reapply_same_endpoints_does_not_touch_deployment_or_duplicate(self):
        self.add_profiles()
        self.save([power()])
        self.apply()
        before = len(self.cluster.patches)
        self.save([power()])
        result = self.apply()
        self.assertFalse(result["result"]["restarted"])
        self.assertEqual(len(self.cluster.patches), before)
        # An endpoint change patches again but never duplicates volume or mount.
        self.save([power(), switch()])
        self.apply()
        container = self.container()
        self.assertEqual(sum(m["name"] == VOLUME for m in container["volumeMounts"]), 1)
        volumes = self.cluster.get("deployments", DEPLOYMENT)["spec"]["template"]["spec"]["volumes"]
        self.assertEqual(sum(v["name"] == VOLUME for v in volumes), 1)

    def test_credential_change_does_not_restart(self):
        self.add_profiles()
        self.save([power()])
        self.apply()
        before = len(self.cluster.patches)
        result = self.svc.credentials(
            {
                "name": "power-shelf",
                "username": "root",
                "password": "other-Pass-1",
                "confirmation": "credentials",
            },
            "a",
        )
        self.assertEqual(len(self.cluster.patches), before + 1)  # the Secret only
        self.assertEqual(self.cluster.patches[-1][0], "secrets")
        self.assertIn("60", result["result"]["message"])

    def test_deployment_write_conflict_changes_nothing(self):
        self.add_profiles()
        self.save([power()])
        self.cluster.stale = True
        with self.assertRaises(MonitoringConflict):
            self.apply()
        self.assertEqual(self.svc.state["applied"]["status"], "failed")
        self.assertEqual(self.svc.state["history"][-1]["status"], "failed")

    def test_wait_timeout_marks_needs_attention(self):
        self.add_profiles()
        self.save([power()])
        self.cluster.patch_orig = self.cluster.patch

        def patch_not_ready(*args, **kwargs):
            row = self.cluster.patch_orig(*args, **kwargs)
            if args[0] == "deployments":
                row["status"]["availableReplicas"] = 0
            return row

        self.cluster.patch = patch_not_ready
        ticks = iter(range(0, 1000, 40))
        self.svc.clock = lambda: next(ticks)
        with self.assertRaisesRegex(ValueError, "未在"):
            self.apply()
        self.assertEqual(self.svc.state["applied"]["status"], "needs_attention")

    def test_baseline_restore_on_disable(self):
        self.add_profiles()
        original = self.cluster.get("deployments", DEPLOYMENT)["spec"]["template"]
        self.save([power()])
        self.apply()
        self.assertIsNotNone(self.svc.state["baseline"])
        result = self.svc.disable(
            {"expected_revision": self.svc.state["revision"], "confirmation": "disable"}, "a"
        )
        self.assertEqual(result["result"]["status"], "disabled")
        restored = self.cluster.get("deployments", DEPLOYMENT)["spec"]["template"]
        self.assertEqual(restored["spec"], original["spec"])
        self.assertEqual(restored["metadata"]["annotations"], {"keep": "me"})
        self.assertIsNone(self.svc.state["applied"])
        self.assertIsNone(self.svc.state["baseline"])
        with self.assertRaisesRegex(ValueError, "无需停用"):
            self.svc.disable(
                {"expected_revision": self.svc.state["revision"], "confirmation": "disable"}, "a"
            )

    def test_rollback_reapplies_history(self):
        self.add_profiles()
        self.save([power()])
        self.apply()
        first = self.svc.state["revision"]
        self.save([power(), switch()])
        self.apply()
        self.svc.rollback(
            {
                "revision": first,
                "expected_revision": self.svc.state["revision"],
                "confirmation": "rollback",
            },
            "a",
        )
        self.assertEqual([e["id"] for e in self.svc.state["endpoints"]], ["ps1"])
        self.assertEqual(self.svc.state["applied"]["status"], "applied")
        with self.assertRaises(ValueError):
            self.svc.rollback(
                {
                    "revision": 99,
                    "expected_revision": self.svc.state["revision"],
                    "confirmation": "rollback",
                },
                "a",
            )

    def test_history_is_bounded(self):
        self.add_profiles()
        for index in range(12):
            self.save([power(serial="PS-%d" % index)])
            self.apply()
        self.assertEqual(len(self.svc.state["history"]), 10)

    def test_drift_detection(self):
        self.add_profiles()
        self.assertFalse(self.svc.view()["drift"]["detected"])
        self.save([power()])
        self.apply()
        self.assertFalse(self.svc.view()["drift"]["detected"])
        row = self.cluster.objects[("deployments", DEPLOYMENT)]
        for item in row["spec"]["template"]["spec"]["containers"][1]["env"]:
            if item["name"] == "CARBIDE_HEALTH__COLLECTORS__LOGS__ENABLED":
                item["value"] = "true"
        self.assertTrue(self.svc.view()["drift"]["detected"])

    def test_state_survives_restart_with_private_mode(self):
        self.add_profiles()
        self.save([power()])
        self.assertEqual(self.svc.path.stat().st_mode & 0o777, 0o600)
        self.build()
        self.assertEqual(self.svc.state["revision"], 1)


class CredentialTests(Base):
    def test_password_never_leaves_the_secret(self):
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            self.add_profiles()
            self.save([power(), switch()])
            responses = [self.apply(), self.svc.view(), self.svc.status() if False else {}]
            self.svc.disable(
                {"expected_revision": self.svc.state["revision"], "confirmation": "disable"}, "a"
            )
            try:
                self.svc.credentials(
                    {
                        "name": "bad name",
                        "username": "x",
                        "password": PASSWORD,
                        "confirmation": "credentials",
                    },
                    "a",
                )
            except ValueError as error:
                with redirect_stdout(io.StringIO()):
                    responses.append(failure(error, method="POST", path="/x")[1])
        self.assertNotIn(PASSWORD, buffer.getvalue())
        self.assertNotIn(PASSWORD, json.dumps(responses))
        self.assertNotIn(PASSWORD, self.svc.path.read_text())
        self.assertNotIn(PASSWORD, json.dumps(self.svc.state))
        profiles = self.svc.view()["profiles"]
        self.assertEqual(
            profiles[0], {"name": "power-shelf", "username": "admin", "credential_present": True}
        )
        stored = json.loads(
            base64.b64decode(
                self.cluster.objects[("secrets", "pxeye-health-bmc-credentials")]["data"][
                    "credentials.json"
                ]
            )
        )
        self.assertEqual(stored["profiles"]["power-shelf"]["password"], PASSWORD)

    def test_validation_and_confirmation(self):
        good = {"name": "p1", "username": "admin", "password": PASSWORD}
        with self.assertRaises(ValueError):
            self.svc.credentials(good, "a")
        for bad in (
            {"name": "p1", "username": "ad min"},
            {"name": "p1", "username": "a" * 65},
            {"name": "p1", "username": "admin", "password": "bad\npass"},
            {"name": "p1", "username": "admin"},
            {"name": "p/1", "username": "admin", "password": "x"},
        ):
            with self.assertRaises(ValueError, msg=bad):
                self.svc.credentials(bad | {"confirmation": "credentials"}, "a")

    def test_update_without_password_keeps_existing(self):
        self.add_profiles()
        self.svc.credentials(
            {"name": "power-shelf", "username": "root", "confirmation": "credentials"}, "a"
        )
        secret = self.cluster.objects[("secrets", "pxeye-health-bmc-credentials")]
        stored = json.loads(base64.b64decode(secret["data"]["credentials.json"]))["profiles"]
        self.assertEqual(stored["power-shelf"], {"username": "root", "password": PASSWORD})

    def test_cannot_delete_referenced_profile(self):
        self.add_profiles()
        self.save([power()])
        with self.assertRaisesRegex(ValueError, "引用"):
            self.svc.credentials(
                {"name": "power-shelf", "delete": True, "confirmation": "credentials"}, "a"
            )
        self.svc.credentials(
            {"name": "switch-bmc", "delete": True, "confirmation": "credentials"}, "a"
        )
        self.assertEqual([p["name"] for p in self.svc.view()["profiles"]], ["power-shelf"])


class StatusTests(Base):
    METRICS = "\n".join(
        [
            "# TYPE carbide_hardware_health_active_endpoints gauge",
            "carbide_hardware_health_active_endpoints 2",
            'carbide_hardware_health_collector_iteration_seconds_count{collector_type="sensor",'
            'endpoint_key="02:00:00:00:00:01",rack_id="rack-01"} 4',
            'carbide_hardware_health_collector_iteration_seconds_count{collector_type="sensor",'
            'endpoint_key="02:00:00:00:00:02",rack_id="rack-01"} 3',
            'carbide_hardware_health_collector_fetch_failures_total{collector_type="sensor",'
            'endpoint_key="02:00:00:00:00:02",rack_id="rack-01"} 6',
        ]
    )
    TELEMETRY = (
        'carbide_hardware_health_hw_temperature{endpoint_key="02:00:00:00:00:01",'
        'endpoint_mac="02:00:00:00:00:01",endpoint_ip="192.0.2.10",collector_type="sensor"} 31.5\n'
        'carbide_hardware_health_hw_fan{endpoint_key="02:00:00:00:00:01",'
        'endpoint_mac="02:00:00:00:00:01",endpoint_ip="192.0.2.10",collector_type="sensor"} 9\n'
    )

    def prepare(self, pages):
        self.add_profiles()
        self.save([power(), switch(), power(id="ps2", ip="192.0.2.30", mac="02:00:00:00:00:03")])
        self.apply()
        self.save(self.svc.state["endpoints"])  # new draft revision, same content
        self.svc.state["endpoints"].append(
            switch(id="sw9", ip="192.0.2.99", mac="02:00:00:00:00:09")
        )
        urls = []

        def fetch(url, limit=0):
            urls.append(url)
            page = pages[url.rsplit("/", 1)[1]]
            if isinstance(page, Exception):
                raise page
            return page

        self.svc._http_get = fetch
        return urls

    def test_states(self):
        urls = self.prepare({"metrics": self.METRICS, "telemetry": self.TELEMETRY})
        result = self.svc.status()
        self.assertEqual(
            urls,
            [
                "http://%s.%s.svc:9009/metrics" % (DEPLOYMENT, NS),
                "http://%s.%s.svc:9009/telemetry" % (DEPLOYMENT, NS),
            ],
        )
        self.assertTrue(result["health"]["reachable"])
        self.assertEqual(result["health"]["ready_replicas"], 1)
        states = {row["id"]: row for row in result["endpoints"]}
        self.assertEqual(states["ps1"]["state"], "ok")
        self.assertEqual(states["ps1"]["metric_samples"], 2)
        self.assertEqual(states["sw1"]["state"], "failing")
        self.assertIn("6 次", states["sw1"]["detail"])
        self.assertIn("不区分认证失败", states["sw1"]["detail"])
        self.assertEqual(states["ps2"]["state"], "pending")
        self.assertEqual(states["sw9"]["state"], "pending")
        self.assertIn("尚未下发", states["sw9"]["detail"])

    def test_stale_samples_after_failed_pass_are_failing(self):
        # Telemetry keeps the last readings; the sensor collector reports 0 entities.
        metrics = self.METRICS + (
            '\ncarbide_hardware_health_monitored_entities{collector_type="sensor_collector",'
            'endpoint_key="02:00:00:00:00:01",rack_id="rack-01"} 0\n'
        )
        self.prepare({"metrics": metrics, "telemetry": self.TELEMETRY})
        states = {row["id"]: row for row in self.svc.status()["endpoints"]}
        self.assertEqual(states["ps1"]["state"], "failing")
        self.assertIn("残留", states["ps1"]["detail"])

    def test_unreachable_service_is_unknown(self):
        self.prepare({"metrics": OSError("down"), "telemetry": OSError("down")})
        result = self.svc.status()
        self.assertFalse(result["health"]["reachable"])
        self.assertTrue(all(r["state"] == "unknown" for r in result["endpoints"]))

    def test_parse_samples_handles_escapes_and_garbage(self):
        rows = list(
            parse_samples(
                '# HELP x\nm{a="q\\"uote",b="1"} 2.5 1700000000\nnot a sample\nn 3\nbad{a="1"} x\n'
            )
        )
        self.assertEqual(rows, [("m", {"a": 'q"uote', "b": "1"}, 2.5), ("n", {}, 3.0)])


class ConfigTests(Base):
    def test_namespace_follows_site_boot_network_and_dashboards(self):
        app = make_app(self.cluster, self.tmp.name)
        app.config["site_boot_network"] = {"namespace": "other"}
        svc = HardwareMonitoring(app)
        self.assertEqual(svc.target()["namespace"], "other")
        self.assertEqual(svc.view()["dashboards"], [])
        directory = app.static / "dashboards"
        directory.mkdir()
        (directory / "overview.zh.json").write_text('{"title": "硬件概览"}')
        rows = svc.view()["dashboards"]
        self.assertEqual(
            rows,
            [
                {
                    "name": "overview.zh",
                    "title": "硬件概览",
                    "language": "zh",
                    "url": "/dashboards/overview.zh.json",
                }
            ],
        )

    def test_disabled_refuses_commands(self):
        app = make_app(self.cluster, self.tmp.name, enabled=False)
        svc = HardwareMonitoring(app)
        self.assertFalse(svc.view()["enabled"])
        with self.assertRaises(ValueError):
            svc.command("preview", {"endpoints": []}, "a")
        with self.assertRaises(ValueError):
            svc.command("nope", {}, "a")

    def test_module_exports_managed_env_names(self):
        self.assertEqual(len(MANAGED_ENV), len(set(MANAGED_ENV)))
        self.assertTrue(all(name.startswith("CARBIDE_HEALTH__") for name in MANAGED_ENV))
        self.assertIs(monitoring.MonitoringConflict, MonitoringConflict)


if __name__ == "__main__":
    unittest.main()
