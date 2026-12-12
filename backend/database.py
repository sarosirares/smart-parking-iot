"""SQLite connection setup and atomic parking allocation operations."""

import os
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
    schema = tuple(_schema_statements(SCHEMA_PATH.read_text(encoding="utf-8")))
    with closing(connect(path)) as connection:
        rebuild = _needs_session_rebuild(connection)
        if rebuild:
            connection.execute("PRAGMA foreign_keys = OFF")
        try:
            with write_transaction(connection):
                _initialize_schema(connection, schema, rebuild)
        finally:
            if rebuild:
                connection.execute("PRAGMA foreign_keys = ON")


def _needs_session_rebuild(connection):
    columns = {row["name"] for row in connection.execute("PRAGMA table_info(parking_sessions)")}
    return bool(columns) and "license_plate" not in columns


def _schema_statements(schema):
    # Execute statements individually because executescript would commit a
    # pending migration. complete_statement keeps trigger bodies intact.
    statement = ""
    for line in schema.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            yield statement
            statement = ""
    if statement.strip():
        raise sqlite3.OperationalError("Incomplete SQL schema statement")


def _initialize_schema(connection, schema, rebuild):
    if _needs_session_rebuild(connection):
        if not rebuild:
            raise sqlite3.OperationalError("Parking session schema changed during initialization")
        _rebuild_parking_sessions(connection, schema)

    columns = {row["name"] for row in connection.execute("PRAGMA table_info(vehicles)")}
    if columns and "is_archived" not in columns:
        connection.execute(
            "ALTER TABLE vehicles ADD COLUMN is_archived INTEGER NOT NULL DEFAULT 0 "
            "CHECK (is_archived IN (0, 1))"
        )
    for statement in schema:
        connection.execute(statement)
    if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise sqlite3.IntegrityError("Database contains invalid foreign key references")


def _rebuild_parking_sessions(connection, schema):
    # Drop dependent triggers before replacing the table. The canonical schema
    # below recreates them after the new table has its final name.
    trigger_names = {
        match[1] for statement in schema
        if (match := re.search(r"^CREATE TRIGGER IF NOT EXISTS (\w+)", statement, re.MULTILINE))
    }
    dependent = connection.execute(
        """
        SELECT name FROM sqlite_schema WHERE type = 'trigger'
          AND (tbl_name = 'parking_sessions' OR instr(lower(sql), 'parking_sessions') > 0)
        """
    ).fetchall()
    for row in dependent:
        name = row["name"]
        if name not in trigger_names:
            raise sqlite3.OperationalError("Unexpected trigger depends on parking_sessions")
        connection.execute(f'DROP TRIGGER "{name}"')

    prefix = "CREATE TABLE IF NOT EXISTS parking_sessions ("
    definition = next(statement for statement in schema if prefix in statement)
    connection.execute(definition.replace(prefix, "CREATE TABLE new_parking_sessions (", 1))
    connection.execute(
        """
        INSERT INTO new_parking_sessions
            (id, user_id, vehicle_id, license_plate, spot_id, reservation_id, entry_time, exit_time, status)
        SELECT s.id, s.user_id, s.vehicle_id, v.license_plate, s.spot_id,
               s.reservation_id, s.entry_time, s.exit_time, s.status
        FROM parking_sessions AS s LEFT JOIN vehicles AS v ON v.id = s.vehicle_id
        """
    )
    connection.execute("DROP TABLE parking_sessions")
    connection.execute("ALTER TABLE new_parking_sessions RENAME TO parking_sessions")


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


class ReservationConflict(ValueError):
    """The selected spot or reservation is no longer available for the action."""


def sensor_cutoff(now):
    value = os.environ.get("SMART_PARKING_SENSOR_MAX_AGE_SECONDS")
    if value is None:
        return None  # Manual previews and simulators can use untimed readings.
    if not re.fullmatch(r"[0-9]{1,10}", value) or not 1 <= int(value) <= 2**31 - 1:
        raise ValueError("SMART_PARKING_SENSOR_MAX_AGE_SECONDS must be an integer from 1 to 2147483647.")
    return now - int(value)


def current_sensor_reading(row, cutoff):
    if cutoff is not None and (row["updated_at"] is None or row["updated_at"] <= cutoff):
        return None
    return row["is_occupied"]


def parking_spot_statuses(connection, now):
    """Return the effective parking states shared by the map and hardware."""
    rows = connection.execute(
        """
        SELECT p.id, p.spot_number, p.is_occupied, p.updated_at,
               EXISTS (
                   SELECT 1 FROM reservations AS r
                   WHERE r.spot_id = p.id AND r.status = 'active' AND r.expires_at > ?1
               ) OR EXISTS (
                   SELECT 1 FROM parking_sessions AS s
                   WHERE s.spot_id = p.id AND s.status IN ('active', 'paid')
               ) OR EXISTS (
                   SELECT 1 FROM entry_authorizations AS a
                   WHERE a.spot_id = p.id AND a.closed_at IS NULL AND a.expires_at > ?1
               ) AS is_allocated
        FROM parking_spots AS p
        ORDER BY p.spot_number
        """,
        (now,),
    ).fetchall()
    cutoff = sensor_cutoff(now)
    return [_serialize_spot(row, cutoff) for row in rows]


def _serialize_spot(row, cutoff):
    reading = current_sensor_reading(row, cutoff)
    if reading == 1:
        status = "occupied"
    elif row["is_allocated"]:
        status = "reserved"
    elif reading is None:
        status = "unknown"
    else:
        status = "available"

    return {
        "id": row["id"],
        "spot_number": row["spot_number"],
        "is_occupied": None if reading is None else bool(reading),
        "updated_at": row["updated_at"] if reading is not None else None,
        "status": status,
        "is_available": status == "available",
    }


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
        return _insert_reservation(connection, user_id, vehicle_id, spot_id, now, arrival_window_seconds)


def reserve_for_account(connection, user_id, spot_number, arrival_window_seconds, *, vehicle_id=None, plate=None):
    """Resolve the vehicle and reserve a spot in a single write transaction."""
    normalized_plate = normalize_license_plate(plate) if plate is not None else None
    with write_transaction(connection):
        now = int(time.time())
        _expire_reservations(connection, now)
        spot = connection.execute(
            "SELECT id FROM parking_spots WHERE spot_number = ?", (spot_number,)
        ).fetchone()
        if spot is None:
            raise ValueError("Select a valid parking spot.")
        if normalized_plate is not None:
            saved = connection.execute(
                "SELECT id FROM vehicles WHERE user_id = ? AND license_plate = ? AND is_archived = 0",
                (user_id, normalized_plate),
            ).fetchone()
            vehicle_id = saved["id"] if saved else add_or_reactivate_vehicle(connection, user_id, normalized_plate)
        return _insert_reservation(connection, user_id, vehicle_id, spot["id"], now, arrival_window_seconds)


def _insert_reservation(connection, user_id, vehicle_id, spot_id, now, arrival_window_seconds):
    if get_selectable_vehicle(connection, user_id, vehicle_id) is None:
        raise ValueError("Select an active vehicle from your account")
    spot = connection.execute(
        "SELECT is_occupied, updated_at FROM parking_spots WHERE id = ?", (spot_id,)
    ).fetchone()
    if spot is None or current_sensor_reading(spot, sensor_cutoff(now)) != 0:
        raise ReservationConflict("Parking spot must have a confirmed free reading")

    # The indexes and triggers check logical availability inside the write lock.
    try:
        return connection.execute(
            """
            INSERT INTO reservations (user_id, vehicle_id, spot_id, created_at, expires_at, status)
            VALUES (?, ?, ?, ?, ?, 'active')
            """,
            (user_id, vehicle_id, spot_id, now, now + arrival_window_seconds),
        ).lastrowid
    except sqlite3.IntegrityError as error:
        if str(error) == "Spot or license plate already has a live entry authorization":
            raise ReservationConflict("The spot or license plate has a live entry authorization.") from None
        raise


def list_reservations(connection, user_id, now):
    """Return the account's history with overdue reservations shown as expired."""
    return connection.execute(
        """
        SELECT r.id, p.spot_number, v.license_plate, r.created_at, r.expires_at,
               CASE WHEN r.status = 'active' AND r.expires_at <= ?
                    THEN 'expired' ELSE r.status END AS status
        FROM reservations AS r
        JOIN parking_spots AS p ON p.id = r.spot_id
        JOIN vehicles AS v ON v.id = r.vehicle_id
        WHERE r.user_id = ?
        ORDER BY r.created_at DESC, r.id DESC
        """,
        (now, user_id),
    ).fetchall()


def cancel_reservation(connection, user_id, reservation_id):
    """Cancel an owned live reservation, returning false for an unknown ID."""
    with write_transaction(connection):
        now = int(time.time())
        result = connection.execute(
            """
            UPDATE reservations SET status = 'cancelled'
            WHERE id = ? AND user_id = ? AND status = 'active' AND expires_at > ?
              AND NOT EXISTS (
                  SELECT 1 FROM entry_authorizations AS a WHERE a.reservation_id = reservations.id
                    AND a.closed_at IS NULL AND a.expires_at > ?
              )
            """,
            (reservation_id, user_id, now, now),
        )
        if result.rowcount:
            return True
        owned = connection.execute(
            "SELECT status, expires_at FROM reservations WHERE id = ? AND user_id = ?", (reservation_id, user_id)
        ).fetchone()
        if owned:
            if owned["status"] == "active" and owned["expires_at"] > now:
                raise ReservationConflict("This reservation has a live entry authorization.")
            raise ReservationConflict("This reservation is no longer active.")
        return False


def convert_reservation_to_session(connection, reservation_id, user_id, *, authorization_id=None):
    """Confirm an owned reservation using the same authorization as guest entry."""
    from .parking_sessions import confirm_reserved_entry

    return confirm_reserved_entry(connection, reservation_id, user_id, authorization_id)


if __name__ == "__main__":
    initialize_database()
    print(f"Initialized {DEFAULT_DATABASE_PATH}")
