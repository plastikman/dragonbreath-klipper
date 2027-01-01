"""DragonBreath API v2 transport tests (stdlib only)."""

import collections
import json
import os
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import dragonbreath  # noqa: E402


def _wait_until(pred, timeout=8.0, interval=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(interval)
    return pred()


class _MockDevice:
    def __init__(self):
        self.command_delay = 0.0
        self.state_delay = 0.0
        self.command_fail_times = 0
        self.lose_next_power_on_reply = False
        self.state_fail_times = 0
        self.drop_commands = False
        self.cut_off_commands = False
        self.live_events = False
        self.replies = {}
        self.external_after_command_failure = False
        self.reject_next_power_on = False
        self.omit_lease_id = False
        self.lease_counter = 0
        self.active_lease_id = None
        self._requests = []
        self._lock = threading.Lock()
        self.state = self._new_state()

    def _new_state(self):
        return {
            "api_version": 2,
            "device_id": "dragonbreath-test",
            "boot_id": "0123456789abcdef0123456789abcdef",
            "firmware": "test",
            "state_revision": 1,
            "mode": "off",
            "source": "boot",
            "target": {
                "requested_c": 0.0,
                "effective_c": 0.0,
                "maximum_c": 70.0,
            },
            "heater": {"demand": False, "output": False},
            "fan": {
                "requested_percent": 100,
                "effective_percent": 0,
                "reason": "off",
            },
            "sensors": {
                "chamber": {"temperature_c": 24.0, "status": "ok"},
                "ptc": {"temperature_c": 25.0, "status": "ok"},
            },
            "environment": {
                "moonraker_connected": True,
                "bed_temperature_c": 60.0,
                "auto_engaged": False,
                "auto_bed_threshold_c": 100.0,
            },
            "drying": {"active": False, "remaining_seconds": 0},
            "control": {
                "lease": {
                    "active": False,
                    "owner": None,
                    "expires_in_ms": 0,
                }
            },
            "safety": {
                "fault_latched": False,
                "inhibited": False,
                "reason": None,
            },
        }

    def record(self, method, path, body=None):
        with self._lock:
            self._requests.append((method, path, body))

    def requests(self, method=None, path=None):
        with self._lock:
            return [
                item for item in self._requests
                if (method is None or item[0] == method)
                and (path is None or item[1] == path)
            ]

    def snapshot(self):
        with self._lock:
            return json.loads(json.dumps(self.state))

    def external_off(self, source="button"):
        with self._lock:
            self.state["state_revision"] += 1
            self.state["mode"] = "off"
            self.state["source"] = source
            self.state["target"]["requested_c"] = 0.0
            self.state["target"]["effective_c"] = 0.0
            self.state["heater"] = {"demand": False, "output": False}
            self.active_lease_id = None
            self.state["control"]["lease"] = {
                "active": False, "owner": None, "expires_in_ms": 0,
            }

    def handle_command(self, body):
        with self._lock:
            if self.command_fail_times:
                self.command_fail_times -= 1
                if self.external_after_command_failure:
                    self.external_after_command_failure = False
                    self.external_off_locked("button")
                return 500, {"error": "temporary"}
            command = body["command"]["name"]
            if command == "power_on" and self.reject_next_power_on:
                self.reject_next_power_on = False
                self.external_off_locked("button")
                return 409, {
                    "ok": False,
                    "error": "revision_conflict",
                    "state": json.loads(json.dumps(self.state)),
                }
            # `off` and `filter` are ungated in the firmware (safe, revision-free).
            if command not in ("off", "filter") and \
                    body.get("expected_revision") != self.state["state_revision"]:
                return 409, {
                    "ok": False,
                    "error": "revision_conflict",
                    "state": json.loads(json.dumps(self.state)),
                }
            self.state["state_revision"] += 1
            self.state["source"] = "klipper"
            if command == "filter":
                pct = int(body["command"].get("percent", 0))
                self.state["fan"]["requested_percent"] = pct
                self.state["fan"]["effective_percent"] = pct
                self.state["fan"]["reason"] = "requested" if pct else "off"
                return 200, {
                    "ok": True,
                    "request_id": body["request_id"],
                    "state": json.loads(json.dumps(self.state)),
                }
            if command == "power_on":
                target = float(body["command"]["target_c"])
                self.lease_counter += 1
                lease_id = ("%032x" % self.lease_counter)[-32:]
                self.active_lease_id = lease_id
                self.state["mode"] = "power_on"
                self.state["target"]["requested_c"] = target
                self.state["target"]["effective_c"] = target
                self.state["heater"] = {"demand": True, "output": True}
                self.state["control"]["lease"] = {
                    "active": True,
                    "owner": body["actor"]["id"],
                    "expires_in_ms": 300000,
                }
            else:
                self.external_off_locked("klipper", increment=False)
            response = {
                "ok": True,
                "request_id": body["request_id"],
                "state": json.loads(json.dumps(self.state)),
            }
            if command == "power_on" and not self.omit_lease_id:
                response["lease_id"] = self.active_lease_id
            return 200, response

    def external_off_locked(self, source, increment=True):
        if increment:
            self.state["state_revision"] += 1
        self.state["mode"] = "off"
        self.state["source"] = source
        self.state["target"]["requested_c"] = 0.0
        self.state["target"]["effective_c"] = 0.0
        self.state["heater"] = {"demand": False, "output": False}
        self.active_lease_id = None
        self.state["control"]["lease"] = {
            "active": False, "owner": None, "expires_in_ms": 0,
        }

    def lease_matches(self, lease_id):
        with self._lock:
            return self.active_lease_id is not None \
                and self.active_lease_id == lease_id


def _make_handler(dev):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _json(self, status, body):
            raw = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            dev.record("GET", self.path)
            if self.path == "/api/v2/info":
                self._json(200, {
                    "api_version": 2,
                    "device_id": "dragonbreath-test",
                    "boot_id": dev.state["boot_id"],
                    "firmware": "test",
                })
            elif self.path == "/api/v2/state":
                if dev.state_delay:
                    time.sleep(dev.state_delay)
                if dev.state_fail_times:
                    dev.state_fail_times -= 1
                    self.close_connection = True
                    return
                self._json(200, dev.snapshot())
            elif self.path == "/api/v2/events":
                if dev.live_events:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    try:
                        while dev.live_events:
                            self.wfile.write(b"data: " + json.dumps(
                                dev.snapshot()).encode() + b"\n\n")
                            self.wfile.flush()
                            time.sleep(0.05)
                    except OSError:
                        pass
                    self.close_connection = True
                    return
                # Force the transport's documented serialized polling fallback.
                self._json(503, {"error": "busy"})
            else:
                self.send_error(404)

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length) or b"{}")
            dev.record("POST", self.path, body)
            if self.path == "/api/v2/command":
                if dev.command_delay:
                    time.sleep(dev.command_delay)
                if dev.cut_off_commands:
                    self.send_response(409)
                    self.send_header("Content-Length", "100")
                    self.end_headers()
                    self.close_connection = True
                    return
                if dev.drop_commands:
                    self.close_connection = True
                    return
                # Like the firmware: a repeated request_id gets the first answer,
                # but only while nothing else has changed the state. OFF and
                # filter are simply carried out again.
                if body["request_id"] in dev.replies:
                    status, response = dev.replies[body["request_id"]]
                    state = dev.snapshot()
                    if (response["state"]["state_revision"]
                            != state["state_revision"]):
                        status, response = 409, {
                            "ok": False,
                            "error": "revision_conflict",
                            "state": state,
                        }
                else:
                    status, response = dev.handle_command(body)
                    if (status == 200 and body["command"]["name"]
                            not in ("off", "filter")):
                        dev.replies[body["request_id"]] = (status, response)
                        if (body["command"]["name"] == "power_on"
                                and dev.lose_next_power_on_reply):
                            dev.lose_next_power_on_reply = False
                            self.close_connection = True
                            return
                self._json(status, response)
            elif self.path == "/api/v2/heartbeat":
                state = dev.snapshot()
                lease = state["control"]["lease"]
                if lease["active"] and dev.lease_matches(body.get("lease_id")):
                    self._json(200, {
                        "ok": True,
                        "state_revision": state["state_revision"],
                        "expires_in_ms": 300000,
                    })
                else:
                    self._json(409, {
                        "ok": False,
                        "error": "stale_lease",
                        "state": state,
                    })
            else:
                self.send_error(404)

    return Handler


class ApiV2TransportTest(unittest.TestCase):
    def setUp(self):
        self.dev = _MockDevice()
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), _make_handler(self.dev))
        self.host, self.port = self.server.server_address
        self.server_thread = threading.Thread(
            target=self.server.serve_forever, daemon=True)
        self.server_thread.start()
        self.transports = []

    def tearDown(self):
        for transport in self.transports:
            transport.stop()
        self.server.shutdown()
        self.server.server_close()

    def transport(self, poll=0.05, on_message=None, on_disconnect=None):
        transport = dragonbreath._DragonBreathHTTP(
            self.host, self.port, "web",
            on_message or (lambda state: None),
            on_disconnect or (lambda: None),
            poll)
        self.transports.append(transport)
        return transport

    def wait_initial_off(self, transport):
        transport.start()
        self.assertTrue(_wait_until(
            lambda: transport._applied_target == 0.0, timeout=5.0))

    def power_commands(self):
        return [
            body for _, _, body in
            self.dev.requests("POST", "/api/v2/command")
            if body["command"]["name"] == "power_on"
        ]

    def filter_commands(self):
        return [
            body for _, _, body in
            self.dev.requests("POST", "/api/v2/command")
            if body["command"]["name"] == "filter"
        ]

    def test_filter_fan_on_off_revision_free_and_idempotent(self):
        transport = self.transport()
        self.wait_initial_off(transport)
        # No spurious filter command on a fresh connect (desired fan == 0).
        time.sleep(0.15)
        self.assertEqual([], self.filter_commands())
        # Turn the blower on: one filter{100}, carrying NO expected_revision
        # (the firmware treats filter as safe/ungated).
        transport.set_fan(100)
        self.assertTrue(_wait_until(
            lambda: any(b["command"].get("percent") == 100
                        for b in self.filter_commands()), timeout=5.0))
        for b in self.filter_commands():
            self.assertNotIn("expected_revision", b)
        # Idempotent: repeating the same intent does not re-send.
        transport.set_fan(100)
        time.sleep(0.2)
        self.assertEqual(1, len([b for b in self.filter_commands()
                                 if b["command"].get("percent") == 100]))
        # Turn it off and confirm the device state followed.
        transport.set_fan(0)
        self.assertTrue(_wait_until(
            lambda: self.dev.state["fan"]["requested_percent"] == 0
                    and any(b["command"].get("percent") == 0
                            for b in self.filter_commands()), timeout=5.0))

    def test_set_target_is_nonblocking(self):
        transport = self.transport()
        self.wait_initial_off(transport)
        self.dev.command_delay = 3.0
        started = time.monotonic()
        transport.set_target(60.0)
        self.assertLess(time.monotonic() - started, 0.05)
        self.assertTrue(_wait_until(
            lambda: bool(self.power_commands()), timeout=5.0))

    def test_state_is_polled_and_delivered(self):
        messages = []
        transport = self.transport(on_message=messages.append)
        transport.start()
        self.assertTrue(_wait_until(
            lambda: any(m.get("temperature") == 24.0 for m in messages),
            timeout=5.0))

    def test_busy_sse_backs_off_while_state_polling_continues(self):
        transport = self.transport(poll=0.05)
        transport.start()
        self.assertTrue(_wait_until(
            lambda: len(self.dev.requests("GET", "/api/v2/events")) >= 2,
            timeout=2.0))
        time.sleep(1.25)
        event_requests = len(
            self.dev.requests("GET", "/api/v2/events"))
        state_requests = len(
            self.dev.requests("GET", "/api/v2/state"))
        self.assertLessEqual(event_requests, 3)
        self.assertGreater(state_requests, event_requests)

    def test_stop_interrupts_sse_backoff(self):
        transport = self.transport(poll=0.05)
        transport.start()
        self.assertTrue(_wait_until(
            lambda: len(self.dev.requests("GET", "/api/v2/events")) >= 2,
            timeout=2.0))
        transport.stop()
        transport._event_thread.join(timeout=0.5)
        self.assertFalse(transport._event_thread.is_alive())

    def test_retry_reuses_request_id(self):
        transport = self.transport()
        self.wait_initial_off(transport)
        self.dev.command_fail_times = 3
        transport.set_target(45.0)
        self.assertTrue(_wait_until(
            lambda: transport._applied_target == 45.0, timeout=8.0))
        commands = self.power_commands()
        self.assertGreaterEqual(len(commands), 4)
        self.assertEqual(1, len({body["request_id"] for body in commands}))

    def test_heartbeat_carries_exact_device_lease(self):
        transport = self.transport()
        self.wait_initial_off(transport)
        transport.set_target(50.0)
        self.assertTrue(_wait_until(
            lambda: bool(self.dev.requests(
                "POST", "/api/v2/heartbeat")), timeout=5.0))
        heartbeat = self.dev.requests(
            "POST", "/api/v2/heartbeat")[-1][2]
        self.assertEqual(
            self.dev.active_lease_id, heartbeat["lease_id"])
        self.assertEqual(32, len(heartbeat["lease_id"]))
        self.assertNotIn(
            "id", self.dev.snapshot()["control"]["lease"])

    def _short_heartbeats(self):
        saved = dragonbreath.HEARTBEAT_INTERVAL
        dragonbreath.HEARTBEAT_INTERVAL = 0.0
        self.addCleanup(setattr, dragonbreath, "HEARTBEAT_INTERVAL", saved)

    def test_lost_power_on_reply_keeps_control(self):
        # The device takes a new target and issues a new lease, but its reply is
        # lost. The next heartbeat must not go out with the superseded lease.
        self._short_heartbeats()
        messages = []
        transport = self.transport(on_message=messages.append)
        self.wait_initial_off(transport)
        transport.set_target(53.0)
        self.assertTrue(_wait_until(
            lambda: transport._applied_target == 53.0, timeout=5.0))
        self.dev.lose_next_power_on_reply = True
        transport.set_target(51.0)
        self.assertTrue(_wait_until(
            lambda: transport._applied_target == 51.0, timeout=5.0))
        time.sleep(0.3)
        self.assertEqual(51.0, transport._desired_target)
        self.assertEqual(self.dev.active_lease_id, transport._lease_id)
        self.assertFalse(any(m.get("countermanded") for m in messages))
        self.assertFalse(any(m.get("protocol_error") for m in messages))

    def test_short_outage_is_not_a_disconnect(self):
        saved = dragonbreath.DISCONNECT_AFTER_SECONDS
        dragonbreath.DISCONNECT_AFTER_SECONDS = 0.5
        self.addCleanup(
            setattr, dragonbreath, "DISCONNECT_AFTER_SECONDS", saved)
        lost = []
        transport = self.transport(on_disconnect=lambda: lost.append(1))
        self.wait_initial_off(transport)
        self.dev.state_fail_times = 1
        self.assertTrue(_wait_until(
            lambda: self.dev.state_fail_times == 0, timeout=5.0))
        time.sleep(0.3)
        self.assertEqual([], lost)
        # Failing for longer than the limit is still reported.
        self.dev.state_fail_times = 1000
        self.assertTrue(_wait_until(lambda: bool(lost), timeout=5.0))

    def test_separate_lost_requests_are_not_added_up(self):
        self._short_disconnect_limit(0.5)
        lost = []
        transport = self.transport(on_disconnect=lambda: lost.append(1))
        self.wait_initial_off(transport)
        for _ in range(2):
            self.dev.state_fail_times = 1
            time.sleep(0.8)
        self.assertEqual([], lost)

    def test_failing_commands_are_a_disconnect(self):
        # The command paths catch transport errors themselves. Reading the state
        # still works here, and must not restart the time limit.
        saved = dragonbreath.DISCONNECT_AFTER_SECONDS
        dragonbreath.DISCONNECT_AFTER_SECONDS = 0.5
        self.addCleanup(
            setattr, dragonbreath, "DISCONNECT_AFTER_SECONDS", saved)
        for name, send in (
                ("target", lambda t: t.set_target(50.0)),
                ("fan", lambda t: t.set_fan(40)),
                ("queued command", lambda t: t.reset_fault())):
            with self.subTest(name):
                lost = []
                self.dev.drop_commands = False
                transport = self.transport(
                    on_disconnect=lambda: lost.append(time.monotonic()))
                self.wait_initial_off(transport)
                self.dev.drop_commands = True
                started = time.monotonic()
                send(transport)
                self.assertTrue(_wait_until(lambda: bool(lost), timeout=5.0))
                self.assertGreaterEqual(lost[0] - started, 0.4)
                # Once commands get through again, no more is reported.
                self.dev.drop_commands = False
                self.assertTrue(_wait_until(
                    lambda: not transport._cmd_queue
                    and transport._applied_seq == transport._intent_seq
                    and transport._last_sent_fan == transport._desired_fan,
                    timeout=5.0))
                time.sleep(0.3)
                count = len(lost)
                time.sleep(0.6)
                self.assertEqual(count, len(lost))
                transport.stop()

    def _short_disconnect_limit(self, seconds=0.5):
        saved = dragonbreath.DISCONNECT_AFTER_SECONDS
        dragonbreath.DISCONNECT_AFTER_SECONDS = seconds
        self.addCleanup(
            setattr, dragonbreath, "DISCONNECT_AFTER_SECONDS", saved)

    def _heat_to(self, transport, target):
        self.wait_initial_off(transport)
        transport.set_target(target)
        self.assertTrue(_wait_until(
            lambda: transport._applied_target == target, timeout=5.0))

    def test_live_events_do_not_undo_a_disconnect(self):
        self._short_disconnect_limit()
        self.dev.live_events = True
        self.addCleanup(setattr, self.dev, "live_events", False)
        module = dragonbreath.DragonBreath.__new__(dragonbreath.DragonBreath)
        module._state_queue = collections.deque()
        module._sensor = None
        module._lookup_heater_target = lambda: None
        module.target = 0.
        module.is_connected = False
        transport = self.transport(
            on_message=module._enqueue, on_disconnect=module._on_disconnect)

        def connected():
            module._reactor_poll(0.)
            return module.is_connected

        self.wait_initial_off(transport)
        self.assertTrue(_wait_until(
            lambda: transport._event_live and connected(), timeout=5.0))
        self.dev.drop_commands = True
        transport.set_fan(40)
        self.assertTrue(_wait_until(lambda: not connected(), timeout=5.0))
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            self.assertFalse(connected())
            time.sleep(0.01)
        self.dev.drop_commands = False
        self.assertTrue(_wait_until(connected, timeout=5.0))

    def test_disconnect_is_reported_when_the_limit_is_reached(self):
        # The retries come after 0.8 s and 1.6 s more here; the report must not
        # wait for the second one.
        self._short_disconnect_limit(1.0)
        lost = []
        transport = self.transport(
            poll=0.4, on_disconnect=lambda: lost.append(time.monotonic()))
        self.wait_initial_off(transport)
        self.dev.state_fail_times = 1000
        self.assertTrue(_wait_until(
            lambda: self.dev.state_fail_times < 1000, timeout=5.0))
        started = time.monotonic()
        self.assertTrue(_wait_until(lambda: bool(lost), timeout=8.0))
        self.assertLess(lost[0] - started, 1.8)

    def test_new_target_after_a_lost_reply_is_applied(self):
        # The device has replaced the lease, and a newer target comes in before
        # the lost reply is fetched. The old lease must not be used.
        self._short_heartbeats()
        messages = []
        transport = self.transport(on_message=messages.append)
        self._heat_to(transport, 53.0)
        original = transport._send_command

        def send(command, fields, *args, **kwargs):
            try:
                return original(command, fields, *args, **kwargs)
            except Exception:
                if fields.get("target_c") == 51.0:
                    transport.set_target(52.0)
                raise

        transport._send_command = send
        self.dev.lose_next_power_on_reply = True
        transport.set_target(51.0)
        self.assertTrue(_wait_until(
            lambda: transport._applied_target == 52.0, timeout=5.0))
        self.assertEqual(52.0, transport._desired_target)
        self.assertEqual(52.0, self.dev.snapshot()["target"]["effective_c"])
        self.assertFalse(any(m.get("protocol_error") for m in messages))

    def _lose_a_power_on_reply(self, transport, then):
        # The next POWER_ON is applied but not answered; `then` runs before the
        # retry.
        original = transport._send_command

        def send(command, *args, **kwargs):
            try:
                return original(command, *args, **kwargs)
            except Exception:
                if command == "power_on":
                    transport._send_command = original
                    then()
                raise

        transport._send_command = send
        self.dev.lose_next_power_on_reply = True

    def _bump_revision(self):
        with self.dev._lock:
            self.dev.state["state_revision"] += 1

    def test_lost_reply_and_a_changed_revision_keep_the_heat(self):
        # For example the automatic filter starts before the retry. The device
        # refuses the retry, but it still heats for us.
        messages = []
        transport = self.transport(on_message=messages.append)
        self.wait_initial_off(transport)
        self._lose_a_power_on_reply(transport, self._bump_revision)
        transport.set_target(50.0)
        self.assertTrue(_wait_until(
            lambda: transport._applied_target == 50.0, timeout=5.0))
        self.assertEqual(50.0, transport._desired_target)
        self.assertEqual(self.dev.active_lease_id, transport._lease_id)
        self.assertFalse(any(m.get("protocol_error") for m in messages))

    def test_new_target_during_an_outage_is_applied(self):
        # The state can't be read either, so the new target goes out with an old
        # revision.
        messages = []
        transport = self.transport(on_message=messages.append)
        self._heat_to(transport, 53.0)

        def then():
            self.dev.state_fail_times = 2
            transport.set_target(52.0)

        self._lose_a_power_on_reply(transport, then)
        transport.set_target(51.0)
        self.assertTrue(_wait_until(
            lambda: transport._applied_target == 52.0, timeout=5.0))
        self.assertEqual(52.0, self.dev.snapshot()["target"]["effective_c"])
        self.assertFalse(any(m.get("protocol_error") for m in messages))

    def test_lost_reply_and_a_fan_change_keep_the_heat(self):
        messages = []
        transport = self.transport(on_message=messages.append)
        self.wait_initial_off(transport)
        transport.set_fan(100)
        self.assertTrue(_wait_until(
            lambda: transport._last_sent_fan == 100, timeout=5.0))
        self._lose_a_power_on_reply(transport, lambda: transport.set_fan(0))
        transport.set_target(50.0)
        self.assertTrue(_wait_until(
            lambda: transport._applied_target == 50.0
            and transport._last_sent_fan == 0, timeout=5.0))
        self.assertFalse(any(m.get("protocol_error") for m in messages))

    def test_unanswered_heat_goes_before_a_fan_change(self):
        # The POWER_ON doesn't even arrive. Sending the fan change first would
        # make its retry invalid.
        messages = []
        transport = self.transport(on_message=messages.append)
        self.wait_initial_off(transport)
        transport.set_fan(100)
        self.assertTrue(_wait_until(
            lambda: transport._last_sent_fan == 100, timeout=5.0))
        original = transport._send_command

        def send(command, *args, **kwargs):
            if command == "power_on":
                transport._send_command = original
                transport.set_fan(0)
                raise OSError("request lost")
            return original(command, *args, **kwargs)

        transport._send_command = send
        transport.set_target(50.0)
        self.assertTrue(_wait_until(
            lambda: transport._applied_target == 50.0
            and transport._last_sent_fan == 0, timeout=5.0))
        self.assertFalse(any(m.get("protocol_error") for m in messages))

    def test_switching_the_fan_on_does_not_wait_for_the_heat(self):
        # Once it heats, the device refuses that.
        transport = self.transport()
        self.wait_initial_off(transport)
        original = transport._send_command
        sent = []

        def send(command, *args, **kwargs):
            sent.append(command)
            if command == "power_on" and sent.count("power_on") == 1:
                transport.set_fan(100)
                raise OSError("request lost")
            return original(command, *args, **kwargs)

        transport._send_command = send
        transport.set_target(50.0)
        self.assertTrue(_wait_until(
            lambda: transport._last_sent_fan == 100, timeout=5.0))
        self.assertEqual(["power_on", "filter"], sent[:2])

    def test_heat_applied_but_answered_with_http_500(self):
        messages = []
        transport = self.transport(on_message=messages.append)
        self.wait_initial_off(transport)
        original = self.dev.handle_command

        def handle(body):
            answer = original(body)
            if body["command"]["name"] == "power_on":
                self.dev.handle_command = original
                return 500, {"error": "internal"}
            return answer

        self.dev.handle_command = handle
        transport.set_target(50.0)
        self.assertTrue(_wait_until(
            lambda: transport._applied_target == 50.0, timeout=5.0))
        self.assertEqual(self.dev.active_lease_id, transport._lease_id)
        self.assertFalse(any(m.get("protocol_error") for m in messages))

    def test_target_is_sent_again_only_once_after_a_conflict(self):
        messages = []
        transport = self.transport(on_message=messages.append)
        self.wait_initial_off(transport)

        def then():
            self._bump_revision()
            original = self.dev.handle_command

            def refuse(body):
                if body["command"]["name"] == "power_on":
                    return 409, {"ok": False, "error": "revision_conflict",
                                 "state": self.dev.snapshot()}
                return original(body)

            self.dev.handle_command = refuse

        self._lose_a_power_on_reply(transport, then)
        transport.set_target(50.0)
        self.assertTrue(_wait_until(
            lambda: any(m.get("protocol_error") for m in messages),
            timeout=5.0))
        time.sleep(0.3)
        sent = [body["command"]["name"] for _, _, body
                in self.dev.requests("POST", "/api/v2/command")]
        self.assertEqual(3, sent.count("power_on"))

    def test_off_pressed_after_the_conflict_is_respected(self):
        # The OFF comes after the device has said that it heats for us, and
        # before the target is sent again.
        for live in (False, True):
            with self.subTest(live_events=live):
                self.dev.live_events = live
                messages = []
                transport = self.transport(on_message=messages.append)
                self.wait_initial_off(transport)
                self._lose_a_power_on_reply(transport, self._bump_revision)
                accept, request = (
                    transport._accept_state, transport._request_json)
                refused = []

                def watch(method, path, *args, **kwargs):
                    status, data = request(method, path, *args, **kwargs)
                    if status == 409:
                        refused.append(data["state"])
                    return status, data

                def accept_then_off(state):
                    result = accept(state)
                    if refused and state is refused[0]:
                        transport._accept_state = accept
                        self.dev.external_off()
                        if live:
                            accept(self.dev.snapshot())
                    return result

                transport._request_json = watch
                transport._accept_state = accept_then_off
                transport.set_target(50.0)
                self.assertTrue(_wait_until(
                    lambda: any(m.get("protocol_error") for m in messages),
                    timeout=5.0))
                time.sleep(0.3)
                self.assertEqual("off", self.dev.snapshot()["mode"])
                self.assertEqual(0.0, transport._desired_target)
                self.dev.live_events = False
                transport.stop()

    def test_someone_elses_change_after_a_lost_reply_is_respected(self):
        def web_change():
            # The heat goes on with our lease, but no longer as we left it.
            with self.dev._lock:
                self.dev.state["state_revision"] += 1
                self.dev.state["source"] = "web"

        def web_heat():
            with self.dev._lock:
                state = self.dev.state
                state["state_revision"] += 1
                state["source"] = "web"
                state["target"]["effective_c"] = 45.0
                state["control"]["lease"]["owner"] = "web-steve"

        for name, then in (("off", self.dev.external_off),
                           ("heat", web_heat), ("change", web_change)):
            with self.subTest(name):
                messages = []
                transport = self.transport(on_message=messages.append)
                self.wait_initial_off(transport)
                self._lose_a_power_on_reply(transport, then)
                transport.set_target(50.0)
                self.assertTrue(_wait_until(
                    lambda: any(m.get("protocol_error") for m in messages),
                    timeout=5.0))
                time.sleep(0.3)
                self.assertEqual(0.0, transport._desired_target)
                if name == "heat":
                    self.assertEqual("power_on", self.dev.snapshot()["mode"])
                sent = [body["command"]["name"] for _, _, body
                        in self.dev.requests("POST", "/api/v2/command")]
                self.assertEqual(2, sent.count("power_on"))
                transport.stop()
                with self.dev._lock:
                    del self.dev._requests[:]

    def test_a_refusal_with_http_500_is_not_a_disconnect(self):
        self._short_disconnect_limit(0.3)
        lost = []
        transport = self.transport(on_disconnect=lambda: lost.append(1))
        self.wait_initial_off(transport)
        self.dev.command_fail_times = 1000
        transport.reset_fault()
        self.assertTrue(_wait_until(
            lambda: self.dev.command_fail_times < 995, timeout=5.0))
        self.assertEqual([], lost)
        self.dev.command_fail_times = 0

    def test_answers_that_are_cut_off_are_a_disconnect(self):
        self._short_disconnect_limit(0.3)
        lost = []
        transport = self.transport(on_disconnect=lambda: lost.append(1))
        self.wait_initial_off(transport)
        self.dev.cut_off_commands = True
        transport.set_fan(40)
        self.assertTrue(_wait_until(lambda: bool(lost), timeout=5.0))

    def test_recovery_is_reported_at_once(self):
        self._short_disconnect_limit(0.3)
        lost, messages = [], []
        transport = self.transport(
            poll=1.0, on_message=messages.append,
            on_disconnect=lambda: lost.append(1))
        self.wait_initial_off(transport)
        self.dev.state_fail_times = 1000
        self.assertTrue(_wait_until(lambda: bool(lost), timeout=5.0))
        del messages[:]
        self.dev.state_fail_times = 0
        self.assertTrue(_wait_until(lambda: bool(messages), timeout=5.0))
        time.sleep(0.3)
        self.assertFalse(messages[-1]["link_down"])

    def test_missing_private_lease_fails_safe_and_commands_off(self):
        messages = []
        transport = self.transport(on_message=messages.append)
        self.wait_initial_off(transport)
        off_before = sum(
            body["command"]["name"] == "off"
            for _, _, body in self.dev.requests(
                "POST", "/api/v2/command"))
        self.dev.omit_lease_id = True
        transport.set_target(50.0)
        self.assertTrue(_wait_until(
            lambda: any(m.get("protocol_error") == "missing_lease_id"
                        for m in messages), timeout=5.0))
        self.assertTrue(_wait_until(
            lambda: sum(
                body["command"]["name"] == "off"
                for _, _, body in self.dev.requests(
                    "POST", "/api/v2/command")) > off_before,
            timeout=5.0))
        self.assertIsNone(transport._lease_id)
        self.assertEqual(0.0, transport._desired_target)

    def test_external_off_invalidates_ownership_without_rearm(self):
        messages = []
        transport = self.transport(on_message=messages.append)
        self.wait_initial_off(transport)
        transport.set_target(50.0)
        self.assertTrue(_wait_until(
            lambda: transport._lease_id is not None, timeout=5.0))
        before = len(self.power_commands())
        self.dev.external_off("button")
        self.assertTrue(_wait_until(
            lambda: any(m.get("countermanded") for m in messages),
            timeout=5.0))
        time.sleep(0.3)
        self.assertIsNone(transport._lease_id)
        self.assertEqual(0.0, transport._desired_target)
        self.assertEqual(before, len(self.power_commands()))

    def test_revision_conflict_is_terminal_not_blind_retry(self):
        messages = []
        transport = self.transport(on_message=messages.append)
        self.wait_initial_off(transport)
        self.dev.reject_next_power_on = True
        transport.set_target(55.0)
        self.assertTrue(_wait_until(
            lambda: any(m.get("protocol_error") == "revision_conflict"
                        for m in messages), timeout=5.0))
        time.sleep(0.3)
        self.assertEqual(1, len(self.power_commands()))
        self.assertEqual(0.0, transport._desired_target)

    def test_retry_keeps_original_expected_revision(self):
        messages = []
        transport = self.transport(on_message=messages.append)
        self.wait_initial_off(transport)
        self.dev.command_fail_times = 1
        self.dev.external_after_command_failure = True
        transport.set_target(52.0)
        self.assertTrue(_wait_until(
            lambda: any(m.get("protocol_error") == "revision_conflict"
                        for m in messages), timeout=5.0))
        commands = self.power_commands()
        self.assertGreaterEqual(len(commands), 2)
        self.assertEqual(
            1, len({body["expected_revision"] for body in commands}))
        self.assertEqual(
            1, len({body["request_id"] for body in commands}))

    def test_force_off_is_unconditional_v2_command(self):
        transport = self.transport()
        self.wait_initial_off(transport)
        before = len(self.dev.requests("POST", "/api/v2/command"))
        transport.force_off()
        self.assertTrue(_wait_until(
            lambda: len(self.dev.requests("POST", "/api/v2/command")) > before,
            timeout=5.0))
        body = self.dev.requests("POST", "/api/v2/command")[-1][2]
        self.assertEqual("off", body["command"]["name"])

    def test_fault_clear_is_queued_not_blocking(self):
        transport = self.transport()
        self.wait_initial_off(transport)
        started = time.monotonic()
        transport.reset_fault()
        self.assertLess(time.monotonic() - started, 0.05)
        self.assertTrue(_wait_until(
            lambda: any(
                body["command"]["name"] == "clear_fault"
                for _, _, body in self.dev.requests(
                    "POST", "/api/v2/command")),
            timeout=5.0))

    def test_never_calls_alpha_routes(self):
        transport = self.transport()
        self.wait_initial_off(transport)
        transport.set_target(45.0)
        self.assertTrue(_wait_until(
            lambda: transport._applied_target == 45.0, timeout=5.0))
        paths = [path for _, path, _ in self.dev.requests()]
        self.assertFalse(any(
            path in ("/status", "/target", "/heartbeat", "/reset")
            for path in paths))

    def test_pwm_rising_edge_does_not_create_a_new_target_intent(self):
        class Module:
            target = 45.0
            _external_off_lockout = False

            def __init__(self):
                self.calls = []

            def set_device_target(self, target):
                self.calls.append(target)

        module = Module()
        pin = dragonbreath.DragonBreathVirtualPin(module)
        pin._lookup_heater_target = lambda: 45.0
        pin.last_value = 0.0
        pin.set_pwm(0.0, 1.0)
        self.assertEqual([], module.calls)


if __name__ == "__main__":
    unittest.main(verbosity=2)
