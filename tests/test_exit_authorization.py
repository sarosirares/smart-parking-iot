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


NOW = 1_800_000_000


class ExitAuthorizationTests(unittest.TestCase):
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
        os.environ.pop("SMART_PARKING_EXIT_TIMEOUT_SECONDS", None)
        os.environ.pop("SMART_PARKING_SENSOR_MAX_AGE_SECONDS", None)
        self.session_id = self.insert_session()
        self.set_sensor(1, False)

    def insert_session(self, plate="B12ABC", spot=1, status="active"):
        return self.db.execute(
            "INSERT INTO parking_sessions (license_plate, spot_id, entry_time, status) VALUES (?, ?, ?, ?)",
            (plate, spot, NOW - 120, status),
        ).lastrowid

    def add_payment(self, *, session_id=None, paid_at=NOW - 60, valid_until=NOW + 60):
        if session_id is None:
            session_id = self.session_id
        payment_id = self.db.execute(
            "INSERT INTO payments (session_id, amount, paid_at, valid_until) VALUES (?, 9, ?, ?)",
            (session_id, paid_at, valid_until),
        ).lastrowid
        self.db.execute("UPDATE parking_sessions SET status = 'paid' WHERE id = ?", (session_id,))
        return payment_id

    def stored_session_state(self):
        return tuple(self.db.execute(
            "SELECT status, exit_time FROM parking_sessions WHERE id = ?", (self.session_id,)
        ).fetchone())

    def set_sensor(self, spot, reading, *, updated_at=NOW):
        self.db.execute(
            "UPDATE parking_spots SET is_occupied = ?, updated_at = ? WHERE id = ?",
            (reading, None if reading is None else updated_at, spot),
        )

    def test_denies_unknown_invalid_unpaid_and_paid_without_payment(self):
        with self.assertRaisesRegex(sessions.ExitConflict, "No unfinished"):
            sessions.authorize_exit(self.db, "B123XYZ")
        with self.assertRaises(ValueError):
            sessions.authorize_exit(self.db, "not a plate")
        with self.assertRaisesRegex(sessions.ExitConflict, "latest payment"):
            sessions.authorize_exit(self.db, "B12ABC")
        self.db.execute("UPDATE parking_sessions SET status = 'paid' WHERE id = ?", (self.session_id,))
        with self.assertRaisesRegex(sessions.ExitConflict, "latest payment"):
            sessions.authorize_exit(self.db, "B12ABC")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM exit_authorizations").fetchone()[0], 0)

    def test_latest_payment_controls_exit_at_exact_deadline(self):
        self.add_payment(paid_at=NOW - 100, valid_until=NOW + 100)
        self.add_payment(paid_at=NOW - 50, valid_until=NOW)
        with self.assertRaisesRegex(sessions.ExitConflict, "latest payment"):
            sessions.authorize_exit(self.db, "B12ABC")
        new_payment = self.add_payment(paid_at=NOW - 50, valid_until=NOW + 1)
        permit = sessions.authorize_exit(self.db, " b 12 abc ")
        self.assertEqual(permit["payment_id"], new_payment)
        self.assertEqual(permit["expires_at"], NOW + 15)
        self.assertEqual(self.stored_session_state(), ("paid", None))

    def test_full_permit_window_survives_payment_expiry_and_retries(self):
        self.add_payment(valid_until=NOW + 1)
        permit = sessions.authorize_exit(self.db, "B12ABC")
        self.clock.return_value = NOW + 1
        self.assertEqual(dict(sessions.authorize_exit(self.db, "b12abc")), dict(permit))
        self.clock.return_value = NOW + 14
        self.assertEqual(dict(sessions.authorize_exit(self.db, "B12ABC")), dict(permit))
        result = sessions.confirm_exit(self.db, permit["id"])
        self.assertEqual(result, {"session_id": self.session_id, "exit_time": NOW + 14})
        self.clock.return_value = NOW + 80
        self.assertEqual(sessions.confirm_exit(self.db, permit["id"]), result)
        self.assertEqual(self.stored_session_state(), ("completed", NOW + 14))

    def test_assigned_spot_must_be_clear_and_fresh_before_issuing_permit(self):
        os.environ["SMART_PARKING_SENSOR_MAX_AGE_SECONDS"] = "8"
        self.add_payment()
        self.set_sensor(2, False)
        for reading, updated_at, reason in (
            (True, NOW, "spot_occupied"),
            (None, NOW, "spot_unknown"),
            (False, NOW - 8, "spot_unknown"),
        ):
            with self.subTest(reading=reading, updated_at=updated_at):
                self.set_sensor(1, reading, updated_at=updated_at)
                with self.assertRaises(sessions.ExitConflict) as denied:
                    sessions.authorize_exit(self.db, "B12ABC")
                self.assertEqual(denied.exception.reason, reason)
                self.assertEqual(self.db.execute("SELECT COUNT(*) FROM exit_authorizations").fetchone()[0], 0)
                self.assertEqual(self.stored_session_state(), ("paid", None))
        self.set_sensor(1, False, updated_at=NOW - 7)
        self.assertEqual(sessions.authorize_exit(self.db, "B12ABC")["session_id"], self.session_id)

    def test_pending_permit_rechecks_spot_without_extending_deadline(self):
        os.environ["SMART_PARKING_SENSOR_MAX_AGE_SECONDS"] = "8"
        self.add_payment(valid_until=NOW + 1)
        permit = sessions.authorize_exit(self.db, "B12ABC")
        self.clock.return_value += 8
        for reading, updated_at, reason in (
            (True, NOW + 8, "spot_occupied"),
            (None, NOW + 8, "spot_unknown"),
            (False, NOW, "spot_unknown"),
        ):
            with self.subTest(reading=reading, updated_at=updated_at):
                self.set_sensor(1, reading, updated_at=updated_at)
                with self.assertRaises(sessions.ExitConflict) as denied:
                    sessions.authorize_exit(self.db, "B12ABC")
                self.assertEqual(denied.exception.reason, reason)
                stored, = self.db.execute("SELECT * FROM exit_authorizations").fetchall()
                self.assertEqual(dict(stored), dict(permit))
                self.assertEqual(self.stored_session_state(), ("paid", None))
        self.set_sensor(1, False, updated_at=NOW + 8)
        self.assertEqual(dict(sessions.authorize_exit(self.db, "B12ABC")), dict(permit))

    def test_first_confirmation_at_exact_deadline_leaves_session_allocated(self):
        self.set_sensor(1, 0)
        self.add_payment(valid_until=NOW + 2)
        permit = sessions.authorize_exit(self.db, "B12ABC")
        self.clock.return_value = NOW + 15
        with self.assertRaisesRegex(sessions.ExitConflict, "Reconcile"):
            sessions.confirm_exit(self.db, permit["id"])
        with self.assertRaisesRegex(sessions.ExitConflict, "latest payment"):
            sessions.authorize_exit(self.db, "B12ABC")
        self.assertEqual(self.stored_session_state(), ("paid", None))
        self.assertIsNone(sessions.select_guest_spot(self.db))

    def test_valid_payment_allows_replacement_after_expiry_but_old_id_stays_invalid(self):
        self.add_payment()
        old = sessions.authorize_exit(self.db, "B12ABC")
        self.clock.return_value = NOW + 15
        replacement = sessions.authorize_exit(self.db, "B12ABC")
        self.assertNotEqual(replacement["id"], old["id"])
        self.assertEqual(replacement["expires_at"], NOW + 30)
        with self.assertRaises(sessions.ExitConflict):
            sessions.confirm_exit(self.db, old["id"])
        with self.assertRaisesRegex(sessions.ExitConflict, "No matching"):
            sessions.confirm_exit(self.db, "invalid-permit")
        self.assertEqual(sessions.confirm_exit(self.db, replacement["id"])["session_id"], self.session_id)

    def test_confirm_releases_logical_allocation_without_changing_sensor_readings(self):
        self.add_payment()
        for spot in (1, 2, 3):
            self.set_sensor(spot, False)
            if spot != 1:
                session_id = self.insert_session(f"CJ2{spot}ABC", spot)
                self.add_payment(session_id=session_id)
        client = create_app(self.path).test_client()

        def spots():
            return client.get("/api/parking/spots").get_json()["spots"][:3]

        permits = [sessions.authorize_exit(self.db, plate) for plate in ("B12ABC", "CJ22ABC", "CJ23ABC")]
        self.set_sensor(2, True)
        self.set_sensor(3, None)
        self.assertEqual([spot["status"] for spot in spots()], ["reserved", "occupied", "reserved"])
        for permit in permits:
            sessions.confirm_exit(self.db, permit["id"])
        self.assertEqual(
            [(spot["status"], spot["is_occupied"], spot["updated_at"]) for spot in spots()],
            [("available", False, NOW), ("occupied", True, NOW), ("unknown", None, None)],
        )
        self.assertEqual(sessions.select_guest_spot(self.db)["id"], 1)

    def test_confirmed_authorization_cannot_complete_later_visit(self):
        self.add_payment()
        permit = sessions.authorize_exit(self.db, "B12ABC")
        original = sessions.confirm_exit(self.db, permit["id"])
        self.clock.return_value = NOW + 60
        later = self.insert_session()
        self.add_payment(session_id=later, paid_at=NOW + 60, valid_until=NOW + 120)
        new_permit = sessions.authorize_exit(self.db, "B12ABC")
        self.assertEqual(sessions.confirm_exit(self.db, permit["id"]), original)
        self.assertEqual(sessions.find_unfinished_session(self.db, "B12ABC")["id"], later)
        self.assertEqual(sessions.confirm_exit(self.db, new_permit["id"])["session_id"], later)

    def test_confirmation_failure_rolls_back_session_completion_and_permit(self):
        self.add_payment()
        permit = sessions.authorize_exit(self.db, "B12ABC")
        self.db.execute("""
            CREATE TEMP TRIGGER fail_exit BEFORE UPDATE ON exit_authorizations
            WHEN NEW.status = 'confirmed'
            BEGIN SELECT RAISE(ABORT, 'Confirmation test failure'); END
        """)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "Confirmation test failure"):
            sessions.confirm_exit(self.db, permit["id"])
        self.assertEqual(self.stored_session_state(), ("paid", None))
        self.assertEqual(dict(sessions.authorize_exit(self.db, "B12ABC")), dict(permit))
        self.db.execute("DROP TRIGGER fail_exit")
        self.assertEqual(sessions.confirm_exit(self.db, permit["id"])["exit_time"], NOW)

    def test_concurrent_authorization_and_confirmation_are_idempotent(self):
        self.add_payment()

        def race(operation, argument):
            barrier = Barrier(2, timeout=5)

            def invoke(_index):
                with closing(database.connect(self.path)) as connection:
                    barrier.wait()
                    return operation(connection, argument)

            with ThreadPoolExecutor(max_workers=2) as pool:
                return list(pool.map(invoke, range(2)))

        left, right = race(sessions.authorize_exit, "B12ABC")
        self.assertEqual(dict(left), dict(right))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM exit_authorizations").fetchone()[0], 1)
        first, second = race(sessions.confirm_exit, left["id"])
        self.assertEqual(first, second)
        self.assertEqual(self.stored_session_state(), ("completed", NOW))

    def test_exit_timeout_setting_and_schema_upgrade_are_repeatable(self):
        self.add_payment()
        # Reconstruct the prior schema using the unchanged statements around
        # the additive exit definitions.
        old_path = self.path.with_name("prior.sqlite3")
        schema = database.SCHEMA_PATH.read_text(encoding="utf-8")
        before, exit_and_seed = schema.split("CREATE UNIQUE INDEX IF NOT EXISTS payments_exit_identity", 1)
        _, seed = exit_and_seed.split("INSERT INTO parking_spots", 1)
        with closing(database.connect(old_path)) as old:
            old.executescript(before + "INSERT INTO parking_spots" + seed)
            old.execute(
                "INSERT INTO parking_sessions (id, license_plate, spot_id, entry_time, status) "
                "VALUES (9, 'B12ABC', 1, ?, 'paid')", (NOW - 120,),
            )
            old.execute("INSERT INTO payments VALUES (7, 9, 9, ?, ?)", (NOW - 60, NOW + 60))
            old.execute("UPDATE parking_spots SET is_occupied = 0, updated_at = ? WHERE id = 1", (NOW,))
            database.initialize_database(old_path)
            for value in ("0", "junk"):
                with patch.dict(os.environ, {"SMART_PARKING_EXIT_TIMEOUT_SECONDS": value}):
                    with self.assertRaisesRegex(ValueError, "SMART_PARKING_EXIT_TIMEOUT_SECONDS"):
                        sessions.authorize_exit(old, "B12ABC")
            with patch.dict(os.environ, {"SMART_PARKING_EXIT_TIMEOUT_SECONDS": "30"}):
                permit = sessions.authorize_exit(old, "B12ABC")
            self.assertEqual((permit["session_id"], permit["payment_id"], permit["expires_at"]), (9, 7, NOW + 30))
            database.initialize_database(old_path)
            self.assertEqual(dict(sessions.authorize_exit(old, "B12ABC")), dict(permit))
            self.assertEqual(old.execute("PRAGMA foreign_key_check").fetchall(), [])
