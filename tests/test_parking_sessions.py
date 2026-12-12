import os
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from backend import database, parking_sessions as sessions
from backend.app import create_app
from backend.payments import account_sessions
from test_database import PREVIOUS_SESSION_SCHEMA


NOW = 1_800_000_000


class ParkingSessionTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "parking.sqlite3"
        database.initialize_database(self.path)
        self.db = database.connect(self.path)
        self.addCleanup(self.db.close)
        clock = patch("backend.parking_sessions.time.time", return_value=NOW)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        environment = patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("SMART_PARKING_ENTRY_TIMEOUT_SECONDS", None)
        self.db.create_function("unixepoch", 0, lambda: self.clock.return_value)
        self.db.executescript("""
            INSERT INTO users (username, email, password_hash, created_at)
            VALUES ('Alice', 'alice@example.test', 'mock', 1), ('Bob', 'bob@example.test', 'mock', 1);
            INSERT INTO vehicles (user_id, license_plate, created_at)
            VALUES (1, 'CJ12ABC', 1), (2, 'CJ12ABC', 1), (2, 'B123XYZ', 1);
        """)

    def free_spots(self, *spot_ids):
        self.db.executemany(
            "UPDATE parking_spots SET is_occupied = 0, updated_at = ? WHERE id = ?",
            [(NOW, spot) for spot in spot_ids],
        )

    def reserve(self, spot_id=1, window=900):
        return database.reserve_for_account(self.db, 1, f"P{spot_id}", window, vehicle_id=1)

    def test_guest_sessions_ignore_zero_one_or_multiple_account_associations(self):
        self.free_spots(1, 2, 3)
        for raw_plate, expected in (("cj 15 aBc", "CJ15ABC"), ("b123xyz", "B123XYZ"), ("CJ12ABC", "CJ12ABC")):
            with self.subTest(plate=raw_plate):
                hold = sessions.authorize_entry(self.db, raw_plate)
                self.assertIsNone(sessions.find_unfinished_session(self.db, raw_plate))
                session_id = sessions.confirm_entry(self.db, hold["id"])
                session = sessions.find_unfinished_session(self.db, raw_plate)
                self.assertEqual((session["id"], session["license_plate"]), (session_id, expected))
                self.assertEqual([session[field] for field in ("user_id", "vehicle_id", "reservation_id")],
                                 [None, None, None])
        with create_app(self.path).app_context():
            self.assertEqual(account_sessions(self.db, 1, self.clock.return_value), [])
            self.assertEqual(account_sessions(self.db, 2, self.clock.return_value), [])
        self.assertTrue(database.archive_vehicle(self.db, 1, 1))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM vehicles").fetchone()[0], 3)

    def test_authorize_is_separate_and_repeated_requests_do_not_extend_hold(self):
        self.free_spots(2)
        assignment = sessions.evaluate_entry_eligibility(self.db, "B12ABC")
        self.assertEqual(assignment.spot_id, 2)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM entry_authorizations").fetchone()[0], 0)
        hold = sessions.authorize_entry(self.db, "B12ABC")
        self.assertEqual(hold["expires_at"], NOW + 15)
        self.clock.return_value += 10
        self.assertEqual(dict(sessions.authorize_entry(self.db, "b 12 abc")), dict(hold))
        self.assertIsNone(sessions.find_unfinished_session(self.db, "B12ABC"))
        with self.assertRaises(sessions.EntryConflict):
            sessions.authorize_entry(self.db, "B13ABC")
        session_id = sessions.confirm_entry(self.db, hold["id"])
        self.assertEqual(sessions.find_unfinished_session(self.db, "B12ABC")["entry_time"], NOW + 10)
        self.clock.return_value = NOW + 100
        self.assertEqual(sessions.confirm_entry(self.db, hold["id"]), session_id)
        with self.assertRaises(sessions.EntryConflict):
            sessions.authorize_entry(self.db, "B12ABC")

    def test_timeout_configuration_and_exact_expiry_without_confirmation(self):
        self.free_spots(1)
        for invalid in ("", "0", "-1", "3.5", "2147483648"):
            with self.subTest(value=invalid), patch.dict(os.environ, {"SMART_PARKING_ENTRY_TIMEOUT_SECONDS": invalid}):
                with self.assertRaisesRegex(ValueError, "SMART_PARKING_ENTRY_TIMEOUT_SECONDS"):
                    sessions.authorize_entry(self.db, "B12ABC")
        with patch.dict(os.environ, {"SMART_PARKING_ENTRY_TIMEOUT_SECONDS": "3"}):
            hold = sessions.authorize_entry(self.db, "B12ABC")
        self.assertEqual(hold["expires_at"], NOW + 3)
        self.clock.return_value = NOW + 3
        with self.assertRaisesRegex(sessions.EntryConflict, "Reconcile"):
            sessions.confirm_entry(self.db, hold["id"])
        self.assertIsNone(sessions.find_unfinished_session(self.db, "B12ABC"))
        new_hold = sessions.authorize_entry(self.db, "B12ABC")
        self.assertNotEqual(new_hold["id"], hold["id"])
        self.assertEqual(new_hold["spot_id"], hold["spot_id"])
        self.assertIsNotNone(self.db.execute(
            "SELECT closed_at FROM entry_authorizations WHERE id = ?", (hold["id"],)
        ).fetchone()[0])

    def test_hold_state_in_public_map_and_paid_session_keeps_allocation(self):
        self.free_spots(1)
        client = create_app(self.path).test_client()

        def first_spot():
            return client.get("/api/parking/spots").get_json()["spots"][0]

        hold = sessions.authorize_entry(self.db, "B12ABC")
        spot = first_spot()
        self.assertEqual((spot["is_occupied"], spot["status"]), (False, "reserved"))
        self.assertEqual(set(spot), {"id", "spot_number", "is_occupied", "updated_at", "status", "is_available"})
        self.db.execute("UPDATE parking_spots SET is_occupied = 1 WHERE id = 1")
        self.assertEqual(first_spot()["status"], "occupied")
        session_id = sessions.confirm_entry(self.db, hold["id"])
        self.db.execute("UPDATE parking_spots SET is_occupied = 0 WHERE id = 1")
        self.db.execute("UPDATE parking_sessions SET status = 'paid' WHERE id = ?", (session_id,))
        self.clock.return_value = NOW + 60
        self.assertEqual(first_spot()["status"], "reserved")
        self.assertEqual(sessions.find_unfinished_session(self.db, "B12ABC")["status"], "paid")
        self.assertIsNone(sessions.select_guest_spot(self.db))

    def test_reserved_entry_in_full_lot_and_only_owner_can_list_session(self):
        self.free_spots(3)
        reservation_id = self.reserve(3, window=7)
        self.assertIsNone(sessions.select_guest_spot(self.db))
        hold = sessions.authorize_entry(self.db, "CJ12ABC")
        self.assertEqual((hold["spot_id"], hold["reservation_id"], hold["expires_at"]), (3, reservation_id, NOW + 7))
        with self.assertRaises(sessions.EntryConflict):
            sessions.confirm_reserved_entry(self.db, reservation_id, 1, None)
        with self.assertRaisesRegex(database.ReservationConflict, "live entry authorization"):
            database.cancel_reservation(self.db, 1, reservation_id)
        self.assertFalse(database.cancel_reservation(self.db, 2, reservation_id))
        self.clock.return_value += 6
        session_id = sessions.confirm_entry(self.db, hold["id"])
        self.assertEqual(self.db.execute("SELECT status FROM reservations").fetchone()[0], "used")
        with create_app(self.path).app_context():
            owned = account_sessions(self.db, 1, self.clock.return_value)
            self.assertEqual([row["id"] for row in owned], [session_id])
            self.assertEqual(account_sessions(self.db, 2, self.clock.return_value), [])
        self.clock.return_value += 10
        self.assertEqual(sessions.confirm_reserved_entry(
            self.db, reservation_id, 1, authorization_id=hold["id"]
        ), session_id)

    def test_blocked_reserved_spot_retains_reservation_and_never_uses_guest_spot(self):
        self.free_spots(1, 2)
        reservation_id = self.reserve()
        for reading in (None, 1):
            with self.subTest(reading=reading):
                self.db.execute("UPDATE parking_spots SET is_occupied = ?, updated_at = ? WHERE id = 1",
                                (reading, None if reading is None else NOW))
                with self.assertRaisesRegex(sessions.EntryConflict, "reserved spot"):
                    sessions.authorize_entry(self.db, "CJ12ABC")
                self.assertEqual(self.db.execute("SELECT status FROM reservations WHERE id = ?", (reservation_id,))
                                 .fetchone()[0], "active")
                self.assertIsNone(sessions.find_unfinished_session(self.db, "CJ12ABC"))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM entry_authorizations").fetchone()[0], 0)

    def test_cancellation_and_map_release_at_hold_deadline(self):
        self.free_spots(1, 2)
        reservation_id = self.reserve()
        sessions.authorize_entry(self.db, "CJ12ABC")
        guest_hold = sessions.authorize_entry(self.db, "B12ABC")
        client = create_app(self.path).test_client()
        self.clock.return_value = NOW + 15
        self.assertEqual(client.get("/api/parking/spots").get_json()["spots"][1]["status"], "available")
        self.assertTrue(database.cancel_reservation(self.db, 1, reservation_id))
        with self.assertRaises(sessions.EntryConflict):
            sessions.confirm_entry(self.db, guest_hold["id"])

    def test_live_hold_blocks_reservation_and_direct_session_allocation_by_spot_and_plate(self):
        self.free_spots(1, 2)
        hold = sessions.authorize_entry(self.db, "CJ12ABC")
        for vehicle_id, spot_id, plate in ((3, 1, "B123XYZ"), (2, 2, "CJ12ABC")):
            with self.subTest(spot=spot_id):
                with self.assertRaisesRegex(database.ReservationConflict, "live entry authorization"):
                    database.reserve_for_account(self.db, 2, f"P{spot_id}", 60, vehicle_id=vehicle_id)
                with self.assertRaisesRegex(sqlite3.IntegrityError, "live entry authorization"):
                    self.db.execute(
                        "INSERT INTO parking_sessions (license_plate, spot_id, entry_time, status) VALUES (?, ?, ?, 'active')",
                        (plate, spot_id, NOW),
                    )
        sessions.confirm_entry(self.db, hold["id"])
        with self.assertRaisesRegex(sqlite3.IntegrityError, "unfinished parking session"):
            database.reserve_for_account(self.db, 2, "P2", 60, vehicle_id=2)

    def test_session_plate_and_owner_constraints(self):
        for user, vehicle, plate in (
            (1, None, "CJ12ABC"), (None, 1, "CJ12ABC"), (2, 1, "CJ12ABC"),
            (1, 1, "B12ABC"), (None, None, "CJ12ABCM"), (None, None, None),
        ):
            with self.subTest(user=user, vehicle=vehicle, plate=plate), self.assertRaises(sqlite3.IntegrityError):
                self.db.execute(
                    "INSERT INTO parking_sessions (user_id, vehicle_id, license_plate, spot_id, entry_time, status) "
                    "VALUES (?, ?, ?, 1, ?, 'active')", (user, vehicle, plate, NOW)
                )
        self.free_spots(1)
        reservation = self.reserve()
        with self.assertRaises(ValueError):
            sessions.confirm_reserved_entry(self.db, reservation, 1, None)

    def test_confirmation_failure_rolls_back_hold_and_reservation(self):
        self.free_spots(1)
        self.reserve()
        hold = sessions.authorize_entry(self.db, "CJ12ABC")
        self.db.execute("""
            CREATE TEMP TRIGGER fail_session BEFORE INSERT ON parking_sessions
            BEGIN SELECT RAISE(ABORT, 'Confirmation test failure'); END
        """)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "Confirmation test failure"):
            sessions.confirm_entry(self.db, hold["id"])
        self.assertEqual(self.db.execute("SELECT status FROM reservations").fetchone()[0], "active")
        self.assertEqual(dict(sessions.authorize_entry(self.db, "CJ12ABC")), dict(hold))
        self.db.execute("DROP TRIGGER fail_session")
        sessions.confirm_entry(self.db, hold["id"])

    def test_concurrent_authorizations_and_confirmations(self):
        self.free_spots(1)

        def race(operation, first, second):
            barrier = Barrier(2, timeout=5)

            def invoke(value):
                with closing(database.connect(self.path)) as connection:
                    connection.create_function("unixepoch", 0, lambda: NOW)
                    barrier.wait()
                    try:
                        return operation(connection, value)
                    except sessions.EntryConflict:
                        return None

            with ThreadPoolExecutor(max_workers=2) as pool:
                left, right = pool.submit(invoke, first), pool.submit(invoke, second)
                return left.result(), right.result()

        holds = race(sessions.authorize_entry, "B12ABC", "b 12 abc")
        self.assertEqual(holds[0]["id"], holds[1]["id"])
        self.assertIsNone(sessions.authorize_entry(self.db, "B12ABC")["session_id"])
        self.assertEqual(race(sessions.authorize_entry, "B13ABC", "B14ABC"), (None, None))
        session_ids = race(sessions.confirm_entry, holds[0]["id"], holds[1]["id"])
        self.assertEqual(session_ids[0], session_ids[1])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM parking_sessions").fetchone()[0], 1)
        self.free_spots(2)
        competing = race(sessions.authorize_entry, "B13ABC", "B14ABC")
        self.assertEqual(sum(hold is not None for hold in competing), 1)

    def test_reservation_and_guest_hold_concurrently_compete_for_capacity(self):
        self.free_spots(1)
        barrier = Barrier(2, timeout=5)

        def claim(guest):
            with closing(database.connect(self.path)) as connection:
                connection.create_function("unixepoch", 0, lambda: NOW)
                barrier.wait()
                try:
                    if guest:
                        sessions.authorize_entry(connection, "B12ABC")
                    else:
                        database.reserve_for_account(connection, 1, "P1", 60, vehicle_id=1)
                except (sessions.EntryConflict, database.ReservationConflict):
                    return False
                return True

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(claim, (True, False)))
        self.assertCountEqual(results, [True, False])


class ParkingSessionMigrationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "legacy.sqlite3"
        self.db = database.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.executescript(PREVIOUS_SESSION_SCHEMA)
        self.db.executescript("""
            INSERT INTO users VALUES (7, 'Alice', 'alice@example.test', 'mock', 'user', 100);
            INSERT INTO vehicles VALUES (9, 7, 'CJ12ABC', 101, 0);
            INSERT INTO reservations VALUES (10, 7, 9, 1, 102, 110, 'used');
            INSERT INTO parking_sessions VALUES (11, 7, 9, 1, 10, 103, 120, 'completed');
            INSERT INTO parking_sessions VALUES (13, 7, 9, 2, NULL, 200, NULL, 'paid');
            INSERT INTO payments VALUES (12, 11, 250, 115, 125);
            INSERT INTO payments VALUES (14, 13, 500, 205, 230);
        """)

    def snapshot(self):
        return [
            [tuple(row) for row in self.db.execute(sql)]
            for sql in (
                "SELECT * FROM users",
                "SELECT * FROM vehicles",
                "SELECT * FROM parking_spots",
                "SELECT * FROM reservations",
                "SELECT id, user_id, vehicle_id, spot_id, reservation_id, entry_time, exit_time, status "
                "FROM parking_sessions ORDER BY id",
                "SELECT * FROM payments ORDER BY id",
            )
        ]

    def test_rebuild_preserves_legacy_rows_and_foreign_keys_and_is_repeatable(self):
        before = self.snapshot()
        database.initialize_database(self.path)
        database.initialize_database(self.path)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual([row[0] for row in self.db.execute(
            "SELECT license_plate FROM parking_sessions ORDER BY id"
        )], ["CJ12ABC", "CJ12ABC"])
        self.assertEqual(self.db.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual(self.db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute("DELETE FROM parking_sessions WHERE id = 11")
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.execute(
                "INSERT INTO parking_sessions (license_plate, spot_id, entry_time, status) VALUES ('CJ12ABC', 3, 200, 'active')"
            )

    def test_late_migration_failure_restores_old_schema_and_all_records(self):
        before = self.snapshot()
        original_schema = self.db.execute("SELECT * FROM sqlite_schema ORDER BY name").fetchall()
        broken = self.path.with_name("broken.sql")
        broken.write_text(
            database.SCHEMA_PATH.read_text(encoding="utf-8")
            + "\nUPDATE parking_spots SET spot_number = 'Changed' WHERE id = 1;\n"
            "INSERT INTO missing_test_table VALUES (1);\n",
            encoding="utf-8",
        )
        with patch.object(database, "SCHEMA_PATH", broken):
            with self.assertRaisesRegex(sqlite3.OperationalError, "missing_test_table"):
                database.initialize_database(self.path)
        self.assertEqual(self.snapshot(), before)
        self.assertEqual(self.db.execute("SELECT * FROM sqlite_schema ORDER BY name").fetchall(), original_schema)
        database.initialize_database(self.path)
        self.assertEqual(self.snapshot(), before)
