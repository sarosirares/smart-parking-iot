import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier
from unittest.mock import patch

from backend import database


NOW = 1_800_000_000


class DatabaseTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "parking.sqlite3"
        database.initialize_database(self.path)
        self.connection = database.connect(self.path)
        self.addCleanup(self.connection.close)
        clock = patch("backend.database.time.time", return_value=NOW)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        self.connection.executemany(
            "INSERT INTO users (username, email, password_hash, created_at) VALUES (?, ?, ?, ?)",
            [("Alice", "alice@example.test", "mock-hash", NOW),
             ("Bob", "bob@example.test", "mock-hash", NOW)],
        )
        self.connection.executemany(
            "INSERT INTO vehicles (user_id, license_plate, created_at) VALUES (?, ?, ?)",
            [(1, "CJ01ABC", NOW), (2, "CJ01ABC", NOW), (2, "CJ02XYZ", NOW)],
        )
        self.spots = dict(self.connection.execute("SELECT spot_number, id FROM parking_spots"))

    def set_reading(self, spot, occupied):
        self.connection.execute(
            "UPDATE parking_spots SET is_occupied = ?, updated_at = ? WHERE id = ?",
            (occupied, NOW, self.spots[spot]),
        )

    def reserve(self, user_id=1, vehicle_id=1, spot="P1", window=60):
        return database.create_reservation(
            self.connection, user_id, vehicle_id, self.spots[spot], window
        )

    def insert_reservation(self, user_id, vehicle_id, spot, status="active"):
        return self.connection.execute(
            """
            INSERT INTO reservations (user_id, vehicle_id, spot_id, created_at, expires_at, status)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (user_id, vehicle_id, self.spots[spot], NOW, NOW + 60, status),
        ).lastrowid

    def insert_session(self, user_id, vehicle_id, spot, status="active", reservation_id=None):
        return self.connection.execute(
            """
            INSERT INTO parking_sessions
                (user_id, vehicle_id, spot_id, reservation_id, entry_time, exit_time, status)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (user_id, vehicle_id, self.spots[spot], reservation_id, NOW,
             NOW if status == "completed" else None, status),
        ).lastrowid

    def reservation_status(self, reservation_id):
        return self.connection.execute(
            "SELECT status FROM reservations WHERE id = ?", (reservation_id,)
        ).fetchone()["status"]

    def test_repeat_initialization_preserves_data_and_sensor_readings(self):
        initial = self.connection.execute(
            "SELECT spot_number, is_occupied, updated_at FROM parking_spots ORDER BY spot_number"
        ).fetchall()
        self.assertEqual([tuple(row) for row in initial], [
            ("P1", None, None), ("P2", None, None), ("P3", None, None), ("P4", None, None)
        ])
        self.set_reading("P1", 0)
        reservation = self.reserve()
        database.initialize_database(self.path)
        self.assertEqual(self.connection.execute("SELECT COUNT(*) FROM parking_spots").fetchone()[0], 4)
        self.assertEqual(self.connection.execute("SELECT COUNT(*) FROM users").fetchone()[0], 2)
        reading = self.connection.execute(
            "SELECT is_occupied, updated_at FROM parking_spots WHERE spot_number = 'P1'"
        ).fetchone()
        self.assertEqual(tuple(reading), (0, NOW))
        self.assertEqual(self.reservation_status(reservation), "active")

    def test_foreign_keys_are_enabled_per_connection_and_enforce_account_match(self):
        with closing(database.connect(self.path)) as second:
            self.assertEqual(second.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            with self.assertRaises(sqlite3.IntegrityError):
                second.execute(
                    "INSERT INTO vehicles (user_id, license_plate, created_at) VALUES (99, 'CJ99XYZ', ?)",
                    (NOW,),
                )
        with self.assertRaises(sqlite3.IntegrityError):
            self.insert_reservation(1, 2, "P1")
        with self.assertRaises(sqlite3.IntegrityError):
            self.insert_session(1, 2, "P1")

    def test_user_roles_and_case_insensitive_uniqueness(self):
        self.assertEqual(self.connection.execute("SELECT role FROM users WHERE id = 1").fetchone()[0], "user")
        insert = """
            INSERT INTO users (username, email, password_hash, role, created_at)
            VALUES (?, ?, 'mock-hash', ?, ?)
        """
        self.connection.execute(insert, ("Admin", "admin@example.test", "admin", NOW))
        for username, email, role in [
            ("aLiCe", "new@example.test", "user"),
            ("New", "ALICE@EXAMPLE.TEST", "user"),
            ("New", "new@example.test", "guest"),
        ]:
            with self.subTest(username=username, email=email, role=role):
                with self.assertRaises(sqlite3.IntegrityError):
                    self.connection.execute(insert, (username, email, role, NOW))

    def test_plate_validation_uniqueness_and_immutable_identity(self):
        self.assertEqual(database.normalize_license_plate(" cj\t01\u2003Abc\r\n"), "CJ01ABC")
        for plate in ("", " \t", "CJ-01", "ß12", "ＣＪ01"):
            with self.subTest(plate=plate), self.assertRaises(ValueError):
                database.normalize_license_plate(plate)
        for plate in ("", "cj01abc", "CJ 01ABC", "CJ01ABC", "TEST\x00"):
            with self.subTest(plate=plate), self.assertRaises(sqlite3.IntegrityError):
                self.connection.execute(
                    "INSERT INTO vehicles (user_id, license_plate, created_at) VALUES (1, ?, ?)",
                    (plate, NOW),
                )
        for update in ("license_plate = 'CJ03XYZ'", "user_id = 2"):
            with self.subTest(update=update), self.assertRaisesRegex(sqlite3.IntegrityError, "immutable"):
                self.connection.execute(f"UPDATE vehicles SET {update} WHERE id = 1")

    def test_romanian_plate_formats_in_python_and_sqlite(self):
        insert = "INSERT INTO vehicles (user_id, license_plate, created_at) VALUES (1, ?, ?)"
        for raw_plate, normalized in [
            ("CJ12ABC", "CJ12ABC"),
            ("CJ 12 ABC", "CJ12ABC"),
            ("cj12abc", "CJ12ABC"),
            ("B12ABC", "B12ABC"),
            ("B123ABC", "B123ABC"),
            ("b 123 abc", "B123ABC"),
        ]:
            with self.subTest(raw_plate=raw_plate):
                self.assertEqual(database.normalize_license_plate(raw_plate), normalized)
        for plate in ("CJ12ABC", "B12ABC", "B123ABC"):
            self.connection.execute(insert, (plate, NOW))
        for plate in ("CJ12ABCM", "CJ123ABC", "CJ12AB", "HELLO", "12345", "CJ-12-ABC",
                      "B1ABC", "B1234ABC", "CJ١٢ABC", "CJ12ABC\x00"):
            with self.subTest(plate=plate):
                with self.assertRaises(ValueError):
                    database.normalize_license_plate(plate)
                with self.assertRaisesRegex(sqlite3.IntegrityError, "Invalid Romanian license plate"):
                    self.connection.execute(insert, (plate, NOW))
        for plate in ("CJ 12 ABC", "cj12abc"):
            with self.subTest(stored_plate=plate), self.assertRaises(sqlite3.IntegrityError):
                self.connection.execute(insert, (plate, NOW))

    def test_repeat_initialization_installs_plate_trigger_and_preserves_legacy_rows(self):
        # The previous schema had the same table definition without this trigger.
        self.connection.execute("DROP TRIGGER vehicles_check_plate_format")
        legacy_id = self.connection.execute(
            "INSERT INTO vehicles (user_id, license_plate, created_at) VALUES (1, 'CJ12ABCM', ?)",
            (NOW,),
        ).lastrowid
        reservation = self.insert_reservation(1, legacy_id, "P1")
        database.initialize_database(self.path)
        database.initialize_database(self.path)
        saved = self.connection.execute("SELECT license_plate FROM vehicles WHERE id = ?", (legacy_id,)).fetchone()
        self.assertEqual(saved["license_plate"], "CJ12ABCM")
        self.assertEqual(self.reservation_status(reservation), "active")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "Invalid Romanian license plate"):
            self.connection.execute(
                "INSERT INTO vehicles (user_id, license_plate, created_at) VALUES (2, 'CJ12ABCM', ?)",
                (NOW,),
            )

    def test_sensor_check_rejects_partial_or_invalid_readings(self):
        for occupied, updated_at in [(None, NOW), (0, None), (1, None), (2, NOW), (0, "bad")]:
            with self.subTest(occupied=occupied, updated_at=updated_at):
                with self.assertRaises(sqlite3.IntegrityError):
                    self.connection.execute(
                        "UPDATE parking_spots SET is_occupied = ?, updated_at = ? WHERE id = ?",
                        (occupied, updated_at, self.spots["P1"]),
                    )

    def test_reservation_requires_physical_and_logical_availability(self):
        with self.assertRaisesRegex(ValueError, "confirmed free"):
            self.reserve()
        self.set_reading("P1", 1)
        with self.assertRaisesRegex(ValueError, "confirmed free"):
            self.reserve()
        self.set_reading("P1", 0)
        self.reserve()
        with self.assertRaises(sqlite3.IntegrityError):
            self.reserve(user_id=2, vehicle_id=3)

    def test_active_reservations_cannot_duplicate_plate_on_insert_or_update(self):
        self.insert_reservation(1, 1, "P1")
        with self.assertRaises(sqlite3.IntegrityError):
            self.insert_reservation(2, 2, "P2")
        historical = self.insert_reservation(2, 2, "P2", "cancelled")
        with self.assertRaises(sqlite3.IntegrityError):
            self.connection.execute("UPDATE reservations SET status = 'active' WHERE id = ?", (historical,))
        self.assertEqual(self.reservation_status(historical), "cancelled")

    def test_active_reservation_blocks_unfinished_sessions_by_plate_or_spot(self):
        self.insert_reservation(1, 1, "P1")
        for vehicle, spot in [(2, "P2"), (3, "P1")]:
            with self.subTest(vehicle=vehicle, spot=spot):
                with self.assertRaises(sqlite3.IntegrityError):
                    self.insert_session(2, vehicle, spot)
                prior = self.insert_session(2, vehicle, spot, "completed")
                with self.assertRaises(sqlite3.IntegrityError):
                    self.connection.execute(
                        "UPDATE parking_sessions SET status = 'paid', exit_time = NULL WHERE id = ?", (prior,)
                    )

    def test_paid_session_blocks_reservations_and_other_sessions_until_completed(self):
        session = self.insert_session(1, 1, "P1", "paid")
        for vehicle, spot in [(2, "P2"), (3, "P1")]:
            with self.subTest(vehicle=vehicle, spot=spot):
                with self.assertRaises(sqlite3.IntegrityError):
                    self.insert_reservation(2, vehicle, spot)
                with self.assertRaises(sqlite3.IntegrityError):
                    self.insert_session(2, vehicle, spot)
                prior = self.insert_reservation(2, vehicle, spot, "expired")
                with self.assertRaises(sqlite3.IntegrityError):
                    self.connection.execute("UPDATE reservations SET status = 'active' WHERE id = ?", (prior,))
                prior_session = self.insert_session(2, vehicle, spot, "completed")
                with self.assertRaises(sqlite3.IntegrityError):
                    self.connection.execute(
                        "UPDATE parking_sessions SET status = 'active', exit_time = NULL WHERE id = ?",
                        (prior_session,),
                    )
        self.connection.execute(
            "UPDATE parking_sessions SET status = 'completed', exit_time = ? WHERE id = ?", (NOW, session)
        )
        self.insert_reservation(2, 2, "P1")

    def test_expiry_at_deadline_and_rebooking(self):
        self.set_reading("P1", 0)
        first = self.reserve(window=10)
        self.clock.return_value = NOW + 9
        self.assertEqual(database.expire_reservations(self.connection), 0)
        self.clock.return_value = NOW + 10
        with self.assertRaises(ValueError):
            database.convert_reservation_to_session(self.connection, first, 1)
        second = self.reserve(user_id=2, vehicle_id=2)
        self.assertEqual(self.reservation_status(first), "expired")
        self.assertEqual(self.reservation_status(second), "active")
        self.clock.return_value = NOW + 70
        self.assertEqual(database.expire_reservations(self.connection), 1)
        self.assertEqual(self.reservation_status(second), "expired")

    def test_conversion_keeps_account_plate_and_spot_and_cannot_repeat(self):
        self.set_reading("P1", 0)
        reservation = self.reserve()
        with self.assertRaises(ValueError):
            database.convert_reservation_to_session(self.connection, reservation, 2)
        session = database.convert_reservation_to_session(self.connection, reservation, 1)
        self.assertEqual(self.reservation_status(reservation), "used")
        row = self.connection.execute(
            "SELECT user_id, vehicle_id, spot_id, reservation_id, entry_time, status FROM parking_sessions WHERE id = ?",
            (session,),
        ).fetchone()
        self.assertEqual(tuple(row), (1, 1, self.spots["P1"], reservation, NOW, "active"))
        with self.assertRaises(ValueError):
            database.convert_reservation_to_session(self.connection, reservation, 1)
        with self.assertRaises(sqlite3.IntegrityError):
            self.insert_session(1, 1, "P1", "completed", reservation)
        with self.assertRaises(sqlite3.IntegrityError):
            self.connection.execute("UPDATE reservations SET status = 'cancelled' WHERE id = ?", (reservation,))

    def test_session_link_requires_used_reservation_matching_account_vehicle_and_spot(self):
        active = self.insert_reservation(1, 1, "P1")
        with self.assertRaises(sqlite3.IntegrityError):
            self.insert_session(1, 1, "P1", "completed", active)
        used = self.insert_reservation(1, 1, "P2", "used")
        for user, vehicle, spot in [(2, 2, "P2"), (1, 1, "P3")]:
            with self.subTest(user=user, spot=spot), self.assertRaises(sqlite3.IntegrityError):
                self.insert_session(user, vehicle, spot, "completed", used)
        self.clock.return_value = NOW + 60
        with self.assertRaises(sqlite3.IntegrityError):
            self.connection.execute(
                """
                INSERT INTO parking_sessions (user_id, vehicle_id, spot_id, reservation_id, entry_time, status)
                VALUES (1, 1, ?, ?, ?, 'active')
                """,
                (self.spots["P2"], used, NOW + 60),
            )

    def test_failed_session_insert_rolls_back_conversion(self):
        self.set_reading("P1", 0)
        reservation = self.reserve()
        self.connection.execute(
            """
            CREATE TEMP TRIGGER fail_session_insert BEFORE INSERT ON parking_sessions
            BEGIN
                SELECT RAISE(ABORT, 'Test insertion failure');
            END
            """
        )
        with self.assertRaisesRegex(sqlite3.IntegrityError, "Test insertion failure"):
            database.convert_reservation_to_session(self.connection, reservation, 1)
        self.assertEqual(self.reservation_status(reservation), "active")
        self.assertEqual(self.connection.execute("SELECT COUNT(*) FROM parking_sessions").fetchone()[0], 0)
        self.assertFalse(self.connection.in_transaction)

    def test_session_exit_time_matches_completion_state(self):
        session = self.insert_session(1, 1, "P1")
        for status, exit_time in [("completed", None), ("completed", NOW - 1), ("paid", NOW), ("invalid", None)]:
            with self.subTest(status=status, exit_time=exit_time), self.assertRaises(sqlite3.IntegrityError):
                self.connection.execute(
                    "UPDATE parking_sessions SET status = ?, exit_time = ? WHERE id = ?",
                    (status, exit_time, session),
                )

    def test_multiple_payments_use_nonnegative_integer_bani_and_valid_timestamps(self):
        session = self.insert_session(1, 1, "P1")
        insert = "INSERT INTO payments (session_id, amount, paid_at, valid_until) VALUES (?, ?, ?, ?)"
        self.connection.execute(insert, (session, 250, NOW, NOW + 60))
        self.connection.execute(insert, (session, 125, NOW + 30, NOW + 90))
        for amount, valid_until in [(-1, NOW), (1.25, NOW), (100, NOW - 1), (100, "bad")]:
            with self.subTest(amount=amount, valid_until=valid_until), self.assertRaises(sqlite3.IntegrityError):
                self.connection.execute(insert, (session, amount, NOW, valid_until))
        rows = self.connection.execute("SELECT amount FROM payments ORDER BY id").fetchall()
        self.assertEqual([row["amount"] for row in rows], [250, 125])
        with self.assertRaises(sqlite3.IntegrityError):
            self.connection.execute("DELETE FROM parking_sessions WHERE id = ?", (session,))

    def test_concurrent_reservations_for_same_spot(self):
        self.assert_one_concurrent_winner((1, 1, "P1"), (2, 3, "P1"))

    def test_concurrent_reservations_for_same_plate_across_accounts(self):
        self.assert_one_concurrent_winner((1, 1, "P1"), (2, 2, "P2"))

    def test_archive_uses_exclusive_expiry_and_leaves_existing_history_valid(self):
        self.connection.create_function("unixepoch", 0, lambda: int(database.time.time()))
        self.set_reading("P1", 0)
        reservation = self.reserve(window=10)
        with self.assertRaises(database.VehicleConflict):
            database.archive_vehicle(self.connection, 1, 1)
        self.clock.return_value = NOW + 10
        self.assertTrue(database.archive_vehicle(self.connection, 1, 1))
        self.assertEqual(self.reservation_status(reservation), "active")
        self.assertEqual(database.expire_reservations(self.connection), 1)
        self.assertEqual(self.reservation_status(reservation), "expired")
        with self.assertRaisesRegex(ValueError, "active vehicle"):
            self.reserve()
        self.reserve(user_id=2, vehicle_id=2)

    def test_paid_and_active_sessions_block_archive_until_completed(self):
        session = self.insert_session(1, 1, "P1")
        for status in ("active", "paid"):
            self.connection.execute("UPDATE parking_sessions SET status = ? WHERE id = ?", (status, session))
            with self.assertRaises(database.VehicleConflict):
                database.archive_vehicle(self.connection, 1, 1)
        self.connection.execute(
            "UPDATE parking_sessions SET status = 'completed', exit_time = ? WHERE id = ?",
            (NOW + 10, session),
        )
        self.assertTrue(database.archive_vehicle(self.connection, 1, 1))
        # Editing a completed record still leaves it a historical allocation.
        self.connection.execute("UPDATE parking_sessions SET exit_time = ? WHERE id = ?", (NOW + 20, session))
        with self.assertRaisesRegex(sqlite3.IntegrityError, "Archived vehicle"):
            self.connection.execute(
                "UPDATE parking_sessions SET status = 'active', exit_time = NULL WHERE id = ?", (session,)
            )

    def test_archived_vehicle_cannot_receive_live_allocations_through_sql(self):
        self.connection.create_function("unixepoch", 0, lambda: NOW)
        self.assertTrue(database.archive_vehicle(self.connection, 1, 1))
        with self.assertRaisesRegex(sqlite3.IntegrityError, "Archived vehicle"):
            self.insert_reservation(1, 1, "P1")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "Archived vehicle"):
            self.insert_session(1, 1, "P1")
        prior = self.insert_reservation(1, 1, "P1", "expired")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "Archived vehicle"):
            self.connection.execute("UPDATE reservations SET status = 'active' WHERE id = ?", (prior,))
        self.insert_session(1, 1, "P1", "completed")
        self.insert_reservation(2, 2, "P1")

    def test_concurrent_archive_and_allocation_have_one_winner(self):
        self.set_reading("P1", 0)
        for allocation in ("reservation", "session"):
            with self.subTest(allocation=allocation):
                start = Barrier(2, timeout=5)

                def archive():
                    with closing(database.connect(self.path)) as connection:
                        connection.create_function("unixepoch", 0, lambda: NOW)
                        start.wait()
                        try:
                            return database.archive_vehicle(connection, 1, 1)
                        except database.VehicleConflict:
                            return False

                def allocate():
                    with closing(database.connect(self.path)) as connection:
                        connection.create_function("unixepoch", 0, lambda: NOW)
                        start.wait()
                        if allocation == "reservation":
                            try:
                                database.create_reservation(connection, 1, 1, self.spots["P1"], 60)
                            except ValueError as error:
                                self.assertIn("active vehicle", str(error))
                                return False
                        else:
                            try:
                                connection.execute(
                                    "INSERT INTO parking_sessions (user_id, vehicle_id, spot_id, entry_time, status) "
                                    "VALUES (1, 1, ?, ?, 'paid')", (self.spots["P1"], NOW)
                                )
                            except sqlite3.IntegrityError as error:
                                self.assertIn("Archived vehicle", str(error))
                                return False
                    return True

                with ThreadPoolExecutor(max_workers=2) as pool:
                    archive_result = pool.submit(archive)
                    allocation_result = pool.submit(allocate)
                    archived, allocated = archive_result.result(), allocation_result.result()
                self.assertNotEqual(archived, allocated)
                self.assertEqual(self.connection.execute("SELECT is_archived FROM vehicles WHERE id = 1").fetchone()[0],
                                 int(archived))
                table = "reservations" if allocation == "reservation" else "parking_sessions"
                self.assertEqual(self.connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], int(allocated))
                self.connection.execute("DELETE FROM reservations")
                self.connection.execute("UPDATE vehicles SET is_archived = 0 WHERE id = 1")

    def assert_one_concurrent_winner(self, first, second):
        self.set_reading("P1", 0)
        self.set_reading("P2", 0)
        start = Barrier(2, timeout=5)

        def reserve(user_id, vehicle_id, spot):
            with closing(database.connect(self.path)) as connection:
                start.wait()
                try:
                    database.create_reservation(connection, user_id, vehicle_id, self.spots[spot], 60)
                except sqlite3.IntegrityError:
                    return "conflict"
                return "reserved"

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(reserve, *request) for request in (first, second)]
            self.assertCountEqual([future.result() for future in futures], ["reserved", "conflict"])
        count = self.connection.execute("SELECT COUNT(*) FROM reservations WHERE status = 'active'").fetchone()[0]
        self.assertEqual(count, 1)


class VehicleMigrationTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "legacy.sqlite3"
        self.schema = database.SCHEMA_PATH.read_text(encoding="utf-8")
        # Build the original DDL before creating the SQLite file. The legacy
        # vehicles table never has the archive column or its new guards.
        before, guards_and_seed = self.schema.split("-- Vehicle archive guards.", 1)
        _, seed = guards_and_seed.split("INSERT INTO parking_spots", 1)
        legacy_schema = before.replace(
            "    is_archived INTEGER NOT NULL DEFAULT 0 CHECK (is_archived IN (0, 1)),\n", ""
        ) + "INSERT INTO parking_spots" + seed

        self.db = database.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.executescript(legacy_schema)
        self.db.executescript("""
            INSERT INTO users VALUES (7, 'Alice', 'alice@example.test', 'mock', 'user', 100);
            INSERT INTO vehicles VALUES (9, 7, 'CJ12ABC', 101);
            INSERT INTO reservations VALUES (10, 7, 9, 1, 102, 110, 'used');
            INSERT INTO parking_sessions VALUES (11, 7, 9, 1, 10, 103, 120, 'completed');
            INSERT INTO payments VALUES (12, 11, 250, 115, 125);
        """)
        self.assertNotIn("is_archived", self.vehicle_columns())
        self.before = self.snapshot()

    def vehicle_columns(self):
        return [row["name"] for row in self.db.execute("PRAGMA table_info(vehicles)")]

    def snapshot(self):
        statements = (
            "SELECT * FROM users",
            "SELECT id, user_id, license_plate, created_at FROM vehicles",
            "SELECT * FROM parking_spots ORDER BY id",
            "SELECT * FROM reservations",
            "SELECT * FROM parking_sessions",
            "SELECT * FROM payments",
        )
        return [[tuple(row) for row in self.db.execute(sql)] for sql in statements]

    def test_legacy_migration_retains_records_and_is_repeatable(self):
        database.initialize_database(self.path)
        self.assertEqual(self.snapshot(), self.before)
        self.assertEqual(self.db.execute("SELECT is_archived FROM vehicles").fetchone()[0], 0)
        self.assertTrue(database.archive_vehicle(self.db, 7, 9))
        database.initialize_database(self.path)
        self.assertEqual(self.db.execute("SELECT is_archived FROM vehicles").fetchone()[0], 1)
        self.assertEqual(database.add_or_reactivate_vehicle(self.db, 7, "CJ 12 ABC"), 9)
        self.assertEqual(self.snapshot(), self.before)
        self.assertEqual(self.db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_fresh_and_migrated_databases_enforce_the_same_archive_rules(self):
        fresh_path = self.path.with_name("fresh.sqlite3")
        database.initialize_database(fresh_path)
        database.initialize_database(self.path)
        with closing(database.connect(fresh_path)) as fresh:
            fresh.execute("INSERT INTO users VALUES (7, 'Alice', 'alice@example.test', 'mock', 'user', 100)")
            fresh.execute(
                "INSERT INTO vehicles (id, user_id, license_plate, created_at) VALUES (9, 7, 'CJ12ABC', 101)"
            )
            for connection in (self.db, fresh):
                with self.assertRaises(sqlite3.IntegrityError):
                    connection.execute("UPDATE vehicles SET is_archived = 2 WHERE id = 9")
                with self.assertRaises(sqlite3.IntegrityError):
                    connection.execute("UPDATE vehicles SET is_archived = NULL WHERE id = 9")
                self.assertTrue(database.archive_vehicle(connection, 7, 9))
                with self.assertRaisesRegex(sqlite3.IntegrityError, "Archived vehicle"):
                    connection.execute(
                        "INSERT INTO parking_sessions (user_id, vehicle_id, spot_id, entry_time, status) "
                        "VALUES (7, 9, 1, 200, 'active')"
                    )

    def test_failed_migration_rolls_back_column_triggers_and_data_changes(self):
        bad_schema = self.path.with_name("failing.sql")
        bad_schema.write_text(
            self.schema + "\nUPDATE parking_spots SET spot_number = 'Changed' WHERE id = 1;\n"
            "INSERT INTO missing_test_table VALUES (1);\n",
            encoding="utf-8",
        )
        with patch.object(database, "SCHEMA_PATH", bad_schema):
            with self.assertRaisesRegex(sqlite3.OperationalError, "missing_test_table"):
                database.initialize_database(self.path)
        self.assertNotIn("is_archived", self.vehicle_columns())
        self.assertEqual(self.snapshot(), self.before)
        self.assertIsNone(self.db.execute(
            "SELECT name FROM sqlite_schema WHERE name = 'vehicles_guard_archiving'"
        ).fetchone())
        database.initialize_database(self.path)
        self.assertEqual(self.snapshot(), self.before)


if __name__ == "__main__":
    unittest.main()
