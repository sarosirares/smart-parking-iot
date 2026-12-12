"""Account-scoped reservation endpoints."""

import re
import sqlite3
import time

from flask import Blueprint, current_app, g, jsonify, request

from . import auth, database, payments


def arrival_window_seconds(configured):
    if configured is None:
        return 900
    value = configured.strip()
    if re.fullmatch(r"[0-9]{1,10}", value) and 0 < int(value) <= 2**31 - 1:
        return int(value)
    raise ValueError("SMART_PARKING_ARRIVAL_WINDOW_SECONDS must be an integer from 1 to 2147483647.")


def create_blueprint(get_db):
    reservations = Blueprint("reservations", __name__, url_prefix="/api/reservations")

    @reservations.before_request
    def authorize():
        if not current_app.secret_key:
            return jsonify(error="Reservations are temporarily unavailable."), 503
        g.reservation_user = auth.current_user(get_db)
        if g.reservation_user is None:
            return jsonify(error="Please sign in to manage reservations."), 401
        if request.method == "POST" and not auth.valid_csrf_token():
            return jsonify(error="Invalid CSRF token. Reload the page and try again."), 400

    @reservations.after_request
    def prevent_caching(response):
        response.headers["Cache-Control"] = "no-store"
        return response

    @reservations.errorhandler(sqlite3.Error)
    def handle_database_error(_error):
        current_app.logger.warning("Reservation database operation failed")
        return jsonify(error="Reservations are temporarily unavailable. Please try again."), 503

    @reservations.get("")
    def list_for_account():
        now = int(time.time())
        user_id = g.reservation_user["id"]
        connection = get_db()
        vehicles = database.list_vehicles(connection, user_id, include_archived=True)
        return jsonify(
            server_now=now,
            reservations=[dict(row) for row in database.list_reservations(connection, user_id, now)],
            parking_sessions=payments.account_sessions(connection, user_id, now),
            vehicles=[{"id": row["id"], "license_plate": row["license_plate"]}
                      for row in vehicles if not row["is_archived"]],
            archived_vehicles=[{"id": row["id"], "license_plate": row["license_plate"]}
                               for row in vehicles if row["is_archived"]],
        )

    @reservations.post("")
    def create():
        spot = request.form.get("spot_number", "").strip()
        selected_vehicle = request.form.get("vehicle_id", "").strip()
        plate = request.form.get("license_plate", "").strip()
        if bool(selected_vehicle) == bool(plate):
            return jsonify(error="Select a saved vehicle or enter one license plate."), 400
        if selected_vehicle and (
            not re.fullmatch(r"[0-9]{1,19}", selected_vehicle) or int(selected_vehicle) > 2**63 - 1
        ):
            return jsonify(error="Select an active vehicle from your account."), 400

        try:
            reservation_id = database.reserve_for_account(
                get_db(writable=True), g.reservation_user["id"], spot,
                current_app.config["ARRIVAL_WINDOW_SECONDS"],
                vehicle_id=int(selected_vehicle) if selected_vehicle else None,
                plate=plate or None,
            )
        except database.ReservationConflict as error:
            return jsonify(error=str(error)), 409
        except ValueError as error:
            return jsonify(error=str(error)), 400
        except sqlite3.IntegrityError as error:
            if error.sqlite_errorcode == sqlite3.SQLITE_CONSTRAINT_UNIQUE or str(error) in (
                "License plate already has an active reservation",
                "Spot or license plate already has an unfinished parking session",
                "Archived vehicle cannot receive an allocation",
            ):
                return jsonify(error="The spot or license plate already has an allocation or is unavailable."), 409
            raise
        return jsonify(reservation_id=reservation_id), 201

    @reservations.post("/<int:reservation_id>/cancel")
    def cancel(reservation_id):
        if reservation_id > 2**63 - 1:
            return jsonify(error="Reservation not found."), 404
        try:
            found = database.cancel_reservation(get_db(writable=True), g.reservation_user["id"], reservation_id)
        except database.ReservationConflict as error:
            return jsonify(error=str(error)), 409
        if not found:
            return jsonify(error="Reservation not found."), 404
        return jsonify(status="cancelled")

    return reservations
