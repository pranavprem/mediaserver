"""Checks on the Grafana files embedded in docker-compose.yaml.

Run: python3 tests/grafana/unit_test.py   (standard library only)

The datasource, the dashboard provider and the dashboard live inline in the
grafana service's command because the compose file is all Portainer deploys.
These tests pull them out of there, so they check exactly what ships.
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


def embedded_files():
    """Path -> content as the container gets it (Compose turns `$$` into `$`)."""
    return {path: body.replace("$$", "$") for path, body in HEREDOC.findall(embedded_script())}


def panels():
    return json.loads(embedded_files()[DASHBOARD_FILE])["panels"]


class EmbeddedFilesTest(unittest.TestCase):
    def test_writes_exactly_the_three_files_then_starts_grafana(self):
        self.assertEqual(sorted(embedded_files()), sorted([DATASOURCE_FILE, PROVIDER_FILE, DASHBOARD_FILE]))
        self.assertTrue(embedded_script().endswith("GRAFANA_FILE\nexec /run.sh\n"))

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
        uid = re.search(r"^\s*uid: (\S+)$", embedded_files()[DATASOURCE_FILE], re.MULTILINE).group(1)
        for panel in panels():
            if panel["type"] != "row":
                self.assertEqual(panel["datasource"]["uid"], uid, panel["title"])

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


if __name__ == "__main__":
    unittest.main()
