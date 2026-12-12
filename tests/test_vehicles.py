import re
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path

from backend import database
from backend.app import create_app


class VehicleRouteTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "parking.sqlite3"
        database.initialize_database(path)
        self.db = database.connect(path)
        self.addCleanup(self.db.close)
        self.db.executemany(
            "INSERT INTO users (username, email, password_hash, role, created_at) VALUES (?, ?, ?, ?, ?)",
            [("Alice", "a@example.test", "mock", "user", 1), ("Bob", "b@example.test", "mock", "admin", 1)],
        )
        app = create_app(path)
        app.config.update(TESTING=True, SECRET_KEY="vehicle-test-only", SESSION_COOKIE_SECURE=False)
        self.alice = self.client_for(app, 1)
        self.bob = self.client_for(app, 2)
        self.guest = app.test_client()

    def client_for(self, app, user_id):
        client = app.test_client()
        with client.session_transaction() as session:
            session["user_id"] = user_id
            session["expires_at"] = int(time.time()) + 600
        return client

    def token(self, client):
        response = client.get("/vehicles")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        return re.search(rb'name="csrf_token" value="([^"]+)"', response.data).group(1).decode("ascii")

    def add(self, client, plate, **extra):
        return client.post("/vehicles", data={
            "csrf_token": self.token(client), "license_plate": plate, **extra,
        })

    def archive(self, client, vehicle_id):
        return client.post(f"/vehicles/{vehicle_id}/archive", data={"csrf_token": self.token(client)})

    def test_guest_cannot_view_or_change_vehicles(self):
        for response in (
            self.guest.get("/vehicles"), self.guest.post("/vehicles"),
            self.guest.post("/vehicles/1/archive"),
        ):
            self.assertEqual((response.status_code, response.location), (303, "/login"))

    def test_normalization_duplicates_and_account_isolation(self):
        self.assertEqual(self.add(self.alice, " cj 12 Abc ", user_id=2).status_code, 303)
        self.assertEqual(self.add(self.alice, "CJ12ABC").status_code, 409)
        self.assertEqual(self.add(self.alice, "CJ12ABCM").status_code, 400)
        self.assertEqual(self.add(self.bob, "CJ12ABC").status_code, 303)
        self.assertEqual(self.add(self.alice, "B123XYZ").status_code, 303)
        self.assertNotIn(b"B123XYZ", self.bob.get("/vehicles").data)
        self.assertEqual(self.archive(self.bob, 1).status_code, 404)
        self.assertEqual(self.archive(self.bob, 999).status_code, 404)
        self.assertEqual(self.bob.get("/vehicles/1/archive").status_code, 405)
        self.assertEqual(
            [tuple(row) for row in self.db.execute(
                "SELECT user_id, license_plate, is_archived FROM vehicles ORDER BY id"
            )],
            [(1, "CJ12ABC", 0), (2, "CJ12ABC", 0), (1, "B123XYZ", 0)],
        )

    def test_archive_and_reactivate_keep_identity_and_other_account(self):
        self.add(self.alice, "CJ12ABC")
        self.add(self.bob, "CJ12ABC")
        original = self.db.execute("SELECT id, created_at FROM vehicles WHERE user_id = 1").fetchone()
        self.assertEqual(self.archive(self.alice, original["id"]).status_code, 303)
        self.assertIn(b"Archived vehicles", self.alice.get("/vehicles").data)
        self.assertNotIn(b"Archived vehicles", self.bob.get("/vehicles").data)
        self.assertEqual(database.list_vehicles(self.db, 1), [])
        self.assertIsNotNone(database.get_selectable_vehicle(self.db, 2, 2))
        self.assertEqual(self.add(self.alice, "cj 12 abc").status_code, 303)
        restored = self.db.execute("SELECT id, created_at, is_archived FROM vehicles WHERE user_id = 1").fetchone()
        self.assertEqual(tuple(restored), (*original, 0))

    def test_dialog_archive_preserves_account_owned_history(self):
        self.add(self.alice, "CJ12ABC")
        self.add(self.bob, "CJ12ABC")
        self.db.execute(
            "INSERT INTO parking_sessions (user_id, vehicle_id, spot_id, entry_time, exit_time, status, license_plate) "
            "VALUES (1, 1, 1, 10, 20, 'completed', 'CJ12ABC')"
        )
        headers = {"Accept": "application/json"}
        self.assertEqual(self.guest.post("/vehicles", headers=headers).status_code, 401)
        self.assertEqual(self.alice.post("/vehicles/1/archive", headers=headers).status_code, 400)
        response = self.alice.post("/vehicles/1/archive", headers=headers, data={"csrf_token": self.token(self.alice)})
        self.assertEqual(response.get_json(), {"ok": True})
        account = self.alice.get("/api/reservations").get_json()
        self.assertEqual(account["vehicles"], [])
        self.assertEqual(account["archived_vehicles"], [{"id": 1, "license_plate": "CJ12ABC"}])
        self.assertEqual([visit["id"] for visit in account["parking_sessions"]], [1])
        self.assertEqual(self.bob.get("/api/reservations").get_json()["parking_sessions"], [])
        response = self.alice.post("/vehicles", headers=headers, data={
            "csrf_token": self.token(self.alice), "license_plate": "CJ12ABC",
        })
        self.assertEqual(response.get_json(), {"ok": True})
        self.assertEqual(self.alice.get("/api/reservations").get_json()["vehicles"], [{"id": 1, "license_plate": "CJ12ABC"}])

    def test_archiving_with_an_unfinished_session_returns_conflict(self):
        self.add(self.alice, "CJ12ABC")
        self.db.execute(
            "INSERT INTO parking_sessions (user_id, vehicle_id, spot_id, entry_time, status, license_plate) "
            "VALUES (1, 1, 1, 10, 'paid', 'CJ12ABC')"
        )
        self.assertEqual(self.archive(self.alice, 1).status_code, 409)
        self.assertIsNotNone(database.get_selectable_vehicle(self.db, 1, 1))

    def test_both_writes_require_valid_csrf(self):
        self.add(self.alice, "CJ12ABC")
        for path in ("/vehicles", "/vehicles/1/archive"):
            for token in ({}, {"csrf_token": "x" * 43}, {"csrf_token": "é" * 43},
                          {"csrf_token": self.token(self.bob)}):
                with self.subTest(path=path, token=token):
                    response = self.alice.post(path, data={"license_plate": "B123ABC", **token})
                    self.assertEqual(response.status_code, 400)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM vehicles").fetchone()[0], 1)
        self.assertIsNotNone(database.get_selectable_vehicle(self.db, 1, 1))

    def test_vehicle_operations_participate_in_caller_transaction(self):
        with self.assertRaisesRegex(RuntimeError, "cancel"):
            with database.write_transaction(self.db):
                vehicle_id = database.add_or_reactivate_vehicle(self.db, 1, "CJ12ABC")
                self.assertTrue(database.archive_vehicle(self.db, 1, vehicle_id))
                self.assertEqual(database.add_or_reactivate_vehicle(self.db, 1, "CJ12ABC"), vehicle_id)
                raise RuntimeError("cancel")
        self.assertEqual(database.list_vehicles(self.db, 1, include_archived=True), [])
