"""Unit tests for the gluetun-healer script embedded in docker-compose.yaml.

Run: python3 tests/gluetun-healer/unit_test.py   (standard library only)

The script lives inline in the compose file because that file is all Portainer
deploys. These tests pull it out of there, so they always exercise exactly
what ships. run.sh covers the behaviour against real containers; this file
covers the decision logic, including cases that are hard to stage for real.
"""

import http.server
import os
import pathlib
import threading
import time
import types
import unittest

COMPOSE_FILE = pathlib.Path(__file__).resolve().parents[2] / "docker-compose.yaml"
SCRIPT_INDENT = " " * 8

ENVIRONMENT = {
    "READ_API": "read-proxy:2375",
    "WRITE_API": "write-proxy:2375",
    "GLUETUN_CONTAINER": "gluetun",
    "HEAL_LABEL": "gluetun-healer.enable=true",
    "POLL_SECONDS": "15",
    "MAX_ATTEMPTS": "3",
    "ALERT_AFTER_SECONDS": "300",
}

GLUETUN_ID = "a" * 64
EARLIER_GLUETUN_ID = "b" * 64
DEPENDENT_ID = "c" * 64
REPLACEMENT_ID = "d" * 64
UNRELATED_ID = "9" * 64
IMAGE_ID = "sha256:" + "1" * 64


def embedded_script():
    lines = COMPOSE_FILE.read_text().splitlines()
    marker = lines.index('    entrypoint: ["python3", "-u", "-c"]')
    start = lines.index("      - |", marker) + 1
    script = []
    for line in lines[start:]:
        if line.strip() and not line.startswith(SCRIPT_INDENT):
            break
        script.append(line[len(SCRIPT_INDENT) :])
    return "\n".join(script)


def load_healer(allow_recreate=False, recreate_setting=None):
    """Load the script as a module, with logging captured and no real Docker API."""
    os.environ.update(ENVIRONMENT, ALLOW_RECREATE=recreate_setting or ("1" if allow_recreate else "0"))
    module = types.ModuleType("healer")
    exec(compile(embedded_script(), "gluetun-healer", "exec"), module.__dict__)
    module.messages = []
    module.log = module.messages.append
    module.known = {}  # what the fake read API can find, by id or name

    def fake_inspect(reference):
        if reference not in module.known:
            raise module.NotFound(reference)
        return module.known[reference]

    module.inspect = fake_inspect
    return module


def gluetun(started="2026-01-01T10:00:00.5Z", status="running", health="healthy", project="mediaserver"):
    state = {"Status": status, "StartedAt": started}
    if health is not None:
        state["Health"] = {"Status": health}
    return {
        "Id": GLUETUN_ID,
        "Name": "/gluetun",
        "State": state,
        "Config": {"Labels": {"com.docker.compose.project": project}},
    }


def dependent(
    started="2026-01-01T09:00:00Z",
    status="running",
    error="",
    owner=GLUETUN_ID,
    project="mediaserver",
    name="sonarr",
    container_id=DEPENDENT_ID,
):
    return {
        "Id": container_id,
        "Name": "/" + name,
        "Image": IMAGE_ID,
        "State": {"Status": status, "StartedAt": started, "Error": error},
        "Config": {"Image": "example/app:latest", "Labels": {"com.docker.compose.project": project}},
        "HostConfig": {"NetworkMode": f"container:{owner}"},
        "Mounts": [],
    }


class EmbeddedScript(unittest.TestCase):
    def test_has_no_dollar_sign(self):
        # Compose would treat one as a variable reference and change the script.
        self.assertNotIn("$", embedded_script())

    def test_recreate_switch_reads_any_non_zero_value_as_on(self):
        # The write proxy does, so the two must not disagree.
        self.assertTrue(load_healer(recreate_setting="2").ALLOW_RECREATE)
        self.assertTrue(load_healer(recreate_setting="1").ALLOW_RECREATE)
        self.assertFalse(load_healer(recreate_setting="0").ALLOW_RECREATE)


class StartTimeOrder(unittest.TestCase):
    def setUp(self):
        self.healer = load_healer()

    def key(self, stamp):
        return self.healer.started_key({"State": {"StartedAt": stamp}})

    def test_shorter_fraction_is_not_misread_as_later(self):
        # As plain strings "…33.5Z" sorts after "…33.51Z".
        self.assertLess(self.key("2026-01-01T10:00:33.5Z"), self.key("2026-01-01T10:00:33.51Z"))

    def test_missing_fraction(self):
        self.assertLess(self.key("2026-01-01T10:00:33Z"), self.key("2026-01-01T10:00:33.000000001Z"))

    def test_whole_seconds_dominate(self):
        self.assertLess(self.key("2026-01-01T10:00:33.999999999Z"), self.key("2026-01-01T10:00:34Z"))


class NeededAction(unittest.TestCase):
    def setUp(self):
        self.healer = load_healer()

    def test_running_and_started_before_gluetun_needs_a_restart(self):
        action, _ = self.healer.needed_action(dependent(started="2026-01-01T09:59:59Z"), gluetun())
        self.assertEqual(action, "restart")

    def test_running_and_started_after_gluetun_needs_nothing(self):
        self.assertIsNone(self.healer.needed_action(dependent(started="2026-01-01T10:00:01Z"), gluetun()))

    def test_running_through_a_gluetun_restart_needs_a_restart_whatever_the_clock_says(self):
        # The host clock was set back, so the start times alone look fine.
        container = dependent(started="2026-01-01T10:00:01Z")
        action, _ = self.healer.needed_action(container, gluetun(), stranded=True)
        self.assertEqual(action, "restart")

    def test_running_while_gluetun_is_stopped_or_missing_needs_a_restart(self):
        newer = dependent(started="2026-01-01T10:00:01Z")
        self.assertEqual(self.healer.needed_action(newer, gluetun(status="exited"))[0], "restart")
        self.assertEqual(self.healer.needed_action(newer, None)[0], "restart")

    def test_exited_with_a_start_error_needs_a_start(self):
        container = dependent(status="exited", error="cannot join network of a non running container")
        action, _ = self.healer.needed_action(container, gluetun())
        self.assertEqual(action, "start")

    def test_stopped_on_purpose_is_left_stopped(self):
        self.assertIsNone(self.healer.needed_action(dependent(status="exited"), gluetun()))
        self.assertIsNone(self.healer.needed_action(dependent(status="exited"), None))

    def test_restarting_and_paused_containers_are_left_alone(self):
        for status in ("restarting", "paused", "dead", "removing"):
            self.assertIsNone(self.healer.needed_action(dependent(status=status), gluetun()), status)

    def test_container_parked_by_an_interrupted_recreate_is_picked_up_again(self):
        parked = dependent(status="exited", name="app" + self.healer.PARKED_SUFFIX)
        action, _ = self.healer.needed_action(parked, gluetun())
        self.assertEqual(action, "recreate")


class Gate(unittest.TestCase):
    def setUp(self):
        self.healer = load_healer()

    def test_open_when_running_and_healthy(self):
        self.assertIsNone(self.healer.gate_reason(gluetun()))

    def test_open_when_gluetun_has_no_healthcheck(self):
        self.assertIsNone(self.healer.gate_reason(gluetun(health=None)))

    def test_closed_while_starting_unhealthy_stopped_or_missing(self):
        self.assertIn("starting", self.healer.gate_reason(gluetun(health="starting")))
        self.assertIn("unhealthy", self.healer.gate_reason(gluetun(health="unhealthy")))
        self.assertIn("exited", self.healer.gate_reason(gluetun(status="exited")))
        self.assertIn("no container", self.healer.gate_reason(None))


class NetworkOwner(unittest.TestCase):
    def setUp(self):
        self.healer = load_healer()

    def test_current_gluetun_by_id(self):
        self.assertEqual(self.healer.network_owner(dependent(), gluetun()), "current")

    def test_current_gluetun_by_name_or_short_id(self):
        for reference in ("gluetun", GLUETUN_ID[:12]):
            self.healer.known[reference] = gluetun()
            self.assertEqual(self.healer.network_owner(dependent(owner=reference), gluetun()), "current")

    def test_a_container_that_no_longer_exists_is_an_earlier_gluetun(self):
        self.assertEqual(self.healer.network_owner(dependent(owner=EARLIER_GLUETUN_ID), gluetun()), "gone")

    def test_some_other_live_container_is_not_gluetun(self):
        self.healer.known[UNRELATED_ID] = {"Id": UNRELATED_ID}
        self.assertEqual(self.healer.network_owner(dependent(owner=UNRELATED_ID), gluetun()), "other")
        self.assertEqual(self.healer.network_owner(dependent(owner=UNRELATED_ID), None), "other")


class Plan(unittest.TestCase):
    def plan(self, container, allow_recreate=False, gate=None, known=None):
        # One healer per test, so repeated calls share its attempt counters.
        if not hasattr(self, "module"):
            self.module = load_healer(allow_recreate)
            self.module.known.update(known or {})
            self.state = self.module.Healer()
        return self.state.plan(container, gluetun(), gate)

    def test_orphan_is_restarted(self):
        self.assertEqual(self.plan(dependent()), "restart")

    def test_closed_gate_blocks_and_counts_as_pending(self):
        self.assertIsNone(self.plan(dependent(), gate="gluetun is unhealthy"))
        self.assertEqual(self.state.pending, 1)
        self.assertTrue(self.module.messages[-1].startswith("WAITING"))

    def test_label_on_a_container_with_its_own_network_is_ignored(self):
        container = dependent()
        container["HostConfig"]["NetworkMode"] = "bridge"
        self.assertIsNone(self.plan(container))
        self.assertEqual(self.state.pending, 0)

    def test_label_on_a_container_sharing_some_other_network_is_ignored(self):
        # A sidecar of a different VPN container must never be moved onto gluetun.
        container = dependent(owner=UNRELATED_ID, project="otherstack")
        known = {UNRELATED_ID: {"Id": UNRELATED_ID}}
        self.assertIsNone(self.plan(container, allow_recreate=True, known=known))
        self.assertEqual(self.state.pending, 0)
        self.assertTrue(self.module.messages[-1].startswith("IGNORED"))

    def test_same_project_container_tied_to_an_earlier_gluetun_is_left_to_its_deploy(self):
        container = dependent(owner=EARLIER_GLUETUN_ID)
        self.assertIsNone(self.plan(container, allow_recreate=True))
        self.assertEqual(self.state.pending, 1)
        self.assertTrue(self.module.messages[-1].startswith("BLOCKED"))

    def test_other_project_container_tied_to_an_earlier_gluetun_is_blocked_by_default(self):
        container = dependent(owner=EARLIER_GLUETUN_ID, project="otherstack")
        self.assertIsNone(self.plan(container))
        self.assertEqual(self.state.pending, 1)
        self.assertIn("GLUETUN_HEALER_RECREATE=1", self.module.messages[-1])

    def test_other_project_container_is_recreated_when_allowed(self):
        container = dependent(owner=EARLIER_GLUETUN_ID, project="otherstack")
        self.assertEqual(self.plan(container, allow_recreate=True), "recreate")

    def test_container_without_a_compose_project_counts_as_another_project(self):
        container = dependent(owner=EARLIER_GLUETUN_ID)
        container["Config"]["Labels"] = None
        self.assertEqual(self.plan(container, allow_recreate=True), "recreate")

    def test_parked_container_is_not_recreated_while_the_switch_is_off(self):
        parked = dependent(
            status="exited",
            owner=EARLIER_GLUETUN_ID,
            project="otherstack",
            name="app-replaced-by-gluetun-healer",
        )
        self.assertIsNone(self.plan(parked))
        self.assertTrue(self.module.messages[-1].startswith("BLOCKED"))

    def test_attempts_are_capped_per_gluetun_start(self):
        # A container that still looks orphaned after every restart (a clock
        # that jumped, for instance) must not be restarted forever.
        container = dependent()
        results = [self.plan(container) for _ in range(5)]
        self.assertEqual(results, ["restart", "restart", "restart", None, None])
        self.assertEqual(sum(message.startswith("GAVE UP") for message in self.module.messages), 1)
        # Still counted as unrecovered, which is what turns the healer unhealthy.
        self.state.pending = 0
        self.assertIsNone(self.plan(container))
        self.assertEqual(self.state.pending, 1)


class DeadlineFile:
    """Stands in for the file the healthcheck reads."""

    def __init__(self):
        self.written = []

    def __call__(self, *_):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def write(self, text):
        self.written.append(int(text))


class Reconcile(unittest.TestCase):
    """Whole polls, with the Docker API replaced by a small in-memory model."""

    def setUp(self):
        self.healer = load_healer()
        self.containers = {}  # id -> inspect result (None: gone), for labelled containers
        self.gluetun = gluetun()
        self.posts = []
        self.clock = 1_000_000
        self.deadlines = DeadlineFile()
        self.healer.labelled_ids = lambda: list(self.containers)
        self.healer.inspect = self.inspect
        self.healer.api = self.api
        # The script looks these up as globals, so they can be replaced here
        # without touching the real modules.
        self.healer.time = types.SimpleNamespace(time=lambda: self.clock)
        self.healer.open = self.deadlines
        self.state = self.healer.Healer()

    def inspect(self, reference):
        if reference in ("gluetun", GLUETUN_ID) and self.gluetun:
            return self.gluetun
        if self.containers.get(reference) is not None:
            return self.containers[reference]
        raise self.healer.NotFound(reference)

    def api(self, host, method, path, body=None, timeout=30):
        self.posts.append(f"{method} {path}")
        # A restart that works gives the container a start time after gluetun's.
        container_id = path.split("/")[2]
        self.containers[container_id]["State"].update(Status="running", StartedAt="2026-01-01T14:00:00Z")

    def poll(self, times=1):
        for _ in range(times):
            self.clock += 15
            self.state.reconcile()

    def messages(self, prefix):
        return [message for message in self.healer.messages if message.startswith(prefix)]

    def test_orphan_is_restarted_once_then_reported_recovered(self):
        self.containers[DEPENDENT_ID] = dependent()
        self.poll(3)
        self.assertEqual(self.posts, [f"POST /containers/{DEPENDENT_ID}/restart"])
        self.assertEqual(len(self.messages("RECOVERED")), 1)
        self.assertIsNone(self.state.pending_since)

    def test_nothing_is_done_and_nothing_is_recovered_while_the_gate_is_closed(self):
        self.containers[DEPENDENT_ID] = dependent()
        self.gluetun = gluetun(health="unhealthy")
        self.poll(30)
        self.assertEqual(self.posts, [])
        self.assertEqual(self.messages("RECOVERED"), [])
        self.assertEqual(len(self.messages("WAITING")), 1)
        self.assertIsNotNone(self.state.pending_since)

    def test_stopped_gluetun_counts_its_running_dependents_as_unrecovered(self):
        self.containers[DEPENDENT_ID] = dependent(started="2026-01-01T10:30:00Z")
        self.gluetun = gluetun(status="exited")
        self.poll()
        self.assertEqual(self.state.pending, 1)
        self.assertEqual(self.posts, [])

    def test_missing_gluetun_counts_as_unrecovered_even_with_no_dependents(self):
        self.gluetun = None
        self.poll(3)
        self.assertEqual(self.state.pending, 1)
        self.assertEqual(len(self.messages("WAITING")), 1)

    def test_attempt_count_starts_again_when_gluetun_starts_again(self):
        self.containers[DEPENDENT_ID] = dependent()
        self.healer.api = lambda *args, **kwargs: self.posts.append("restart")  # never helps
        self.poll(6)
        self.assertEqual(len(self.posts), 3)
        self.gluetun = gluetun(started="2026-01-01T12:00:00Z")
        self.poll(6)
        self.assertEqual(len(self.posts), 6)

    def test_container_running_through_a_gluetun_restart_is_caught_without_the_clock(self):
        # Its start time is later than gluetun's new one, as after a clock set back.
        self.containers[DEPENDENT_ID] = dependent(started="2026-01-01T13:00:00Z")
        self.poll()
        self.assertEqual(self.posts, [])
        self.gluetun = gluetun(started="2026-01-01T12:00:00Z")
        self.poll()
        self.assertEqual(self.posts, [f"POST /containers/{DEPENDENT_ID}/restart"])
        self.poll(3)
        self.assertEqual(len(self.posts), 1)

    def test_container_that_disappears_between_list_and_inspect_is_skipped(self):
        self.containers[DEPENDENT_ID] = None
        self.poll()
        self.assertEqual(self.state.pending, 0)

    def test_deadline_is_a_few_polls_ahead_when_all_is_well(self):
        self.poll()
        self.assertEqual(self.deadlines.written, [self.clock + 60])

    def test_deadline_stops_moving_once_something_has_waited_too_long(self):
        self.containers[DEPENDENT_ID] = dependent()
        self.gluetun = gluetun(health="unhealthy")
        self.poll()
        first_seen = self.clock
        self.poll(40)
        self.assertEqual(self.deadlines.written[-1], first_seen + 300)
        self.assertLess(self.deadlines.written[-1], self.clock)


class RecreateBody(unittest.TestCase):
    COMPOSE_ANONYMOUS = "e" * 64
    IMAGE_ANONYMOUS = "f" * 64

    def setUp(self):
        self.healer = load_healer(allow_recreate=True)
        self.container = {
            "Config": {
                "Hostname": "abc",
                "Domainname": "",
                "MacAddress": "",
                "Image": "example/app:latest",
                "ExposedPorts": {"6969/tcp": {}},
                "Env": ["MARKER=kept"],
                "Labels": {"keep": "me"},
                "Volumes": {"/image-anonymous": {}},
            },
            "HostConfig": {
                "NetworkMode": f"container:{EARLIER_GLUETUN_ID}",
                "Binds": ["/host/path:/bound:ro", "named:/named"],
                "Mounts": [
                    {"Type": "volume", "Source": "declared", "Target": "/declared"},
                    # How Compose asks for an anonymous volume: no Source.
                    {"Type": "volume", "Target": "/compose-anonymous"},
                    {"Type": "tmpfs", "Target": "/scratch"},
                ],
                "RestartPolicy": {"Name": "unless-stopped"},
            },
            "Mounts": [
                {"Type": "bind", "Source": "/host/path", "Destination": "/bound", "RW": False},
                {"Type": "volume", "Name": "named", "Destination": "/named", "RW": True},
                {"Type": "volume", "Name": "declared", "Destination": "/declared", "RW": True},
                {"Type": "volume", "Name": self.COMPOSE_ANONYMOUS, "Destination": "/compose-anonymous"},
                {"Type": "volume", "Name": self.IMAGE_ANONYMOUS, "Destination": "/image-anonymous"},
            ],
        }
        self.body = self.healer.recreate_body(self.container, GLUETUN_ID)

    def test_points_at_the_current_gluetun(self):
        self.assertEqual(self.body["HostConfig"]["NetworkMode"], f"container:{GLUETUN_ID}")

    def test_drops_fields_docker_refuses_on_a_borrowed_network(self):
        for refused in ("Hostname", "Domainname", "ExposedPorts", "MacAddress"):
            self.assertNotIn(refused, self.body)

    def test_keeps_everything_else(self):
        self.assertEqual(self.body["Env"], ["MARKER=kept"])
        self.assertEqual(self.body["Labels"], {"keep": "me"})
        self.assertEqual(self.body["Image"], "example/app:latest")
        self.assertEqual(self.body["HostConfig"]["RestartPolicy"], {"Name": "unless-stopped"})

    def test_anonymous_volume_requested_by_compose_keeps_using_the_same_volume(self):
        self.assertEqual(
            self.body["HostConfig"]["Mounts"],
            [
                {"Type": "volume", "Source": "declared", "Target": "/declared"},
                {"Type": "volume", "Source": self.COMPOSE_ANONYMOUS, "Target": "/compose-anonymous"},
                {"Type": "tmpfs", "Target": "/scratch"},
            ],
        )

    def test_anonymous_volume_declared_by_the_image_is_carried_over_and_nothing_twice(self):
        self.assertEqual(
            self.body["HostConfig"]["Binds"],
            ["/host/path:/bound:ro", "named:/named", f"{self.IMAGE_ANONYMOUS}:/image-anonymous"],
        )

    def test_does_not_change_the_inspected_container(self):
        host_config = self.container["HostConfig"]
        self.assertEqual(host_config["NetworkMode"], f"container:{EARLIER_GLUETUN_ID}")
        self.assertEqual(len(host_config["Binds"]), 2)
        self.assertNotIn("Source", host_config["Mounts"][1])


class Killed(BaseException):
    """The healer being killed part-way through a recreate."""


class Recreate(unittest.TestCase):
    """The order of Docker calls, with the API replaced by a recorder."""

    PARKED = "app-replaced-by-gluetun-healer"

    def setUp(self):
        self.healer = load_healer(allow_recreate=True)
        self.calls = []
        self.failing = set()  # "METHOD /path" prefixes the write API refuses
        self.replacement_image = IMAGE_ID
        self.killed_after = None  # number of write calls that still go through
        self.healer.api = self.fake_api

    def fake_api(self, host, method, path, body=None, timeout=30):
        if self.killed_after is not None and len(self.calls) >= self.killed_after:
            raise Killed
        call = f"{method} {path}"
        self.calls.append(call)
        if any(call.startswith(prefix) for prefix in self.failing):
            raise self.healer.ApiError(call)
        if path.startswith("/containers/create"):
            self.healer.known[REPLACEMENT_ID] = self.replacement()
            return {"Id": REPLACEMENT_ID}
        return None

    def replacement(self, labels=None, name="app"):
        container = dependent(owner=GLUETUN_ID, project="otherstack", name=name, container_id=REPLACEMENT_ID)
        container["Image"] = self.replacement_image
        if labels is not None:
            container["Config"]["Labels"] = labels
        return container

    def original(self, name="app"):
        return dependent(owner=EARLIER_GLUETUN_ID, project="otherstack", name=name)

    def test_parks_the_old_container_stops_it_then_replaces_it(self):
        self.healer.recreate(self.original(), GLUETUN_ID)
        self.assertEqual(
            self.calls,
            [
                f"POST /containers/{DEPENDENT_ID}/rename?name={self.PARKED}",
                f"POST /containers/{DEPENDENT_ID}/stop",
                "POST /containers/create?name=app",
                f"POST /containers/{REPLACEMENT_ID}/start",
                f"DELETE /containers/{DEPENDENT_ID}?force=1",
            ],
        )

    def test_being_killed_at_any_step_leaves_a_state_the_next_poll_acts_on(self):
        # Never an exited container under its normal name with no start error:
        # that would look like one that was stopped on purpose and be forgotten.
        for step in range(5):
            with self.subTest(killed_after_calls=step):
                self.setUp()
                self.killed_after = step
                with self.assertRaises(Killed):
                    self.healer.recreate(self.original(), GLUETUN_ID)
                renamed = any("/rename" in call for call in self.calls)
                stopped = any(call.endswith("/stop") for call in self.calls)
                survivor = self.original(self.PARKED if renamed else "app")
                survivor["State"]["Status"] = "exited" if stopped else "running"
                self.assertIsNotNone(self.healer.needed_action(survivor, gluetun()))

    def test_resumes_when_interrupted_before_the_replacement_was_created(self):
        self.healer.recreate(self.original(self.PARKED), GLUETUN_ID)
        self.assertEqual(
            self.calls,
            [
                f"POST /containers/{DEPENDENT_ID}/stop",
                "POST /containers/create?name=app",
                f"POST /containers/{REPLACEMENT_ID}/start",
                f"DELETE /containers/{DEPENDENT_ID}?force=1",
            ],
        )

    def test_resumes_when_interrupted_after_the_replacement_was_created(self):
        self.healer.known["app"] = self.replacement()
        self.healer.recreate(self.original(self.PARKED), GLUETUN_ID)
        self.assertEqual(
            self.calls,
            [
                f"POST /containers/{DEPENDENT_ID}/stop",
                f"POST /containers/{REPLACEMENT_ID}/start",
                f"DELETE /containers/{DEPENDENT_ID}?force=1",
            ],
        )

    def test_never_adopts_or_deletes_an_unrelated_container_that_has_the_name(self):
        strangers = {
            "different labels": self.replacement(labels={"someone": "else"}),
            "matched by id prefix only": self.replacement(name="apple"),
        }
        for why, stranger in strangers.items():
            with self.subTest(why):
                self.calls.clear()
                self.healer.known["app"] = stranger
                with self.assertRaises(self.healer.ApiError):
                    self.healer.recreate(self.original(self.PARKED), GLUETUN_ID)
                self.assertEqual(self.calls, [f"POST /containers/{DEPENDENT_ID}/stop"])

    def test_does_not_delete_an_adopted_replacement_that_will_not_start(self):
        self.healer.known["app"] = self.replacement()
        self.failing.add(f"POST /containers/{REPLACEMENT_ID}/start")
        with self.assertRaises(self.healer.ApiError):
            self.healer.recreate(self.original(self.PARKED), GLUETUN_ID)
        self.assertFalse(any(call.startswith("DELETE") for call in self.calls))

    def test_puts_the_original_back_when_the_replacement_cannot_be_created(self):
        self.failing.add("POST /containers/create")
        with self.assertRaises(self.healer.ApiError):
            self.healer.recreate(self.original(), GLUETUN_ID)
        self.assertEqual(
            self.calls[2:],
            [
                "POST /containers/create?name=app",
                f"POST /containers/{DEPENDENT_ID}/start",
                f"POST /containers/{DEPENDENT_ID}/rename?name=app",
            ],
        )

    def test_removes_a_replacement_that_will_not_start_and_keeps_the_original(self):
        self.failing.add(f"POST /containers/{REPLACEMENT_ID}/start")
        with self.assertRaises(self.healer.ApiError):
            self.healer.recreate(self.original(), GLUETUN_ID)
        self.assertEqual(
            self.calls[3:],
            [
                f"POST /containers/{REPLACEMENT_ID}/start",
                f"DELETE /containers/{REPLACEMENT_ID}?force=1",
                f"POST /containers/{DEPENDENT_ID}/start",
                f"POST /containers/{DEPENDENT_ID}/rename?name=app",
            ],
        )
        self.assertNotIn(f"DELETE /containers/{DEPENDENT_ID}?force=1", self.calls)

    def test_refuses_when_the_image_tag_has_moved_to_a_different_image(self):
        self.replacement_image = "sha256:" + "2" * 64
        with self.assertRaises(self.healer.ApiError):
            self.healer.recreate(self.original(), GLUETUN_ID)
        self.assertNotIn(f"POST /containers/{REPLACEMENT_ID}/start", self.calls)
        self.assertIn(f"DELETE /containers/{REPLACEMENT_ID}?force=1", self.calls)
        self.assertNotIn(f"DELETE /containers/{DEPENDENT_ID}?force=1", self.calls)

    def test_no_delete_ever_asks_for_volumes_to_be_removed(self):
        self.healer.recreate(self.original(), GLUETUN_ID)
        self.assertFalse(any("v=1" in call for call in self.calls))


class Api(unittest.TestCase):
    """The HTTP helper against a real local server."""

    ANSWERS = {
        "/ok": (200, b'{"Id": "abc"}'),
        "/empty": (204, b""),
        "/missing": (404, b'{"message": "No such container: x"}'),
        "/refused": (403, b"<html><body><h1>403 Forbidden</h1>\nRequest forbidden</body></html>"),
        "/garbage": (200, b"<html>not json</html>"),
    }

    @classmethod
    def setUpClass(cls):
        class Handler(http.server.BaseHTTPRequestHandler):
            def answer(self):
                status, body = cls.ANSWERS[self.path]
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = answer

            def log_message(self, *_):
                pass

        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.host = f"127.0.0.1:{cls.server.server_port}"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.healer = load_healer()

    def test_returns_decoded_json(self):
        self.assertEqual(self.healer.api(self.host, "GET", "/ok"), {"Id": "abc"})

    def test_empty_answer_is_none(self):
        self.assertIsNone(self.healer.api(self.host, "POST", "/empty"))

    def test_404_is_not_found(self):
        with self.assertRaises(self.healer.NotFound):
            self.healer.api(self.host, "GET", "/missing")

    def test_proxy_refusal_is_an_error_with_a_short_one_line_detail(self):
        with self.assertRaises(self.healer.ApiError) as raised:
            self.healer.api(self.host, "POST", "/refused")
        self.assertNotIsInstance(raised.exception, self.healer.NotFound)
        self.assertIn("403", str(raised.exception))
        self.assertNotIn("\n", str(raised.exception))

    def test_answer_that_is_not_json_is_an_error(self):
        with self.assertRaises(self.healer.ApiError):
            self.healer.api(self.host, "GET", "/garbage")

    def test_unreachable_host_is_an_error_not_a_crash(self):
        started = time.monotonic()
        with self.assertRaises(self.healer.ApiError):
            self.healer.api("127.0.0.1:1", "GET", "/ok", timeout=2)
        self.assertLess(time.monotonic() - started, 5)


if __name__ == "__main__":
    unittest.main()
