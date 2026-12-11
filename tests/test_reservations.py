import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from backend import database
from backend.app import create_app


NOW = 1_800_000_000
CSRF = "a" * 43


class ReservationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "parking.sqlite3"
        database.initialize_database(path)
        self.db = database.connect(path)
        self.addCleanup(self.db.close)
        self.db.executescript("""
            INSERT INTO users (username, email, password_hash, created_at)
            VALUES ('Alice', 'alice@example.test', 'mock', 1), ('Bob', 'bob@example.test', 'mock', 1);
            INSERT INTO vehicles (user_id, license_plate, created_at)
            VALUES (1, 'CJ12ABC', 1), (2, 'CJ12ABC', 2), (2, 'B123XYZ', 3);
            UPDATE parking_spots SET is_occupied = 0, updated_at = 10;
        """)
        clock = patch("backend.reservations.time.time", return_value=NOW)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        with patch.dict(os.environ):
            os.environ.pop("SMART_PARKING_ARRIVAL_WINDOW_SECONDS", None)
            self.app = create_app(path)
        self.app.config.update(TESTING=True, SECRET_KEY="reservation-tests-only", SESSION_COOKIE_SECURE=False)
        self.alice = self.client_for(1)
        self.bob = self.client_for(2)

    def client_for(self, user_id, *, session_deadline=2_000_000_000):
        client = self.app.test_client()
        with client.session_transaction() as session:
            session.update(user_id=user_id, expires_at=session_deadline, csrf_token=CSRF)
        return client

    def reserve(self, client, spot="P1", **fields):
        return client.post("/api/reservations", data={"spot_number": spot, "csrf_token": CSRF, **fields})

    def cancel(self, client, reservation_id, token=CSRF):
        return client.post(f"/api/reservations/{reservation_id}/cancel", data={"csrf_token": token})

    def account_state(self, client):
        response = client.get("/api/reservations")
        self.assertEqual(response.status_code, 200)
        return response.get_json()

    def public_spot(self, number=1):
        return self.app.test_client().get("/api/parking/spots").get_json()["spots"][number - 1]

    def test_arrival_window_defaults_and_invalid_values(self):
        self.assertEqual(self.app.config["ARRIVAL_WINDOW_SECONDS"], 900)
        path = self.app.config["DATABASE_PATH"]
        with patch.dict(os.environ, {"SMART_PARKING_ARRIVAL_WINDOW_SECONDS": "120"}):
            self.assertEqual(create_app(path).config["ARRIVAL_WINDOW_SECONDS"], 120)
        for value in ("", "0", "-1", "1.5", "soon", "2147483648"):
            with self.subTest(value=value), patch.dict(os.environ, {"SMART_PARKING_ARRIVAL_WINDOW_SECONDS": value}):
                with self.assertRaisesRegex(ValueError, "SMART_PARKING_ARRIVAL_WINDOW_SECONDS"):
                    create_app(path)

    def test_create_with_saved_vehicle_and_get_account_scoped_data(self):
        response = self.reserve(self.alice, vehicle_id=1)
        self.assertEqual(response.status_code, 201)
        state = self.account_state(self.alice)
        self.assertEqual(state["server_now"], NOW)
        self.assertEqual(state["reservations"], [{
            "id": response.get_json()["reservation_id"], "spot_number": "P1",
            "license_plate": "CJ12ABC", "status": "active", "created_at": NOW, "expires_at": NOW + 900,
        }])
        self.assertEqual(self.account_state(self.bob)["reservations"], [])
        self.assertEqual(self.public_spot()["status"], "reserved")
        self.assertEqual(set(self.public_spot()), {"id", "spot_number", "status", "is_available", "is_occupied", "updated_at"})
        page = self.alice.get("/")
        self.assertIn(b'id="reservation-form"', page.data)
        self.assertIn(b"CJ12ABC", page.data)
        self.assertNotIn(b"B123XYZ", page.data)

    def test_manual_plate_reuses_active_and_saves_new_plate(self):
        self.assertEqual(self.reserve(self.alice, license_plate=" cj 12 abc ").status_code, 201)
        self.assertEqual(self.reserve(self.alice, "P2", license_plate=" b 125 abc ").status_code, 201)
        state = self.account_state(self.alice)
        self.assertEqual({row["license_plate"] for row in state["vehicles"]}, {"CJ12ABC", "B125ABC"})
        self.assertEqual(len(state["reservations"]), 2)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM vehicles WHERE user_id = 1").fetchone()[0], 2)
        self.assertEqual(self.db.execute("SELECT vehicle_id FROM reservations WHERE spot_id = 1").fetchone()[0], 1)

    def test_manual_plate_reactivates_existing_row_without_changing_identity(self):
        self.assertTrue(database.archive_vehicle(self.db, 1, 1))
        self.assertEqual(self.reserve(self.alice, vehicle_id=1).status_code, 400)
        self.assertEqual(self.reserve(self.alice, license_plate="cj12abc").status_code, 201)
        row = self.db.execute("SELECT id, created_at, is_archived FROM vehicles WHERE user_id = 1").fetchone()
        self.assertEqual(tuple(row), (1, 1, 0))
        self.assertEqual(self.account_state(self.alice)["vehicles"], [{"id": 1, "license_plate": "CJ12ABC"}])

    def test_rolls_back_new_vehicle_and_reactivation_after_insert_conflict(self):
        self.assertEqual(self.reserve(self.bob, vehicle_id=3).status_code, 201)
        self.assertTrue(database.archive_vehicle(self.db, 1, 1))
        for plate in ("B126ABC", "cj 12 abc"):
            with self.subTest(plate=plate):
                self.assertEqual(self.reserve(self.alice, license_plate=plate).status_code, 409)
        self.assertEqual(
            [tuple(row) for row in self.db.execute(
                "SELECT id, created_at, is_archived, license_plate FROM vehicles WHERE user_id = 1"
            )],
            [(1, 1, 1, "CJ12ABC")],
        )
        self.assertEqual(self.account_state(self.alice)["reservations"], [])

    def test_unknown_occupied_and_unfinished_session_spots_are_unavailable(self):
        self.db.execute("UPDATE parking_spots SET is_occupied = NULL, updated_at = NULL WHERE id = 1")
        self.db.execute("UPDATE parking_spots SET is_occupied = 1 WHERE id = 2")
        self.db.execute(
            "INSERT INTO parking_sessions (user_id, vehicle_id, spot_id, entry_time, status, license_plate) "
            "VALUES (2, 3, 3, 10, 'paid', 'B123XYZ')"
        )
        for spot in ("P1", "P2", "P3"):
            with self.subTest(spot=spot):
                self.assertEqual(self.reserve(self.alice, spot, vehicle_id=1).status_code, 409)
        self.assertEqual(self.reserve(self.bob, "P4", vehicle_id=3).status_code, 409)

    def test_authorization_and_invalid_requests(self):
        guest = self.app.test_client()
        expired = self.client_for(1, session_deadline=NOW)
        with patch("backend.auth.time", return_value=NOW):
            for client in (guest, expired):
                self.assertEqual(client.get("/api/reservations").status_code, 401)
                self.assertEqual(self.reserve(client, vehicle_id=1).status_code, 401)
                self.assertEqual(self.cancel(client, 1).status_code, 401)
        for fields in ({}, {"vehicle_id": 1, "license_plate": "CJ12ABC"},
                       {"vehicle_id": 3}, {"vehicle_id": "9" * 19}, {"license_plate": "CJ12ABCM"}):
            with self.subTest(fields=fields):
                self.assertEqual(self.reserve(self.alice, **fields).status_code, 400)
        self.assertEqual(self.reserve(self.alice, "P99", vehicle_id=1).status_code, 400)

    def test_csrf_required_for_creation_and_cancellation(self):
        self.assertEqual(self.reserve(self.alice, vehicle_id=1).status_code, 201)
        for token in ("", "é" * 43, "x" * 43):
            with self.subTest(token=token):
                response = self.alice.post("/api/reservations", data={
                    "spot_number": "P2", "license_plate": "B125ABC", "csrf_token": token,
                })
                self.assertEqual(response.status_code, 400)
                self.assertEqual(self.cancel(self.alice, 1, token).status_code, 400)
        self.assertEqual(len(self.account_state(self.alice)["vehicles"]), 1)
        self.assertEqual(self.public_spot()["status"], "reserved")

    def test_cancel_is_owned_releases_spot_and_preserves_history(self):
        self.reserve(self.alice, vehicle_id=1)
        self.assertEqual(self.cancel(self.bob, 1).status_code, 404)
        self.assertEqual(self.public_spot()["status"], "reserved")
        self.clock.return_value = NOW + 899
        self.assertEqual(self.cancel(self.alice, 1).status_code, 200)
        self.assertEqual(self.cancel(self.alice, 1).status_code, 409)
        self.assertEqual(self.account_state(self.alice)["reservations"][0]["status"], "cancelled")
        self.assertEqual(self.public_spot()["status"], "available")
        self.assertEqual(self.reserve(self.bob, vehicle_id=2).status_code, 201)

    def test_exact_expiration_deadline_is_visible_before_lazy_write(self):
        self.reserve(self.alice, vehicle_id=1)
        self.clock.return_value = NOW + 899
        self.assertEqual(self.public_spot()["status"], "reserved")
        self.assertEqual(self.account_state(self.alice)["reservations"][0]["status"], "active")
        self.clock.return_value = NOW + 900
        self.assertEqual(self.public_spot()["status"], "available")
        self.assertEqual(self.account_state(self.alice)["reservations"][0]["status"], "expired")
        self.assertEqual(self.cancel(self.alice, 1).status_code, 409)
        self.assertEqual(self.db.execute("SELECT status FROM reservations WHERE id = 1").fetchone()[0], "active")
        self.assertEqual(self.reserve(self.bob, vehicle_id=2).status_code, 201)
        self.assertEqual(self.db.execute("SELECT status FROM reservations WHERE id = 1").fetchone()[0], "expired")

    def test_concurrent_spot_or_plate_allocation_has_one_winner(self):
        for second_spot, second_vehicle in (("P1", 3), ("P2", 2)):
            with self.subTest(second_spot=second_spot, second_vehicle=second_vehicle):
                start = Barrier(2, timeout=5)

                def try_reserve(user_id, spot, vehicle_id):
                    client = self.client_for(user_id)
                    start.wait()
                    return self.reserve(client, spot, vehicle_id=vehicle_id).status_code

                with ThreadPoolExecutor(max_workers=2) as pool:
                    first = pool.submit(try_reserve, 1, "P1", 1)
                    second = pool.submit(try_reserve, 2, second_spot, second_vehicle)
                    self.assertCountEqual([first.result(), second.result()], [201, 409])
                self.assertEqual(self.db.execute("SELECT COUNT(*) FROM reservations").fetchone()[0], 1)
                self.db.execute("DELETE FROM reservations")
