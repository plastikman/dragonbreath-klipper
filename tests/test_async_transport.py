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
                self._json(200, dev.snapshot())
            elif self.path == "/api/v2/events":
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
                status, response = dev.handle_command(body)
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

    def _heat_and_settle(self, transport, target):
        self.wait_initial_off(transport)
        transport.set_target(target)
        self.assertTrue(_wait_until(
            lambda: transport._applied_target == target, timeout=5.0))

    def test_refused_new_target_turns_off_the_old_heat(self):
        transport = self.transport()
        self._heat_and_settle(transport, 53.0)
        original = self.dev.handle_command

        def refuse(body):
            if body["command"]["name"] == "power_on":
                return 409, {"ok": False, "error": "revision_conflict",
                             "state": self.dev.snapshot()}
            return original(body)

        self.dev.handle_command = refuse
        transport.set_target(51.0)
        self.assertTrue(_wait_until(
            lambda: self.dev.snapshot()["mode"] == "off", timeout=5.0))
        self.assertEqual(0.0, transport._desired_target)

    def test_losing_control_turns_off_our_own_heat(self):
        # Another client changes something, but the heat still runs on our lease.
        transport = self.transport()
        self._heat_and_settle(transport, 50.0)
        with self.dev._lock:
            self.dev.state["state_revision"] += 1
            self.dev.state["source"] = "web"
        self.assertTrue(_wait_until(
            lambda: self.dev.snapshot()["mode"] == "off", timeout=5.0))

    def _someone_else_heats(self, source, owner):
        with self.dev._lock:
            state = self.dev.state
            state["state_revision"] += 1
            state["source"] = source
            state["mode"] = "power_on"
            state["target"]["effective_c"] = 45.0
            state["control"]["lease"]["active"] = owner is not None
            state["control"]["lease"]["owner"] = owner

    def test_repeated_off_does_not_stop_someone_elses_heat(self):
        # Our OFF worked but its answer is lost, and then someone starts heating.
        for name, source, owner in (
                ("button", "button", None), ("web", "web", "web-steve")):
            with self.subTest(name):
                transport = self.transport()
                self._heat_and_settle(transport, 50.0)
                original = transport._send_command

                def send(command, *args, **kwargs):
                    answer = original(command, *args, **kwargs)
                    if command == "off":
                        transport._send_command = original
                        self._someone_else_heats(source, owner)
                        raise OSError("answer lost")
                    return answer

                transport._send_command = send
                with self.dev._lock:
                    self.dev.state["state_revision"] += 1
                    self.dev.state["source"] = "web"
                self.assertTrue(_wait_until(
                    lambda: transport._send_command == original
                    and transport._applied_seq == transport._intent_seq,
                    timeout=5.0))
                time.sleep(0.2)
                self.assertEqual("power_on", self.dev.snapshot()["mode"])
                transport.stop()

    def test_waiting_target_does_not_stop_someone_elses_heat(self):
        # Someone else starts heating while our command is under way, and a newer
        # target is waiting when we hear about it.
        transport = self.transport()
        self.wait_initial_off(transport)
        original = transport._send_command

        def send(command, *args, **kwargs):
            if command == "power_on":
                transport._send_command = original
                self._someone_else_heats("web", "web-steve")
                transport.set_target(55.0)
            return original(command, *args, **kwargs)

        transport._send_command = send
        transport.set_target(50.0)
        self.assertTrue(_wait_until(
            lambda: transport._send_command == original
            and transport._applied_seq == transport._intent_seq, timeout=5.0))
        time.sleep(0.3)
        self.assertEqual("power_on", self.dev.snapshot()["mode"])
        self.assertEqual(0.0, transport._desired_target)

    def test_heat_that_arrives_after_giving_up_is_turned_off(self):
        # The POWER_ON seems lost and is given up, but reaches the device later.
        transport = self.transport()
        self.wait_initial_off(transport)
        original = transport._send_command
        late = []

        def send(command, *args, **kwargs):
            if command == "power_on":
                transport._send_command = original
                late.append(lambda: original(command, *args, **kwargs))
                transport.give_up()
                raise OSError("timed out")
            return original(command, *args, **kwargs)

        transport._send_command = send
        transport.set_target(50.0)
        self.assertTrue(_wait_until(
            lambda: late and transport._applied_seq == transport._intent_seq,
            timeout=5.0))
        self.assertEqual(200, late[0]()[0])
        self.assertEqual("power_on", self.dev.snapshot()["mode"])
        self.assertTrue(_wait_until(
            lambda: self.dev.snapshot()["mode"] == "off", timeout=5.0))

    def test_refused_off_is_not_repeated_without_a_pause(self):
        # Someone changed the token on the device: it refuses every command.
        transport = self.transport(poll=0.2)
        self._heat_and_settle(transport, 50.0)
        self.dev.handle_command = lambda body: (
            403, {"ok": False, "error": "auth_failed"})
        transport.give_up()
        before = len(self.dev.requests("POST", "/api/v2/command"))
        time.sleep(1.0)
        sent = len(self.dev.requests("POST", "/api/v2/command")) - before
        self.assertGreaterEqual(sent, 2)
        self.assertLessEqual(sent, 8)

    def test_off_that_was_asked_for_is_always_sent(self):
        # Also when the device answers a POWER_ON after the OFF was asked for.
        transport = self.transport()
        self.wait_initial_off(transport)
        original = transport._send_command

        def send(command, *args, **kwargs):
            answer = original(command, *args, **kwargs)
            if command == "power_on":
                transport.set_target(0.0)
            return answer

        transport._send_command = send
        transport.set_target(50.0)
        self.assertTrue(_wait_until(
            lambda: transport._applied_seq == transport._intent_seq,
            timeout=5.0))
        self.assertEqual("off", self.dev.snapshot()["mode"])
        self.assertIsNone(transport._give_up_seq)

    def test_restart_first_seen_in_the_power_on_answer(self):
        transport = self.transport(poll=0.5)
        self.wait_initial_off(transport)
        time.sleep(0.6)
        with self.dev._lock:
            self.dev.state["boot_id"] = "f" * 32
        transport.set_target(50.0)
        self.assertTrue(_wait_until(
            lambda: self.dev.requests("POST", "/api/v2/command")[-1][2][
                "command"]["name"] == "off"
            and transport._applied_seq == transport._intent_seq
            and len(self.dev.requests("POST", "/api/v2/command")) >= 3,
            timeout=5.0))
        self.assertEqual("off", self.dev.snapshot()["mode"])
        self.assertIsNone(transport._lease_id)

    def _module(self):
        # The Klipper side without Klipper: one heater and the state queue.
        module = dragonbreath.DragonBreath.__new__(dragonbreath.DragonBreath)
        heater = type("Heater", (), {"target_temp": 0.0})()
        heater.set_temp = lambda degrees: setattr(
            heater, "target_temp", degrees)
        module._heater = heater
        module._heater_set_temp_orig = heater.set_temp
        module._lookup_heater_target = lambda: heater.target_temp
        module._state_queue = collections.deque()
        module._sensor = None
        module._last_temp_time = 0.0
        module._in_shutdown = False
        module._external_off_lockout = False
        module.target = 0.0
        module._transport = self.transport(on_message=module._enqueue)
        return module

    def _klipper_target(self, module, degrees):
        module._heater.target_temp = degrees
        module._external_off_lockout = False
        module.set_device_target(degrees)

    def test_klipper_at_zero_means_the_device_is_off(self):
        # Each of these clears Klipper's target although our lease is still fine.
        def filter_on(module):
            original = self.dev.handle_command

            def busy(body):
                if body["command"]["name"] == "filter":
                    return 409, {"ok": False, "error": "busy",
                                 "state": self.dev.snapshot()}
                return original(body)

            self.dev.handle_command = busy
            module.set_fan_percent(100)

        def late_reset(module):
            module._transport._cmd_queue.append({
                "command": "clear_fault", "request_id": "1",
                "expected_revision": 0})
            module._transport._wake.set()

        def new_target_before_the_bad_news(module):
            self.dev.external_off("web")
            self.assertTrue(_wait_until(
                lambda: module._transport._lease_id is None, timeout=5.0))
            self._klipper_target(module, 55.0)
            self.assertTrue(_wait_until(
                lambda: module._transport._applied_target == 55.0,
                timeout=5.0))

        for what in (filter_on, late_reset, new_target_before_the_bad_news):
            with self.subTest(what.__name__):
                module = self._module()
                transport = module._transport
                self.wait_initial_off(transport)
                self._klipper_target(module, 50.0)
                self.assertTrue(_wait_until(
                    lambda: transport._applied_target == 50.0, timeout=5.0))
                module._reactor_poll(0.0)
                self.assertEqual(50.0, module._heater.target_temp)
                what(module)

                def klipper_off():
                    module._reactor_poll(0.0)
                    return module._heater.target_temp == 0.0

                self.assertTrue(_wait_until(klipper_off, timeout=5.0))
                self.assertTrue(_wait_until(
                    lambda: self.dev.snapshot()["mode"] == "off", timeout=5.0))
                transport.stop()

    def test_heat_started_by_someone_else_is_left_alone(self):
        transport = self.transport()
        self._heat_and_settle(transport, 50.0)
        with self.dev._lock:
            self.dev.state["state_revision"] += 1
            self.dev.state["source"] = "web"
            self.dev.state["target"]["effective_c"] = 45.0
            self.dev.state["control"]["lease"]["owner"] = "web-steve"
        self.assertTrue(_wait_until(
            lambda: transport._lease_id is None, timeout=5.0))
        time.sleep(0.4)
        self.assertEqual("power_on", self.dev.snapshot()["mode"])

    def test_refused_heartbeat_turns_off_heat_that_is_still_ours(self):
        # The device heats for this Klipper under a lease the module doesn't know.
        saved = dragonbreath.HEARTBEAT_INTERVAL
        dragonbreath.HEARTBEAT_INTERVAL = 0.0
        self.addCleanup(setattr, dragonbreath, "HEARTBEAT_INTERVAL", saved)
        transport = self.transport()
        self._heat_and_settle(transport, 50.0)
        with self.dev._lock:
            self.dev.active_lease_id = "f" * 32
        self.assertTrue(_wait_until(
            lambda: self.dev.snapshot()["mode"] == "off", timeout=5.0))
        self.assertEqual(0.0, transport._desired_target)


if __name__ == "__main__":
    unittest.main(verbosity=2)
