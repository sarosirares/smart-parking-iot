"""Internal entry and exit authorization and confirmation operations."""

import os
import re
import secrets
import time
from dataclasses import dataclass

from . import database, payments


class AuthorizationConflict(ValueError):
    def __init__(self, message, *, reason=None):
        super().__init__(message)
        self.reason = reason


class EntryConflict(AuthorizationConflict):
    """Entry cannot be authorized or confirmed with the current allocation."""


class ExitConflict(AuthorizationConflict):
    """Exit cannot be authorized or confirmed for the current session."""


@dataclass(frozen=True)
class EntryAssignment:
    license_plate: str
    spot_id: int
    reservation_id: int | None
    reservation_expires_at: int | None = None


def _authorization_timeout(direction):
    setting = f"SMART_PARKING_{direction}_TIMEOUT_SECONDS"
    value = os.environ.get(setting, "15").strip()
    if not re.fullmatch(r"[0-9]{1,10}", value) or not 1 <= int(value) <= 2**31 - 1:
        raise ValueError(f"{setting} must be an integer from 1 to 2147483647.")
    return int(value)


def find_valid_reservation(connection, raw_plate, *, now=None):
    plate = database.normalize_license_plate(raw_plate)
    if now is None:
        now = int(time.time())
    return connection.execute(
        """
        SELECT r.id, r.user_id, r.vehicle_id, r.spot_id, r.expires_at, p.is_occupied, p.updated_at
        FROM reservations AS r
        JOIN vehicles AS v ON v.id = r.vehicle_id
        JOIN parking_spots AS p ON p.id = r.spot_id
        WHERE v.license_plate = ? AND v.is_archived = 0 AND r.status = 'active'
          AND r.created_at <= ? AND r.expires_at > ?
        """,
        (plate, now, now),
    ).fetchone()


def select_guest_spot(connection, *, now=None):
    """Find a confirmed free, unallocated spot in stable spot-number order."""
    if now is None:
        now = int(time.time())
    return connection.execute(
        """
        SELECT p.id, p.spot_number FROM parking_spots AS p
        WHERE p.is_occupied = 0
          AND (?2 IS NULL OR p.updated_at > ?2)
          AND NOT EXISTS (
              SELECT 1 FROM reservations AS r WHERE r.spot_id = p.id AND r.status = 'active'
                AND r.expires_at > ?1
          )
          AND NOT EXISTS (
              SELECT 1 FROM parking_sessions AS s WHERE s.spot_id = p.id AND s.status IN ('active', 'paid')
          )
          AND NOT EXISTS (
              SELECT 1 FROM entry_authorizations AS a WHERE a.spot_id = p.id AND a.closed_at IS NULL
                AND a.expires_at > ?1
          )
        ORDER BY p.spot_number LIMIT 1
        """,
        (now, database.sensor_cutoff(now)),
    ).fetchone()


def find_unfinished_session(connection, raw_plate):
    plate = database.normalize_license_plate(raw_plate)
    return connection.execute(
        "SELECT * FROM parking_sessions WHERE license_plate = ? AND status IN ('active', 'paid')",
        (plate,),
    ).fetchone()


def _find_live_authorization(connection, plate, now):
    return connection.execute(
        """
        SELECT * FROM entry_authorizations
        WHERE license_plate = ? AND closed_at IS NULL AND expires_at > ?
        """,
        (plate, now),
    ).fetchone()


def evaluate_entry_eligibility(connection, raw_plate):
    """Evaluate entry without claiming capacity. Authorization rechecks under a write lock."""
    plate = database.normalize_license_plate(raw_plate)
    now = int(time.time())
    if _find_live_authorization(connection, plate, now) is not None:
        raise EntryConflict("This plate already has a live entry authorization.")
    return _entry_assignment(connection, plate, now)


def _entry_assignment(connection, plate, now):
    if find_unfinished_session(connection, plate) is not None:
        raise EntryConflict("This plate already has an unfinished session.")
    reservation = find_valid_reservation(connection, plate, now=now)
    if reservation is not None:
        if database.current_sensor_reading(reservation, database.sensor_cutoff(now)) != 0:
            raise EntryConflict("The reserved spot does not have a confirmed free reading.")
        return EntryAssignment(plate, reservation["spot_id"], reservation["id"], reservation["expires_at"])
    spot = select_guest_spot(connection, now=now)
    if spot is None:
        raise EntryConflict("No confirmed available spot for guest parking.", reason="parking_full")
    return EntryAssignment(plate, spot["id"], None)


def authorize_entry(connection, raw_plate):
    """Claim a spot briefly, without starting a session."""
    plate = database.normalize_license_plate(raw_plate)
    timeout = _authorization_timeout("ENTRY")
    with database.write_transaction(connection):
        now = int(time.time())
        existing = _find_live_authorization(connection, plate, now)
        if existing is not None:
            return existing
        connection.execute(
            "UPDATE entry_authorizations SET closed_at = ? WHERE closed_at IS NULL AND expires_at <= ?",
            (now, now),
        )
        database._expire_reservations(connection, now)
        assignment = _entry_assignment(connection, plate, now)
        expires_at = now + timeout
        if assignment.reservation_expires_at is not None:
            expires_at = min(expires_at, assignment.reservation_expires_at)
        return connection.execute(
            """
            INSERT INTO entry_authorizations (id, license_plate, spot_id, reservation_id, issued_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?) RETURNING *
            """,
            (secrets.token_urlsafe(24), plate, assignment.spot_id, assignment.reservation_id, now, expires_at),
        ).fetchone()


def confirm_entry(connection, authorization_id):
    """Record trusted passage confirmation and return the session ID, including on retries."""
    with database.write_transaction(connection):
        hold = connection.execute(
            "SELECT * FROM entry_authorizations WHERE id = ?", (authorization_id,)
        ).fetchone()
        return _confirm(connection, hold, int(time.time()))


def confirm_reserved_entry(connection, reservation_id, user_id, authorization_id):
    """Support the existing reservation converter through the same confirmation logic."""
    with database.write_transaction(connection):
        now = int(time.time())
        hold = connection.execute(
            """
            SELECT a.* FROM entry_authorizations AS a JOIN reservations AS r ON r.id = a.reservation_id
            WHERE a.id = ? AND r.id = ? AND r.user_id = ?
            """,
            (authorization_id, reservation_id, user_id),
        ).fetchone()
        return _confirm(connection, hold, now)


def _confirm(connection, hold, now):
    if hold is None:
        raise EntryConflict("No matching entry authorization.")
    if hold["session_id"] is not None:
        return hold["session_id"]
    if hold["closed_at"] is not None or not hold["issued_at"] <= now < hold["expires_at"]:
        raise EntryConflict("Entry authorization expired or is invalid. Reconcile this entry manually.")

    database._expire_reservations(connection, now)
    # Release the hold before claiming the spot in parking_sessions. The writer
    # lock and rollback cover the hold, reservation and session as a single unit.
    connection.execute("UPDATE entry_authorizations SET closed_at = ? WHERE id = ?", (now, hold["id"]))
    user_id = vehicle_id = None
    if hold["reservation_id"] is not None:
        reservation = connection.execute(
            """
            UPDATE reservations SET status = 'used'
            WHERE id = ? AND status = 'active' AND created_at <= ? AND expires_at > ?
            RETURNING user_id, vehicle_id
            """,
            (hold["reservation_id"], now, now),
        ).fetchone()
        if reservation is None:
            raise EntryConflict("The reservation is no longer valid. Reconcile this entry manually.")
        user_id, vehicle_id = reservation

    session_id = connection.execute(
        """
        INSERT INTO parking_sessions (user_id, vehicle_id, license_plate, spot_id, reservation_id, entry_time, status)
        VALUES (?, ?, ?, ?, ?, ?, 'active')
        """,
        (user_id, vehicle_id, hold["license_plate"], hold["spot_id"], hold["reservation_id"], now),
    ).lastrowid
    connection.execute("UPDATE entry_authorizations SET session_id = ? WHERE id = ?", (session_id, hold["id"]))
    return session_id


def authorize_exit(connection, raw_plate):
    """Issue a paid session a short exit permit without releasing its spot."""
    timeout = _authorization_timeout("EXIT")
    with database.write_transaction(connection):
        now = int(time.time())
        session = find_unfinished_session(connection, raw_plate)
        if session is None:
            raise ExitConflict("No unfinished parking session for this plate.", reason="no_session")

        pending = connection.execute(
            "SELECT * FROM exit_authorizations WHERE session_id = ? AND status = 'pending'",
            (session["id"],),
        ).fetchone()
        # A permit already issued while payment was valid remains usable for
        # its full lifetime. A retry never changes the original deadline.
        reuse_pending = pending is not None and pending["issued_at"] <= now < pending["expires_at"]
        if not reuse_pending:
            payment = payments.latest_payment(connection, session["id"])
            if session["status"] != "paid" or not payments.payment_is_valid(payment, now):
                reason = "extra_fee" if payment is not None and payment["valid_until"] <= now else "payment_required"
                raise ExitConflict("The latest payment must be valid to authorize exit.", reason=reason)

        spot = connection.execute(
            "SELECT is_occupied, updated_at FROM parking_spots WHERE id = ?", (session["spot_id"],)
        ).fetchone()
        reading = database.current_sensor_reading(spot, database.sensor_cutoff(now)) if spot is not None else None
        if reading is None:
            raise ExitConflict("The assigned spot's sensor reading is unknown or stale.", reason="spot_unknown")
        if reading:
            raise ExitConflict("The assigned parking spot is still occupied.", reason="spot_occupied")
        if reuse_pending:
            return pending

        if pending is not None:
            if now < pending["issued_at"]:
                raise ExitConflict("The pending exit authorization is not yet valid.")
            connection.execute(
                "UPDATE exit_authorizations SET status = 'expired' WHERE id = ?", (pending["id"],)
            )
        return connection.execute(
            """
            INSERT INTO exit_authorizations (id, session_id, payment_id, issued_at, expires_at)
            VALUES (?, ?, ?, ?, ?) RETURNING *
            """,
            (secrets.token_urlsafe(24), session["id"], payment["id"], now, now + timeout),
        ).fetchone()


def confirm_exit(connection, authorization_id):
    """Record trusted departure and return the session ID and exit timestamp."""
    with database.write_transaction(connection):
        now = int(time.time())
        permit = connection.execute(
            "SELECT * FROM exit_authorizations WHERE id = ?", (authorization_id,)
        ).fetchone()
        if permit is None:
            raise ExitConflict("No matching exit authorization.")
        if permit["status"] == "confirmed":
            return {"session_id": permit["session_id"], "exit_time": permit["confirmed_at"]}
        if permit["status"] != "pending" or not permit["issued_at"] <= now < permit["expires_at"]:
            raise ExitConflict("Exit authorization expired or is invalid. Reconcile this exit manually.")

        updated = connection.execute(
            """
            UPDATE parking_sessions SET status = 'completed', exit_time = ?
            WHERE id = ? AND status = 'paid' AND exit_time IS NULL AND entry_time <= ?
            """,
            (now, permit["session_id"], now),
        )
        if updated.rowcount != 1:
            raise ExitConflict("The parking session is no longer eligible for exit confirmation.")
        connection.execute(
            "UPDATE exit_authorizations SET status = 'confirmed', confirmed_at = ? WHERE id = ?",
            (now, authorization_id),
        )
        return {"session_id": permit["session_id"], "exit_time": now}
