"""SQLite connection setup and atomic parking allocation operations."""

import re
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path


DEFAULT_DATABASE_PATH = Path(__file__).with_name("smart_parking.sqlite3")
SCHEMA_PATH = Path(__file__).with_name("schema.sql")


def connect(path=DEFAULT_DATABASE_PATH):
    """Open a connection in autocommit mode for explicit transaction control."""
    connection = sqlite3.connect(path, timeout=5.0, isolation_level=None)
    connection.row_factory = sqlite3.Row
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        if connection.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
            raise RuntimeError("SQLite foreign key enforcement is unavailable")
    except BaseException:
        connection.close()
        raise
    return connection


def initialize_database(path=DEFAULT_DATABASE_PATH):
    """Create or upgrade the database without replacing existing rows."""
    schema = SCHEMA_PATH.read_text(encoding="utf-8")
    with closing(connect(path)) as connection, write_transaction(connection):
        columns = {row["name"] for row in connection.execute("PRAGMA table_info(vehicles)")}
        if columns and "is_archived" not in columns:
            connection.execute(
                "ALTER TABLE vehicles ADD COLUMN is_archived INTEGER NOT NULL DEFAULT 0 "
                "CHECK (is_archived IN (0, 1))"
            )

        # Execute complete statements individually. executescript would commit
        # the pending migration before running the schema and its triggers.
        statement = ""
        for line in schema.splitlines(keepends=True):
            statement += line
            if sqlite3.complete_statement(statement):
                connection.execute(statement)
                statement = ""
        if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise sqlite3.IntegrityError("Database contains invalid foreign key references")


def normalize_license_plate(raw_plate):
    """Normalize a Romanian county or Bucharest registration number."""
    compact_plate = "".join(raw_plate.split())
    if not re.fullmatch(r"(?:[A-Za-z]{2}[0-9]{2}|[Bb][0-9]{2,3})[A-Za-z]{3}", compact_plate):
        raise ValueError("License plate must match CJ12ABC, B12ABC, or B123ABC format")
    return compact_plate.upper()


@contextmanager
def write_transaction(connection):
    # Take the writer lock before reading availability so concurrent writers
    # cannot both make decisions using the same snapshot.
    connection.execute("BEGIN IMMEDIATE")
    with connection:
        yield


class VehicleConflict(ValueError):
    """The requested change conflicts with the association's current state."""


def list_vehicles(connection, user_id, *, include_archived=False):
    """List the account's selectable vehicles, optionally including archived ones."""
    return connection.execute(
        """
        SELECT id, license_plate, created_at, is_archived FROM vehicles
        WHERE user_id = ? AND (is_archived = 0 OR ?)
        ORDER BY is_archived, license_plate
        """,
        (user_id, include_archived),
    ).fetchall()


def get_selectable_vehicle(connection, user_id, vehicle_id):
    """Return an active association only if it belongs to the account."""
    return connection.execute(
        "SELECT id, license_plate FROM vehicles WHERE id = ? AND user_id = ? AND is_archived = 0",
        (vehicle_id, user_id),
    ).fetchone()


def add_or_reactivate_vehicle(connection, user_id, raw_plate):
    """Save a plate and return its ID, participating in any caller transaction."""
    plate = normalize_license_plate(raw_plate)
    row = connection.execute(
        """
        INSERT INTO vehicles (user_id, license_plate, created_at)
        VALUES (?, ?, ?)
        ON CONFLICT (user_id, license_plate)
        DO UPDATE SET is_archived = 0 WHERE vehicles.is_archived = 1
        RETURNING id
        """,
        (user_id, plate, int(time.time())),
    ).fetchone()
    if row is None:
        raise VehicleConflict("That plate is already saved to your account.")
    return row["id"]


def archive_vehicle(connection, user_id, vehicle_id):
    """Archive an owned association, returning whether it exists."""
    try:
        row = connection.execute(
            "UPDATE vehicles SET is_archived = 1 WHERE id = ? AND user_id = ? RETURNING id",
            (vehicle_id, user_id),
        ).fetchone()
    except sqlite3.IntegrityError as error:
        if str(error) != "Vehicle has a current allocation":
            raise
        raise VehicleConflict("This vehicle has a current reservation or parking session.") from None
    return row is not None


def _expire_reservations(connection, now):
    return connection.execute(
        """
        UPDATE reservations SET status = 'expired'
        WHERE status = 'active' AND expires_at <= ?
        """,
        (now,),
    ).rowcount


def expire_reservations(connection):
    """Release expired claims and return the number of updated reservations."""
    with write_transaction(connection):
        return _expire_reservations(connection, int(time.time()))


def create_reservation(connection, user_id, vehicle_id, spot_id, arrival_window_seconds):
    """Reserve a confirmed free spot for the given account and vehicle."""
    if type(arrival_window_seconds) is not int or arrival_window_seconds <= 0:
        raise ValueError("Arrival window must be a positive number of seconds")

    with write_transaction(connection):
        now = int(time.time())
        _expire_reservations(connection, now)
        if get_selectable_vehicle(connection, user_id, vehicle_id) is None:
            raise ValueError("Select an active vehicle from your account")
        spot = connection.execute(
            "SELECT is_occupied FROM parking_spots WHERE id = ?", (spot_id,)
        ).fetchone()
        if spot is None or spot["is_occupied"] != 0:
            raise ValueError("Parking spot must have a confirmed free reading")

        # The indexes and triggers check logical availability at insertion.
        return connection.execute(
            """
            INSERT INTO reservations (user_id, vehicle_id, spot_id, created_at, expires_at, status)
            VALUES (?, ?, ?, ?, ?, 'active')
            """,
            (user_id, vehicle_id, spot_id, now, now + arrival_window_seconds),
        ).lastrowid


def convert_reservation_to_session(connection, reservation_id, user_id):
    """Consume an unexpired reservation and start its parking session atomically."""
    with write_transaction(connection):
        now = int(time.time())
        _expire_reservations(connection, now)
        # Release the reservation's claim before inserting the session's claim.
        # If insertion fails, the transaction restores the original reservation.
        updated = connection.execute(
            """
            UPDATE reservations SET status = 'used'
            WHERE id = ? AND user_id = ? AND status = 'active'
              AND created_at <= ? AND expires_at > ?
            """,
            (reservation_id, user_id, now, now),
        )
        if updated.rowcount != 1:
            raise ValueError("No matching active reservation within its arrival window")

        return connection.execute(
            """
            INSERT INTO parking_sessions (user_id, vehicle_id, spot_id, reservation_id, entry_time, status)
            SELECT user_id, vehicle_id, spot_id, id, ?, 'active'
            FROM reservations WHERE id = ?
            """,
            (now, reservation_id),
        ).lastrowid


if __name__ == "__main__":
    initialize_database()
    print(f"Initialized {DEFAULT_DATABASE_PATH}")
