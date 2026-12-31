"""Guard how the Cloudflare solver (byparr) is wired in. Run with Python 3 and PyYAML.

Run: python3 tests/byparr/unit_test.py

It runs a browser on pages from the internet and its API has no login, so
these checks keep it where it was put: inside gluetun's network namespace,
bound to loopback, published nowhere, with nothing mounted.
"""

from pathlib import Path
import re
import unittest

import yaml


ROOT = Path(__file__).resolve().parents[2]
SERVICES = yaml.safe_load((ROOT / "docker-compose.yaml").read_text())["services"]
BYPARR = SERVICES["byparr"]
ENV = dict(entry.split("=", 1) for entry in BYPARR["environment"])
SOLVER_PORT = "8191"
SHARES_GLUETUN = "service:gluetun"


def example_env():
    """Variable -> default from example.env, used to resolve gluetun's port list."""
    pairs = re.findall(r"^([A-Z0-9_]+)=(.*)$", (ROOT / "example.env").read_text(), re.MULTILINE)
    return dict(pairs)


def resolve(text, variables):
    """Fill in ${NAME} and ${NAME:-default} the way Compose would with example.env."""
    def value(match):
        name, default = match.group(1), match.group(2)
        return variables.get(name) or default or ""
    return re.sub(r"\$\{([A-Z0-9_]+)(?::-([^}]*))?\}", value, text)


class SolverPlacement(unittest.TestCase):
    def test_shares_gluetun_like_the_other_dependents(self):
        self.assertEqual(BYPARR["network_mode"], SHARES_GLUETUN)
        self.assertEqual(BYPARR["depends_on"], {"gluetun": {"condition": "service_healthy"}})
        self.assertIn("gluetun-healer.enable=true", BYPARR["labels"])
        self.assertEqual(BYPARR["restart"], "unless-stopped")
        self.assertEqual(ENV["TZ"], "${TZ}")

    def test_api_is_loopback_only_and_published_nowhere(self):
        self.assertEqual(ENV["HOST"], "127.0.0.1")
        self.assertNotIn("PORT", ENV)
        self.assertNotIn("ports", BYPARR)
        self.assertNotIn("networks", BYPARR)
        variables = example_env()
        for name, service in SERVICES.items():
            for port in service.get("ports", []):
                with self.subTest(service=name, port=port):
                    self.assertNotIn(SOLVER_PORT, re.split(r"[:/]", resolve(str(port), variables)))

    def test_least_privilege(self):
        self.assertEqual(BYPARR["cap_drop"], ["ALL"])
        self.assertIn("no-new-privileges:true", BYPARR["security_opt"])
        for forbidden in ("volumes", "privileged", "cap_add", "devices", "user", "pid"):
            with self.subTest(key=forbidden):
                self.assertNotIn(forbidden, BYPARR)
        # /tmp in RAM is the only mount, and never over the image's browser cache.
        self.assertEqual([entry.split(":", 1)[0] for entry in BYPARR["tmpfs"]], ["/tmp"])

    def test_memory_ceiling_without_swap(self):
        self.assertEqual(BYPARR["mem_limit"], BYPARR["memswap_limit"])

    def test_healthcheck_sees_a_dead_namespace_and_starts_no_browser(self):
        command = BYPARR["healthcheck"]["test"][1]
        self.assertIn("grep -q 'eth0:' /proc/net/dev &&", command)
        self.assertIn(f"http://localhost:{SOLVER_PORT}/docs", command)
        # The released image's /health loads a page in a browser on every call.
        self.assertNotIn("/health", command)


class GluetunDependents(unittest.TestCase):
    def test_makefile_list_matches_the_compose_file(self):
        # `make update-gluetun` only stops and recreates the names in this list;
        # a dependent missing from it is left on the old gluetun container.
        makefile = (ROOT / "Makefile").read_text()
        listed = re.search(r"^GLUETUN_DEPS = (.+)$", makefile, re.MULTILINE).group(1).split()
        sharing = [name for name, service in SERVICES.items() if service.get("network_mode") == SHARES_GLUETUN]
        self.assertEqual(sorted(listed), sorted(sharing))

    def test_every_dependent_is_healed_and_checks_eth0(self):
        for name, service in SERVICES.items():
            if service.get("network_mode") != SHARES_GLUETUN:
                continue
            with self.subTest(service=name):
                self.assertIn("gluetun-healer.enable=true", service["labels"])
                self.assertIn("grep -q 'eth0:' /proc/net/dev", service["healthcheck"]["test"][1])


if __name__ == "__main__":
    unittest.main()
