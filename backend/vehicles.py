"""Account-scoped vehicle profile routes."""

import sqlite3

from flask import Blueprint, current_app, g, redirect, render_template, request, url_for

from . import auth, database


def create_blueprint(get_db):
    vehicles = Blueprint("vehicles", __name__)

    @vehicles.before_request
    def authorize():
        if not current_app.secret_key:
            return "Vehicle management is temporarily unavailable", 503
        g.vehicle_user = auth.current_user(get_db)
        if g.vehicle_user is None:
            return redirect(url_for("auth.login"), code=303)
        if request.method == "POST" and not auth.valid_csrf_token():
            return "Invalid CSRF token", 400

    @vehicles.after_request
    def prevent_caching(response):
        response.headers["Cache-Control"] = "no-store"
        return response

    @vehicles.errorhandler(sqlite3.Error)
    def handle_database_error(_error):
        current_app.logger.warning("Vehicle database operation failed")
        return "Vehicle management is temporarily unavailable", 503

    def render_profile(error=None, status=200):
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
        return redirect(url_for("vehicles.index"), code=303)

    @vehicles.post("/vehicles/<int:vehicle_id>/archive")
    def archive(vehicle_id):
        if vehicle_id > 2**63 - 1:
            return "Vehicle not found", 404
        try:
            found = database.archive_vehicle(get_db(writable=True), g.vehicle_user["id"], vehicle_id)
        except database.VehicleConflict as error:
            return render_profile(str(error), 409)
        if not found:
            return "Vehicle not found", 404
        return redirect(url_for("vehicles.index"), code=303)

    return vehicles
