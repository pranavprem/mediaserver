"""Guard the Watchtower deployment settings. Run with Python 3 and PyYAML."""

from pathlib import Path
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[2]
COMPOSE = yaml.safe_load((ROOT / "docker-compose.yaml").read_text())
SERVICES = COMPOSE["services"]
WATCHTOWER = SERVICES["watchtower"]
ENV = dict(entry.split("=", 1) for entry in WATCHTOWER["environment"])


class WatchtowerSafety(unittest.TestCase):
    def test_reviewed_fork_and_unchanged_access(self):
        self.assertRegex(WATCHTOWER["image"], r"^nickfedor/watchtower:\d+\.\d+\.\d+$")
        self.assertEqual(WATCHTOWER["container_name"], "watchtower")
        self.assertEqual(WATCHTOWER["volumes"], ["/var/run/docker.sock:/var/run/docker.sock:ro"])
        self.assertEqual(WATCHTOWER["networks"], ["management"])
        self.assertIn("no-new-privileges:true", WATCHTOWER["security_opt"])
        self.assertNotIn("ports", WATCHTOWER)
        self.assertNotIn("DOCKER_API_VERSION", ENV)
        self.assertNotIn("command", WATCHTOWER)

    def test_existing_update_schedule_and_exclusions(self):
        self.assertEqual(ENV["WATCHTOWER_SCHEDULE"], "${WATCHTOWER_SCHEDULE:-0 0 4 * * *}")
        self.assertEqual(ENV["WATCHTOWER_DISABLE_CONTAINERS"], "${WATCHTOWER_DISABLE_CONTAINERS:-}")
        self.assertEqual(ENV["TZ"], "${TZ}")
        self.assertEqual(ENV["WATCHTOWER_CLEANUP"], "true")
        self.assertEqual(ENV["WATCHTOWER_TIMEOUT"], "60s")
        self.assertIn("com.centurylinklabs.watchtower.enable=false", SERVICES["gluetun"]["labels"])
        self.assertEqual(SERVICES["qbittorrent"]["network_mode"], "service:gluetun")
        self.assertEqual(SERVICES["sabnzbd"]["network_mode"], "service:gluetun")
        for name in ("qbittorrent", "sabnzbd"):
            self.assertIn("com.centurylinklabs.watchtower.depends-on=gluetun", SERVICES[name]["labels"])

    def test_no_extra_update_triggers_or_restart_expansion(self):
        for flag in (
            "WATCHTOWER_ROLLING_RESTART",
            "WATCHTOWER_UPDATE_ON_START",
            "WATCHTOWER_UPDATE_ON_CONTAINER_START",
            "WATCHTOWER_CONTAINER_SCHEDULES",
            "WATCHTOWER_USE_COMPOSE_DEPENDS_ON",
            "WATCHTOWER_INCLUDE_STOPPED",
        ):
            with self.subTest(flag=flag):
                self.assertEqual(ENV[flag], "false")
        for flag in ("WATCHTOWER_MONITOR_ONLY", "WATCHTOWER_NO_RESTART", "WATCHTOWER_GIT_ENABLE",
                     "WATCHTOWER_HTTP_API_UPDATE", "WATCHTOWER_LABEL_ENABLE", "WATCHTOWER_REVIVE_STOPPED"):
            self.assertEqual(ENV.get(flag, "false"), "false")

    def test_notifications_pass_through(self):
        self.assertEqual(ENV["WATCHTOWER_NOTIFICATIONS"], "${WATCHTOWER_NOTIFICATIONS:-}")
        self.assertEqual(ENV["WATCHTOWER_NOTIFICATION_URL"], "${WATCHTOWER_NOTIFICATION_URL:-}")


if __name__ == "__main__":
    unittest.main()
