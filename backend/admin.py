"""Admin dashboard blueprint, management operations, and bootstrap CLI."""

import argparse
import getpass
import json
import logging
import os
import re
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

from flask import Blueprint, current_app, g, jsonify, redirect, render_template, request, url_for
from werkzeug.security import generate_password_hash

from . import auth, database, parking_sessions, payments


LOG = logging.getLogger(__name__)
HARDWARE_STATUS_STALE_SECONDS = 15
ALLOWED_HARDWARE_COMMANDS = frozenset({
    "rearm", "rearm_entry", "rearm_exit",
    "barrier_open", "barrier_close",
    "lcd_message", "submit_plate", "confirm_passage",
})
ALLOWED_LANES = frozenset({"entry", "exit"})
ALLOWED_SENSOR_STATES = {
    "free": 0,
    "occupied": 1,
    "unknown": None,
}
ALLOWED_ROLES = frozenset({"user", "admin"})


class AdminConflict(ValueError):
    """The requested admin action conflicts with the current state."""


def _validate_lcd_line(text, label):
    if not isinstance(text, str):
        raise ValueError(f"{label} must be text.")
    if len(text) > 16 or "|" in text or any(not 32 <= ord(ch) <= 126 for ch in text):
        raise ValueError(f"{label} must be at most 16 printable ASCII characters without '|'.")
    return text


def _validate_positive_int(raw, name, *, allow_zero=False):
    text = str(raw).strip()
    if not re.fullmatch(r"[0-9]{1,10}", text):
        raise ValueError(f"{name} must be a valid integer.")
    value = int(text)
    minimum = 0 if allow_zero else 1
    if not minimum <= value <= 2**31 - 1:
        raise ValueError(f"{name} must be between {minimum} and 2147483647.")
    return value


def create_user_account(connection, username, email, password, *, role="user", now=None):
    """Create a user or admin account using the same validation rules as auth."""
    clean_username = (username or "").strip()
    normalized_email = auth._normalize_email(email or "")
    raw_password = password or ""
    if not auth.USERNAME_PATTERN.fullmatch(clean_username):
        raise ValueError("Use 3–32 letters, digits, or underscores for the username.")
    if normalized_email is None:
        raise ValueError("Enter a valid email address.")
    if not 15 <= len(raw_password) <= 128:
        raise ValueError("Use a password of 15–128 characters.")
    if role not in ALLOWED_ROLES:
        raise ValueError("Role must be 'user' or 'admin'.")

    created_at = int(time.time()) if now is None else int(now)
    password_hash = generate_password_hash(raw_password)
    try:
        with database.write_transaction(connection):
            row = connection.execute(
                """
                INSERT INTO users (username, email, password_hash, role, created_at)
                VALUES (?, ?, ?, ?, ?)
                RETURNING id, username, email, role, created_at
                """,
                (clean_username, normalized_email, password_hash, role, created_at),
            ).fetchone()
    except sqlite3.IntegrityError as error:
        if error.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_UNIQUE:
            raise AdminConflict("That username or email is already in use.") from None
        raise
    return dict(row)


def set_user_role(connection, user_id, new_role, *, acting_user_id=None, allow_zero_admins=False):
    """Promote or demote a user account while preventing lockout."""
    if new_role not in ALLOWED_ROLES:
        raise ValueError("Role must be 'user' or 'admin'.")
    if acting_user_id is not None and acting_user_id == user_id and new_role != "admin":
        raise AdminConflict("You cannot remove your own admin role.")

    with database.write_transaction(connection):
        target = connection.execute(
            "SELECT id, username, email, role, created_at FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()
        if target is None:
            return None
        if target["role"] == "admin" and new_role != "admin" and not allow_zero_admins:
            admin_count = connection.execute(
                "SELECT COUNT(*) FROM users WHERE role = 'admin'"
            ).fetchone()[0]
            if admin_count <= 1:
                raise AdminConflict("Cannot demote the last remaining admin account.")
        row = connection.execute(
            """
            UPDATE users SET role = ? WHERE id = ?
            RETURNING id, username, email, role, created_at
            """,
            (new_role, user_id),
        ).fetchone()
    return dict(row)


def set_role_by_identifier(connection, identifier, new_role, *, allow_zero_admins=False):
    """Promote or demote a user matched by email or username."""
    clean = (identifier or "").strip()
    if not clean:
        raise ValueError("Provide a username or email address.")
    row = connection.execute(
        "SELECT id FROM users WHERE email = ? OR username = ?",
        (clean, clean),
    ).fetchone()
    if row is None:
        return None
    return set_user_role(connection, row["id"], new_role, allow_zero_admins=allow_zero_admins)


def bootstrap_admin(database_path):
    """Optionally promote or create an admin configured via environment variables.

    SMART_PARKING_BOOTSTRAP_ADMIN: email address of the admin account.
    If the account already exists, ensures role='admin'.
    If it does not exist and SMART_PARKING_BOOTSTRAP_ADMIN_PASSWORD is set,
    creates the account using SMART_PARKING_BOOTSTRAP_ADMIN_USERNAME (default 'admin').
    """
    raw_email = (os.environ.get("SMART_PARKING_BOOTSTRAP_ADMIN") or "").strip()
    if not raw_email:
        return False
    email = auth._normalize_email(raw_email)
    if email is None:
        LOG.warning("Ignoring invalid SMART_PARKING_BOOTSTRAP_ADMIN email address")
        return False
    path = Path(database_path)
    if not path.is_file():
        return False
    try:
        with closing(database.connect(path)) as connection:
            has_users = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'users'"
            ).fetchone()
            if has_users is None:
                return False
            existing = connection.execute(
                "SELECT id, role FROM users WHERE email = ?", (email,)
            ).fetchone()
            if existing is not None:
                if existing["role"] != "admin":
                    with database.write_transaction(connection):
                        connection.execute("UPDATE users SET role = 'admin' WHERE id = ?", (existing["id"],))
                    LOG.info("Promoted configured bootstrap admin account")
                return True

            password = os.environ.get("SMART_PARKING_BOOTSTRAP_ADMIN_PASSWORD") or ""
            if not password:
                return False
            username = (os.environ.get("SMART_PARKING_BOOTSTRAP_ADMIN_USERNAME") or "admin").strip()
            create_user_account(connection, username, email, password, role="admin")
            LOG.info("Created configured bootstrap admin account")
            return True
    except (sqlite3.Error, ValueError, AdminConflict) as error:
        LOG.warning("Bootstrap admin setup skipped: %s", error)
        return False


def set_spot_sensor(connection, spot_number, state, *, now=None):
    """Manually override a parking bay's ultrasonic sensor reading."""
    clean_spot = (spot_number or "").strip().upper()
    clean_state = (state or "").strip().lower()
    if clean_state not in ALLOWED_SENSOR_STATES:
        raise ValueError("Sensor state must be 'free', 'occupied', or 'unknown'.")
    reading = ALLOWED_SENSOR_STATES[clean_state]
    timestamp = None if reading is None else (int(time.time()) if now is None else int(now))

    with database.write_transaction(connection):
        row = connection.execute(
            """
            UPDATE parking_spots SET is_occupied = ?, updated_at = ?
            WHERE spot_number = ?
            RETURNING id, spot_number, is_occupied, updated_at
            """,
            (reading, timestamp, clean_spot),
        ).fetchone()
    if row is None:
        return None
    return dict(row)


def admin_archive_vehicle(connection, vehicle_id):
    """Archive any vehicle by ID while respecting SQLite allocation guards."""
    try:
        with database.write_transaction(connection):
            row = connection.execute(
                "UPDATE vehicles SET is_archived = 1 WHERE id = ? RETURNING id, user_id, license_plate",
                (vehicle_id,),
            ).fetchone()
    except sqlite3.IntegrityError as error:
        if str(error) != "Vehicle has a current allocation":
            raise
        raise database.VehicleConflict("This vehicle has a current reservation or parking session.") from None
    return dict(row) if row is not None else None


def admin_cancel_reservation(connection, reservation_id, *, now=None):
    """Cancel any live reservation while protecting live entry authorizations."""
    current_time = int(time.time()) if now is None else int(now)
    with database.write_transaction(connection):
        result = connection.execute(
            """
            UPDATE reservations SET status = 'cancelled'
            WHERE id = ? AND status = 'active' AND expires_at > ?
              AND NOT EXISTS (
                  SELECT 1 FROM entry_authorizations AS a
                  WHERE a.reservation_id = reservations.id
                    AND a.closed_at IS NULL AND a.expires_at > ?
              )
            """,
            (reservation_id, current_time, current_time),
        )
        if result.rowcount:
            return True
        existing = connection.execute(
            "SELECT status, expires_at FROM reservations WHERE id = ?",
            (reservation_id,),
        ).fetchone()
        if existing is not None:
            if existing["status"] == "active" and existing["expires_at"] > current_time:
                raise database.ReservationConflict("This reservation has a live entry authorization.")
            raise database.ReservationConflict("This reservation is no longer active.")
        return False


def expire_overdue_reservations(connection, *, now=None):
    """Immediately mark overdue active reservations as expired."""
    current_time = int(time.time()) if now is None else int(now)
    with database.write_transaction(connection):
        return database._expire_reservations(connection, current_time)


def close_entry_authorization(connection, authorization_id, *, now=None):
    """Close an open, unconfirmed entry authorization hold."""
    current_time = int(time.time()) if now is None else int(now)
    with database.write_transaction(connection):
        existing = connection.execute(
            "SELECT id, issued_at, closed_at, session_id FROM entry_authorizations WHERE id = ?",
            (authorization_id,),
        ).fetchone()
        if existing is None:
            return False
        if existing["session_id"] is not None:
            raise AdminConflict("This entry authorization was already confirmed into a session.")
        if existing["closed_at"] is not None:
            raise AdminConflict("This entry authorization is already closed.")
        closed_at = max(current_time, existing["issued_at"])
        connection.execute(
            "UPDATE entry_authorizations SET closed_at = ? WHERE id = ?",
            (closed_at, authorization_id),
        )
    return True


def expire_exit_authorization(connection, authorization_id):
    """Expire a pending exit authorization permit."""
    with database.write_transaction(connection):
        existing = connection.execute(
            "SELECT id, status FROM exit_authorizations WHERE id = ?",
            (authorization_id,),
        ).fetchone()
        if existing is None:
            return False
        if existing["status"] != "pending":
            raise AdminConflict(f"Exit authorization is already {existing['status']}.")
        connection.execute(
            "UPDATE exit_authorizations SET status = 'expired' WHERE id = ?",
            (authorization_id,),
        )
    return True


def record_admin_payment(
    connection, session_id, *, tariff_bani_per_hour, grace_seconds, amount_bani=None, now=None
):
    """Record a simulated or admin-adjusted payment for any unfinished session."""
    current_time = int(time.time()) if now is None else int(now)
    with database.write_transaction(connection):
        row = connection.execute(
            payments.SESSION_WITH_PAYMENT + " WHERE s.id = ? AND s.status IN ('active', 'paid')",
            (session_id,),
        ).fetchone()
        if row is None:
            return None

        state, computed_amount = payments.payment_state(row, current_time, tariff_bani_per_hour)
        if amount_bani is None:
            if state == "paid_valid":
                raise AdminConflict(
                    "Session already has a valid exit payment. Specify an explicit amount (e.g. 0) to extend grace."
                )
            charge = computed_amount
        else:
            charge = _validate_positive_int(amount_bani, "Amount (bani)", allow_zero=True)

        valid_until = current_time + grace_seconds
        payment_id = connection.execute(
            "INSERT INTO payments (session_id, amount, paid_at, valid_until) VALUES (?, ?, ?, ?)",
            (session_id, charge, current_time, valid_until),
        ).lastrowid
        connection.execute(
            "UPDATE parking_sessions SET status = 'paid' WHERE id = ?",
            (session_id,),
        )
    return {
        "payment_id": payment_id,
        "session_id": session_id,
        "amount_bani": charge,
        "paid_at": current_time,
        "valid_until": valid_until,
    }


def force_complete_session(connection, session_id, *, now=None):
    """Manually reconcile and close an unfinished parking session."""
    current_time = int(time.time()) if now is None else int(now)
    with database.write_transaction(connection):
        row = connection.execute(
            "SELECT id, entry_time, status FROM parking_sessions WHERE id = ?",
            (session_id,),
        ).fetchone()
        if row is None:
            return None
        if row["status"] == "completed":
            raise AdminConflict("This parking session is already completed.")

        exit_time = max(current_time, row["entry_time"])
        connection.execute(
            "UPDATE exit_authorizations SET status = 'expired' WHERE session_id = ? AND status = 'pending'",
            (session_id,),
        )
        connection.execute(
            "UPDATE parking_sessions SET status = 'completed', exit_time = ? WHERE id = ?",
            (exit_time, session_id),
        )
    return {"session_id": session_id, "exit_time": exit_time}


def enqueue_hardware_command(connection, command, payload=None, *, requested_by=None, now=None):
    """Validate and queue a hardware command for sync_sensors.py to execute."""
    clean_cmd = (command or "").strip().lower()
    if clean_cmd not in ALLOWED_HARDWARE_COMMANDS:
        raise ValueError("Unsupported hardware command.")

    normalized_payload = None
    if clean_cmd in ("rearm", "rearm_entry", "rearm_exit"):
        normalized_payload = None
    elif clean_cmd in ("barrier_open", "barrier_close", "confirm_passage"):
        lane = ((payload or {}).get("lane") or "").strip().lower()
        if lane not in ALLOWED_LANES:
            raise ValueError("Lane must be 'entry' or 'exit'.")
        normalized_payload = json.dumps({"lane": lane})
    elif clean_cmd == "submit_plate":
        lane = ((payload or {}).get("lane") or "").strip().lower()
        if lane not in ALLOWED_LANES:
            raise ValueError("Lane must be 'entry' or 'exit'.")
        plate = database.normalize_license_plate((payload or {}).get("license_plate", ""))
        normalized_payload = json.dumps({"lane": lane, "license_plate": plate})
    elif clean_cmd == "lcd_message":
        line1 = _validate_lcd_line((payload or {}).get("line1", ""), "LCD line 1")
        line2 = _validate_lcd_line((payload or {}).get("line2", ""), "LCD line 2")
        if not line1.strip() and not line2.strip():
            raise ValueError("Enter at least one line of text for the LCD.")
        normalized_payload = json.dumps({"line1": line1, "line2": line2})

    created_at = int(time.time()) if now is None else int(now)
    with database.write_transaction(connection):
        row = connection.execute(
            """
            INSERT INTO hardware_commands (command, payload, requested_by, created_at, status)
            VALUES (?, ?, ?, ?, 'pending')
            RETURNING id, command, payload, requested_by, created_at, status, result_message, processed_at
            """,
            (clean_cmd, normalized_payload, requested_by, created_at),
        ).fetchone()
    return dict(row)


def _spot_holders(connection, now):
    holders = {}
    for row in connection.execute(
        """
        SELECT s.spot_id, s.id, s.license_plate, s.status, u.username
        FROM parking_sessions AS s
        LEFT JOIN users AS u ON u.id = s.user_id
        WHERE s.status IN ('active', 'paid')
        """
    ):
        holders[row["spot_id"]] = {
            "type": "session",
            "id": row["id"],
            "license_plate": row["license_plate"],
            "status": row["status"],
            "owner": row["username"] or "Guest",
        }
    for row in connection.execute(
        """
        SELECT r.spot_id, r.id, v.license_plate, r.expires_at, u.username
        FROM reservations AS r
        JOIN vehicles AS v ON v.id = r.vehicle_id
        JOIN users AS u ON u.id = r.user_id
        WHERE r.status = 'active' AND r.expires_at > ?
        """,
        (now,),
    ):
        holders.setdefault(row["spot_id"], {
            "type": "reservation",
            "id": row["id"],
            "license_plate": row["license_plate"],
            "expires_at": row["expires_at"],
            "owner": row["username"],
        })
    for row in connection.execute(
        """
        SELECT a.spot_id, a.id, a.license_plate, a.expires_at
        FROM entry_authorizations AS a
        WHERE a.closed_at IS NULL AND a.expires_at > ?
        """,
        (now,),
    ):
        holders[row["spot_id"]] = {
            "type": "entry_authorization",
            "id": row["id"],
            "license_plate": row["license_plate"],
            "expires_at": row["expires_at"],
            "owner": holders.get(row["spot_id"], {}).get("owner") or "Incoming",
        }
    return holders


def get_admin_overview(connection, now, app_config):
    """Collect a consistent read-only snapshot of all system state for the admin UI."""
    tariff = app_config["TARIFF_BANI_PER_HOUR"]
    cutoff = database.sensor_cutoff(0)
    sensor_max_age = None if cutoff is None else -cutoff

    raw_spots = {
        row["id"]: dict(row)
        for row in connection.execute("SELECT id, is_occupied, updated_at FROM parking_spots")
    }
    holders = _spot_holders(connection, now)
    spots = []
    for spot in database.parking_spot_statuses(connection, now):
        raw = raw_spots.get(spot["id"], {})
        spots.append({
            **spot,
            "raw_is_occupied": None if raw.get("is_occupied") is None else bool(raw["is_occupied"]),
            "raw_updated_at": raw.get("updated_at"),
            "holder": holders.get(spot["id"]),
        })

    users = [
        dict(row)
        for row in connection.execute(
            """
            SELECT u.id, u.username, u.email, u.role, u.created_at,
                   (SELECT COUNT(*) FROM vehicles AS v WHERE v.user_id = u.id AND v.is_archived = 0) AS active_vehicles,
                   (SELECT COUNT(*) FROM reservations AS r
                    WHERE r.user_id = u.id AND r.status = 'active' AND r.expires_at > ?1) AS active_reservations,
                   (SELECT COUNT(*) FROM parking_sessions AS s
                    WHERE s.user_id = u.id AND s.status IN ('active', 'paid')) AS active_sessions
            FROM users AS u
            ORDER BY CASE u.role WHEN 'admin' THEN 0 ELSE 1 END, u.created_at DESC, u.id DESC
            """,
            (now,),
        )
    ]

    vehicles_list = [
        {**dict(row), "is_archived": bool(row["is_archived"])}
        for row in connection.execute(
            """
            SELECT v.id, v.user_id, u.username, v.license_plate, v.created_at, v.is_archived
            FROM vehicles AS v
            JOIN users AS u ON u.id = v.user_id
            ORDER BY v.is_archived, u.username COLLATE NOCASE, v.license_plate
            """
        )
    ]

    reservations_list = [
        {**dict(row), "has_live_entry_auth": bool(row["has_live_entry_auth"])}
        for row in connection.execute(
            """
            SELECT r.id, r.user_id, u.username, p.spot_number, v.license_plate,
                   r.created_at, r.expires_at,
                   CASE WHEN r.status = 'active' AND r.expires_at <= ?1
                        THEN 'expired' ELSE r.status END AS status,
                   EXISTS (
                       SELECT 1 FROM entry_authorizations AS a
                       WHERE a.reservation_id = r.id AND a.closed_at IS NULL AND a.expires_at > ?1
                   ) AS has_live_entry_auth
            FROM reservations AS r
            JOIN users AS u ON u.id = r.user_id
            JOIN parking_spots AS p ON p.id = r.spot_id
            JOIN vehicles AS v ON v.id = r.vehicle_id
            ORDER BY r.created_at DESC, r.id DESC
            LIMIT 100
            """,
            (now,),
        )
    ]

    sessions_list = []
    for row in connection.execute(
        """
        SELECT s.id, s.user_id, u.username, s.license_plate, s.entry_time, s.exit_time,
               s.status, s.reservation_id, spot.spot_number,
               payment.id AS payment_id, payment.paid_at, payment.valid_until,
               COALESCE((SELECT SUM(amount) FROM payments WHERE session_id = s.id), 0) AS total_paid_bani
        FROM parking_sessions AS s
        LEFT JOIN users AS u ON u.id = s.user_id
        JOIN parking_spots AS spot ON spot.id = s.spot_id
        LEFT JOIN payments AS payment ON payment.id = (
            SELECT id FROM payments WHERE session_id = s.id ORDER BY paid_at DESC, id DESC LIMIT 1
        )
        ORDER BY CASE WHEN s.status IN ('active', 'paid') THEN 0 ELSE 1 END,
                 s.entry_time DESC, s.id DESC
        LIMIT 100
        """
    ):
        state, amount_due = payments.payment_state(row, now, tariff)
        end = row["exit_time"] if state == "completed" else now
        sessions_list.append({
            "id": row["id"],
            "user_id": row["user_id"],
            "username": row["username"],
            "is_guest": row["user_id"] is None,
            "license_plate": row["license_plate"],
            "spot_number": row["spot_number"],
            "reservation_id": row["reservation_id"],
            "entry_time": row["entry_time"],
            "exit_time": row["exit_time"],
            "status": row["status"],
            "payment_state": state,
            "amount_due_bani": amount_due,
            "total_paid_bani": row["total_paid_bani"],
            "elapsed_seconds": max(0, end - row["entry_time"]),
            "grace_seconds_remaining": max(0, row["valid_until"] - now) if state == "paid_valid" else 0,
            "paid_at": row["paid_at"],
            "valid_until": row["valid_until"],
        })

    entry_auths = [
        {
            **dict(row),
            "is_live": row["closed_at"] is None and row["expires_at"] > now,
        }
        for row in connection.execute(
            """
            SELECT a.id, a.license_plate, p.spot_number, a.reservation_id,
                   a.issued_at, a.expires_at, a.closed_at, a.session_id
            FROM entry_authorizations AS a
            JOIN parking_spots AS p ON p.id = a.spot_id
            ORDER BY a.issued_at DESC, a.rowid DESC
            LIMIT 50
            """
        )
    ]

    exit_auths = [
        {
            **dict(row),
            "is_live": row["status"] == "pending" and row["issued_at"] <= now < row["expires_at"],
        }
        for row in connection.execute(
            """
            SELECT a.id, a.session_id, a.payment_id, s.license_plate, p.spot_number,
                   a.issued_at, a.expires_at, a.status, a.confirmed_at
            FROM exit_authorizations AS a
            JOIN parking_sessions AS s ON s.id = a.session_id
            JOIN parking_spots AS p ON p.id = s.spot_id
            ORDER BY a.issued_at DESC, a.rowid DESC
            LIMIT 50
            """
        )
    ]

    payments_list = [
        dict(row)
        for row in connection.execute(
            """
            SELECT pay.id, pay.session_id, s.license_plate, p.spot_number, s.status AS session_status,
                   u.username, pay.amount AS amount_bani, pay.paid_at, pay.valid_until
            FROM payments AS pay
            JOIN parking_sessions AS s ON s.id = pay.session_id
            JOIN parking_spots AS p ON p.id = s.spot_id
            LEFT JOIN users AS u ON u.id = s.user_id
            ORDER BY pay.paid_at DESC, pay.id DESC
            LIMIT 100
            """
        )
    ]

    revenue_row = connection.execute(
        "SELECT COUNT(*) AS count, COALESCE(SUM(amount), 0) AS total_bani FROM payments"
    ).fetchone()

    hw_status_row = connection.execute(
        "SELECT * FROM hardware_status WHERE id = 1"
    ).fetchone()
    stale_limit = max(HARDWARE_STATUS_STALE_SECONDS, (sensor_max_age or 8) * 2)
    if hw_status_row is None:
        hw_status = None
    else:
        age = max(0, now - hw_status_row["updated_at"])
        is_fresh = age <= stale_limit
        hw_status = {
            "worker_online": bool(hw_status_row["worker_online"]) and is_fresh,
            "is_fresh": is_fresh,
            "age_seconds": age,
            "supervised": bool(hw_status_row["supervised"]),
            "armed": bool(hw_status_row["armed"]) and is_fresh,
            "mega_connected": bool(hw_status_row["mega_connected"]) and is_fresh,
            "uno_connected": bool(hw_status_row["uno_connected"]) and is_fresh,
            "entry_sensor": None if hw_status_row["entry_sensor"] is None else bool(hw_status_row["entry_sensor"]),
            "entry_phase": hw_status_row["entry_phase"],
            "entry_fault": hw_status_row["entry_fault"],
            "exit_sensor": None if hw_status_row["exit_sensor"] is None else bool(hw_status_row["exit_sensor"]),
            "exit_phase": hw_status_row["exit_phase"],
            "exit_fault": hw_status_row["exit_fault"],
            "last_event": hw_status_row["last_event"],
            "updated_at": hw_status_row["updated_at"],
        }

    hw_commands = [
        dict(row)
        for row in connection.execute(
            """
            SELECT c.id, c.command, c.payload, c.requested_by, u.username AS requested_by_username,
                   c.created_at, c.status, c.result_message, c.processed_at
            FROM hardware_commands AS c
            LEFT JOIN users AS u ON u.id = c.requested_by
            ORDER BY c.id DESC
            LIMIT 30
            """
        )
    ]

    try:
        entry_timeout = parking_sessions._authorization_timeout("ENTRY")
    except ValueError:
        entry_timeout = None
    try:
        exit_timeout = parking_sessions._authorization_timeout("EXIT")
    except ValueError:
        exit_timeout = None

    spot_counts = {status: 0 for status in ("available", "reserved", "occupied", "unknown")}
    for spot in spots:
        spot_counts[spot["status"]] = spot_counts.get(spot["status"], 0) + 1

    return {
        "server_now": now,
        "config": {
            "tariff_bani_per_hour": tariff,
            "exit_grace_seconds": app_config["EXIT_GRACE_SECONDS"],
            "arrival_window_seconds": app_config["ARRIVAL_WINDOW_SECONDS"],
            "sensor_max_age_seconds": sensor_max_age,
            "entry_timeout_seconds": entry_timeout,
            "exit_timeout_seconds": exit_timeout,
        },
        "stats": {
            "spots_total": len(spots),
            "spots_available": spot_counts["available"],
            "spots_reserved": spot_counts["reserved"],
            "spots_occupied": spot_counts["occupied"],
            "spots_unknown": spot_counts["unknown"],
            "active_reservations": sum(1 for r in reservations_list if r["status"] == "active"),
            "unfinished_sessions": sum(1 for s in sessions_list if s["status"] in ("active", "paid")),
            "completed_sessions": connection.execute(
                "SELECT COUNT(*) FROM parking_sessions WHERE status = 'completed'"
            ).fetchone()[0],
            "live_entry_authorizations": sum(1 for a in entry_auths if a["is_live"]),
            "live_exit_authorizations": sum(1 for a in exit_auths if a["is_live"]),
            "total_users": len(users),
            "total_admins": sum(1 for u in users if u["role"] == "admin"),
            "active_vehicles": sum(1 for v in vehicles_list if not v["is_archived"]),
            "total_payments": revenue_row["count"],
            "total_revenue_bani": revenue_row["total_bani"],
        },
        "spots": spots,
        "users": users,
        "vehicles": vehicles_list,
        "reservations": reservations_list,
        "sessions": sessions_list,
        "entry_authorizations": entry_auths,
        "exit_authorizations": exit_auths,
        "payments": payments_list,
        "hardware": {
            "status": hw_status,
            "commands": hw_commands,
        },
    }


def create_blueprint(get_db):
    admin = Blueprint("admin", __name__)

    def _is_api():
        return request.path.startswith("/api/admin")

    @admin.before_request
    def authorize():
        if not current_app.secret_key:
            if _is_api():
                return jsonify(error="Admin panel is temporarily unavailable."), 503
            return "Admin panel is temporarily unavailable", 503
        user = auth.current_user(get_db)
        if user is None:
            if _is_api():
                return jsonify(error="Please sign in with an admin account."), 401
            return redirect(url_for("auth.login"), code=303)
        if user["role"] != "admin":
            if _is_api():
                return jsonify(error="Administrator access required."), 403
            return "Administrator access required", 403
        g.admin_user = user
        if request.method == "POST" and not auth.valid_csrf_token():
            if _is_api():
                return jsonify(error="Invalid CSRF token. Reload the page and try again."), 400
            return "Invalid CSRF token", 400

    @admin.after_request
    def prevent_caching(response):
        response.headers["Cache-Control"] = "no-store"
        return response

    @admin.errorhandler(sqlite3.Error)
    def handle_database_error(_error):
        current_app.logger.warning("Admin database operation failed")
        if _is_api():
            return jsonify(error="Admin operation is temporarily unavailable. Please try again."), 503
        return "Admin panel is temporarily unavailable", 503

    @admin.errorhandler(AdminConflict)
    @admin.errorhandler(database.ReservationConflict)
    @admin.errorhandler(database.VehicleConflict)
    @admin.errorhandler(parking_sessions.AuthorizationConflict)
    def handle_conflict(error):
        payload = {"error": str(error)}
        reason = getattr(error, "reason", None)
        if reason:
            payload["reason"] = reason
        return jsonify(payload), 409

    @admin.errorhandler(ValueError)
    def handle_value_error(error):
        return jsonify(error=str(error)), 400

    @admin.get("/admin")
    def dashboard():
        return render_template(
            "admin.html",
            user=g.admin_user,
            csrf_token=auth.csrf_token(),
        )

    @admin.get("/api/admin/overview")
    def overview():
        data = get_admin_overview(get_db(), int(time.time()), current_app.config)
        data["current_admin_id"] = g.admin_user["id"]
        return jsonify(data)

    # --- Spots & Sensor Override ---
    @admin.post("/api/admin/spots/<spot_number>/sensor")
    def override_spot_sensor(spot_number):
        state = request.form.get("state", "")
        updated = set_spot_sensor(get_db(writable=True), spot_number, state)
        if updated is None:
            return jsonify(error="Parking spot not found."), 404
        return jsonify(spot=updated)

    # --- Users & Roles ---
    @admin.post("/api/admin/users")
    def create_user():
        created = create_user_account(
            get_db(writable=True),
            request.form.get("username", ""),
            request.form.get("email", ""),
            request.form.get("password", ""),
            role=(request.form.get("role", "user") or "user").strip().lower(),
        )
        return jsonify(user=created), 201

    @admin.post("/api/admin/users/<int:user_id>/role")
    def update_user_role(user_id):
        if user_id > 2**63 - 1:
            return jsonify(error="User not found."), 404
        role = request.form.get("role", "").strip().lower()
        updated = set_user_role(
            get_db(writable=True), user_id, role, acting_user_id=g.admin_user["id"]
        )
        if updated is None:
            return jsonify(error="User not found."), 404
        return jsonify(user=updated)

    # --- Vehicles ---
    @admin.post("/api/admin/vehicles")
    def add_vehicle():
        raw_user_id = request.form.get("user_id", "").strip()
        user_id = _validate_positive_int(raw_user_id, "User")
        plate = request.form.get("license_plate", "")
        db = get_db(writable=True)
        with database.write_transaction(db):
            if db.execute("SELECT 1 FROM users WHERE id = ?", (user_id,)).fetchone() is None:
                return jsonify(error="User not found."), 404
            vehicle_id = database.add_or_reactivate_vehicle(db, user_id, plate)
        return jsonify(vehicle_id=vehicle_id), 201

    @admin.post("/api/admin/vehicles/<int:vehicle_id>/archive")
    def archive_vehicle(vehicle_id):
        if vehicle_id > 2**63 - 1:
            return jsonify(error="Vehicle not found."), 404
        archived = admin_archive_vehicle(get_db(writable=True), vehicle_id)
        if archived is None:
            return jsonify(error="Vehicle not found."), 404
        return jsonify(vehicle=archived)

    # --- Reservations ---
    @admin.post("/api/admin/reservations")
    def create_reservation():
        raw_user_id = request.form.get("user_id", "").strip()
        user_id = _validate_positive_int(raw_user_id, "User")
        spot = request.form.get("spot_number", "").strip().upper()
        selected_vehicle = request.form.get("vehicle_id", "").strip()
        plate = request.form.get("license_plate", "").strip()
        raw_window = request.form.get("arrival_window_seconds", "").strip()
        window = (
            _validate_positive_int(raw_window, "Arrival window (seconds)")
            if raw_window else current_app.config["ARRIVAL_WINDOW_SECONDS"]
        )
        if bool(selected_vehicle) == bool(plate):
            return jsonify(error="Select a saved vehicle or enter one license plate."), 400
        vehicle_id = _validate_positive_int(selected_vehicle, "Vehicle") if selected_vehicle else None

        db = get_db(writable=True)
        if db.execute("SELECT 1 FROM users WHERE id = ?", (user_id,)).fetchone() is None:
            return jsonify(error="User not found."), 404
        try:
            reservation_id = database.reserve_for_account(
                db, user_id, spot, window, vehicle_id=vehicle_id, plate=plate or None,
            )
        except sqlite3.IntegrityError as error:
            if error.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_UNIQUE or str(error) in (
                "License plate already has an active reservation",
                "Spot or license plate already has an unfinished parking session",
                "Archived vehicle cannot receive an allocation",
            ):
                return jsonify(error="The spot or license plate already has an allocation or is unavailable."), 409
            raise
        return jsonify(reservation_id=reservation_id), 201

    @admin.post("/api/admin/reservations/<int:reservation_id>/cancel")
    def cancel_reservation(reservation_id):
        if reservation_id > 2**63 - 1:
            return jsonify(error="Reservation not found."), 404
        if not admin_cancel_reservation(get_db(writable=True), reservation_id):
            return jsonify(error="Reservation not found."), 404
        return jsonify(status="cancelled")

    @admin.post("/api/admin/reservations/expire")
    def expire_reservations():
        count = expire_overdue_reservations(get_db(writable=True))
        return jsonify(expired_count=count)

    # --- Entry & Exit Authorizations ---
    @admin.post("/api/admin/entry/authorize")
    def authorize_entry():
        plate = request.form.get("license_plate", "")
        hold = parking_sessions.authorize_entry(get_db(writable=True), plate)
        return jsonify(authorization=dict(hold)), 201

    @admin.post("/api/admin/entry/<authorization_id>/confirm")
    def confirm_entry(authorization_id):
        session_id = parking_sessions.confirm_entry(get_db(writable=True), authorization_id)
        return jsonify(session_id=session_id)

    @admin.post("/api/admin/entry/<authorization_id>/close")
    def close_entry(authorization_id):
        if not close_entry_authorization(get_db(writable=True), authorization_id):
            return jsonify(error="Entry authorization not found."), 404
        return jsonify(status="closed")

    @admin.post("/api/admin/exit/authorize")
    def authorize_exit():
        plate = request.form.get("license_plate", "")
        permit = parking_sessions.authorize_exit(get_db(writable=True), plate)
        return jsonify(authorization=dict(permit)), 201

    @admin.post("/api/admin/exit/<authorization_id>/confirm")
    def confirm_exit(authorization_id):
        result = parking_sessions.confirm_exit(get_db(writable=True), authorization_id)
        return jsonify(result)

    @admin.post("/api/admin/exit/<authorization_id>/expire")
    def expire_exit(authorization_id):
        if not expire_exit_authorization(get_db(writable=True), authorization_id):
            return jsonify(error="Exit authorization not found."), 404
        return jsonify(status="expired")

    # --- Parking Sessions & Payments ---
    @admin.post("/api/admin/sessions/<int:session_id>/pay")
    def pay_session(session_id):
        if session_id > 2**63 - 1:
            return jsonify(error="Parking session not found."), 404
        raw_amount = request.form.get("amount_bani", "").strip()
        raw_grace = request.form.get("grace_seconds", "").strip()
        grace = (
            _validate_positive_int(raw_grace, "Grace window (seconds)")
            if raw_grace else current_app.config["EXIT_GRACE_SECONDS"]
        )
        result = record_admin_payment(
            get_db(writable=True),
            session_id,
            tariff_bani_per_hour=current_app.config["TARIFF_BANI_PER_HOUR"],
            grace_seconds=grace,
            amount_bani=raw_amount if raw_amount != "" else None,
        )
        if result is None:
            return jsonify(error="Unfinished parking session not found."), 404
        return jsonify(payment=result)

    @admin.post("/api/admin/sessions/<int:session_id>/complete")
    def complete_session(session_id):
        if session_id > 2**63 - 1:
            return jsonify(error="Parking session not found."), 404
        result = force_complete_session(get_db(writable=True), session_id)
        if result is None:
            return jsonify(error="Parking session not found."), 404
        return jsonify(result)

    # --- Hardware Bridge Commands ---
    @admin.post("/api/admin/hardware/command")
    def queue_hardware_command():
        command = request.form.get("command", "")
        payload = {
            "lane": request.form.get("lane", ""),
            "license_plate": request.form.get("license_plate", ""),
            "line1": request.form.get("line1", ""),
            "line2": request.form.get("line2", ""),
        }
        queued = enqueue_hardware_command(
            get_db(writable=True),
            command,
            payload,
            requested_by=g.admin_user["id"],
        )
        return jsonify(command=queued), 202

    return admin


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="python -m backend.admin",
        description="Manage Smart Parking administrator accounts.",
    )
    parser.add_argument(
        "--database", type=Path, default=database.DEFAULT_DATABASE_PATH,
        help="Path to the Smart Parking SQLite database.",
    )
    subparsers = parser.add_subparsers(dest="action", required=True)

    create_cmd = subparsers.add_parser("create", help="Create a new administrator account.")
    create_cmd.add_argument("--username", required=True, help="Username (3-32 letters, digits, underscores).")
    create_cmd.add_argument("--email", required=True, help="Email address.")
    create_cmd.add_argument("--password", help="Password (15-128 chars). Prompted securely if omitted.")

    promote_cmd = subparsers.add_parser("promote", help="Promote an existing user to administrator.")
    promote_cmd.add_argument("identifier", help="Existing account email or username.")

    demote_cmd = subparsers.add_parser("demote", help="Demote an administrator back to regular user.")
    demote_cmd.add_argument("identifier", help="Existing account email or username.")
    demote_cmd.add_argument("--force", action="store_true", help="Allow demoting the last admin.")

    subparsers.add_parser("list", help="List current administrator accounts.")

    args = parser.parse_args(argv)
    if not args.database.is_file():
        parser.error(f"Database file not found: {args.database}. Run `python -m backend.database` first.")

    try:
        with closing(database.connect(args.database)) as connection:
            if args.action == "create":
                password = args.password
                if password is None:
                    password = getpass.getpass("Admin password (15-128 chars): ")
                    confirm = getpass.getpass("Confirm password: ")
                    if password != confirm:
                        parser.error("Passwords do not match.")
                user = create_user_account(connection, args.username, args.email, password, role="admin")
                print(f"Created admin account: {user['username']} <{user['email']}> (id={user['id']})")
            elif args.action == "promote":
                user = set_role_by_identifier(connection, args.identifier, "admin")
                if user is None:
                    print(f"No user found matching '{args.identifier}'.", file=sys.stderr)
                    return 1
                print(f"Promoted {user['username']} <{user['email']}> to admin.")
            elif args.action == "demote":
                user = set_role_by_identifier(
                    connection, args.identifier, "user", allow_zero_admins=args.force
                )
                if user is None:
                    print(f"No user found matching '{args.identifier}'.", file=sys.stderr)
                    return 1
                print(f"Demoted {user['username']} <{user['email']}> to user.")
            elif args.action == "list":
                rows = connection.execute(
                    "SELECT id, username, email, created_at FROM users WHERE role = 'admin' ORDER BY id"
                ).fetchall()
                if not rows:
                    print("No admin accounts found.")
                for row in rows:
                    print(f"{row['id']}: {row['username']} <{row['email']}>")
    except (ValueError, AdminConflict, sqlite3.Error) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
