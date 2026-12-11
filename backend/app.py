"""Read-only Flask endpoints for the Smart Parking prototype."""

import sqlite3
import time
from pathlib import Path

from flask import Flask, g, jsonify, render_template

from . import database


TEMPLATE_DIR = Path(__file__).resolve().parents[1] / "frontend" / "templates"


def create_app(database_path=database.DEFAULT_DATABASE_PATH):
    app = Flask(__name__, template_folder=str(TEMPLATE_DIR), static_folder=None)
    app.config["DATABASE_PATH"] = Path(database_path)

    def get_db():
        if "db" not in g:
            path = app.config["DATABASE_PATH"]
            # sqlite3.connect() would otherwise create an empty file.
            if not path.is_file():
                raise sqlite3.OperationalError("Parking database file is missing")
            g.db = database.connect(path)
            g.db.execute("PRAGMA query_only = ON")
        return g.db

    @app.teardown_appcontext
    def close_db(_error):
        connection = g.pop("db", None)
        if connection is not None:
            connection.close()

    @app.get("/")
    def index():
        return render_template("index.html")

    @app.get("/api/health")
    def health():
        try:
            get_db().execute(
                "SELECT spot_number, is_occupied, updated_at FROM parking_spots LIMIT 1"
            ).fetchone()
        except sqlite3.Error:
            app.logger.exception("Parking database health check failed")
            return jsonify(server="ok", database="unavailable"), 503
        return jsonify(server="ok", database="ok")

    @app.get("/api/parking/spots")
    def parking_spots():
        try:
            rows = get_db().execute(
                """
                SELECT p.id, p.spot_number, p.is_occupied, p.updated_at,
                       EXISTS (
                           SELECT 1 FROM reservations AS r
                           WHERE r.spot_id = p.id AND r.status = 'active' AND r.expires_at > ?
                       ) OR EXISTS (
                           SELECT 1 FROM parking_sessions AS s
                           WHERE s.spot_id = p.id AND s.status IN ('active', 'paid')
                       ) AS is_allocated
                FROM parking_spots AS p
                ORDER BY p.spot_number
                """,
                (int(time.time()),),
            ).fetchall()
        except sqlite3.Error:
            app.logger.exception("Could not read parking spots")
            return jsonify(error="database_unavailable"), 503
        return jsonify(spots=[_serialize_spot(row) for row in rows])

    return app


def _serialize_spot(row):
    reading = row["is_occupied"]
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
        "updated_at": row["updated_at"],
        "status": status,
        "is_available": status == "available",
    }
