"""Run the Portainer startup script with stub CLIs. Requires Python 3 and Bash."""

import os
from pathlib import Path
import subprocess
import tempfile
from textwrap import dedent
import unittest


ROOT = Path(__file__).resolve().parents[2]
SERVICE = (ROOT / "docker-compose.yaml").read_text().split("\n  recyclarr:\n", 1)[1]
SCRIPT = dedent(SERVICE.split("      - |\n", 1)[1].split("\n    networks:", 1)[0])
SCRIPT = SCRIPT.replace("$$", "$").replace("${RADARR_PORT:-7878}", "7878")


class MovieSync(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for name, body in {
            "recyclarr": 'echo "$@" >> calls',
            "supercronic": 'echo "$@" > scheduler',
            "sleep": "exit 0",
        }.items():
            path = self.root / name
            path.write_text("#!/bin/sh\n" + body + "\n")
            path.chmod(0o700)
        self.env = dict(os.environ, PATH=f"{tmp.name}:/usr/bin:/bin", CRON_SCHEDULE="@daily")

    def run_script(self, script):
        return subprocess.run(
            ["bash", "-ec", script], cwd=self.root, env=self.env, check=True,
            capture_output=True, text=True, timeout=5,
        )

    def start(self, key):
        (self.root / "config.xml").write_text(f"<Config>\n  <ApiKey>{key}</ApiKey>\n</Config>\n")
        return self.run_script(SCRIPT.replace("/tmp/", "./").replace("/run/radarr.xml", "./config.xml"))

    def test_same_profile_in_both_deployment_paths(self):
        embedded = SCRIPT.split("<<'PROFILE'\n", 1)[1].split("\nPROFILE", 1)[0]
        local = (ROOT / "recyclarr.yml").read_text()
        self.assertEqual(embedded.replace("!file /tmp/radarr.key", "__RADARR_API_KEY__"),
                         local[local.index("\nradarr:\n") + 1:].rstrip())
        self.assertIn("allowed: true\n          until_quality: Bluray-2160p", embedded)
        self.assertLess(embedded.index("name: WEB 2160p"), embedded.index("name: Bluray-1080p"))

    def test_deploy_only_syncs_movies_then_daily_syncs_both(self):
        key = "a" * 32
        result = self.start(key)
        calls = self.root / "calls"
        movie = "sync radarr --config ./radarr.yml"
        self.assertEqual(calls.read_text().splitlines(), [movie])
        keyfile = self.root / "radarr.key"
        self.assertEqual(keyfile.read_text().strip(), key)
        self.assertEqual(keyfile.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(key, result.stdout + result.stderr + (self.root / "radarr.yml").read_text())
        schedule, job = (self.root / "crontab").read_text().strip().split(" ", 1)
        self.assertEqual(schedule, "@daily")
        self.run_script(job)
        self.assertEqual(calls.read_text().splitlines(), [movie, movie, "sync sonarr"])

    def test_missing_key_still_starts_scheduler(self):
        result = self.start("")
        self.assertFalse((self.root / "calls").exists())
        self.assertIn("Missing Radarr API key", result.stderr)
        self.assertTrue((self.root / "scheduler").is_file())


if __name__ == "__main__":
    unittest.main()
