import os
import re
import tempfile
import unittest
from collections import deque
from pathlib import Path
from queue import Queue, SimpleQueue
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

from backend import admin, database, parking_sessions
from backend.app import create_app
from hardware.arduino_bridge import SpotSerialMonitor
from hardware.barrier_controller import BarrierBench
from hardware.sync_sensors import HardwareBridge, IndicatorSync, publish_readings


NOW = 1_800_000_000
PASSWORD = "AdminLongPassword123!"


class FakeSerial:
    def __init__(self, respond=None):
        self.respond = respond or (lambda cmd: [b"OK LCD\n"] if cmd.startswith("LCD ") else [])
        self.frames = deque()
        self.commands = []

    def write(self, data):
        command = data.decode("ascii").strip()
        self.commands.append(command)
        self.frames.extend(self.respond(command))
        return len(data)

    def read_until(self, delimiter, size):
        return self.frames.popleft() if self.frames else b""


class AdminWebTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "parking.sqlite3"
        database.initialize_database(self.path)
        self.db = database.connect(self.path)
        self.addCleanup(self.db.close)

        self.admin_user = admin.create_user_account(
            self.db, "boss", "admin@example.test", PASSWORD, role="admin", now=NOW
        )
        self.driver = admin.create_user_account(
            self.db, "alice", "alice@example.test", PASSWORD, role="user", now=NOW
        )

        self.env = patch.dict(os.environ, {}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)
        os.environ.pop("SMART_PARKING_SENSOR_MAX_AGE_SECONDS", None)
        os.environ.pop("SMART_PARKING_BOOTSTRAP_ADMIN", None)
        os.environ.pop("SMART_PARKING_BOOTSTRAP_ADMIN_PASSWORD", None)

        self.app = create_app(self.path)
        self.app.config.update(
            TESTING=True,
            SECRET_KEY="test-only-admin-key",
            SESSION_COOKIE_SECURE=False,
        )
        self.client = self.app.test_client()

    def csrf_from(self, path):
        response = self.client.get(path)
        self.assertEqual(response.status_code, 200)
        match = re.search(rb'name="csrf_token" value="([A-Za-z0-9_-]+)"', response.data)
        if match is None:
            match = re.search(rb'data-csrf="([A-Za-z0-9_-]+)"', response.data)
        self.assertIsNotNone(match)
        return match.group(1).decode("ascii")

    def login_as(self, email):
        token = self.csrf_from("/login")
        response = self.client.post("/login", data={
            "email": email, "password": PASSWORD, "csrf_token": token,
        })
        self.assertEqual((response.status_code, response.location), (303, "/"))
        return self.csrf_from("/")

    def test_access_control_and_csrf_and_removed_controls(self):
        # Unauthenticated
        res = self.client.get("/admin")
        self.assertEqual((res.status_code, res.location), (303, "/login"))
        self.assertEqual(self.client.get("/api/admin/overview").status_code, 401)

        # Regular user forbidden
        self.login_as("alice@example.test")
        home = self.client.get("/")
        self.assertNotIn(b'href="/admin"', home.data)
        self.assertEqual(self.client.get("/admin").status_code, 403)
        self.assertEqual(self.client.get("/api/admin/overview").status_code, 403)

        # Admin allowed
        self.client.post("/logout", data={"csrf_token": self.csrf_from("/")})
        token = self.login_as("admin@example.test")
        home = self.client.get("/")
        self.assertIn(b'href="/admin"', home.data)

        dashboard = self.client.get("/admin")
        self.assertEqual(dashboard.status_code, 200)
        self.assertEqual(dashboard.headers["Cache-Control"], "no-store")
        self.assertIn(b"Smart Parking Admin", dashboard.data)
        self.assertNotIn(b'data-tab="payments"', dashboard.data)
        self.assertNotIn(b"hw-lcd-form", dashboard.data)
        self.assertNotIn(b"hw-plate-form", dashboard.data)
        self.assertNotIn(b"entry-auth-form", dashboard.data)
        self.assertNotIn(b"exit-auth-form", dashboard.data)

        # Missing CSRF rejected
        bad = self.client.post("/api/admin/reservations/expire", data={})
        self.assertEqual(bad.status_code, 400)

        # Removed web endpoints are 404
        for path in (
            "/api/admin/spots/P1/sensor",
            f"/api/admin/users/{self.driver['id']}/role",
            "/api/admin/entry/authorize",
            "/api/admin/exit/authorize",
            "/api/admin/sessions/1/pay",
        ):
            with self.subTest(path=path):
                self.assertEqual(
                    self.client.post(path, data={"csrf_token": token}).status_code,
                    404,
                )

        # Disabled without secret key
        self.app.config["SECRET_KEY"] = None
        self.assertEqual(self.client.get("/admin").status_code, 503)
        self.assertEqual(self.client.get("/api/admin/overview").status_code, 503)

    def test_users_always_created_as_regular_user_and_vehicles_and_reservations(self):
        token = self.login_as("admin@example.test")
        publish_readings(self.db, {"P1": False, "P2": True})

        # Create user ignores any submitted role="admin"
        created = self.client.post("/api/admin/users", data={
            "username": "bob_driver", "email": "bob@example.test", "password": PASSWORD,
            "role": "admin", "csrf_token": token,
        })
        self.assertEqual(created.status_code, 201)
        self.assertEqual(created.get_json()["user"]["role"], "user")

        # Add vehicle to alice and reserve P1 for alice
        veh = self.client.post("/api/admin/vehicles", data={
            "user_id": self.driver["id"], "license_plate": "CJ12ABC", "csrf_token": token,
        })
        self.assertEqual(veh.status_code, 201)
        veh_id = veh.get_json()["vehicle_id"]

        res = self.client.post("/api/admin/reservations", data={
            "user_id": self.driver["id"], "spot_number": "P1", "vehicle_id": veh_id,
            "arrival_window_seconds": "600", "csrf_token": token,
        })
        self.assertEqual(res.status_code, 201)
        res_id = res.get_json()["reservation_id"]

        # Archiving allocated vehicle is blocked
        self.assertEqual(
            self.client.post(f"/api/admin/vehicles/{veh_id}/archive", data={"csrf_token": token}).status_code,
            409,
        )

        # Cancel reservation then archive vehicle
        self.assertEqual(
            self.client.post(f"/api/admin/reservations/{res_id}/cancel", data={"csrf_token": token}).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(f"/api/admin/vehicles/{veh_id}/archive", data={"csrf_token": token}).status_code,
            200,
        )

        exp = self.client.post("/api/admin/reservations/expire", data={"csrf_token": token})
        self.assertEqual(exp.status_code, 200)
        self.assertEqual(exp.get_json()["expired_count"], 0)

    def test_reconciliation_and_session_payment_counts_in_overview(self):
        token = self.login_as("admin@example.test")
        publish_readings(self.db, {"P1": False, "P2": False})

        # Confirm entry via admin, record two payments (initial + extra fee), confirm exit
        hold = parking_sessions.authorize_entry(self.db, "B12ABC")
        conf = self.client.post(f"/api/admin/entry/{hold['id']}/confirm", data={"csrf_token": token})
        self.assertEqual(conf.status_code, 200)
        session_id = conf.get_json()["session_id"]

        now_ts = self.db.execute("SELECT entry_time FROM parking_sessions WHERE id = ?", (session_id,)).fetchone()[0]
        self.db.execute(
            "INSERT INTO payments (session_id, amount, paid_at, valid_until) VALUES (?, 300, ?, ?)",
            (session_id, now_ts - 120, now_ts - 60),
        )
        self.db.execute(
            "INSERT INTO payments (session_id, amount, paid_at, valid_until) VALUES (?, 200, ?, ?)",
            (session_id, now_ts, now_ts + 900),
        )
        self.db.execute("UPDATE parking_sessions SET status = 'paid' WHERE id = ?", (session_id,))

        permit = parking_sessions.authorize_exit(self.db, "B12ABC")
        done = self.client.post(f"/api/admin/exit/{permit['id']}/confirm", data={"csrf_token": token})
        self.assertEqual(done.status_code, 200)

        # Close an unconfirmed entry authorization
        hold2 = parking_sessions.authorize_entry(self.db, "CJ99XYZ")
        self.assertEqual(
            self.client.post(f"/api/admin/entry/{hold2['id']}/close", data={"csrf_token": token}).status_code,
            200,
        )

        # Force-complete reconciliation flow
        hold3 = parking_sessions.authorize_entry(self.db, "CJ99XYZ")
        sess2 = parking_sessions.confirm_entry(self.db, hold3["id"])
        reconciled = self.client.post(f"/api/admin/sessions/{sess2}/complete", data={"csrf_token": token})
        self.assertEqual(reconciled.status_code, 200)

        overview = self.client.get("/api/admin/overview").get_json()
        self.assertNotIn("payments", overview)
        self.assertEqual(overview["stats"]["total_payments"], 2)
        self.assertEqual(overview["stats"]["total_revenue_bani"], 500)
        self.assertEqual(overview["stats"]["completed_sessions"], 2)
        paid_session = next(s for s in overview["sessions"] if s["id"] == session_id)
        self.assertEqual(paid_session["payment_count"], 2)
        self.assertEqual(paid_session["total_paid_bani"], 500)
        self.assertTrue(all("password_hash" not in u for u in overview["users"]))

    def test_hardware_command_queue_validation_and_bootstrap_and_cli(self):
        token = self.login_as("admin@example.test")

        self.assertEqual(
            self.client.post("/api/admin/hardware/command", data={
                "command": "rearm", "csrf_token": token,
            }).status_code,
            202,
        )
        # Removed hardware commands rejected
        for cmd in ("lcd_message", "submit_plate"):
            with self.subTest(cmd=cmd):
                self.assertEqual(
                    self.client.post("/api/admin/hardware/command", data={
                        "command": cmd, "lane": "entry", "license_plate": "CJ12ABC",
                        "line1": "Hi", "line2": "There", "csrf_token": token,
                    }).status_code,
                    400,
                )

        # Bootstrap promotes existing user and creates new admin when configured
        with patch.dict(os.environ, {"SMART_PARKING_BOOTSTRAP_ADMIN": "alice@example.test"}):
            self.assertTrue(admin.bootstrap_admin(self.path))
        role = self.db.execute("SELECT role FROM users WHERE email = 'alice@example.test'").fetchone()[0]
        self.assertEqual(role, "admin")

        with patch.dict(os.environ, {
            "SMART_PARKING_BOOTSTRAP_ADMIN": "boot@example.test",
            "SMART_PARKING_BOOTSTRAP_ADMIN_USERNAME": "bootstrapper",
            "SMART_PARKING_BOOTSTRAP_ADMIN_PASSWORD": PASSWORD,
        }):
            self.assertTrue(admin.bootstrap_admin(self.path))
        boot = self.db.execute("SELECT username, role FROM users WHERE email = 'boot@example.test'").fetchone()
        self.assertEqual((boot["username"], boot["role"]), ("bootstrapper", "admin"))

        # CLI create / promote / demote / list still work for terminal administration
        rc = admin.main([
            "--database", str(self.path), "create",
            "--username", "cli_admin", "--email", "cli@example.test", "--password", PASSWORD,
        ])
        self.assertEqual(rc, 0)
        self.assertEqual(admin.main(["--database", str(self.path), "demote", "cli@example.test"]), 0)
        self.assertEqual(admin.main(["--database", str(self.path), "promote", "cli_admin"]), 0)
        self.assertEqual(admin.main(["--database", str(self.path), "list"]), 0)


class HardwareBridgeTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "bridge.sqlite3"
        database.initialize_database(self.path)
        self.db = database.connect(self.path)
        self.addCleanup(self.db.close)
        publish_readings(self.db, {"P1": False})

    def test_bridge_publishes_status_and_executes_and_expires_commands(self):
        barrier_cmds = []
        readings = {"entry": False, "exit": False}
        recognizer = SimpleNamespace(submit=lambda _: True, results=SimpleQueue())
        bench = BarrierBench(self.db, Queue(), max_age=8, recognizer=recognizer)

        def respond(cmd):
            if cmd.startswith("B "):
                _, bid, act = cmd.split()
                angle = 90 if act == "OPEN" else 0
                barrier_cmds.append((int(bid), act, angle))
                return [f"OK B {bid} {angle}\n".encode()]
            if cmd.startswith("LANES "):
                tag = cmd.split()[1]
                e = "1" if readings["entry"] else "0"
                x = "1" if readings["exit"] else "0"
                return [f"OK LANES {tag} {e} {x}\n".encode()]
            if cmd.startswith("LCD "):
                return [b"OK LCD\n"]
            return []

        port = FakeSerial(respond)
        monitor = SpotSerialMonitor(port, lambda _: None, Event(), snapshot_interval=2, reply_timeout=1)
        indicators = IndicatorSync(monitor, lambda: [{"id": 1, "spot_number": "P1", "status": "available"}])
        bench.attach(monitor)
        monitor.refresh_lanes()

        bridge = HardwareBridge(self.db, supervised=True, status_interval=0, command_interval=0)

        # Barrier command rejected while disarmed
        c_blocked = admin.enqueue_hardware_command(self.db, "barrier_open", {"lane": "entry"}, now=NOW)
        # Rearm, then open barrier
        c_rearm = admin.enqueue_hardware_command(self.db, "rearm", now=NOW)
        c_open = admin.enqueue_hardware_command(self.db, "barrier_open", {"lane": "entry"}, now=NOW)
        # Stale command should expire
        c_stale = admin.enqueue_hardware_command(self.db, "rearm_entry", now=NOW - 120)

        with patch("hardware.sync_sensors.time.time", return_value=NOW):
            bridge.process_commands(monitor=monitor, indicators=indicators, bench=bench)
            indicators.cycle()
            bridge.publish_status(worker_online=True, mega_connected=True, uno_connected=False, bench=bench, force=True)

        rows = {
            r["id"]: dict(r)
            for r in self.db.execute("SELECT * FROM hardware_commands").fetchall()
        }
        self.assertEqual(rows[c_blocked["id"]]["status"], "failed")
        self.assertIn("Disarmed", rows[c_blocked["id"]]["result_message"])
        self.assertEqual(rows[c_rearm["id"]]["status"], "executed")
        self.assertEqual(rows[c_open["id"]]["status"], "executed")
        self.assertEqual(rows[c_stale["id"]]["status"], "expired")
        self.assertEqual(barrier_cmds, [(0, "OPEN", 90)])

        status = dict(self.db.execute("SELECT * FROM hardware_status WHERE id = 1").fetchone())
        self.assertEqual(status["worker_online"], 1)
        self.assertEqual(status["supervised"], 1)
        self.assertEqual(status["armed"], 1)
        self.assertEqual(status["mega_connected"], 1)
        self.assertEqual(status["uno_connected"], 0)
        self.assertEqual(status["entry_sensor"], 0)
        self.assertEqual(status["entry_phase"], "idle")


if __name__ == "__main__":
    unittest.main()
