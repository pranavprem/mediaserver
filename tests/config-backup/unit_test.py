"""Unit tests for the config-backup script embedded in docker-compose.yaml.

Run: python3 tests/config-backup/unit_test.py   (standard library only)

The script lives inline in the compose file because that file is all Portainer
deploys. These tests pull it out of there, so they always exercise exactly
what ships: the decision rules against a fake clock, and the copy itself
against temporary directories.

As an ordinary user, cases that need root (other owners, set-id bits on other
users' files, Linux hardlink protection) or Linux (file names that are not
valid UTF-8) are skipped, each with its reason. Run every case as root in a
throwaway container with the service's own flags:

  docker run --rm --network none --read-only --tmpfs /tmp \
    --tmpfs /scratch:size=256m --cap-drop ALL --cap-add DAC_OVERRIDE \
    --cap-add CHOWN --cap-add FOWNER --cap-add FSETID \
    --security-opt no-new-privileges -e TMPDIR=/scratch \
    -v "$PWD":/repo:ro -w /repo python:3.13-alpine \
    python3 -B tests/config-backup/unit_test.py
"""

import calendar
import os
import pathlib
import re
import tempfile
import time
import types
import unittest

COMPOSE_FILE = pathlib.Path(__file__).resolve().parents[2] / "docker-compose.yaml"
SERVICE_MARKER = "    container_name: config-backup"
SCRIPT_INDENT = " " * 8
LOS_ANGELES = "America/Los_Angeles"

# Local time is UTC unless a test says otherwise, so dates below read as written.
os.environ["TZ"] = "UTC"
time.tzset()


def service_lines():
    lines = COMPOSE_FILE.read_text().splitlines()
    # The healer's entrypoint and environment come earlier in the file, so
    # every lookup starts from this service.
    return lines, lines.index(SERVICE_MARKER)


def embedded_script():
    lines, service = service_lines()
    entrypoint = lines.index('    entrypoint: ["python3", "-u", "-c"]', service)
    start = lines.index("      - |", entrypoint) + 1
    script = []
    for line in lines[start:]:
        if line.strip() and not line.startswith(SCRIPT_INDENT):
            break
        script.append(line[len(SCRIPT_INDENT) :])
    return "\n".join(script)


def compose_environment():
    """The service's environment as Compose passes it when no stack variable is set."""
    lines, service = service_lines()
    environment = {}
    for line in lines[lines.index("    environment:", service) + 1 :]:
        entry = line.strip()
        if entry.startswith("#"):
            continue
        if not entry.startswith("- "):
            break
        key, _, value = entry[2:].partition("=")
        # ${VAR:-default} becomes its default and ${VAR} becomes empty.
        environment[key] = re.sub(r"\$\{\w+(?::-([^}]*))?\}", lambda match: match.group(1) or "", value)
    return environment


def enabled_environment(**changes):
    return {**compose_environment(), "BACKUP_ROOT_SETTING": "/path/to/config-snapshots", **changes}


def load_script():
    """Load the shipped script as a module, with its log captured."""
    module = types.ModuleType("config_backup")
    # exec is the point: it runs the script exactly as it stands in the compose file.
    exec(compile(embedded_script(), "config-backup", "exec"), module.__dict__)  # noqa: S102
    module.messages = []
    module.log = module.messages.append
    return module


def local(text):
    """Seconds since the epoch for a local wall-clock time written as YYYY-MM-DD HH:MM:SS."""
    return time.mktime(time.strptime(text, "%Y-%m-%d %H:%M:%S"))


def utc(text):
    return calendar.timegm(time.strptime(text, "%Y-%m-%d %H:%M:%S"))


class Patched:
    """Stands in for a module such as os or time, with some of its names replaced.

    The script looks its modules up as globals at call time, so assigning one of
    these to script.os injects a fault or a hook without touching the real module.
    """

    def __init__(self, real, **replacements):
        self._real = real
        self.__dict__.update(replacements)

    def __getattr__(self, name):
        return getattr(self._real, name)


class Interrupt(BaseException):
    """Ends one of the script's endless loops from inside a fake sleep."""


def sleep_then_interrupt(calls, after):
    def sleep(seconds):
        calls.append(seconds)
        if len(calls) >= after:
            raise Interrupt

    return sleep


class TimeZone:
    """Switches the process's local time zone for the length of a with block."""

    def __init__(self, name):
        self.name = name

    def __enter__(self):
        os.environ["TZ"] = self.name
        time.tzset()

    def __exit__(self, *_):
        os.environ["TZ"] = "UTC"
        time.tzset()


# What the compose file sets for every number, by Settings field.
NUMBER_DEFAULTS = {
    "keep_daily": 7,
    "keep_weekly": 4,
    "settle_passes": 5,
    "racy_seconds": 2,
    "max_run_seconds": 21600,
    "max_age_seconds": 129600,
    "retry_seconds": 3600,
    "startup_delay_seconds": 900,
    "poll_seconds": 60,
    "shrink_percent": 50,
    "shrink_min_entries": 50,
    "hold_seconds": 2592000,
    "shrink_alert_seconds": 604800,
    "unsettled_alert_runs": 3,
    "min_free_mb": 2048,
}


class EmbeddedScript(unittest.TestCase):
    def test_has_no_dollar_sign(self):
        # Compose would treat one as a variable reference and change the script.
        self.assertNotIn("$", embedded_script())


class Settings(unittest.TestCase):
    def setUp(self):
        self.script = load_script()

    def parse(self, environment):
        return self.script.parse_settings(environment)

    def rejected(self, environment):
        with self.assertRaises(self.script.SettingsError) as raised:
            self.parse(environment)
        return str(raised.exception)

    def test_compose_defaults_leave_snapshots_disabled(self):
        settings = self.parse(compose_environment())
        self.assertFalse(settings.enabled)
        self.assertEqual((settings.hour, settings.minute), (5, 30))
        for field, value in NUMBER_DEFAULTS.items():
            self.assertEqual(getattr(settings, field), value, field)

    def test_every_number_in_the_compose_file_is_a_setting(self):
        numbers = set(compose_environment()) - {"BACKUP_ROOT_SETTING", "BACKUP_TIME", "TZ"}
        self.assertEqual({key.lower() for key in numbers}, set(NUMBER_DEFAULTS))

    def test_absolute_root_enables_snapshots(self):
        settings = self.parse(enabled_environment(BACKUP_TIME="23:05"))
        self.assertTrue(settings.enabled)
        self.assertEqual(settings.root, "/path/to/config-snapshots")
        self.assertEqual((settings.hour, settings.minute), (23, 5))

    def test_rejects_a_time_that_is_not_hh_mm(self):
        for value in ("25:00", "5", "ab:cd", "05:60", "5:30", "", "05:30 "):
            with self.subTest(value=value):
                self.assertIn("CONFIG_BACKUP_TIME", self.rejected(enabled_environment(BACKUP_TIME=value)))

    def test_rejects_a_root_that_is_not_an_absolute_path(self):
        # A bare word never gets this far (Compose rejects it as an undeclared
        # volume), but a relative path lands inside Portainer's checkout.
        for value in ("backups", "./x", " /leading-space"):
            with self.subTest(value=value):
                message = self.rejected(enabled_environment(BACKUP_ROOT_SETTING=value))
                self.assertIn("CONFIG_BACKUP_ROOT", message)
                self.assertIn("absolute", message)

    def test_rejects_numbers_that_are_not_whole_and_positive(self):
        for field in NUMBER_DEFAULTS:
            for value in ("0", "-1", "", "seven", "1.5", " 7"):
                with self.subTest(field=field, value=value):
                    message = self.rejected(enabled_environment(**{field.upper(): value}))
                    self.assertIn(field.upper(), message)

    def test_missing_entry_is_named(self):
        environment = enabled_environment()
        del environment["KEEP_DAILY"]
        self.assertIn("KEEP_DAILY", self.rejected(environment))


class Schedule(unittest.TestCase):
    def setUp(self):
        self.script = load_script()
        self.settings = self.script.parse_settings(enabled_environment())

    def due(self, now, names):
        return self.script.is_due(local(now), names, self.settings)

    def test_last_scheduled_is_today_once_the_time_has_passed(self):
        last = self.script.last_scheduled(local("2026-12-03 06:00:00"), 5, 30)
        self.assertEqual(last, local("2026-12-03 05:30:00"))

    def test_last_scheduled_is_the_time_itself_at_that_moment(self):
        last = self.script.last_scheduled(local("2026-12-03 05:30:00"), 5, 30)
        self.assertEqual(last, local("2026-12-03 05:30:00"))

    def test_last_scheduled_is_yesterday_before_the_time(self):
        last = self.script.last_scheduled(local("2026-12-03 05:29:59"), 5, 30)
        self.assertEqual(last, local("2026-12-02 05:30:00"))

    def test_last_scheduled_crosses_a_month_and_a_year(self):
        last = self.script.last_scheduled(local("2027-01-01 01:00:00"), 5, 30)
        self.assertEqual(last, local("2026-12-31 05:30:00"))

    def test_last_scheduled_on_the_days_the_clocks_change(self):
        with TimeZone(LOS_ANGELES):
            # Clocks go back at 02:00 on 2026-11-01: 05:30 is standard time (UTC-8).
            self.assertEqual(self.script.last_scheduled(utc("2026-11-01 14:00:00"), 5, 30), utc("2026-11-01 13:30:00"))
            # Clocks go forward at 02:00 on 2026-03-08: 05:30 is summer time (UTC-7).
            self.assertEqual(self.script.last_scheduled(utc("2026-03-08 13:00:00"), 5, 30), utc("2026-03-08 12:30:00"))

    def test_snapshot_time_reads_only_names_this_script_writes(self):
        self.assertEqual(self.script.snapshot_time("2026-12-03_053000"), local("2026-12-03 05:30:00"))
        for name in ("2026-12-03_53000", "2026-1-03_053000", "2026-13-03_053000", "2026-12-03_053000.x", "x", ""):
            with self.subTest(name=name):
                self.assertIsNone(self.script.snapshot_time(name))

    def test_due_when_there_is_no_snapshot(self):
        self.assertTrue(self.due("2026-12-03 01:00:00", []))

    def test_due_when_the_newest_is_older_than_the_last_scheduled_time(self):
        self.assertTrue(self.due("2026-12-03 05:31:00", ["2026-12-01_053000", "2026-12-02_053005"]))

    def test_not_due_when_the_newest_is_after_the_last_scheduled_time(self):
        self.assertFalse(self.due("2026-12-03 05:31:00", ["2026-12-02_053005", "2026-12-03_053010"]))
        self.assertFalse(self.due("2026-12-03 05:29:00", ["2026-12-02_053005"]))

    def test_not_due_when_the_clock_reads_earlier_than_the_newest(self):
        # Time sync after a boot can set the clock back past the newest name.
        self.assertFalse(self.due("2026-12-03 05:31:00", ["2026-12-04_053000"]))

    def test_next_name_is_the_local_time(self):
        self.assertEqual(self.script.next_name(local("2026-12-03 05:30:07"), []), "2026-12-03_053007")

    def test_next_name_steps_past_a_name_that_exists(self):
        names = ["2026-12-02_053000", "2026-12-03_053007"]
        name = self.script.next_name(local("2026-12-03 05:30:07"), names)
        self.assertNotIn(name, names)
        self.assertGreater(name, names[-1])

    def test_next_name_sorts_last_even_when_the_clock_is_behind(self):
        names = ["2026-12-04_053000"]
        name = self.script.next_name(local("2026-12-03 05:30:00"), names)
        self.assertGreater(name, names[-1])
        self.assertIsNotNone(self.script.snapshot_time(name))

    def test_next_name_sorts_last_in_the_hour_that_repeats_when_clocks_go_back(self):
        with TimeZone(LOS_ANGELES):
            # 01:30 summer time was taken; it is now 01:15 standard time.
            names = ["2026-11-01_013000"]
            name = self.script.next_name(utc("2026-11-01 09:15:00"), names)
            self.assertGreater(name, names[-1])


class Idle(unittest.TestCase):
    """start() while snapshots are off or a setting is wrong."""

    def setUp(self):
        self.script = load_script()
        self.directory = tempfile.TemporaryDirectory()
        self.script.HEALTH_FILE = os.path.join(self.directory.name, "healthy-until")
        self.sleeps = []

    def tearDown(self):
        self.directory.cleanup()

    def start(self, environment):
        self.script.os = Patched(os, environ=environment)
        self.script.time = Patched(time, sleep=sleep_then_interrupt(self.sleeps, after=3))
        with self.assertRaises(Interrupt):
            self.script.start()

    def deadline(self):
        with open(self.script.HEALTH_FILE) as deadline_file:
            return int(deadline_file.read())

    def test_disabled_says_so_once_and_stays_healthy(self):
        self.start(compose_environment())
        self.assertEqual(len(self.script.messages), 1)
        self.assertTrue(self.script.messages[0].startswith("DISABLED"))
        self.assertIn("CONFIG_BACKUP_ROOT", self.script.messages[0])
        self.assertGreater(self.deadline(), time.time() + 60)
        self.assertEqual(self.sleeps, [60, 60, 60])

    def test_bad_setting_names_the_cause_and_never_reports_healthy(self):
        self.start(enabled_environment(BACKUP_ROOT_SETTING="./x"))
        self.assertTrue(all(message.startswith("SETTINGS") for message in self.script.messages))
        self.assertIn("CONFIG_BACKUP_ROOT", self.script.messages[0])
        self.assertFalse(os.path.exists(self.script.HEALTH_FILE))
        # Repeated once a day while it lasts, not once a minute.
        self.assertEqual(self.sleeps, [86400] * 3)


if __name__ == "__main__":
    unittest.main()
