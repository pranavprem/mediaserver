"""Checks on the Grafana files embedded in docker-compose.yaml.

Run: python3 tests/grafana/unit_test.py   (standard library only)

The datasource, the dashboard provider, the dashboard, the alert rules and
where alerts are sent live inline in the grafana service's command because the
compose file is all Portainer deploys. These tests pull them out of there, so
they check exactly what ships.
tests/grafana/run.sh starts a real Grafana from the same file.
"""
import json
import pathlib
import posixpath
import re
import unittest

COMPOSE_FILE = pathlib.Path(__file__).resolve().parents[2] / "docker-compose.yaml"
SERVICE_MARKER = "    container_name: grafana"
SCRIPT_INDENT = " " * 8
DATASOURCE_FILE = "/etc/grafana/provisioning/datasources/prometheus.yml"
PROVIDER_FILE = "/etc/grafana/provisioning/dashboards/default.yml"
DASHBOARD_FILE = "/etc/grafana/provisioning/dashboard-files/mediaserver.json"
RULES_FILE = "/etc/grafana/provisioning/alerting/rules.yml"
DELIVERY_FILE = "/etc/grafana/provisioning/alerting/delivery.yml"
ADDRESS_VARIABLE = "GRAFANA_ALERT_WEBHOOK_URL"
KIND_VARIABLE = "GRAFANA_ALERT_KIND"
HEREDOC = re.compile(r"^cat > (\S+) <<'GRAFANA_FILE'\n(.*?\n)GRAFANA_FILE\n", re.DOTALL | re.MULTILINE)


def compose_lines():
    return COMPOSE_FILE.read_text(encoding="utf-8").splitlines()


def embedded_script():
    """The grafana service's command, exactly as written in the compose file."""
    lines = compose_lines()
    start = lines.index("      - |", lines.index(SERVICE_MARKER)) + 1
    body = []
    for line in lines[start:]:
        if line.strip() and not line.startswith(SCRIPT_INDENT):
            break
        body.append(line[len(SCRIPT_INDENT):])
    return "\n".join(body).rstrip("\n") + "\n"


def written_files():
    """(path, content) in the order written, as the container gets them
    (Compose turns `$$` into `$`). The delivery file appears twice: once for
    an address being set, once for none."""
    return [(path, body.replace("$$", "$")) for path, body in HEREDOC.findall(embedded_script())]


def embedded_files():
    """Path -> content, for the files that are written exactly once."""
    return {path: body for path, body in written_files() if path != DELIVERY_FILE}


def delivery_files():
    """The delivery file with an address set, and with none."""
    switched_on, switched_off = [body for path, body in written_files() if path == DELIVERY_FILE]
    return switched_on, switched_off


def datasource_uid():
    return re.search(r"^\s*uid: (\S+)$", embedded_files()[DATASOURCE_FILE], re.MULTILINE).group(1)


def alert_rules():
    """One text block per alert rule."""
    return re.split(r"^      - uid: ", embedded_files()[RULES_FILE], flags=re.MULTILINE)[1:]


def panels():
    return json.loads(embedded_files()[DASHBOARD_FILE])["panels"]


class EmbeddedFilesTest(unittest.TestCase):
    def test_writes_exactly_these_files_then_starts_grafana(self):
        self.assertEqual(
            [path for path, _ in written_files()],
            [DATASOURCE_FILE, PROVIDER_FILE, DASHBOARD_FILE, RULES_FILE, DELIVERY_FILE, DELIVERY_FILE],
        )
        self.assertTrue(embedded_script().endswith("GRAFANA_FILE\nfi\nexec /run.sh\n"))

    def test_every_dollar_is_doubled(self):
        # A single `$` is a Compose variable: the deploy would fail or the
        # file would silently lose text.
        self.assertNotIn("$", embedded_script().replace("$$", ""))

    def test_provider_reads_the_folder_the_dashboard_is_written_to(self):
        path = re.search(r"^\s*path: (\S+)$", embedded_files()[PROVIDER_FILE], re.MULTILINE).group(1)
        self.assertEqual(path, posixpath.dirname(DASHBOARD_FILE))

    def test_no_mount_is_relative_to_the_repo(self):
        # Under Portainer a relative source is an empty folder on the host.
        relative = [line for line in compose_lines() if re.match(r"\s*- \.{1,2}/", line)]
        self.assertEqual(relative, [])


class DashboardTest(unittest.TestCase):
    def test_panel_ids_are_unique(self):
        ids = [panel["id"] for panel in panels()]
        self.assertEqual(len(ids), len(set(ids)))

    def test_every_panel_uses_the_provisioned_datasource(self):
        for panel in panels():
            if panel["type"] != "row":
                self.assertEqual(panel["datasource"]["uid"], datasource_uid(), panel["title"])

    def test_every_metric_has_a_safe_window(self):
        for panel in panels():
            if panel["type"] == "row":
                continue
            defaults = panel["fieldConfig"]["defaults"]
            colors = [step["color"] for step in defaults["thresholds"]["steps"]]
            self.assertEqual(colors, ["green", "yellow", "red"], panel["title"])
            if panel["type"] == "timeseries":
                # Without this Grafana keeps the thresholds but draws nothing.
                self.assertEqual(defaults["custom"]["thresholdsStyle"]["mode"], "line+area", panel["title"])


class AlertRulesTest(unittest.TestCase):
    def test_rule_ids_are_unique(self):
        uids = [rule.split("\n", 1)[0] for rule in alert_rules()]
        self.assertGreater(len(uids), 0)
        self.assertEqual(len(uids), len(set(uids)))

    def test_every_rule_reads_the_provisioned_datasource_and_compares_it(self):
        for rule in alert_rules():
            sources = re.findall(r"^\s*datasourceUid: (\S+)$", rule, re.MULTILINE)
            self.assertEqual(sources, [datasource_uid(), "__expr__"], rule.split("\n", 1)[0])
            self.assertRegex(rule, r"(?m)^\s*condition: C$")
            self.assertRegex(rule, r"(?m)^\s*type: threshold$")
            self.assertRegex(rule, r"(?m)^\s*expression: A$")

    def test_every_rule_says_what_happened_and_what_to_do(self):
        for rule in alert_rules():
            for field in ("for", "summary", "description"):
                self.assertRegex(rule, rf"(?m)^\s*{field}: \S", rule.split("\n", 1)[0])

    def test_a_broken_query_is_reported_and_missing_data_is_not(self):
        # Most rules have no data while nothing is wrong (no failed disk, no
        # unhealthy container). A query that cannot run must not stay silent.
        for rule in alert_rules():
            self.assertRegex(rule, r"(?m)^\s*noDataState: OK$")
            self.assertRegex(rule, r"(?m)^\s*execErrState: Error$")

    def test_rules_hold_no_dollar(self):
        # Grafana replaces `$name` in these files with environment variables,
        # so a `$` in a rule would silently lose text.
        self.assertNotIn("$", embedded_files()[RULES_FILE])


class AlertDeliveryTest(unittest.TestCase):
    def test_the_address_and_kind_come_from_grafanas_environment(self):
        # The only two `$` Grafana is meant to replace; the address itself is
        # never written to the file.
        switched_on, switched_off = delivery_files()
        self.assertEqual(sorted(re.findall(r"\$(\w*)", switched_on)), sorted([ADDRESS_VARIABLE, KIND_VARIABLE]))
        self.assertNotIn("$", switched_off)
        self.assertIn(f"export {KIND_VARIABLE}\n", embedded_script())

    def test_the_service_passes_the_address_as_optional(self):
        self.assertIn(f"      - {ADDRESS_VARIABLE}=${{{ADDRESS_VARIABLE}:-}}", compose_lines())

    def test_alerts_are_routed_to_the_contact_point_the_file_creates(self):
        switched_on, _ = delivery_files()
        name = re.search(r"^    name: (\S+)$", switched_on, re.MULTILINE).group(1)
        receiver = re.search(r"^    receiver: (\S+)$", switched_on, re.MULTILINE).group(1)
        self.assertEqual(receiver, name)

    def test_emptying_the_address_removes_what_setting_it_created(self):
        switched_on, switched_off = delivery_files()
        created = re.search(r"^      - uid: (\S+)$", switched_on, re.MULTILINE).group(1)
        deleted = re.search(r"^    uid: (\S+)$", switched_off, re.MULTILINE).group(1)
        self.assertEqual(deleted, created)
        self.assertIn("resetPolicies:", switched_off)

    def test_the_address_is_never_echoed(self):
        # It is a secret. The refusal names the variable, not its value.
        echoes = [line for line in embedded_script().splitlines() if line.lstrip().startswith("echo ")]
        self.assertEqual(len(echoes), 1)
        self.assertIn(ADDRESS_VARIABLE, echoes[0])
        self.assertNotIn("$", echoes[0])

    def test_a_refused_address_stops_even_if_the_message_cannot_be_written(self):
        # `echo ... && exit 1` would start Grafana when stderr is closed.
        lines = [line.strip() for line in embedded_script().splitlines()]
        self.assertEqual(lines[next(i for i, line in enumerate(lines) if line.startswith("echo ")) + 1], "exit 1")


if __name__ == "__main__":
    unittest.main()
