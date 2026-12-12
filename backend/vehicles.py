"""Account-scoped vehicle profile routes."""

import sqlite3

from flask import Blueprint, current_app, g, jsonify, redirect, render_template, request, url_for

from . import auth, database


def create_blueprint(get_db):
    vehicles = Blueprint("vehicles", __name__)

    def wants_json():
        return request.accept_mimetypes.best_match(["text/html", "application/json"]) == "application/json"

    def vehicle_error(message, status):
        if wants_json():
            return jsonify(error=message), status
        return message, status

    @vehicles.before_request
    def authorize():
        if not current_app.secret_key:
            return vehicle_error("Vehicle management is temporarily unavailable", 503)
        g.vehicle_user = auth.current_user(get_db)
        if g.vehicle_user is None:
            if wants_json():
                return vehicle_error("Sign in to manage your vehicles.", 401)
            return redirect(url_for("auth.login"), code=303)
        if request.method == "POST" and not auth.valid_csrf_token():
            return vehicle_error("Invalid CSRF token", 400)

    @vehicles.after_request
    def prevent_caching(response):
        response.headers["Cache-Control"] = "no-store"
        return response

    @vehicles.errorhandler(sqlite3.Error)
    def handle_database_error(_error):
        current_app.logger.warning("Vehicle database operation failed")
        return vehicle_error("Vehicle management is temporarily unavailable", 503)

    def render_profile(error=None, status=200):
        if error and wants_json():
            return vehicle_error(error, status)
        saved = database.list_vehicles(get_db(), g.vehicle_user["id"], include_archived=True)
        return render_template(
            "vehicles.html",
            active_vehicles=[vehicle for vehicle in saved if not vehicle["is_archived"]],
            archived_vehicles=[vehicle for vehicle in saved if vehicle["is_archived"]],
            csrf_token=auth.csrf_token(),
            error=error,
        ), status

    @vehicles.get("/vehicles")
    def index():
        return render_profile()

    @vehicles.post("/vehicles")
    def add():
        try:
            database.add_or_reactivate_vehicle(
                get_db(writable=True), g.vehicle_user["id"], request.form.get("license_plate", "")
            )
        except database.VehicleConflict as error:
            return render_profile(str(error), 409)
        except ValueError as error:
            return render_profile(str(error), 400)
        if wants_json():
            return jsonify(ok=True)
        return redirect(url_for("vehicles.index"), code=303)

    @vehicles.post("/vehicles/<int:vehicle_id>/archive")
    def archive(vehicle_id):
        if vehicle_id > 2**63 - 1:
            return vehicle_error("Vehicle not found", 404)
        try:
            found = database.archive_vehicle(get_db(writable=True), g.vehicle_user["id"], vehicle_id)
        except database.VehicleConflict as error:
            return render_profile(str(error), 409)
        if not found:
            return vehicle_error("Vehicle not found", 404)
        if wants_json():
            return jsonify(ok=True)
        return redirect(url_for("vehicles.index"), code=303)

    return vehicles
