import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from backend import database
from backend.app import create_app


NOW = 1_800_000_000


class AppTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "parking.sqlite3"
        database.initialize_database(self.path)
        app = create_app(self.path)
        app.config["TESTING"] = True
        self.client = app.test_client()
        self.db = database.connect(self.path)
        self.addCleanup(self.db.close)
        clock = patch("backend.app.time.time", return_value=NOW)
        clock.start()
        self.addCleanup(clock.stop)

    def test_welcome_and_guest_parking(self):
        self.client.application.config.update(
            SECRET_KEY="welcome-test-only", TARIFF_BANI_PER_HOUR=725,
            ARRIVAL_WINDOW_SECONDS=120, EXIT_GRACE_SECONDS=75,
        )
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, "text/html")
        for content in (b"Smart Parking", b"Log in", b"Create an account", b"Continue as guest"):
            self.assertIn(content, response.data)
        self.assertNotIn(b"<svg", response.data)
        parking = self.client.get("/parking").data
        for content in (b"/api/parking/spots", b"7.25 RON", b"2 min", b"75 sec", b'find-pay-dialog'):
            self.assertIn(content, parking)
        for content in (b"My Reservations", b"My Vehicles", b"My Parking", b"Log out", b"/api/health"):
            self.assertNotIn(content, parking)

    def test_health_checks_initialized_database(self):
        response = self.client.get("/api/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"server": "ok", "database": "ok"})

    def test_unavailable_database_responses(self):
        empty_path = self.path.with_name("empty.sqlite3")
        with closing(sqlite3.connect(empty_path)):
            pass
        missing_path = self.path.with_name("missing.sqlite3")

        for path in (empty_path, missing_path):
            with self.subTest(path=path.name):
                app = create_app(path)
                client = app.test_client()
                self.assertEqual(client.get("/").status_code, 200)
                with self.assertLogs(app.logger, "ERROR"):
                    health = client.get("/api/health")
                    spots = client.get("/api/parking/spots")
                self.assertEqual(health.status_code, 503)
                self.assertEqual(health.get_json(), {"server": "ok", "database": "unavailable"})
                self.assertEqual(spots.status_code, 503)
                self.assertEqual(spots.get_json(), {"error": "database_unavailable"})
        self.assertFalse(missing_path.exists())

    def test_initial_spots_are_ordered_and_unknown(self):
        response = self.client.get("/api/parking/spots")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {
            "spots": [
                {
                    "id": index,
                    "spot_number": f"P{index}",
                    "is_occupied": None,
                    "updated_at": None,
                    "status": "unknown",
                    "is_available": False,
                }
                for index in range(1, 5)
            ],
        })

    def test_status_priority_with_every_sensor_and_allocation_combination(self):
        self.db.execute(
            "INSERT INTO users (username, email, password_hash, created_at) VALUES (?, ?, ?, ?)",
            ("Alice", "alice@example.test", "mock-hash", NOW),
        )
        self.db.execute(
            "INSERT INTO vehicles (user_id, license_plate, created_at) VALUES (1, ?, ?)",
            ("CJ12ABC", NOW),
        )
        scenarios = {
            "none": ("unknown", "available", "occupied"),
            "reservation": ("reserved", "reserved", "occupied"),
            "expired_reservation": ("unknown", "available", "occupied"),
            "active_session": ("reserved", "reserved", "occupied"),
            "paid_session": ("reserved", "reserved", "occupied"),
            "completed_session": ("unknown", "available", "occupied"),
        }
        for allocation, statuses in scenarios.items():
            self.db.execute("DELETE FROM reservations")
            self.db.execute("DELETE FROM parking_sessions")
            self._set_allocation(allocation)
            for reading, status in zip((None, False, True), statuses):
                with self.subTest(allocation=allocation, reading=reading):
                    timestamp = None if reading is None else NOW
                    self.db.execute(
                        "UPDATE parking_spots SET is_occupied = ?, updated_at = ? WHERE id = 1",
                        (reading, timestamp),
                    )
                    response = self.client.get("/api/parking/spots")
                    self.assertEqual(response.status_code, 200)
                    spot = response.get_json()["spots"][0]
                    self.assertIs(spot["is_occupied"], reading)
                    self.assertEqual(spot["updated_at"], timestamp)
                    self.assertEqual(spot["status"], status)
                    self.assertIs(spot["is_available"], status == "available")
            if allocation == "expired_reservation":
                self.assertEqual(self.db.execute("SELECT status FROM reservations").fetchone()[0], "active")

    def _set_allocation(self, allocation):
        if allocation in ("reservation", "expired_reservation"):
            expires_at = NOW if allocation == "expired_reservation" else NOW + 60
            self.db.execute(
                """
                INSERT INTO reservations (user_id, vehicle_id, spot_id, created_at, expires_at, status)
                VALUES (1, 1, 1, ?, ?, 'active')
                """,
                (NOW - 60, expires_at),
            )
        elif allocation.endswith("_session"):
            status = allocation.removesuffix("_session")
            self.db.execute(
                """
                INSERT INTO parking_sessions (user_id, vehicle_id, spot_id, entry_time, exit_time, status, license_plate)
                VALUES (1, 1, 1, ?, ?, ?, 'CJ12ABC')
                """,
                (NOW - 60, NOW if status == "completed" else None, status),
            )


if __name__ == "__main__":
    unittest.main()
