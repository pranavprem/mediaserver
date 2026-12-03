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
import dataclasses
import errno
import hashlib
import json
import os
import pathlib
import re
import resource
import shutil
import signal
import stat
import tempfile
import time
import types
import unittest

COMPOSE_FILE = pathlib.Path(__file__).resolve().parents[2] / "docker-compose.yaml"
SERVICE_MARKER = "    container_name: config-backup"
SCRIPT_INDENT = " " * 8
LOS_ANGELES = "America/Los_Angeles"
IS_ROOT = os.geteuid() == 0
NEEDS_ROOT = "needs root to give files other owners; run this file in the container described at the top"
# Fixture files carry this modification time, well clear of the racy window.
OLD_NS = 1_577_934_245_000_000_000
OTHER_UID, OTHER_GID = 1234, 5678
SECRET = b"must never be copied"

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
    "shrink_min_bytes": 10485760,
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


def stat_like(**changes):
    """An object with the stat fields the script compares, for the pure rules."""
    fields = {
        "st_mode": stat.S_IFREG | 0o644,
        "st_ino": 42,
        "st_dev": 7,
        "st_nlink": 1,
        "st_uid": 1000,
        "st_gid": 1000,
        "st_size": 100,
        "st_atime_ns": OLD_NS,
        "st_mtime_ns": OLD_NS,
        "st_ctime_ns": OLD_NS,
    }
    return types.SimpleNamespace(**{**fields, **changes})


class Rules(unittest.TestCase):
    """link_or_copy and is_clean on their own."""

    def setUp(self):
        self.script = load_script()

    def test_link_only_when_size_time_mode_and_owner_all_match(self):
        self.assertEqual(self.script.link_or_copy(stat_like(), stat_like(st_ino=99, st_dev=8)), "link")
        for change in (
            {"st_size": 101},
            {"st_mtime_ns": OLD_NS + 1},
            {"st_mode": stat.S_IFREG | 0o600},
            {"st_uid": 1001},
            {"st_gid": 1001},
        ):
            with self.subTest(change=change):
                self.assertEqual(self.script.link_or_copy(stat_like(**change), stat_like()), "copy")

    def test_copy_when_there_is_no_previous_file_or_either_is_not_a_regular_file(self):
        self.assertEqual(self.script.link_or_copy(stat_like(), None), "copy")
        link = stat_like(st_mode=stat.S_IFLNK | 0o777)
        self.assertEqual(self.script.link_or_copy(link, link), "copy")
        self.assertEqual(self.script.link_or_copy(stat_like(), link), "copy")

    def test_clean_when_unchanged_and_modified_well_before_the_read(self):
        read_started = OLD_NS / 1e9 + 10
        self.assertTrue(self.script.is_clean(stat_like(), stat_like(), read_started, 2))

    def test_not_clean_when_modified_within_the_racy_window(self):
        # The same tick of a coarse clock can hide a write made during the read.
        for offset in (-1.9, 0, 1.9):
            with self.subTest(offset=offset):
                self.assertFalse(self.script.is_clean(stat_like(), stat_like(), OLD_NS / 1e9 + offset, 2))

    def test_not_clean_when_its_change_time_is_within_the_racy_window(self):
        # A write that put the old modification time back (touch -d, tar) still moves ctime.
        read_started = OLD_NS / 1e9 + 3600
        changed = stat_like(st_ctime_ns=int(read_started * 1e9))
        self.assertFalse(self.script.is_clean(changed, changed, read_started, 2))

    def test_clean_when_modified_far_in_the_future(self):
        # Any write would move the time back to now, so nothing can hide.
        self.assertTrue(self.script.is_clean(stat_like(), stat_like(), OLD_NS / 1e9 - 3600, 2))

    def test_not_clean_when_anything_changed_during_the_read(self):
        read_started = OLD_NS / 1e9 + 10
        for change in (
            {"st_size": 101},
            {"st_ino": 43},
            {"st_mtime_ns": OLD_NS + 1},
            {"st_ctime_ns": OLD_NS + 1},
            {"st_mode": stat.S_IFREG | 0o600},
        ):
            with self.subTest(change=change):
                self.assertFalse(self.script.is_clean(stat_like(), stat_like(**change), read_started, 2))


def file_names_need_not_be_utf8(directory):
    """False on filesystems that refuse other bytes in names (macOS APFS answers EILSEQ)."""
    probe = os.path.join(os.fsencode(directory), b"caf\xe9")
    try:
        os.close(os.open(probe, os.O_CREAT | os.O_WRONLY))
    except OSError as error:
        if error.errno == errno.EILSEQ:
            return False
        raise
    os.unlink(probe)
    return True


def manifest(root):
    """Every entry under root (and root itself) with what a restore must reproduce."""
    entries = {}
    paths = [root]
    for folder, folders, files in os.walk(root):
        paths += [os.path.join(folder, name) for name in folders + files]
    for path in paths:
        info = os.lstat(path)
        kind = stat.S_IFMT(info.st_mode)
        detail = None
        if stat.S_ISLNK(info.st_mode):
            detail = os.readlink(path)
        elif stat.S_ISREG(info.st_mode):
            with open(path, "rb") as copied:
                detail = copied.read()
        # A symlink's own mode means nothing on Linux and is never set.
        mode = None if stat.S_ISLNK(info.st_mode) else stat.S_IMODE(info.st_mode)
        size = info.st_size if stat.S_ISREG(info.st_mode) else None
        relative = os.path.relpath(path, root)
        entries[relative] = (kind, mode, info.st_uid, info.st_gid, size, info.st_mtime_ns, detail)
    return entries


def without_specials(entries):
    return {path: entry for path, entry in entries.items() if entry[0] in (stat.S_IFDIR, stat.S_IFREG, stat.S_IFLNK)}


def make_removable(root):
    """Lets an ordinary user delete what a test left behind, whatever modes it got."""
    if IS_ROOT:
        return
    for folder, _, _ in os.walk(root):
        os.chmod(folder, 0o700)


class SnapshotCase(unittest.TestCase):
    """A real source folder and backup folder in a temporary directory."""

    def setUp(self):
        self.script = load_script()
        self.sleeps = []
        self.script.time = Patched(time, sleep=self.sleeps.append)
        self.temporary = tempfile.TemporaryDirectory()
        base = os.fsencode(self.temporary.name)
        self.source = os.path.join(base, b"source")
        self.backup = os.path.join(base, b"backup")
        self.outside = os.path.join(base, b"outside")
        for folder in (self.source, self.backup, self.outside):
            os.mkdir(folder)
        self.write_at(os.path.join(self.outside, b"secret.txt"), SECRET)
        self.settings = self.script.parse_settings(enabled_environment(MIN_FREE_MB="1"))
        self.progress_calls = 0

    def tearDown(self):
        make_removable(self.temporary.name)
        self.temporary.cleanup()

    def progress(self):
        self.progress_calls += 1

    def later(self):
        """The time builds read files at: an hour after the fixture was made.

        Every fixture file was just created, so its change time (ctime) is now, and a
        read within RACY_SECONDS of it does not count as clean.
        """
        return time.time() + 3600

    def write_at(self, path, content, mode=0o644):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as created:
            created.write(content)
        os.chmod(path, mode)
        os.utime(path, ns=(OLD_NS, OLD_NS))
        return path

    def write(self, relative, content=b"data", mode=0o644):
        return self.write_at(os.path.join(self.source, relative), content, mode)

    def source_path(self, relative):
        return os.path.join(self.source, relative)

    def partial(self, relative=b""):
        return os.path.join(self.backup, b".partial", relative)

    def snapshot(self, name, relative=None):
        path = os.path.join(self.backup, b"snapshots", name.encode())
        return path if relative is None else os.path.join(path, relative)

    def age(self):
        """Gives every folder and symlink the old fixture time; files have it already."""
        for folder, _, files in os.walk(self.source, topdown=False):
            for name in files:
                path = os.path.join(folder, name)
                if os.path.islink(path):
                    os.utime(path, ns=(OLD_NS, OLD_NS), follow_symlinks=False)
            os.utime(folder, ns=(OLD_NS, OLD_NS))

    def rich_tree(self):
        self.write(b"app/config.xml", b"<config/>")
        self.write(b"app/db.sqlite", os.urandom(3 * 1024 * 1024 + 17), 0o600)
        self.write(b"app/nested/deeper/notes.txt", b"notes", 0o640)
        self.write(b"app/hard-a", b"shared inode")
        os.link(self.source_path(b"app/hard-a"), self.source_path(b"app/nested/hard-b"))
        os.symlink(b"does-not-exist", self.source_path(b"app/link-dangling"))
        os.symlink(b"/etc/hosts", self.source_path(b"app/link-absolute"))
        os.symlink(b"../../outside/secret.txt", self.source_path(b"app/link-outside"))
        os.symlink(b"../outside", self.source_path(b"app/link-outside-folder"))
        os.mkfifo(self.source_path(b"app/fifo"))
        self.write(b"app/new\nline", b"newline")
        self.write(b"app/-rf", b"dash")
        self.write(b"app/ spaced name ", b"spaces")
        os.mkdir(self.source_path(b"app/empty"))
        self.write(b"media/poster.jpg", b"jpeg")
        self.write(b"top-file.txt", b"top level file")
        os.symlink(b"app/config.xml", self.source_path(b"top-link"))
        self.age()

    def build(self, previous=None):
        source_fd = os.open(self.source, os.O_RDONLY | os.O_DIRECTORY)
        backup_fd = os.open(self.backup, os.O_RDONLY | os.O_DIRECTORY)
        try:
            return self.script.build_snapshot(self.settings, source_fd, backup_fd, previous, self.progress, self.later)
        finally:
            os.close(source_fd)
            os.close(backup_fd)

    def keep(self, name):
        """Moves the finished tree to where a published snapshot lives."""
        os.makedirs(os.path.join(self.backup, b"snapshots"), exist_ok=True)
        os.rename(self.partial(), self.snapshot(name))

    def assert_failed(self, *expected_words, previous=None):
        with self.assertRaises(self.script.RunFailed) as raised:
            self.build(previous)
        for word in expected_words:
            self.assertIn(word, str(raised.exception))
        self.assertFalse(os.path.lexists(self.partial()), "a failed run must remove .partial")
        return str(raised.exception)

    def assert_matches_source(self, root):
        self.assertEqual(manifest(root), without_specials(manifest(self.source)))

    def assert_secret_not_copied(self, root):
        for folder, _, files in os.walk(root):
            for name in files:
                path = os.path.join(folder, name)
                if not os.path.islink(path):
                    with open(path, "rb") as copied:
                        self.assertNotIn(SECRET, copied.read(), path)

    def hook(self, **replacements):
        self.script.os = Patched(os, **replacements)

    def inode(self, path):
        return os.lstat(path).st_ino

    def live(self):
        """The identity of the live config folder, which no delete may reach."""
        return os.stat(self.source)

    def at_backup(self, function, *args):
        """Calls one of the script's functions with a handle on the backup folder."""
        backup_fd = os.open(self.backup, os.O_RDONLY | os.O_DIRECTORY)
        try:
            return function(backup_fd, *args)
        finally:
            os.close(backup_fd)

    def publish(self, name, summary):
        self.at_backup(self.script.publish, name, summary, self.progress)

    def snapshots(self):
        return self.at_backup(self.script.list_snapshots)

    def tree_identity(self, root):
        """Inode, mode, owner, group, time, size and content of everything under root:
        what must never change once a snapshot is published."""
        identity = {}
        for folder, folders, files in os.walk(root):
            for name in [b"."] + folders + files:
                path = os.path.join(folder, name)
                info = os.lstat(path)
                digest = None
                if stat.S_ISREG(info.st_mode):
                    with open(path, "rb") as content:
                        digest = hashlib.sha256(content.read()).hexdigest()
                identity[path] = (
                    info.st_ino,
                    info.st_mode,
                    info.st_uid,
                    info.st_gid,
                    info.st_mtime_ns,
                    info.st_size,
                    digest,
                )
        return identity


class Killed(BaseException):
    """The script being killed part-way through a step."""


def summary_with(script, entries=1000, size=1_000_000, folders=None):
    return script.RunSummary(
        entries=entries,
        bytes=size,
        copied_files=0,
        linked_files=0,
        skipped_special=0,
        folders=folders or {},
        unsettled=[],
        started=0.0,
        seconds=0.0,
    )


class BuildSnapshot(SnapshotCase):
    REGULAR_FILES = 10

    def test_first_run_copies_everything_exactly(self):
        self.rich_tree()
        summary = self.build()
        self.assert_matches_source(self.partial())
        self.assertEqual(summary.copied_files, self.REGULAR_FILES)
        self.assertEqual(summary.linked_files, 0)
        self.assertEqual(summary.skipped_special, 1)
        self.assertEqual(summary.unsettled, [])
        copied = without_specials(manifest(self.source))
        self.assertEqual(summary.entries, len(copied) - 1)
        in_app = [path for path in copied if path == b"app" or path.startswith(b"app/")]
        self.assertEqual(summary.folders["app"]["entries"], len(in_app))
        self.assertEqual(summary.folders["top-file.txt"], {"entries": 1, "bytes": len(b"top level file")})
        self.assertGreaterEqual(self.progress_calls, self.REGULAR_FILES)

    def test_second_run_links_every_unchanged_file_to_the_previous_snapshot(self):
        self.rich_tree()
        self.build()
        self.keep("2026-12-01_053000")
        summary = self.build(previous="2026-12-01_053000")
        self.assert_matches_source(self.partial())
        self.assertEqual((summary.copied_files, summary.linked_files), (0, self.REGULAR_FILES))
        for path, entry in manifest(self.partial()).items():
            if entry[0] == stat.S_IFREG:
                with self.subTest(path=path):
                    previous = self.snapshot("2026-12-01_053000", path)
                    self.assertEqual(self.inode(self.partial(path)), self.inode(previous))

    def test_source_hardlinks_share_one_inode_in_the_snapshot(self):
        self.rich_tree()
        self.build()
        first, second = self.partial(b"app/hard-a"), self.partial(b"app/nested/hard-b")
        self.assertEqual(self.inode(first), self.inode(second))
        self.assertNotEqual(self.inode(first), self.inode(self.source_path(b"app/hard-a")))

    def test_symlinks_are_recreated_verbatim_and_never_followed(self):
        self.rich_tree()
        self.build()
        for name in (b"app/link-dangling", b"app/link-absolute", b"app/link-outside", b"top-link"):
            with self.subTest(name=name):
                self.assertTrue(os.path.islink(self.partial(name)))
                self.assertEqual(os.readlink(self.partial(name)), os.readlink(self.source_path(name)))
                self.assertEqual(os.lstat(self.partial(name)).st_mtime_ns, OLD_NS)
        self.assert_secret_not_copied(self.partial())

    def test_special_files_are_skipped_and_counted(self):
        self.rich_tree()
        summary = self.build()
        self.assertFalse(os.path.lexists(self.partial(b"app/fifo")))
        self.assertEqual(summary.skipped_special, 1)

    def test_names_that_are_not_utf8_are_copied_byte_for_byte(self):
        if not file_names_need_not_be_utf8(self.source):
            self.skipTest("this filesystem refuses names that are not UTF-8 (macOS); the container run covers it")
        self.write(b"caf\xe9/men\xfc", b"bytes")
        self.age()
        summary = self.build()
        self.assert_matches_source(self.partial())
        self.assertIn(os.fsdecode(b"caf\xe9"), summary.folders)

    def test_changed_mode_is_copied_and_the_previous_snapshot_keeps_its_mode(self):
        self.rich_tree()
        self.build()
        self.keep("2026-12-01_053000")
        os.chmod(self.source_path(b"app/config.xml"), 0o600)
        summary = self.build(previous="2026-12-01_053000")
        previous = self.snapshot("2026-12-01_053000", b"app/config.xml")
        self.assertEqual(summary.copied_files, 1)
        self.assertEqual(stat.S_IMODE(os.lstat(previous).st_mode), 0o644)
        self.assertEqual(stat.S_IMODE(os.lstat(self.partial(b"app/config.xml")).st_mode), 0o600)
        self.assertNotEqual(self.inode(previous), self.inode(self.partial(b"app/config.xml")))

    def test_changes_during_the_copy_are_redone_without_touching_the_previous_snapshot(self):
        self.rich_tree()
        self.write(b"app/zz-late.bin", b"late")
        self.build()
        self.keep("2026-12-01_053000")
        previous = self.tree_identity(self.snapshot("2026-12-01_053000"))
        # app/zz-late.bin is copied after app/config.xml has been linked. While
        # it is read, both change, the linked one in content and mode.
        self.write(b"app/zz-late.bin", b"late, edited")
        late = os.lstat(self.source_path(b"app/zz-late.bin")).st_ino
        changes = []

        def read(fd, size):
            if os.fstat(fd).st_ino == late and not changes:
                changes.append(fd)
                self.write(b"app/config.xml", b"<config changed='yes'/>", 0o600)
                self.write(b"app/zz-late.bin", b"late, edited twice")
            return os.read(fd, size)

        self.hook(read=read)
        summary = self.build(previous="2026-12-01_053000")
        self.assertTrue(changes)
        self.assertEqual(self.tree_identity(self.snapshot("2026-12-01_053000")), previous)
        with open(self.partial(b"app/config.xml"), "rb") as config:
            self.assertEqual(config.read(), b"<config changed='yes'/>")
        self.assertEqual(stat.S_IMODE(os.lstat(self.partial(b"app/config.xml")).st_mode), 0o600)
        with open(self.partial(b"app/zz-late.bin"), "rb") as late_copy:
            self.assertEqual(late_copy.read(), b"late, edited twice")
        self.assertEqual(summary.unsettled, [])

    def test_folder_swapped_for_a_symlink_before_descent_is_not_followed(self):
        self.rich_tree()
        self.write(b"app/swapped/inside.txt", b"inside")
        self.age()
        app = os.lstat(self.source_path(b"app")).st_ino
        swapped = []

        def open_hook(path, flags, mode=0o777, *, dir_fd=None):
            if path == b"swapped" and flags & os.O_DIRECTORY and not swapped and os.fstat(dir_fd).st_ino == app:
                swapped.append(path)
                os.rename(self.source_path(b"app/swapped"), self.source_path(b"app/moved-away"))
                os.symlink(self.outside, self.source_path(b"app/swapped"))
            return os.open(path, flags, mode, dir_fd=dir_fd)

        self.hook(open=open_hook)
        self.build()
        self.assertTrue(swapped)
        self.assertTrue(os.path.islink(self.partial(b"app/swapped")))
        self.assertEqual(os.readlink(self.partial(b"app/swapped")), self.outside)
        self.assert_secret_not_copied(self.partial())

    def test_file_that_vanishes_mid_walk_is_left_out(self):
        self.rich_tree()
        self.write(b"app/vanishing.txt", b"gone soon")

        def open_hook(path, flags, mode=0o777, *, dir_fd=None):
            if path == b"vanishing.txt" and not flags & (os.O_DIRECTORY | os.O_WRONLY):
                os.unlink(self.source_path(b"app/vanishing.txt"))
            return os.open(path, flags, mode, dir_fd=dir_fd)

        self.hook(open=open_hook)
        summary = self.build()
        self.assertFalse(os.path.lexists(self.partial(b"app/vanishing.txt")))
        self.assertEqual(summary.unsettled, [])

    def test_read_refused_fails_the_run(self):
        self.rich_tree()

        def open_hook(path, flags, mode=0o777, *, dir_fd=None):
            if path == b"config.xml" and not flags & (os.O_DIRECTORY | os.O_WRONLY):
                raise PermissionError(errno.EACCES, "Permission denied", path)
            return os.open(path, flags, mode, dir_fd=dir_fd)

        self.hook(open=open_hook)
        message = self.assert_failed("app/config.xml", "EACCES")
        self.assertIn("capabilities", message)

    def test_file_that_changes_on_every_read_leaves_its_folder_unsettled(self):
        self.rich_tree()
        busy = self.write(b"app/busy.log", b"line\n")
        opened = []

        def open_hook(path, flags, mode=0o777, *, dir_fd=None):
            fd = os.open(path, flags, mode, dir_fd=dir_fd)
            if path == b"busy.log" and not flags & (os.O_DIRECTORY | os.O_WRONLY):
                opened.append(fd)
            return fd

        def read(fd, size):
            if opened and opened[-1] == fd:
                opened.append(None)  # once per open
                with open(busy, "ab") as log_file:
                    log_file.write(b"line\n")
                os.utime(busy, ns=(OLD_NS, OLD_NS + len(opened) * 1_000_000_000))
            return os.read(fd, size)

        self.hook(open=open_hook, read=read)
        summary = self.build()
        copies = len([fd for fd in opened if fd is not None])
        self.assertEqual(copies, 1 + self.settings.settle_passes)
        self.assertEqual(summary.unsettled, ["app"])
        # Five growing waits for app, then one each for media, top-file.txt and
        # top-link, which settle on their first walk.
        self.assertEqual(self.sleeps, [1, 2, 4, 8, 8, 1, 1, 1])
        self.assertTrue(os.path.exists(self.partial(b"app/busy.log")))

    def test_verify_fails_the_run_when_the_copy_was_altered(self):
        self.rich_tree()
        verify = self.script.verify_snapshot

        def altered_then_verified(*args):
            os.chmod(self.partial(b"app/config.xml"), 0o666)
            return verify(*args)

        self.script.verify_snapshot = altered_then_verified
        self.assert_failed("app/config.xml", "mode")

    def test_free_space_under_the_floor_fails_the_run(self):
        self.rich_tree()
        self.hook(fstatvfs=lambda fd: types.SimpleNamespace(f_bavail=10, f_frsize=4096))
        self.assert_failed("MIN_FREE_MB")

    def deep_chain(self, levels):
        """A folder "deep" with a chain of that many folders named "d" below it."""
        bottom = self.write(b"deep/" + b"d/" * levels + b"bottom.txt", b"bottom")
        self.age()
        return bottom

    def test_a_file_changed_just_before_the_read_is_read_again(self):
        # The change-time half of the racy rule, on the real clock: the file's
        # modification time is years old, but it was just written (as when a tool puts
        # the old time back), so its first copy does not count and it is read again.
        self.script.time = time
        self.settings = self.script.parse_settings(enabled_environment(MIN_FREE_MB="1", RACY_SECONDS="1"))
        self.write(b"app/touched.db", b"just written")
        self.age()
        reads = []

        def open_hook(path, flags, mode=0o777, *, dir_fd=None):
            if path == b"touched.db" and not flags & (os.O_DIRECTORY | os.O_WRONLY):
                reads.append(time.time())
            return os.open(path, flags, mode, dir_fd=dir_fd)

        self.hook(open=open_hook)
        source_fd = os.open(self.source, os.O_RDONLY | os.O_DIRECTORY)
        backup_fd = os.open(self.backup, os.O_RDONLY | os.O_DIRECTORY)
        try:
            summary = self.script.build_snapshot(self.settings, source_fd, backup_fd, None, self.progress, time.time)
        finally:
            os.close(source_fd)
            os.close(backup_fd)
        self.assertEqual(len(reads), 2)
        self.assertEqual(summary.unsettled, [])
        with open(self.partial(b"app/touched.db"), "rb") as copy:
            self.assertEqual(copy.read(), b"just written")

    def test_a_folder_nested_400_levels_deep_is_copied(self):
        # Any app can make such a chain; it must not stop every other app's backup.
        self.script.allow_deep_folders()
        self.rich_tree()
        self.deep_chain(400)
        self.build()
        self.assert_matches_source(self.partial())

    def test_a_folder_nested_deeper_than_the_limit_fails_the_run_and_names_its_top_folder(self):
        self.script.MAX_FOLDER_DEPTH = 30
        self.rich_tree()
        self.deep_chain(40)
        message = self.assert_failed("deep", "30 levels", "remove")
        self.assertLess(len(message), 600)

    def test_running_out_of_file_handles_fails_the_run_and_names_the_top_folder(self):
        self.rich_tree()
        self.deep_chain(40)
        opened = []

        def open_hook(path, flags, mode=0o777, *, dir_fd=None):
            if path == b"d" and flags & os.O_DIRECTORY:
                opened.append(path)
                # Once: after the walk unwinds its handles are closed again.
                if len(opened) == 21:
                    raise OSError(errno.EMFILE, "Too many open files")
            return os.open(path, flags, mode, dir_fd=dir_fd)

        self.hook(open=open_hook)
        message = self.assert_failed("deep/d/", "EMFILE", "open-file limit")
        self.assertLess(len(message), 600)

    def test_the_open_file_limit_is_raised_for_deep_folders(self):
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (256, hard))
            self.script.allow_deep_folders()
            raised, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
            self.assertEqual(raised, min(self.script.OPEN_FILES_NEEDED, hard))
        finally:
            resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))

    def test_a_top_level_summary_file_in_the_source_is_left_out(self):
        # What a whole-folder restore leaves behind if it keeps the snapshot's summary.
        self.rich_tree()
        self.write(b".config-backup.json", b"{}")
        summary = self.build()
        self.assertFalse(os.path.lexists(self.partial(b".config-backup.json")))
        self.assertEqual(summary.left_out, [".config-backup.json"])
        left_out = [message for message in self.script.messages if message.startswith("LEFT OUT")]
        self.assertEqual(len(left_out), 1)
        self.assertIn("can be deleted", left_out[0])
        # Deeper down, the same name is an ordinary file.
        self.write(b"app/.config-backup.json", b"{}")
        self.script.messages.clear()
        os.rename(self.partial(), os.path.join(self.backup, b"first"))
        self.build()
        self.assertTrue(os.path.exists(self.partial(b"app/.config-backup.json")))

    def cross_folder_link(self):
        self.rich_tree()
        os.link(self.source_path(b"app/config.xml"), self.source_path(b"media/config-link.xml"))
        self.age()

    def test_a_file_hardlinked_between_two_top_level_folders_stays_one_inode_while_unchanged(self):
        self.cross_folder_link()
        for night, previous in enumerate((None, "2026-12-01_053000")):
            with self.subTest(night=night):
                summary = self.build(previous)
                first = self.inode(self.partial(b"app/config.xml"))
                self.assertEqual(self.inode(self.partial(b"media/config-link.xml")), first)
                self.assertEqual((summary.unsettled, summary.split_hardlinks), ([], 0))
                if previous is None:
                    self.keep("2026-12-01_053000")

    def test_a_cross_folder_hardlink_that_changes_mid_run_is_stored_as_two_files(self):
        # app/ settles before media/ is copied and is not walked again, so a change in
        # between reaches only media's name. Documented in the README's known limits.
        self.cross_folder_link()
        self.build()
        self.keep("2026-12-01_053000")
        older = self.tree_identity(self.snapshot("2026-12-01_053000"))
        root = os.lstat(self.source).st_ino
        changed = []

        def open_hook(path, flags, mode=0o777, *, dir_fd=None):
            entering_media = path == b"media" and flags & os.O_DIRECTORY and dir_fd is not None
            if entering_media and not changed and os.fstat(dir_fd).st_ino == root:
                changed.append(path)
                with open(self.source_path(b"app/config.xml"), "r+b") as shared:
                    shared.truncate(0)
                    shared.write(b"<config changed/>")
                os.utime(self.source_path(b"app/config.xml"), ns=(OLD_NS, OLD_NS + 10**9))
            return os.open(path, flags, mode, dir_fd=dir_fd)

        self.hook(open=open_hook)
        summary = self.build("2026-12-01_053000")
        self.script.os = os
        self.assertTrue(changed)
        with open(self.partial(b"app/config.xml"), "rb") as app_copy:
            self.assertEqual(app_copy.read(), b"<config/>")
        with open(self.partial(b"media/config-link.xml"), "rb") as media_copy:
            self.assertEqual(media_copy.read(), b"<config changed/>")
        self.assertNotEqual(
            self.inode(self.partial(b"app/config.xml")), self.inode(self.partial(b"media/config-link.xml"))
        )
        self.assertEqual(summary.split_hardlinks, 1)
        split = [message for message in self.script.messages if message.startswith("SPLIT")]
        self.assertEqual(len(split), 1)
        self.assertIn("media/config-link.xml", split[0])
        self.assertEqual(self.tree_identity(self.snapshot("2026-12-01_053000")), older)
        # The next quiet night joins them again.
        os.rename(self.partial(), self.snapshot("2026-12-02_053000"))
        summary = self.build("2026-12-02_053000")
        self.assertEqual(
            self.inode(self.partial(b"app/config.xml")), self.inode(self.partial(b"media/config-link.xml"))
        )
        self.assertEqual(summary.split_hardlinks, 0)

    def test_a_file_linked_again_after_a_same_owner_chown_leaves_no_temporary_name(self):
        # An app's start-up chown -R to the owner it already has moves only the change
        # time. The settle walk then links the file to the same previous copy again, and
        # renaming one link over another link to the same file does nothing (POSIX).
        self.rich_tree()
        self.build()
        self.keep("2026-12-01_053000")
        older = self.tree_identity(self.snapshot("2026-12-01_053000"))
        config = self.source_path(b"app/config.xml")
        chowned = []

        def link_hook(source, target, *, src_dir_fd=None, dst_dir_fd=None, follow_symlinks=True):
            os.link(source, target, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd, follow_symlinks=follow_symlinks)
            if source == b"config.xml" and not chowned:
                chowned.append(source)
                info = os.lstat(config)
                os.chown(config, info.st_uid, info.st_gid)

        self.hook(link=link_hook)
        summary = self.build("2026-12-01_053000")
        self.script.os = os
        self.assertTrue(chowned)
        self.at_backup(self.script.publish, "2026-12-02_053000", summary, self.progress)
        published = self.snapshot("2026-12-02_053000")
        self.assertEqual([path for path in manifest(published) if b".config-backup-" in path], [])
        self.assertEqual(
            self.inode(os.path.join(published, b"app/config.xml")),
            self.inode(self.snapshot("2026-12-01_053000", b"app/config.xml")),
        )
        self.assertEqual(self.tree_identity(self.snapshot("2026-12-01_053000")), older)

    def test_a_failed_build_leaves_no_handle_open(self):
        self.rich_tree()
        self.build()
        self.keep("2026-12-01_053000")
        previous_app = os.lstat(self.snapshot("2026-12-01_053000", b"app")).st_ino

        def open_hook(path, flags, mode=0o777, *, dir_fd=None):
            in_previous = path == b"nested" and dir_fd is not None and os.fstat(dir_fd).st_ino == previous_app
            if in_previous:
                raise OSError(errno.EMFILE, "Too many open files")
            return os.open(path, flags, mode, dir_fd=dir_fd)

        handles = len(os.listdir("/dev/fd"))
        self.hook(open=open_hook)
        with self.assertRaises(self.script.RunFailed):
            self.build("2026-12-01_053000")
        self.assertEqual(len(os.listdir("/dev/fd")), handles)

    def test_progress_is_reported_while_folders_are_finished_and_verified(self):
        self.rich_tree()
        phases = []
        for name in ("finish_folders", "verify_snapshot"):
            real = getattr(self.script, name)

            def in_phase(*args, real=real, name=name):
                # finish_folders calls itself through this wrapper; only the outer call ends the phase.
                outer = self.phase is None
                self.phase = name
                try:
                    return real(*args)
                finally:
                    if outer:
                        self.phase = None

            setattr(self.script, name, in_phase)
        self.phase = None
        self.progress = lambda: phases.append(self.phase)
        self.build()
        self.assertGreater(phases.count("finish_folders"), 3)
        self.assertGreater(phases.count("verify_snapshot"), 10)

    def test_summary_survives_json_with_names_that_are_not_utf8(self):
        summary = self.script.RunSummary(
            entries=3,
            bytes=10,
            copied_files=1,
            linked_files=1,
            skipped_special=0,
            folders={os.fsdecode(b"caf\xe9"): {"entries": 3, "bytes": 10}},
            unsettled=[os.fsdecode(b"caf\xe9")],
            started=1.5,
            seconds=2.5,
        )
        self.assertEqual(self.script.RunSummary.from_json(summary.to_json()), summary)


class BackupInsideSource(SnapshotCase):
    """CONFIG_BACKUP_ROOT set to a folder inside the config folder."""

    def setUp(self):
        super().setUp()
        self.rich_tree()
        self.backup = self.source_path(b"app/backups")
        os.mkdir(self.backup)

    def test_the_backup_folder_is_left_out_and_never_walked(self):
        summary = self.build()
        self.assertFalse(os.path.lexists(self.partial(b"app/backups")))
        self.assertEqual(summary.left_out, ["app/backups"])
        left_out = [message for message in self.script.messages if message.startswith("LEFT OUT")]
        self.assertEqual(len(left_out), 1)
        self.assertIn("CONFIG_BACKUP_ROOT", left_out[0])
        self.assertEqual(summary.unsettled, [])

    def test_the_backup_folder_being_the_config_folder_itself_is_refused(self):
        source_fd = os.open(self.source, os.O_RDONLY | os.O_DIRECTORY)
        try:
            with self.assertRaises(self.script.ForeignFolder) as raised:
                self.script.check_dedicated(source_fd, source_fd)
        finally:
            os.close(source_fd)
        self.assertIn("CONFIG_BACKUP_ROOT is the config folder itself", str(raised.exception))


class SummaryFile(unittest.TestCase):
    def setUp(self):
        self.script = load_script()
        self.summary = summary_with(self.script, folders={"app": {"entries": 3, "bytes": 10}})
        self.fields = json.loads(self.summary.to_json())

    def from_fields(self, fields):
        return self.script.RunSummary.from_json(json.dumps(fields))

    def test_unknown_fields_are_ignored(self):
        self.assertEqual(self.from_fields({**self.fields, "colour": "blue"}), self.summary)

    def test_a_missing_or_wrongly_typed_required_field_makes_it_unreadable(self):
        broken = {
            "missing": {key: value for key, value in self.fields.items() if key != "entries"},
            "wrong type": {**self.fields, "entries": "many"},
            "wrong type inside": {**self.fields, "folders": {"app": {"entries": "3", "bytes": 10}}},
            "not an object": [],
        }
        for why, fields in broken.items():
            with self.subTest(why), self.assertRaises((TypeError, ValueError)):
                self.from_fields(fields)


@unittest.skipUnless(IS_ROOT, NEEDS_ROOT)
class BuildSnapshotAsRoot(SnapshotCase):
    """Owners, groups and set-id bits, which only root can set up and keep."""

    def owned(self, relative, content=b"data", mode=0o644):
        path = self.write(relative, content, mode)
        os.chown(path, OTHER_UID, OTHER_GID)
        # chown clears set-id bits, so the mode goes on afterwards.
        os.chmod(path, mode)
        os.utime(path, ns=(OLD_NS, OLD_NS))
        return path

    def other_users_tree(self):
        self.owned(b"app/setuid", b"#!/bin/sh\n", 0o4755)
        self.owned(b"app/setgid", b"#!/bin/sh\n", 0o2755)
        self.owned(b"app/locked", b"nobody may read this", 0o000)
        self.owned(b"app/private/key", b"key", 0o600)
        os.symlink(b"setuid", self.source_path(b"app/link"))
        os.mkdir(self.source_path(b"app/sticky"))
        for relative, mode in ((b"app/private", 0o700), (b"app/sticky", 0o1777), (b"app", 0o750)):
            os.chown(self.source_path(relative), OTHER_UID, OTHER_GID)
            os.chmod(self.source_path(relative), mode)
        os.chown(self.source_path(b"app/link"), OTHER_UID, OTHER_GID, follow_symlinks=False)
        self.age()

    def test_owners_groups_modes_and_set_id_bits_are_kept(self):
        self.other_users_tree()
        self.build()
        self.assert_matches_source(self.partial())

    def test_second_run_links_files_that_belong_to_other_users(self):
        # Linux only lets the owner hardlink a file unless the caller has FOWNER.
        self.other_users_tree()
        self.build()
        self.keep("2026-12-01_053000")
        summary = self.build(previous="2026-12-01_053000")
        self.assertEqual(summary.copied_files, 0)
        self.assertEqual(
            self.inode(self.partial(b"app/private/key")),
            self.inode(self.snapshot("2026-12-01_053000", b"app/private/key")),
        )
        self.assert_matches_source(self.partial())


class Publish(SnapshotCase):
    NAME = "2026-12-01_053000"

    def test_publish_turns_the_tree_into_a_snapshot_with_its_summary(self):
        self.rich_tree()
        summary = self.build()
        self.publish(self.NAME, summary)
        self.assertEqual(self.snapshots(), [self.NAME])
        self.assertFalse(os.path.lexists(self.partial()))
        with open(self.snapshot(self.NAME, b".config-backup.json")) as summary_file:
            self.assertEqual(self.script.RunSummary.from_json(summary_file.read()), summary)
        published = manifest(self.snapshot(self.NAME))
        del published[b".config-backup.json"]
        # Includes the root's own times, which adding the summary must not change.
        self.assertEqual(published, without_specials(manifest(self.source)))

    def test_an_existing_snapshot_is_never_replaced(self):
        self.rich_tree()
        self.publish(self.NAME, self.build())
        before = self.tree_identity(self.snapshot(self.NAME))
        summary = self.build()
        with self.assertRaises(self.script.RunFailed):
            self.publish(self.NAME, summary)
        self.assertEqual(self.tree_identity(self.snapshot(self.NAME)), before)

    def test_killed_between_summary_and_rename_publishes_nothing(self):
        self.rich_tree()
        summary = self.build()

        def rename(*args, **kwargs):
            raise Killed

        self.hook(rename=rename)
        with self.assertRaises(Killed):
            self.publish(self.NAME, summary)
        self.assertTrue(os.path.exists(self.partial(b".config-backup.json")))
        self.assertEqual(self.snapshots(), [])

    def test_progress_is_reported_right_before_the_sync(self):
        # os.sync() can take long on a busy disk; it must not look like a stall.
        self.rich_tree()
        summary = self.build()
        events = []
        self.progress = lambda: events.append("progress")
        self.hook(sync=lambda: events.append("sync"))
        self.publish(self.NAME, summary)
        self.assertEqual(events, ["progress", "sync"])

    def test_only_folders_with_snapshot_names_count(self):
        os.makedirs(self.snapshot("2026-12-03_053000"))
        os.mkdir(self.snapshot("2026-12-01"))
        os.mkdir(self.snapshot("2026-12-01_053000.old"))
        self.write_at(self.snapshot("notes.txt"), b"stray")
        self.write_at(self.snapshot("2026-12-02_053000"), b"a file, not a folder")
        os.symlink(self.snapshot("2026-12-03_053000"), self.snapshot("2026-12-04_053000"))
        os.mkdir(self.partial())
        self.assertEqual(self.snapshots(), ["2026-12-03_053000"])

    def test_no_snapshots_folder_means_no_snapshots(self):
        self.assertEqual(self.snapshots(), [])

    def test_disk_full_mid_copy_fails_and_leaves_earlier_snapshots_alone(self):
        self.rich_tree()
        self.publish(self.NAME, self.build())
        before = self.tree_identity(self.snapshot(self.NAME))
        # Only the changed database is copied; everything else is linked to the
        # earlier snapshot. The disk fills up during its second megabyte.
        self.write(b"app/db.sqlite", os.urandom(2 * 1024 * 1024), 0o600)
        full_chunks = []

        def write(fd, data):
            if len(data) == 1024 * 1024:
                full_chunks.append(fd)
                if len(full_chunks) > 1:
                    raise OSError(errno.ENOSPC, "No space left on device")
            return os.write(fd, data)

        self.hook(write=write)
        message = self.assert_failed("ENOSPC", "Free up space", previous=self.NAME)
        self.assertIn("app/db.sqlite", message)
        self.assertEqual(self.tree_identity(self.snapshot(self.NAME)), before)


class RemoveTree(SnapshotCase):
    def setUp(self):
        super().setUp()
        self.rich_tree()
        self.publish("2026-12-01_053000", self.build())
        self.publish("2026-12-02_053000", self.build(previous="2026-12-01_053000"))

    def test_removing_a_snapshot_leaves_the_files_it_shares_with_another(self):
        newer = manifest(self.snapshot("2026-12-02_053000"))
        self.at_backup(self.script.remove_tree, b"snapshots/2026-12-01_053000", self.live(), self.progress)
        self.assertEqual(self.snapshots(), ["2026-12-02_053000"])
        self.assertEqual(manifest(self.snapshot("2026-12-02_053000")), newer)
        self.assertEqual(os.listdir(os.path.join(self.backup, b".trash")), [])

    def test_killed_after_the_move_leaves_nothing_under_the_name_and_the_next_start_empties_trash(self):
        def rename(*args, **kwargs):
            os.rename(*args, **kwargs)
            raise Killed

        self.hook(rename=rename)
        with self.assertRaises(Killed):
            self.at_backup(self.script.remove_tree, b"snapshots/2026-12-01_053000", self.live(), self.progress)
        self.assertEqual(self.snapshots(), ["2026-12-02_053000"])
        self.assertEqual(len(os.listdir(os.path.join(self.backup, b".trash"))), 1)
        self.script.os = os
        self.at_backup(self.script.discard_leftovers, self.live(), self.progress)
        self.assertEqual(os.listdir(os.path.join(self.backup, b".trash")), [])

    def test_progress_is_reported_while_deleting(self):
        entries = len(manifest(self.snapshot("2026-12-01_053000")))
        os.makedirs(self.partial(b"half/copied"))
        self.at_backup(self.script.remove_tree, b"snapshots/2026-12-01_053000", self.live(), self.progress)
        self.assertGreaterEqual(self.progress_calls, entries - 1)
        self.progress_calls = 0
        self.at_backup(self.script.discard_leftovers, self.live(), self.progress)
        self.assertGreaterEqual(self.progress_calls, 2)

    def test_progress_is_reported_while_a_tree_is_scanned_before_it_moves(self):
        folders = sum(
            1 for path, entry in manifest(self.snapshot("2026-12-01_053000")).items() if entry[0] == stat.S_IFDIR
        )
        calls_at_move = []

        def rename(*args, **kwargs):
            calls_at_move.append(self.progress_calls)
            return os.rename(*args, **kwargs)

        self.hook(rename=rename)
        self.progress_calls = 0  # setUp's builds counted too
        self.at_backup(self.script.remove_tree, b"snapshots/2026-12-01_053000", self.live(), self.progress)
        # The scan for the live config folder reports each folder it enters, before anything moves.
        self.assertGreaterEqual(calls_at_move[0], folders - 1)

    def test_leftovers_of_an_interrupted_run_are_removed(self):
        os.makedirs(self.partial(b"half/copied"))
        self.at_backup(self.script.discard_leftovers, self.live(), self.progress)
        self.assertFalse(os.path.lexists(self.partial()))
        self.assertEqual(self.snapshots(), ["2026-12-01_053000", "2026-12-02_053000"])


class LiveFolderGuard(SnapshotCase):
    """No delete may reach the live config folder, even if it sits inside the backup folder."""

    def setUp(self):
        super().setUp()
        self.rich_tree()
        self.publish("2026-12-01_053000", self.build())

    def test_emptying_trash_stops_at_a_live_folder_several_levels_down(self):
        live = os.path.join(self.backup, b".trash", b"old", b"a", b"b", b"live")
        self.write_at(os.path.join(live, b"app.db"), b"live data")
        with self.assertRaises(self.script.RunFailed) as raised:
            self.at_backup(self.script.discard_leftovers, os.stat(live), self.progress)
        self.assertIn(".trash/old/a/b/live", str(raised.exception))
        with open(os.path.join(live, b"app.db"), "rb") as kept:
            self.assertEqual(kept.read(), b"live data")

    def test_a_snapshot_holding_the_live_folder_several_levels_down_is_never_moved(self):
        snapshot = self.snapshot("2026-12-01_053000")
        live = os.path.join(snapshot, b"app", b"nested", b"deeper")
        before = self.tree_identity(snapshot)
        with self.assertRaises(self.script.RunFailed) as raised:
            self.at_backup(self.script.remove_tree, b"snapshots/2026-12-01_053000", os.stat(live), self.progress)
        self.assertIn("snapshots/2026-12-01_053000/app/nested/deeper", str(raised.exception))
        self.assertEqual(self.snapshots(), ["2026-12-01_053000"])
        self.assertEqual(self.tree_identity(snapshot), before)

    def test_a_tree_that_is_the_live_folder_is_never_moved(self):
        snapshot = self.snapshot("2026-12-01_053000")
        before = self.tree_identity(snapshot)
        with self.assertRaises(self.script.RunFailed):
            self.at_backup(self.script.remove_tree, b"snapshots/2026-12-01_053000", os.stat(snapshot), self.progress)
        self.assertEqual(self.tree_identity(snapshot), before)


class Retention(unittest.TestCase):
    def setUp(self):
        self.script = load_script()

    def daily(self, first, days):
        start = local(first + " 05:30:00")
        return [self.script.snapshot_name(start + day * 86400) for day in range(days)]

    def test_keeps_seven_daily_and_the_newest_of_each_of_four_weeks(self):
        # 2026-11-20 is a Friday: the names span ISO weeks 47, 48 and 49.
        names = self.daily("2026-11-20", 12)
        prunable = self.script.select_prunable(names, set(), 7, 4)
        self.assertEqual(
            prunable,
            ["2026-11-20_053000", "2026-11-21_053000", "2026-11-23_053000", "2026-11-24_053000"],
        )

    def test_weekly_keep_reaches_back_four_weeks_and_no_further(self):
        names = self.daily("2026-10-01", 60)
        kept = sorted(set(names) - set(self.script.select_prunable(names, set(), 7, 4)))
        # The newest 7 (Monday 2026-11-23 to Sunday 2026-11-29, all of ISO week
        # 48) plus the Sundays that end weeks 45, 46 and 47.
        self.assertEqual(kept[:3], ["2026-11-08_053000", "2026-11-15_053000", "2026-11-22_053000"])
        self.assertEqual(kept[3:], names[-7:])

    def test_a_held_snapshot_is_never_pruned(self):
        names = self.daily("2026-11-20", 12)
        self.assertNotIn("2026-11-20_053000", self.script.select_prunable(names, {"2026-11-20_053000"}, 7, 4))

    def test_fewer_snapshots_than_kept_daily_prunes_nothing(self):
        self.assertEqual(self.script.select_prunable(self.daily("2026-11-20", 6), set(), 7, 4), [])


class Shrink(unittest.TestCase):
    def setUp(self):
        self.script = load_script()
        self.settings = self.script.parse_settings(enabled_environment())

    def findings(self, previous, new):
        return self.script.shrink_findings(previous, new, self.settings)

    def test_whole_tree_below_half_its_entries(self):
        found = self.findings(summary_with(self.script, entries=1000), summary_with(self.script, entries=490))
        self.assertTrue(found.whole_tree)

    def test_whole_tree_at_exactly_half_is_not_a_shrink(self):
        found = self.findings(summary_with(self.script, entries=1000), summary_with(self.script, entries=500))
        self.assertFalse(found.whole_tree)

    def test_whole_tree_below_half_its_bytes(self):
        found = self.findings(summary_with(self.script, size=1000), summary_with(self.script, size=400))
        self.assertTrue(found.whole_tree)

    def test_folder_that_lost_more_than_half(self):
        before = summary_with(self.script, folders={"app": {"entries": 1000, "bytes": 10}})
        after = summary_with(self.script, folders={"app": {"entries": 400, "bytes": 10}})
        self.assertEqual(self.findings(before, after).folders, ["app"])

    def test_a_folder_with_few_entries_that_lost_most_of_its_bytes(self):
        before = summary_with(self.script, folders={"db": {"entries": 4, "bytes": 200 * 2**20}})
        after = summary_with(self.script, folders={"db": {"entries": 4, "bytes": 20 * 2**20}})
        self.assertEqual(self.findings(before, after).folders, ["db"])

    def test_bytes_under_their_own_floor_are_not_checked(self):
        before = summary_with(self.script, folders={"app": {"entries": 900, "bytes": 5 * 2**20}})
        after = summary_with(self.script, folders={"app": {"entries": 900, "bytes": 0}})
        self.assertEqual(self.findings(before, after).folders, [])

    def test_small_folders_are_not_checked(self):
        before = summary_with(self.script, folders={"tiny": {"entries": 30, "bytes": 10}})
        after = summary_with(self.script, folders={"tiny": {"entries": 0, "bytes": 0}})
        self.assertEqual(self.findings(before, after).folders, [])

    def test_a_folder_that_disappeared_counts_as_shrunk_to_nothing(self):
        before = summary_with(self.script, folders={"app": {"entries": 60, "bytes": 10}})
        self.assertEqual(self.findings(before, summary_with(self.script)).folders, ["app"])

    def test_growth_is_not_a_shrink(self):
        before = summary_with(self.script, entries=100, folders={"app": {"entries": 60, "bytes": 10}})
        after = summary_with(self.script, entries=200, folders={"app": {"entries": 90, "bytes": 20}})
        found = self.findings(before, after)
        self.assertEqual((found.folders, found.whole_tree), ([], False))


class StateFile(SnapshotCase):
    def state_path(self):
        return os.path.join(self.backup, b"state.json")

    def load(self):
        return self.at_backup(self.script.load_state)

    def test_saved_state_loads_back(self):
        state = self.script.State(
            holds={"2026-12-01_053000": 1.5},
            unsettled_streaks={os.fsdecode(b"caf\xe9"): 2},
            whole_tree_shrink_until=3.5,
            last_full_snapshot="2026-12-01_053000",
            last_failure="the disk is full",
            last_failure_at=4.5,
        )
        self.at_backup(self.script.save_state, state)
        self.assertEqual(self.load(), state)

    def test_missing_empty_truncated_or_garbled_state_loads_empty_with_a_log_line(self):
        contents = {
            "empty": b"",
            "truncated": b'{"holds": {"2026-12-01_053000": 1.',
            "not json": b"\x00\xffgarbage",
            "wrong shape": b"[1, 2, 3]",
            "wrong types": b'{"holds": "everything"}',
            "wrong types inside": b'{"holds": {"2026-12-01_053000": "soon"}}',
        }
        for why, content in contents.items():
            with self.subTest(why):
                self.script.messages.clear()
                self.write_at(self.state_path(), content)
                self.assertEqual(self.load(), self.script.State())
                self.assertEqual(len(self.script.messages), 1)
                self.assertTrue(self.script.messages[0].startswith("STATE"))
        os.unlink(self.state_path())
        self.script.messages.clear()
        self.assertEqual(self.load(), self.script.State())
        self.assertEqual(len(self.script.messages), 1)

    def test_unknown_fields_are_ignored_and_holds_kept(self):
        # As after a rollback to an older compose file, or a field that was removed.
        self.write_at(self.state_path(), b'{"holds": {"2026-12-01_053000": 1.5}, "colour": "blue"}')
        self.assertEqual(self.load(), self.script.State(holds={"2026-12-01_053000": 1.5}))
        self.assertEqual(self.script.messages, [])

    def test_killed_between_write_and_rename_leaves_the_old_file_whole(self):
        old = self.script.State(holds={"2026-12-01_053000": 1.0})
        self.at_backup(self.script.save_state, old)

        def replace(*args, **kwargs):
            raise Killed

        self.hook(replace=replace, rename=replace)
        with self.assertRaises(Killed):
            self.at_backup(self.script.save_state, self.script.State(last_failure="newer"))
        self.script.os = os
        self.assertEqual(self.load(), old)


class Clock:
    """A settable stand-in for time.time."""

    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class Health(unittest.TestCase):
    def setUp(self):
        self.script = load_script()
        self.settings = self.script.parse_settings(enabled_environment())
        self.now = local("2026-12-03 12:00:00")

    def problems(self, names=("2026-12-03_053000",), state=None, same_filesystem=False, started=None, settings=None):
        return self.script.health_problems(
            self.now,
            list(names),
            state or self.script.State(),
            settings or self.settings,
            same_filesystem,
            self.now - 3600 if started is None else started,
        )

    def test_healthy_after_a_recent_snapshot(self):
        self.assertEqual(self.problems(), [])
        # 30.5 hours old: still inside the 36 hours.
        self.assertEqual(self.problems(names=["2026-12-02_053000"]), [])

    def test_overdue_when_the_newest_snapshot_is_older_than_the_limit(self):
        problems = self.problems(names=["2026-12-01_053000"])
        self.assertEqual(len(problems), 1)
        self.assertIn("2026-12-01_053000", problems[0])
        self.assertIn("36 hours", problems[0])

    def test_no_snapshot_yet_is_only_a_problem_once_the_limit_has_passed_since_start(self):
        self.assertEqual(self.problems(names=[], started=self.now - 3600), [])
        problems = self.problems(names=[], started=self.now - 129_601)
        self.assertEqual(len(problems), 1)
        self.assertIn("no snapshot", problems[0])

    def test_failed_run_stays_a_problem_until_one_succeeds(self):
        state = self.script.State(last_failure="copying app/db failed: disk full", last_failure_at=self.now - 60)
        problems = self.problems(state=state)
        self.assertEqual(len(problems), 1)
        self.assertIn("copying app/db failed: disk full", problems[0])

    def test_backup_on_the_same_filesystem(self):
        problems = self.problems(same_filesystem=True)
        self.assertEqual(len(problems), 1)
        self.assertIn("CONFIG_BACKUP_ROOT", problems[0])

    def test_folder_unsettled_in_three_runs_in_a_row(self):
        state = self.script.State(unsettled_streaks={"app": 3, "media": 2})
        problems = self.problems(state=state)
        self.assertEqual(len(problems), 1)
        self.assertIn("app", problems[0])
        self.assertEqual(self.problems(state=self.script.State(unsettled_streaks={"app": 0})), [])

    def test_whole_tree_shrink_alerts_until_its_time_runs_out(self):
        state = self.script.State(whole_tree_shrink_until=self.now + 60, last_full_snapshot="2026-12-02_053000")
        problems = self.problems(state=state)
        self.assertEqual(len(problems), 1)
        self.assertIn("2026-12-02_053000", problems[0])
        expired = dataclasses.replace(state, whole_tree_shrink_until=self.now - 1)
        self.assertEqual(self.problems(state=expired), [])

    def test_clock_behind_the_newest_snapshot(self):
        # Nothing runs while the clock is behind, so that must not look healthy.
        problems = self.problems(names=["2026-12-04_053000"])
        self.assertEqual(len(problems), 1)
        self.assertIn("clock", problems[0])
        self.assertIn("move 2026-12-04_053000 out of snapshots/", problems[0])

    def test_disabled_is_never_a_problem(self):
        settings = self.script.parse_settings(compose_environment())
        state = self.script.State(last_failure="x", unsettled_streaks={"app": 9})
        self.assertEqual(self.problems([], state, True, self.now - 10**7, settings), [])

    def test_a_problem_reads_the_same_on_every_poll(self):
        # Logging once per problem, and again once a day, relies on this.
        state = self.script.State(
            last_failure="x", unsettled_streaks={"app": 3}, whole_tree_shrink_until=self.now + 7200
        )
        first = self.problems(names=["2026-12-01_053000"], state=state, same_filesystem=True)
        self.now += 3600
        self.assertEqual(self.problems(names=["2026-12-01_053000"], state=state, same_filesystem=True), first)


class RunCase(SnapshotCase):
    """A snapshot case with a fake clock and a deadline file of its own.

    The fake clock is years away from the real one, which sets every file's change
    time (ctime): a run would otherwise see each fixture file as just changed.
    """

    START = "2021-12-03 05:30:00"

    def setUp(self):
        super().setUp()
        self.clock = Clock(local(self.START))
        self.script.time = Patched(time, time=self.clock, monotonic=self.clock, sleep=self.sleeps.append)
        self.script.HEALTH_FILE = os.path.join(self.temporary.name, "healthy-until")

    def deadline_value(self):
        with open(self.script.HEALTH_FILE) as deadline_file:
            return int(deadline_file.read())

    def lines(self, prefix):
        return [message for message in self.script.messages if message.startswith(prefix)]

    def name(self, days=0):
        """The name a run gets that many days after START."""
        return self.script.snapshot_name(local(self.START) + days * 86400)

    def summary_of(self, name):
        with open(self.snapshot(name, b".config-backup.json")) as summary_file:
            return self.script.RunSummary.from_json(summary_file.read())


class RunOnce(RunCase):
    def setUp(self):
        super().setUp()
        self.deadline = self.script.Deadline()
        self.state = self.script.State()

    def run_once(self, healthy=True, backup=None, source=None):
        source_fd = os.open(source or self.source, os.O_RDONLY | os.O_DIRECTORY)
        backup_fd = os.open(backup or self.backup, os.O_RDONLY | os.O_DIRECTORY)
        try:
            self.state = self.script.run_once(self.settings, self.state, source_fd, backup_fd, self.deadline, healthy)
        finally:
            os.close(source_fd)
            os.close(backup_fd)

    def test_a_run_publishes_and_saves_its_state(self):
        self.rich_tree()
        self.run_once()
        self.assertEqual(self.snapshots(), [self.name()])
        self.assertEqual(self.state.last_failure, "")
        self.assertEqual(self.at_backup(self.script.load_state), self.state)
        self.assertEqual(len(self.lines("PUBLISHED")), 1)

    def test_backup_folder_is_made_private_and_leftovers_are_removed_first(self):
        os.chmod(self.backup, 0o755)
        os.makedirs(self.partial(b"stale"))
        os.makedirs(os.path.join(self.backup, b".trash", b"old"))
        self.rich_tree()
        self.run_once()
        self.assertEqual(stat.S_IMODE(os.stat(self.backup).st_mode), 0o700)
        self.assertFalse(os.path.lexists(self.partial()))
        self.assertEqual(os.listdir(os.path.join(self.backup, b".trash")), [])
        self.assertEqual(self.snapshots(), [self.name()])

    def everything_under(self, root):
        return {path: entry for path, entry in manifest(root).items()}

    def assert_refused_and_untouched(self, backup, because="did not make"):
        before = self.everything_under(backup)
        self.run_once(backup=backup)
        self.assertIn(because, self.state.last_failure)
        self.assertIn("new, empty folder", self.state.last_failure)
        self.assertEqual(self.everything_under(backup), before, "nothing may be written to a folder that is not ours")
        self.assertEqual(self.lines("STARTED"), [])
        return self.lines("FAILED")[0]

    def test_a_backup_folder_holding_anything_else_is_refused_and_left_untouched(self):
        self.rich_tree()
        self.write_at(os.path.join(self.backup, b"notes.txt"), b"someone else's")
        os.mkdir(os.path.join(self.backup, b"photos"))
        self.write_at(os.path.join(self.backup, b"x" * 120), b"long name")
        os.mkdir(os.path.join(self.backup, b"zz-fourth"))
        os.chmod(self.backup, 0o755)
        line = self.assert_refused_and_untouched(self.backup)
        self.assertIn("notes.txt", line)
        self.assertIn("photos", line)
        self.assertIn("and 1 more", line)
        self.assertIn("if this folder is already this service's own, remove the listed entries (needs root)", line)
        self.assertNotIn("x" * 60, line, "long names are shortened")
        self.assertEqual(stat.S_IMODE(os.stat(self.backup).st_mode), 0o755)
        # An hour later, still refused, still nothing written.
        self.clock.advance(3600)
        self.assert_refused_and_untouched(self.backup)

    def test_the_config_folder_itself_as_backup_folder_gets_nothing_written_into_it(self):
        self.rich_tree()
        self.assert_refused_and_untouched(self.source, because="CONFIG_BACKUP_ROOT is the config folder itself")

    def test_a_parent_of_the_config_folder_as_backup_folder_gets_nothing_written_into_it(self):
        self.rich_tree()
        self.assert_refused_and_untouched(os.path.dirname(self.source))

    def test_a_backup_folder_that_cannot_be_listed_gets_nothing_written(self):
        self.rich_tree()
        self.write_at(os.path.join(self.backup, b"notes.txt"), b"someone else's")
        backup = os.stat(self.backup).st_ino
        listing = self.script.listing

        def failing_listing(folder_fd):
            if os.fstat(folder_fd).st_ino == backup:
                raise OSError(errno.EIO, "Input/output error")
            return listing(folder_fd)

        self.script.listing = failing_listing
        before = self.everything_under(self.backup)
        self.run_once()
        self.assertIn("reading the backup folder failed", self.state.last_failure)
        self.assertEqual(self.everything_under(self.backup), before)

    def test_a_bug_before_the_folder_is_checked_gets_nothing_written(self):
        self.rich_tree()

        def broken(*args):
            raise ZeroDivisionError("division by zero")

        self.script.check_dedicated = broken
        self.run_once()
        self.assertIn("bug", self.state.last_failure)
        self.assertEqual(os.listdir(self.backup), [])

    def test_a_stop_while_the_folder_is_refused_gets_nothing_written(self):
        self.rich_tree()
        self.at_backup(self.script.save_state, self.script.State(run_started=self.clock() - 60))
        self.write_at(os.path.join(self.backup, b"notes.txt"), b"someone else's")
        self.state = self.at_backup(self.script.load_state)
        before = self.everything_under(self.backup)
        listing = self.script.listing

        def stopped_while_listing(folder_fd):
            self.script.listing = listing
            raise self.script.Stopped("SIGTERM")

        self.script.listing = stopped_while_listing
        with self.assertRaises(self.script.Stopped):
            self.run_once()
        self.assertEqual(self.everything_under(self.backup), before)

    def test_the_folder_may_hold_what_this_service_leaves_there(self):
        self.rich_tree()
        os.makedirs(os.path.join(self.backup, b"snapshots"))
        os.makedirs(self.partial(b"half"))
        os.makedirs(os.path.join(self.backup, b".trash", b"old"))
        self.write_at(os.path.join(self.backup, b"state.json.tmp"), b"half written")
        self.at_backup(self.script.save_state, self.script.State())
        self.run_once()
        self.assertEqual(self.state.last_failure, "")
        self.assertEqual(self.snapshots(), [self.name()])

    def test_the_folder_becomes_private_to_the_service(self):
        self.rich_tree()
        os.chmod(self.backup, 0o755)
        if IS_ROOT:
            os.chown(self.backup, OTHER_UID, OTHER_GID)
        self.run_once()
        info = os.stat(self.backup)
        self.assertEqual(stat.S_IMODE(info.st_mode), 0o700)
        # The service runs as 0:0, so that is root in production.
        self.assertEqual((info.st_uid, info.st_gid), (os.geteuid(), os.getegid()))

    def test_a_config_folder_that_is_one_of_our_own_folders_is_refused_and_nothing_changes(self):
        # As when CONFIG_ROOT is pointed at a snapshot as a quick restore.
        self.rich_tree()
        self.run_once()
        first = self.name()
        os.makedirs(self.partial(b"half"))
        os.makedirs(os.path.join(self.backup, b".trash", b"old"))
        places = {
            f"snapshot {first}": self.snapshot(first),
            "snapshots": os.path.join(self.backup, b"snapshots"),
            ".partial": os.path.join(self.backup, b".partial"),
            ".trash": os.path.join(self.backup, b".trash"),
        }
        for where, live in places.items():
            with self.subTest(where):
                before = self.tree_identity(self.backup)
                self.clock.advance(86400)
                self.run_once(source=live)
                self.assertIn(f"is {where} in the backup folder", self.state.last_failure)
                self.assertIn("never used as the live config folder", self.state.last_failure)
                self.assertEqual(self.tree_identity(self.backup), before)

    def test_an_empty_config_folder_as_the_backup_folder_gets_nothing_written(self):
        self.run_once(backup=self.source)
        self.assertIn("CONFIG_BACKUP_ROOT is the config folder itself", self.state.last_failure)
        self.assertEqual(os.listdir(self.source), [])

    def test_a_live_folder_deep_inside_a_snapshot_stops_the_prune_and_stays_whole(self):
        # CONFIG_ROOT=snapshots/<name>/app is deeper than the start-up check looks.
        self.settings = self.script.parse_settings(
            enabled_environment(MIN_FREE_MB="1", KEEP_DAILY="1", KEEP_WEEKLY="1")
        )
        self.rich_tree()
        self.run_once()
        live = self.snapshot(self.name(), b"app")
        before = self.tree_identity(live)
        self.clock.advance(86400)
        self.run_once(source=live)
        self.assertIn(f"snapshots/{self.name()}/app", self.state.last_failure)
        self.assertIn(self.name(), self.snapshots())
        self.assertEqual(self.tree_identity(live), before)

    def test_a_config_folder_emptied_after_the_checks_is_not_published(self):
        self.rich_tree()
        prepare = self.script.prepare_backup

        def prepare_then_empty(*args):
            names = prepare(*args)
            for name in os.listdir(self.source):
                path = os.path.join(self.source, name)
                if os.path.isdir(path) and not os.path.islink(path):
                    shutil.rmtree(path)
                else:
                    os.unlink(path)
            return names

        self.script.prepare_backup = prepare_then_empty
        self.run_once()
        self.assertIn("the config folder is empty", self.state.last_failure)
        self.assertEqual(self.snapshots(), [])
        self.assertFalse(os.path.lexists(self.partial()))

    def test_failure_is_recorded_then_cleared_by_the_next_success(self):
        self.run_once()  # the source is still empty
        self.assertIn("empty", self.state.last_failure)
        self.assertEqual(self.snapshots(), [])
        self.assertEqual(self.at_backup(self.script.load_state).last_failure, self.state.last_failure)
        self.assertEqual(len(self.lines("FAILED")), 1)
        self.rich_tree()
        self.clock.advance(3600)
        self.run_once()
        self.assertEqual(self.state.last_failure, "")
        self.assertEqual(self.snapshots(), [self.script.snapshot_name(local(self.START) + 3600)])

    def test_a_hold_saved_before_publishing_survives_a_stop(self):
        self.first_night_then_shrink()

        def stopped(*args):
            raise self.script.Stopped("SIGTERM")

        self.script.publish = stopped
        with self.assertRaises(self.script.Stopped):
            self.run_once()
        saved = self.at_backup(self.script.load_state)
        self.assertIn(self.name(), saved.holds)
        self.assertGreater(saved.whole_tree_shrink_until, self.clock())
        self.assertEqual(saved.run_started, 0)
        self.assertEqual(self.snapshots(), [self.name()])

    def test_a_stop_just_after_publishing_still_records_the_success(self):
        self.rich_tree()
        self.state = dataclasses.replace(self.state, last_failure="an earlier attempt failed")

        def stopped(*args):
            raise self.script.Stopped("SIGTERM")

        self.script.describe = stopped  # the first thing after the rename
        with self.assertRaises(self.script.Stopped):
            self.run_once()
        saved = self.at_backup(self.script.load_state)
        self.assertEqual(self.snapshots(), [self.name()])
        self.assertEqual((saved.run_started, saved.last_failure), (0, ""))

    def test_after_a_failure_before_publishing_the_next_attempt_is_an_hour_later(self):
        self.run_once()  # the source is empty
        expected = self.script.local_clock(self.clock() + 3600)
        self.assertTrue(self.lines("FAILED")[0].endswith(f"Next attempt at {expected}"), self.lines("FAILED")[0])

    def test_after_a_failure_once_published_the_next_attempt_is_the_next_scheduled_time(self):
        # Nothing is due again until the next scheduled time, so the line must say so.
        self.settings = self.script.parse_settings(
            enabled_environment(MIN_FREE_MB="1", KEEP_DAILY="1", KEEP_WEEKLY="1")
        )
        self.rich_tree()
        self.run_once()
        self.clock.advance(86400)

        def unwritable(*args):
            raise OSError(errno.EIO, "Input/output error")

        self.script.remove_tree = unwritable
        self.run_once()
        failed = self.lines("FAILED")
        self.assertEqual(len(failed), 1)
        self.assertIn("pruning", failed[0])
        self.assertTrue(failed[0].endswith(f"Next attempt at {self.script.local_clock(local(self.START) + 2 * 86400)}"))

    def test_a_bug_is_recorded_as_a_failure_instead_of_escaping(self):
        self.rich_tree()

        def broken(*args):
            raise ZeroDivisionError("division by zero")

        self.script.build_snapshot = broken
        self.run_once()
        self.assertIn("ZeroDivisionError", self.state.last_failure)
        self.assertIn("bug", self.state.last_failure)

    def test_unsettled_streaks_count_runs_in_a_row_and_reset(self):
        self.rich_tree()
        build = self.script.build_snapshot
        unsettled = [["app"], ["app"], []]

        def build_with_unsettled(*args):
            return dataclasses.replace(build(*args), unsettled=unsettled.pop(0))

        self.script.build_snapshot = build_with_unsettled
        streaks = []
        for _ in range(3):
            self.run_once()
            streaks.append(self.state.unsettled_streaks)
            self.clock.advance(86400)
        self.assertEqual(streaks, [{"app": 1}, {"app": 2}, {}])

    def shrinking_setup(self):
        """One daily and one weekly kept, three-day holds, and a source where app/ is most of the tree."""
        self.settings = self.script.parse_settings(
            enabled_environment(
                MIN_FREE_MB="1",
                SHRINK_MIN_ENTRIES="5",
                KEEP_DAILY="1",
                KEEP_WEEKLY="1",
                HOLD_SECONDS=str(3 * 86400),
                SHRINK_ALERT_SECONDS=str(2 * 86400),
            )
        )
        for number in range(10):
            self.write(b"app/file-%d" % number)
        self.write(b"other/kept.txt")
        self.age()

    def shrink_source(self):
        """Deletes 8 of app's 10 files: app/ and the whole tree both lose more than half."""
        for number in range(8):
            os.unlink(self.source_path(b"app/file-%d" % number))

    def first_night_then_shrink(self):
        self.shrinking_setup()
        self.run_once()
        self.shrink_source()
        self.clock.advance(86400)

    def test_shrink_holds_the_previous_snapshot_until_the_hold_runs_out(self):
        first = self.name()
        self.first_night_then_shrink()
        self.run_once()
        self.assertIn(first, self.state.holds)
        self.assertEqual(self.state.last_full_snapshot, first)
        self.assertEqual(len(self.lines("HELD")), 1)
        self.clock.advance(86400)
        self.run_once()
        # The second night's snapshot went (only one daily and one weekly are kept); the held one stays.
        self.assertEqual(self.snapshots(), [first, self.name(2)])
        self.clock.advance(3 * 86400)
        self.run_once()
        self.assertEqual(self.snapshots(), [self.name(5)])
        self.assertEqual(self.state.holds, {})

    def test_progress_is_reported_while_pruning(self):
        self.first_night_then_shrink()
        for number in range(8):
            self.write(b"app/file-%d" % number)
        self.clock.advance(4 * 86400)
        self.phase = None
        phases = []
        run_progress = self.script.run_progress

        def counted_run_progress(*args):
            progress = run_progress(*args)

            def counted():
                phases.append(self.phase)
                progress()

            return counted

        remove_tree = self.script.remove_tree

        def pruning(*args):
            self.phase = "pruning"
            try:
                return remove_tree(*args)
            finally:
                self.phase = None

        self.script.run_progress = counted_run_progress
        self.script.remove_tree = pruning
        pruned_entries = len(manifest(self.snapshot(self.name())))
        self.run_once()
        self.assertEqual(self.snapshots(), [self.name(5)])
        # The run's own callback, once per entry deleted, so a long prune is not a stall.
        self.assertGreaterEqual(phases.count("pruning"), pruned_entries - 1)

    def test_the_held_line_says_what_shrank_and_since_when(self):
        self.first_night_then_shrink()
        self.run_once()
        held = self.lines("HELD")
        self.assertEqual(len(held), 1)
        self.assertTrue(held[0].endswith("lost more than 50% of its entries or bytes since it was taken"), held[0])

    def test_the_new_snapshots_summary_names_what_shrank(self):
        self.first_night_then_shrink()
        self.run_once()
        summary = self.summary_of(self.name(1))
        self.assertEqual(summary.shrunk_folders, ["app"])
        self.assertTrue(summary.whole_tree_shrunk)
        self.assertEqual(self.summary_of(self.name()).shrunk_folders, [])

    def test_an_unreadable_previous_summary_holds_the_previous_snapshot(self):
        self.rich_tree()
        self.run_once()
        self.write_at(self.snapshot(self.name(), b".config-backup.json"), b"not json")
        self.clock.advance(86400)
        self.run_once()
        self.assertIn(self.name(), self.state.holds)
        self.assertIn("unreadable", self.lines("HELD")[0])
        # A missing comparison is no evidence of a shrink, so no alarm.
        self.assertEqual(self.state.whole_tree_shrink_until, 0)

    def test_the_hold_is_saved_before_the_rename_so_a_kill_there_loses_nothing(self):
        self.first_night_then_shrink()
        second = self.name(1).encode()

        def rename(source, target, **kwargs):
            if target == second:
                raise Killed
            return os.rename(source, target, **kwargs)

        self.hook(rename=rename)
        with self.assertRaises(Killed):
            self.run_once()
        saved = self.at_backup(self.script.load_state)
        self.assertEqual(self.snapshots(), [self.name()])
        self.assertIn(self.name(), saved.holds)
        self.assertEqual(saved.last_full_snapshot, self.name())
        self.assertGreater(saved.whole_tree_shrink_until, self.clock())
        # Nothing has to be undone: with the source refilled, the hold runs out
        # by itself and the held snapshot is pruned like any other.
        self.script.os = os
        for number in range(8):
            self.write(b"app/file-%d" % number)
        self.state = saved
        self.clock.advance(4 * 86400)
        self.run_once()
        self.assertEqual(self.snapshots(), [self.name(5)])
        self.assertEqual(self.state.holds, {})

    def test_a_failed_save_after_publishing_keeps_the_hold(self):
        self.first_night_then_shrink()
        save = self.script.save_state

        def save_failing_after_publish(backup_fd, state):
            # The save after the rename is the only one with no run marker and no failure.
            if not state.run_started and not state.last_failure:
                raise OSError(errno.EIO, "Input/output error")
            save(backup_fd, state)

        self.script.save_state = save_failing_after_publish
        self.run_once()
        self.assertEqual(self.snapshots(), [self.name(), self.name(1)])
        saved = self.at_backup(self.script.load_state)
        self.assertIn(self.name(), saved.holds)
        self.assertGreater(saved.whole_tree_shrink_until, self.clock())
        self.assertIn("after publishing", saved.last_failure)
        self.assertEqual(saved.run_started, 0)

    def test_the_run_is_marked_as_started_in_state_json_before_the_copy(self):
        self.rich_tree()
        marks = []
        build = self.script.build_snapshot

        def build_after_looking(*args):
            marks.append(self.at_backup(self.script.load_state).run_started)
            return build(*args)

        self.script.build_snapshot = build_after_looking
        self.run_once()
        self.assertEqual(marks, [self.clock()])
        self.assertEqual(self.at_backup(self.script.load_state).run_started, 0)

    def test_a_hung_copy_lets_the_deadline_lapse(self):
        self.rich_tree()
        self.deadline.push(self.clock() + 180)

        def hung(*args):
            self.clock.advance(2 * 3600)  # no progress reported all that time
            raise self.script.RunFailed("stand-in for a copy that never came back")

        self.script.build_snapshot = hung
        self.run_once()
        self.assertLess(self.deadline_value(), self.clock())

    def test_progress_moves_the_deadline_but_never_past_the_run_limit(self):
        self.rich_tree()
        start = self.clock()
        seen = []

        def slow(settings, source_fd, backup_fd, previous, progress, now):
            for elapsed in (5400, 10800, 21500):
                self.clock.now = start + elapsed
                progress()
                seen.append(self.deadline_value() - start)
            self.clock.now = start + 21601
            progress()

        self.script.build_snapshot = slow
        self.run_once()
        self.assertEqual(seen, [5400 + 180, 10800 + 180, 21600])
        self.assertIn("MAX_RUN_SECONDS", self.state.last_failure)

    def test_the_run_limit_ignores_the_wall_clock_jumping(self):
        self.rich_tree()
        wall = Clock(self.clock())
        self.script.time = Patched(time, time=wall, monotonic=self.clock, sleep=self.sleeps.append)
        build = self.script.build_snapshot

        def build_while_time_sync_jumps(settings, source_fd, backup_fd, previous, progress, now):
            wall.advance(2 * 86400)
            progress()
            return build(settings, source_fd, backup_fd, previous, progress, now)

        self.script.build_snapshot = build_while_time_sync_jumps
        self.run_once()
        self.assertEqual(self.state.last_failure, "")

    def test_progress_does_not_report_healthy_when_a_problem_was_present(self):
        self.rich_tree()
        self.run_once(healthy=False)
        self.assertEqual(self.snapshots(), [self.name()])
        self.assertFalse(os.path.exists(self.script.HEALTH_FILE))


class Loop(RunCase):
    START = "2021-12-03 04:00:00"

    def setUp(self):
        super().setUp()
        self.rich_tree()
        self.script.same_filesystem = lambda source_fd, backup_fd: False
        self.source_fd = os.open(self.source, os.O_RDONLY | os.O_DIRECTORY)
        self.backup_fd = os.open(self.backup, os.O_RDONLY | os.O_DIRECTORY)
        self.service = self.script.Service(self.settings, self.clock(), self.source_fd, self.backup_fd)

    def tearDown(self):
        os.close(self.source_fd)
        os.close(self.backup_fd)
        super().tearDown()

    def poll(self, after=60, times=1):
        for _ in range(times):
            self.clock.advance(after)
            self.service.poll()

    def restart(self):
        """A new Service on the same folders, as after the container restarted."""
        self.service = self.script.Service(self.settings, self.clock(), self.source_fd, self.backup_fd)

    def cut_short_then_restart(self, interruption):
        finish = self.script.finish_folders

        def cut_short(*args):
            raise interruption("cut short")

        self.script.finish_folders = cut_short
        with self.assertRaises(interruption):
            self.poll(after=900)
        self.assertTrue(os.path.exists(self.partial()))
        self.script.finish_folders = finish
        self.restart()

    def assert_counted_as_failed_then_retried(self):
        interrupted = self.lines("INTERRUPTED")
        self.assertEqual(len(interrupted), 1)
        self.assertIn("mem_limit", interrupted[0])
        # A run outcome is a FAILED or PUBLISHED line; this is neither.
        self.assertEqual(self.lines("FAILED"), [])
        self.assertIn("never finished", self.service.state.last_failure)
        self.assertEqual(self.at_backup(self.script.load_state).run_started, 0)
        self.poll(after=900)
        self.assertEqual(self.snapshots(), [], "the retry waits RETRY_SECONDS, not the startup delay")
        self.assertLess(self.deadline_value(), self.clock(), "unhealthy meanwhile")
        self.poll(after=2700)
        self.assertEqual(len(self.snapshots()), 1)
        self.assertFalse(os.path.lexists(self.partial()))
        self.assertEqual(self.service.state.last_failure, "")

    def test_a_run_killed_part_way_counts_as_failed_and_the_retry_cleans_up(self):
        self.cut_short_then_restart(Killed)
        self.assert_counted_as_failed_then_retried()

    def test_a_run_stopped_part_way_is_not_a_failure_and_waits_only_the_startup_delay(self):
        # SIGTERM, as in a routine redeploy.
        self.cut_short_then_restart(self.script.Stopped)
        self.assertEqual(self.lines("INTERRUPTED"), [])
        self.assertEqual(self.service.state.last_failure, "")
        self.assertEqual(self.at_backup(self.script.load_state).run_started, 0)
        self.poll(after=899)
        self.assertEqual(self.snapshots(), [])
        self.poll(after=1)
        self.assertEqual(len(self.snapshots()), 1)
        self.assertFalse(os.path.lexists(self.partial()))

    def test_a_kill_after_publishing_is_not_a_failed_run(self):
        # Killed between the rename and the state save after it: the run did its job.
        self.service.state = dataclasses.replace(self.service.state, last_failure="an earlier attempt failed")
        publish = self.script.publish

        def publish_then_die(*args):
            publish(*args)
            raise Killed

        self.script.publish = publish_then_die
        with self.assertRaises(Killed):
            self.poll(after=900)
        self.script.publish = publish
        self.assertEqual(self.at_backup(self.script.load_state).run_started, self.clock())
        self.restart()
        self.assertEqual(self.lines("INTERRUPTED"), [])
        self.assertEqual(len(self.lines("COMPLETED")), 1)
        self.assertIn(self.snapshots()[0], self.lines("COMPLETED")[0])
        saved = self.at_backup(self.script.load_state)
        self.assertEqual((saved.run_started, saved.last_failure), (0, ""))
        self.poll()
        self.assertGreater(self.deadline_value(), self.clock(), "healthy")

    def test_a_refused_folder_is_unhealthy_from_the_first_poll_until_it_is_fixed(self):
        notes = self.write_at(os.path.join(self.backup, b"notes.txt"), b"someone else's")
        self.restart()
        self.poll(after=0)
        refused = [line for line in self.lines("UNHEALTHY") if "did not make" in line]
        self.assertEqual(len(refused), 1, "logged at the first poll")
        self.assertFalse(os.path.exists(self.script.HEALTH_FILE), "never reported healthy")
        self.poll(after=900)
        self.assertEqual(len(self.lines("FAILED")), 1)
        self.assertEqual(len(self.lines("UNHEALTHY")), 1, "the failed run repeats the same cause; logged once")
        self.assertFalse(os.path.exists(self.script.HEALTH_FILE))
        os.unlink(notes)
        self.poll()
        self.assertEqual(len(self.snapshots()), 1, "tried at once when the folder is fixed")
        self.poll()
        self.assertGreater(self.deadline_value(), self.clock())

    def test_a_folder_fixed_during_the_startup_delay_still_waits_for_the_delay(self):
        # A redeploy restarts every app at once; a quick fix must not start a copy then.
        notes = self.write_at(os.path.join(self.backup, b"notes.txt"), b"someone else's")
        self.restart()
        self.poll(after=0)
        self.poll(after=60)
        os.unlink(notes)
        self.poll(after=60)
        self.poll(after=60, times=12)
        self.assertEqual(self.snapshots(), [], "nothing before the 15 minutes are up")
        self.poll(after=60)
        self.assertEqual(len(self.snapshots()), 1)

    def test_an_entry_that_comes_and_goes_does_not_bring_a_failed_run_forward(self):
        self.poll(after=900)

        def disk_full(*args):
            raise self.script.RunFailed("the disk is full")

        self.script.build_snapshot = disk_full
        self.poll(after=86400)
        started = len(self.lines("STARTED"))
        flapping = os.path.join(self.backup, b"flap")
        for number in range(10):
            if number % 2 == 0:
                self.write_at(flapping, b"x")
            else:
                os.unlink(flapping)
            self.poll()
        self.assertEqual(len(self.lines("STARTED")), started, "the next attempt stays an hour after the failure")

    def test_a_config_folder_mounted_from_a_snapshot_is_unhealthy_from_the_first_poll(self):
        self.poll(after=900)
        live = os.open(self.snapshot(self.snapshots()[0]), os.O_RDONLY | os.O_DIRECTORY)
        try:
            self.service = self.script.Service(self.settings, self.clock(), live, self.backup_fd)
            self.poll(after=0)
        finally:
            os.close(live)
        self.assertTrue(any("never used as the live config folder" in line for line in self.lines("UNHEALTHY")))

    def test_an_unfinished_run_in_a_folder_that_is_not_ours_writes_nothing_at_start(self):
        self.at_backup(self.script.save_state, self.script.State(run_started=self.clock() - 60))
        self.write_at(os.path.join(self.backup, b"notes.txt"), b"someone else's")
        before = manifest(self.backup)
        self.restart()
        self.assertEqual(manifest(self.backup), before)
        self.assertEqual(self.lines("INTERRUPTED"), [])

    def test_a_kill_while_pruning_is_not_a_failed_run(self):
        self.settings = self.script.parse_settings(
            enabled_environment(MIN_FREE_MB="1", KEEP_DAILY="1", KEEP_WEEKLY="1")
        )
        self.restart()
        self.poll(after=900)
        remove_tree = self.script.remove_tree

        def killed(*args):
            raise Killed

        self.script.remove_tree = killed
        self.clock.advance(86400)
        with self.assertRaises(Killed):
            self.service.poll()
        self.script.remove_tree = remove_tree
        self.restart()
        self.assertEqual(self.lines("INTERRUPTED"), [])
        self.assertEqual(self.service.state.last_failure, "")

    def test_the_first_run_waits_for_the_startup_delay(self):
        self.poll(after=0)
        self.poll(after=899)
        self.assertEqual(self.snapshots(), [])
        self.poll(after=1)
        self.assertEqual(self.snapshots(), ["2021-12-03_041500"])

    def test_after_a_failure_the_next_attempt_waits_the_retry_time(self):
        attempts = []

        def failing(*args):
            attempts.append(self.clock())
            raise self.script.RunFailed("the disk is full")

        self.script.build_snapshot = failing
        self.poll(after=900)
        self.poll(times=59)
        self.assertEqual(len(attempts), 1)
        self.poll()
        self.assertEqual(attempts, [attempts[0], attempts[0] + 3600])

    def test_the_deadline_moves_only_while_nothing_is_wrong(self):
        self.poll(after=900)
        self.assertGreaterEqual(self.deadline_value(), self.clock() + 180)
        self.service.state = dataclasses.replace(self.service.state, last_failure="the disk is full")
        before = self.deadline_value()
        self.poll(times=10)
        self.assertEqual(self.deadline_value(), before)
        self.assertLess(self.deadline_value(), self.clock())

    def test_runs_on_the_same_filesystem_but_reports_unhealthy(self):
        self.script.same_filesystem = lambda source_fd, backup_fd: True
        self.poll(after=900)
        self.assertEqual(self.snapshots(), ["2021-12-03_041500"])
        self.assertFalse(os.path.exists(self.script.HEALTH_FILE))
        self.assertEqual(len(self.lines("UNHEALTHY")), 1)

    def test_a_problem_is_logged_once_then_daily_and_its_end_is_logged(self):
        self.script.same_filesystem = lambda source_fd, backup_fd: True
        self.poll(after=0)
        self.poll(after=3600, times=23)
        self.assertEqual(len(self.lines("UNHEALTHY")), 1)
        self.poll(after=3600)
        self.assertEqual(len(self.lines("UNHEALTHY")), 2)
        self.script.same_filesystem = lambda source_fd, backup_fd: False
        self.poll(times=3)
        self.assertEqual(len(self.lines("HEALTHY")), 1)

    def test_an_unreadable_backup_folder_is_unhealthy_not_fatal(self):
        def unreadable(backup_fd):
            raise OSError(errno.EIO, "Input/output error")

        self.script.list_snapshots = unreadable
        self.poll(after=900, times=3)
        self.assertFalse(os.path.exists(self.script.HEALTH_FILE))
        self.assertEqual(len(self.lines("UNHEALTHY")), 1)
        self.assertIn("backup", self.lines("UNHEALTHY")[0])


class Stopping(unittest.TestCase):
    def setUp(self):
        self.script = load_script()
        # The handlers must not be installed in the test process itself.
        self.script.signal = Patched(signal, signal=lambda *args: None)

    def test_sigterm_raises_so_a_run_stops_at_once(self):
        with self.assertRaises(self.script.Stopped):
            self.script.request_stop(signal.SIGTERM, None)

    def test_main_reports_the_stop_and_returns(self):
        self.script.start = lambda: self.script.request_stop(signal.SIGTERM, None)
        self.script.main()
        self.assertTrue(self.script.messages[-1].startswith("STOPPED"))
        self.assertIn("SIGTERM", self.script.messages[-1])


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
