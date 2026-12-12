import json
import os
import re
import tempfile
import unittest
from collections import deque
from contextlib import closing
from pathlib import Path
from queue import Queue, SimpleQueue
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

from backend import admin, database, parking_sessions
from backend.app import create_app
from hardware.arduino_bridge import SpotSerialMonitor
from hardware.barrier_controller import BarrierBench
from hardware.sync_sensors import HardwareBridge, IndicatorSync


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

    def test_access_control_and_csrf_and_index_link(self):
        # Unauthenticated
        res = self.client.get("/admin")
        self.assertEqual((res.status_code, res.location), (303, "/login"))
        api = self.client.get("/api/admin/overview")
        self.assertEqual(api.status_code, 401)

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

        # Missing CSRF rejected
        bad = self.client.post("/api/admin/spots/P1/sensor", data={"state": "free"})
        self.assertEqual(bad.status_code, 400)

        # Valid CSRF accepted
        ok = self.client.post("/api/admin/spots/P1/sensor", data={"state": "free", "csrf_token": token})
        self.assertEqual(ok.status_code, 200)

        # Disabled without secret key
        self.app.config["SECRET_KEY"] = None
        self.assertEqual(self.client.get("/admin").status_code, 503)
        self.assertEqual(self.client.get("/api/admin/overview").status_code, 503)

    def test_spots_users_vehicles_and_reservations_management(self):
        token = self.login_as("admin@example.test")

        # Sensor override P1 -> free, P2 -> occupied, P3 -> unknown
        self.assertEqual(
            self.client.post("/api/admin/spots/P1/sensor", data={"state": "free", "csrf_token": token}).status_code,
            200,
        )
        self.assertEqual(
            self.client.post("/api/admin/spots/P2/sensor", data={"state": "occupied", "csrf_token": token}).status_code,
            200,
        )
        self.assertEqual(
            self.client.post("/api/admin/spots/P1/sensor", data={"state": "bad", "csrf_token": token}).status_code,
            400,
        )

        # Create user and manage roles
        created = self.client.post("/api/admin/users", data={
            "username": "bob_driver", "email": "bob@example.test", "password": PASSWORD,
            "role": "user", "csrf_token": token,
        })
        self.assertEqual(created.status_code, 201)
        bob_id = created.get_json()["user"]["id"]

        # Cannot self-demote
        self.assertEqual(
            self.client.post(f"/api/admin/users/{self.admin_user['id']}/role", data={
                "role": "user", "csrf_token": token,
            }).status_code,
            409,
        )
        # Promote bob then demote bob
        self.assertEqual(
            self.client.post(f"/api/admin/users/{bob_id}/role", data={
                "role": "admin", "csrf_token": token,
            }).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(f"/api/admin/users/{bob_id}/role", data={
                "role": "user", "csrf_token": token,
            }).status_code,
            200,
        )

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

        # Expire endpoint returns 200
        exp = self.client.post("/api/admin/reservations/expire", data={"csrf_token": token})
        self.assertEqual(exp.status_code, 200)
        self.assertEqual(exp.get_json()["expired_count"], 0)

    def test_entry_exit_payment_and_manual_reconciliation_flows(self):
        token = self.login_as("admin@example.test")
        self.client.post("/api/admin/spots/P1/sensor", data={"state": "free", "csrf_token": token})
        self.client.post("/api/admin/spots/P2/sensor", data={"state": "free", "csrf_token": token})

        # Guest entry -> confirm -> pay -> exit -> confirm
        entry = self.client.post("/api/admin/entry/authorize", data={
            "license_plate": "B12ABC", "csrf_token": token,
        })
        self.assertEqual(entry.status_code, 201)
        entry_id = entry.get_json()["authorization"]["id"]

        conf = self.client.post(f"/api/admin/entry/{entry_id}/confirm", data={"csrf_token": token})
        self.assertEqual(conf.status_code, 200)
        session_id = conf.get_json()["session_id"]

        # Exit denied before payment
        denied = self.client.post("/api/admin/exit/authorize", data={
            "license_plate": "B12ABC", "csrf_token": token,
        })
        self.assertEqual(denied.status_code, 409)
        self.assertEqual(denied.get_json()["reason"], "payment_required")

        # Admin records payment (standard or custom amount)
        paid = self.client.post(f"/api/admin/sessions/{session_id}/pay", data={
            "amount_bani": "500", "csrf_token": token,
        })
        self.assertEqual(paid.status_code, 200)
        self.assertEqual(paid.get_json()["payment"]["amount_bani"], 500)

        # Authorize and confirm exit (P1 is clear)
        ex = self.client.post("/api/admin/exit/authorize", data={
            "license_plate": "B12ABC", "csrf_token": token,
        })
        self.assertEqual(ex.status_code, 201)
        exit_id = ex.get_json()["authorization"]["id"]

        done = self.client.post(f"/api/admin/exit/{exit_id}/confirm", data={"csrf_token": token})
        self.assertEqual(done.status_code, 200)

        # Close an unconfirmed entry authorization
        hold = self.client.post("/api/admin/entry/authorize", data={
            "license_plate": "CJ99XYZ", "csrf_token": token,
        }).get_json()["authorization"]["id"]
        self.assertEqual(
            self.client.post(f"/api/admin/entry/{hold}/close", data={"csrf_token": token}).status_code,
            200,
        )

        # Force-complete reconciliation flow
        hold2 = self.client.post("/api/admin/entry/authorize", data={
            "license_plate": "CJ99XYZ", "csrf_token": token,
        }).get_json()["authorization"]["id"]
        sess2 = self.client.post(f"/api/admin/entry/{hold2}/confirm", data={"csrf_token": token}).get_json()["session_id"]
        reconciled = self.client.post(f"/api/admin/sessions/{sess2}/complete", data={"csrf_token": token})
        self.assertEqual(reconciled.status_code, 200)

        # Overview reflects stats & revenue without leaking password hashes
        overview = self.client.get("/api/admin/overview").get_json()
        self.assertEqual(overview["stats"]["total_revenue_bani"], 500)
        self.assertEqual(overview["stats"]["completed_sessions"], 2)
        self.assertTrue(all("password_hash" not in u for u in overview["users"]))

    def test_hardware_command_queue_validation_and_bootstrap_and_cli(self):
        token = self.login_as("admin@example.test")

        # Queue valid commands
        r1 = self.client.post("/api/admin/hardware/command", data={
            "command": "rearm", "csrf_token": token,
        })
        self.assertEqual(r1.status_code, 202)
        r2 = self.client.post("/api/admin/hardware/command", data={
            "command": "lcd_message", "line1": "Hello", "line2": "Admin", "csrf_token": token,
        })
        self.assertEqual(r2.status_code, 202)

        # Invalid LCD line rejected
        bad_lcd = self.client.post("/api/admin/hardware/command", data={
            "command": "lcd_message", "line1": "Has|Pipe", "line2": "Ok", "csrf_token": token,
        })
        self.assertEqual(bad_lcd.status_code, 400)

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

        # CLI create / promote / demote / list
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
        admin.set_spot_sensor(self.db, "P1", "free", now=NOW)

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
        # Rearm, then open barrier, then custom LCD
        c_rearm = admin.enqueue_hardware_command(self.db, "rearm", now=NOW)
        c_open = admin.enqueue_hardware_command(self.db, "barrier_open", {"lane": "entry"}, now=NOW)
        c_lcd = admin.enqueue_hardware_command(
            self.db, "lcd_message", {"line1": "Admin Test", "line2": "Line Two"}, now=NOW
        )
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
        self.assertEqual(rows[c_lcd["id"]]["status"], "executed")
        self.assertEqual(rows[c_stale["id"]]["status"], "expired")
        self.assertEqual(barrier_cmds, [(0, "OPEN", 90)])
        self.assertIn("LCD Admin Test|Line Two", port.commands)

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
