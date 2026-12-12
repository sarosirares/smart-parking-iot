"""Flask application for the Smart Parking prototype."""

import os
import sqlite3
import time
from datetime import timedelta
from pathlib import Path

from flask import Flask, g, jsonify, render_template, session

from . import admin, auth, database, payments, reservations, vehicles


TEMPLATE_DIR = Path(__file__).resolve().parents[1] / "frontend" / "templates"
STATIC_DIR = TEMPLATE_DIR.parent / "static"


def create_app(database_path=database.DEFAULT_DATABASE_PATH):
    database.sensor_cutoff(0)  # Validate the optional hardware freshness setting.
    app = Flask(__name__, template_folder=str(TEMPLATE_DIR), static_folder=str(STATIC_DIR))
    app.config.update(
        DATABASE_PATH=Path(database_path),
        SECRET_KEY=os.environ.get("SMART_PARKING_SECRET_KEY") or None,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get("SMART_PARKING_SECURE_COOKIE") == "1",
        SESSION_REFRESH_EACH_REQUEST=False,
        PERMANENT_SESSION_LIFETIME=timedelta(seconds=auth.SESSION_SECONDS),
        ARRIVAL_WINDOW_SECONDS=reservations.arrival_window_seconds(
            os.environ.get("SMART_PARKING_ARRIVAL_WINDOW_SECONDS")
        ),
    )
    app.config.update(payments.settings())

    def get_db(*, writable=False):
        key = "write_db" if writable else "read_db"
        if key not in g:
            path = app.config["DATABASE_PATH"]
            # sqlite3.connect() would otherwise create an empty file.
            try:
                if not path.is_file():
                    raise sqlite3.OperationalError("Parking database file is missing")
                setattr(g, key, database.connect(path))
            except (OSError, RuntimeError):
                raise sqlite3.OperationalError("Could not open database") from None
            if not writable:
                getattr(g, key).execute("PRAGMA query_only = ON")
        return getattr(g, key)

    @app.teardown_appcontext
    def close_db(_error):
        for key in ("read_db", "write_db"):
            connection = g.pop(key, None)
            if connection is not None:
                connection.close()

    app.register_blueprint(auth.create_blueprint(get_db))
    app.register_blueprint(vehicles.create_blueprint(get_db))
    app.register_blueprint(reservations.create_blueprint(get_db))
    app.register_blueprint(payments.create_blueprint(get_db))
    app.register_blueprint(admin.create_blueprint(get_db))
    admin.bootstrap_admin(app.config["DATABASE_PATH"])

    @app.get("/")
    def index():
        user = parking_user()
        if user:
            return render_parking(user)
        return render_template("welcome.html", auth_enabled=bool(app.secret_key)), {"Cache-Control": "no-store"}

    def parking_user():
        if app.secret_key and "user_id" in session:
            try:
                return auth.current_user(get_db)
            except sqlite3.Error:
                app.logger.warning("Could not load the signed-in account")
        return None

    @app.get("/parking")
    def parking():
        return render_parking(parking_user())

    def render_parking(user):
        saved_vehicles = []
        if user:
            try:
                saved_vehicles = database.list_vehicles(get_db(), user["id"])
            except sqlite3.Error:
                app.logger.warning("Could not load the signed-in account")
        return render_template(
            "index.html", auth_enabled=bool(app.secret_key), user=user,
            saved_vehicles=saved_vehicles,
            csrf_token=auth.csrf_token() if app.secret_key else None,
        ), {"Cache-Control": "no-store"}

    @app.get("/api/health")
    def health():
        try:
            get_db().execute(
                "SELECT spot_number, is_occupied, updated_at FROM parking_spots LIMIT 1"
            ).fetchone()
        except sqlite3.Error:
            app.logger.error("Parking database health check failed")
            return jsonify(server="ok", database="unavailable"), 503
        return jsonify(server="ok", database="ok")

    @app.get("/api/parking/spots")
    def parking_spots():
        try:
            spots = database.parking_spot_statuses(get_db(), int(time.time()))
        except sqlite3.Error:
            app.logger.error("Could not read parking spots")
            return jsonify(error="database_unavailable"), 503
        return jsonify(spots=spots)

    return app
